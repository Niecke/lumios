"""
Password-protected galleries: the unlock route, the access cookie and the 401
of every public library route without it.
"""

from unittest.mock import patch

import pytest
from sqlalchemy import func, select, text

from config import FAILED_LOGIN_BLOCK_MINUTES, FAILED_LOGIN_MAX_ATTEMPTS
from models import (
    db,
    AuditLog,
    CustomerState,
    Image,
    Library,
    Notification,
    Video,
)
from test_api_public import (  # noqa: F401  (fixtures)
    OWNER_STATES,
    _owner_state_requests,
    _set_owner_state,
    owner_library,
    photographer,
    photographer_role,
    video_enabled,
)

BASE = "/api/v1/public"
PASSWORD = "summer2026"
LOCKED = {
    "error": "Gallery password required",
    "code": "gallery_password_required",
}

# Route name (as in _owner_state_requests) -> (URL rule suffix, method)
ROUTES = {
    "view": ("", "GET"),
    "image_state": ("/images/<image_uuid>/state", "PATCH"),
    "video_state": ("/videos/<video_uuid>/state", "PATCH"),
    "finish": ("/finish", "POST"),
    "image_download": ("/images/<image_uuid>/download", "GET"),
    "video_download": ("/videos/<video_uuid>/download", "GET"),
    "zip_download": ("/download", "GET"),
    "image_upload": ("/images", "POST"),
    "video_init": ("/videos/init", "POST"),
    "video_finalize": ("/videos/<video_uuid>/finalize", "POST"),
    "video_status": ("/videos/<video_uuid>", "GET"),
}


@pytest.fixture
def library(owner_library):
    owner_library.set_password(PASSWORD)
    db.session.commit()
    return owner_library


@pytest.fixture
def storage_mocks(video_enabled):
    with patch("blueprints.api.public.storage") as public_st, patch(
        "services.images.storage"
    ) as images_st, patch("services.videos.storage") as videos_st, patch(
        "blueprints.api.public.notify_gallery_finished"
    ) as notify:
        public_st.presign_many.side_effect = lambda reqs: {r: "http://x/y" for r in reqs}
        public_st.get_presigned_download_url.return_value = "http://x/y"
        public_st.iter_object_chunks.return_value = [b"data"]
        videos_st.create_presigned_put_url.return_value = "http://x/put"
        yield [public_st, images_st, videos_st, notify]


def _unlock(client, lib, password=PASSWORD, ip=None):
    headers = {"X-Forwarded-For": ip} if ip else {}
    return client.post(
        f"{BASE}/libraries/{lib.uuid}/unlock",
        json={"password": password},
        headers=headers,
    )


def _view(client, lib):
    return client.get(f"{BASE}/libraries/{lib.uuid}")


def _cookie_path(lib):
    return f"/api/v1/public/libraries/{lib.uuid}"


def _cookie(client, lib):
    return client.get_cookie("gallery_access", path=_cookie_path(lib))


def _send(client, lib, name):
    return dict(_owner_state_requests(client, lib))[name]()


class TestEveryPublicRoute:
    def test_all_routes_are_covered(self, app):
        """A new route under /libraries/<uuid> needs an entry here (and the check)."""
        prefix = f"{BASE}/libraries/<library_uuid>"
        registered = {
            (rule.rule.removeprefix(prefix), method)
            for rule in app.url_map.iter_rules()
            if rule.rule.startswith(prefix)
            for method in rule.methods - {"HEAD", "OPTIONS"}
        }
        assert registered == set(ROUTES.values()) | {("/unlock", "POST")}

    def test_request_list_matches_the_routes(self, client, library):
        assert {name for name, _ in _owner_state_requests(client, library)} == set(ROUTES)

    @pytest.mark.parametrize("name", ROUTES)
    def test_locked_returns_401(self, client, library, storage_mocks, name):
        res = _send(client, library, name)
        assert res.status_code == 401
        assert res.get_json() == LOCKED
        assert res.headers["Cache-Control"] == "no-store"

    @pytest.mark.parametrize("name", ROUTES)
    def test_unlocked_works_as_before(self, client, library, storage_mocks, name):
        assert _unlock(client, library).status_code == 200
        res = _send(client, library, name)
        # finalize: the fixture's video is ready, not uploading
        expected = {"image_upload": 201, "video_init": 201, "video_finalize": 409}
        assert res.status_code == expected.get(name, 200)

    def test_locked_requests_change_nothing(self, client, library, storage_mocks):
        image = db.session.execute(select(Image)).scalar_one()
        image.customer_state = CustomerState.none
        db.session.commit()

        with patch("blueprints.api.public.record_share_link_view") as metric:
            for _, send in _owner_state_requests(client, library):
                assert send().status_code == 401
        metric.assert_not_called()

        db.session.expire_all()
        lib = db.session.get(Library, library.id)
        assert lib.finished_at is None
        assert lib.last_viewed_at is None
        assert db.session.execute(select(Image)).scalar_one().customer_state == CustomerState.none
        assert db.session.execute(select(Video)).scalar_one().customer_state == CustomerState.none
        for model in (Notification, AuditLog):
            assert db.session.scalar(select(func.count()).select_from(model)) == 0
        assert db.session.scalar(text("SELECT count(*) FROM procrastinate_jobs")) == 0
        for mock in storage_mocks:
            assert not mock.method_calls
            mock.assert_not_called()

    def test_locked_view_never_uses_the_page_cache(self, client, library):
        cached = {"library": {"uuid": library.uuid, "name": library.name}, "images": []}
        with patch("blueprints.api.public.cache_get", return_value=cached) as cache, patch(
            "blueprints.api.public._record_library_view"
        ) as record:
            res = _view(client, library)
        assert res.status_code == 401
        assert library.name not in res.get_data(as_text=True)
        cache.assert_not_called()
        record.assert_not_called()

    def test_unlocked_view_is_not_stored_by_the_browser(
        self, client, library, storage_mocks
    ):
        _unlock(client, library)
        assert _view(client, library).headers["Cache-Control"] == "no-store"
        cached = {"library": {}, "images": []}
        with patch("blueprints.api.public.cache_get", return_value=cached), patch(
            "blueprints.api.public.public_library_cache_key", return_value="k"
        ):
            res = _view(client, library)
        assert res.get_json() == cached
        assert res.headers["Cache-Control"] == "no-store"

    @pytest.mark.parametrize("name", ROUTES)
    def test_gallery_without_password_needs_no_cookie(
        self, client, owner_library, storage_mocks, name
    ):
        assert _send(client, owner_library, name).status_code != 401


class TestUnlock:
    def test_right_password(self, client, library):
        res = _unlock(client, library)
        assert res.status_code == 200
        assert res.get_json() == {"ok": True}
        assert _cookie(client, library) is not None

    def test_surrounding_spaces_are_ignored(self, client, library):
        assert _unlock(client, library, f"  {PASSWORD} ").status_code == 200

    @pytest.mark.parametrize("password", ["wrong-password", "a" * 129, "\ud800abcdef"])
    def test_wrong_password(self, client, library, password):
        res = _unlock(client, library, password)
        assert res.status_code == 403
        assert res.get_json() == {"error": "Wrong gallery password"}
        assert "Set-Cookie" not in res.headers

    def test_too_long_password_is_not_hashed(self, client, library):
        with patch.object(Library, "verify_password") as verify:
            assert _unlock(client, library, "a" * 129).status_code == 403
        verify.assert_not_called()

    @pytest.mark.parametrize(
        "body", [None, {}, {"password": ""}, {"password": "   "}, {"password": 123456}, ["x"]]
    )
    def test_missing_password(self, client, library, body):
        url = f"{BASE}/libraries/{library.uuid}/unlock"
        for _ in range(FAILED_LOGIN_MAX_ATTEMPTS + 1):
            res = client.post(url, json=body)
            # not counted as an attempt
            assert res.status_code == 400
        assert res.get_json() == {"error": "Password is required"}

    def test_gallery_without_password(self, client, owner_library):
        res = _unlock(client, owner_library)
        assert res.status_code == 200
        assert "Set-Cookie" not in res.headers

    def test_private_gallery_is_404(self, client, library):
        library.is_private = True
        db.session.commit()
        self._assert_not_found(client, library)

    def test_deleted_gallery_is_404(self, client, library):
        library.deleted_at = library.created_at
        db.session.commit()
        self._assert_not_found(client, library)

    @pytest.mark.parametrize("state", sorted(OWNER_STATES))
    def test_gallery_of_inactive_owner_is_404(self, client, library, photographer, state):
        _set_owner_state(photographer, state)
        self._assert_not_found(client, library)

    def test_private_gallery_is_404_on_a_locked_route(self, client, library):
        library.is_private = True
        db.session.commit()
        res = _view(client, library)
        assert res.status_code == 404
        assert res.get_json() == {"error": "Library not found"}

    def _assert_not_found(self, client, library):
        res = _unlock(client, library)
        assert res.status_code == 404
        assert res.get_json() == {"error": "Library not found"}


class TestCookie:
    @pytest.fixture(autouse=True)
    def _storage(self, storage_mocks):
        pass

    def test_attributes(self, client, library):
        header = _unlock(client, library).headers["Set-Cookie"]
        assert header.startswith("gallery_access=")
        assert "HttpOnly" in header
        assert "SameSite=Lax" in header
        assert f"Path={_cookie_path(library)}" in header
        assert "Expires" not in header
        assert "Max-Age" not in header
        assert "Secure" not in header  # DEBUG in tests

    def test_secure_outside_debug(self, client, library):
        with patch("services.gallery_access.DEBUG", False):
            assert "Secure" in _unlock(client, library).headers["Set-Cookie"]

    def test_tampered_cookie(self, client, library):
        _unlock(client, library)
        value = _cookie(client, library).value
        for bad in ("x" + value[1:], value[:-2], "garbage"):
            client.set_cookie("gallery_access", bad, path=_cookie_path(library))
            assert _view(client, library).status_code == 401

    def test_expired_cookie(self, client, library):
        _unlock(client, library)
        with patch("services.gallery_access.GALLERY_ACCESS_MAX_AGE", -1):
            assert _view(client, library).status_code == 401

    def test_cookie_of_another_gallery(self, client, library, photographer):
        other = Library(user_id=photographer.id, name="Other")
        db.session.add(other)
        db.session.commit()
        # same hash, so only the uuid in the cookie tells them apart
        other.password_hash = library.password_hash
        db.session.commit()
        _unlock(client, other)
        client.set_cookie(
            "gallery_access", _cookie(client, other).value, path=_cookie_path(library)
        )
        assert _view(client, library).status_code == 401

    def test_changed_password_locks_out(self, client, library):
        _unlock(client, library)
        assert _view(client, library).status_code == 200
        # the same text again is a new hash too
        library.set_password(PASSWORD)
        db.session.commit()
        assert _view(client, library).status_code == 401

    def test_removed_password_opens_the_gallery(self, client, library):
        assert _view(client, library).status_code == 401
        library.set_password(None)
        db.session.commit()
        assert _view(client, library).status_code == 200


class TestAttempts:
    def _fail(self, client, library, ip="198.51.100.1"):
        for _ in range(FAILED_LOGIN_MAX_ATTEMPTS):
            assert _unlock(client, library, "wrong-password", ip).status_code == 403

    def test_blocked_even_with_the_right_password(self, client, library):
        self._fail(client, library)
        with patch.object(Library, "verify_password") as verify:
            res = _unlock(client, library, PASSWORD, "198.51.100.1")
        assert res.status_code == 429
        assert res.get_json() == {
            "error": "Too many attempts. Please try again later."
        }
        assert 0 < int(res.headers["Retry-After"]) <= FAILED_LOGIN_BLOCK_MINUTES * 60
        verify.assert_not_called()

    def test_other_ip_gallery_and_login_are_not_affected(
        self, client, library, photographer
    ):
        other = Library(user_id=photographer.id, name="Other")
        other.set_password(PASSWORD)
        db.session.add(other)
        db.session.commit()
        self._fail(client, library)

        ip = "198.51.100.1"
        assert _unlock(client, library, PASSWORD, "198.51.100.2").status_code == 200
        assert _unlock(client, other, PASSWORD, ip).status_code == 200
        res = client.post(
            "/api/v1/auth/login",
            json={"email": "photo@test.com", "password": "PhotoPass123!"},
            headers={"X-Forwarded-For": ip},
        )
        assert res.status_code == 200

    def test_success_clears_the_counter(self, client, library):
        for _ in range(2):
            for _ in range(FAILED_LOGIN_MAX_ATTEMPTS - 1):
                assert _unlock(client, library, "wrong-password").status_code == 403
            assert _unlock(client, library).status_code == 200
