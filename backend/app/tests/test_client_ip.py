"""The rate limiter, the audit log and the gallery view dedupe use the
right-most trusted X-Forwarded-For entry (``get_client_ip``), never the
client-controlled leftmost one."""

from unittest.mock import MagicMock, patch

from sqlalchemy import select

from main import limiter
from models import AuditLog, AuditLogType, Library, User, db
from services.audit import write_audit_log
from blueprints.api.public import _record_library_view

CLIENT_IP = "198.51.100.9"


def _xff(spoofed, right=CLIENT_IP):
    return {"X-Forwarded-For": f"{spoofed}, {right}"}


def _audit_ips():
    return [
        row.ip_address
        for row in db.session.execute(
            select(AuditLog).where(AuditLog.audit_type == AuditLogType.login_failed)
        ).scalars()
    ]


# ---------------------------------------------------------------------------
# Rate limiter
# ---------------------------------------------------------------------------


def test_limiter_key_ignores_spoofed_leftmost_entry(app):
    keys = []
    for spoofed in ("1.2.3.4", "5.6.7.8"):
        with app.test_request_context("/", headers=_xff(spoofed)):
            keys.append(limiter._key_func())
    assert keys == [CLIENT_IP, CLIENT_IP]


def test_limiter_key_changes_with_rightmost_entry(app):
    with app.test_request_context("/", headers=_xff("1.2.3.4", "203.0.113.5")):
        assert limiter._key_func() == "203.0.113.5"


def test_limiter_key_falls_back_to_remote_addr(app):
    with app.test_request_context("/", environ_base={"REMOTE_ADDR": "192.0.2.7"}):
        assert limiter._key_func() == "192.0.2.7"


# ---------------------------------------------------------------------------
# Audit log
# ---------------------------------------------------------------------------


def test_audit_log_stores_rightmost_trusted_ip(app):
    for spoofed in ("1.2.3.4", "5.6.7.8"):
        with app.test_request_context("/", headers=_xff(spoofed)):
            write_audit_log(AuditLogType.login_failed)
            db.session.commit()
    assert _audit_ips() == [CLIENT_IP, CLIENT_IP]


def test_failed_login_with_oversized_forwarded_for_is_audited(client, regular_user):
    """A right-most entry longer than audit_logs.ip_address (45 chars) must not
    make the audit insert fail: it is not an IP, so the peer address is used."""
    resp = client.post(
        "/api/v1/auth/login",
        json={"email": regular_user.email, "password": "wrong-password"},
        headers={"X-Forwarded-For": "x" * 100},
        environ_base={"REMOTE_ADDR": "192.0.2.7"},
    )
    assert resp.status_code == 401
    assert _audit_ips() == ["192.0.2.7"]


def test_audit_log_outside_request_context_stores_empty_ip(app):
    write_audit_log(AuditLogType.login_failed)
    db.session.commit()
    assert _audit_ips() == [""]


# ---------------------------------------------------------------------------
# Gallery view dedupe
# ---------------------------------------------------------------------------


def _library():
    user = User(email="viewer-test@test.com", active=True)
    user.set_password("PhotoPass123!")
    db.session.add(user)
    db.session.commit()
    lib = Library(user_id=user.id, name="Gallery", is_private=False)
    db.session.add(lib)
    db.session.commit()
    return lib


def _view_key(app, library, headers):
    fake_redis = MagicMock()
    fake_redis.set.return_value = True
    with patch("blueprints.api.public.get_redis", return_value=fake_redis):
        with app.test_request_context("/", headers=headers):
            _record_library_view(library)
    fake_redis.set.assert_called_once()
    return fake_redis.set.call_args.args[0]


def test_view_dedupe_key_ignores_spoofed_leftmost_entry(app):
    library = _library()
    first = _view_key(app, library, _xff("1.2.3.4"))
    second = _view_key(app, library, _xff("5.6.7.8"))
    assert first == second
    assert first.startswith(f"library:viewed:{library.id}:")


def test_view_dedupe_key_differs_for_other_client(app):
    library = _library()
    first = _view_key(app, library, _xff("1.2.3.4"))
    other = _view_key(app, library, _xff("1.2.3.4", "203.0.113.5"))
    assert first != other
