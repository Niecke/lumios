"""Audit log helper — call write_audit_log() at each auditable event."""

from flask import has_request_context
from models import db, AuditLog, AuditLogType
from services.login_protection import get_client_ip


def _get_ip() -> str:
    if not has_request_context():
        return ""  # CLI commands run without a request
    return get_client_ip()


def write_audit_log(
    audit_type: AuditLogType,
    *,
    creator_id: int | None = None,
    related_object_type: str | None = None,
    related_object_id: str | None = None,
) -> None:
    """Insert an audit log row into the current session.

    The row is committed together with whatever surrounding transaction calls
    db.session.commit().  If you need the event persisted independently (e.g.
    for a failed login where there is no other commit), call db.session.commit()
    after this function.
    """
    entry = AuditLog(
        audit_type=audit_type,
        ip_address=_get_ip(),
        creator_id=creator_id,
        related_object_type=related_object_type,
        related_object_id=related_object_id,
    )
    db.session.add(entry)
