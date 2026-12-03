"""
Tests for authentication routes: /login, /logout, and the protected index /.
"""

import pytest

from conftest import do_login, do_logout


class TestLoginPage:
    def test_get_login_returns_200(self, client):
        response = client.get("/login")
        assert response.status_code == 200

    def test_get_login_contains_form(self, client):
        response = client.get("/login")
        html = response.data.decode()
        assert "email" in html.lower()
        assert "password" in html.lower()


class TestLoginPost:
    def test_valid_credentials_redirect_to_index(self, client, regular_user):
        response = client.post(
            "/login",
            data={"email": "user@test.com", "password": "UserPass123!"},
            follow_redirects=False,
        )
        assert response.status_code == 302
        assert response.location.endswith("/")

    def test_valid_credentials_follow_redirect_shows_index(self, client, regular_user):
        response = do_login(client, "user@test.com", "UserPass123!")
        assert response.status_code == 200

    def test_wrong_password_stays_on_login(self, client, regular_user):
        response = do_login(client, "user@test.com", "WrongPassword!")
        assert response.status_code == 200
        html = response.data.decode()
        assert "Invalid email or password" in html

    def test_ssr_login_blocked_after_max_failed_attempts(self, client, regular_user):
        from config import FAILED_LOGIN_MAX_ATTEMPTS

        for _ in range(FAILED_LOGIN_MAX_ATTEMPTS):
            do_login(client, "user@test.com", "WrongPassword!")
        response = do_login(client, "user@test.com", "UserPass123!")
        assert response.status_code == 429
        assert "Too many failed login attempts" in response.data.decode()

    def test_nonexistent_email_shows_error(self, client):
        response = do_login(client, "ghost@test.com", "SomePassword1!")
        assert response.status_code == 200
        html = response.data.decode()
        assert "Invalid email or password" in html

    def test_inactive_user_cannot_login(self, client, inactive_user):
        response = do_login(client, "inactive@test.com", "InactivePass123!")
        assert response.status_code == 200
        html = response.data.decode()
        assert "Invalid email or password" in html

    def test_inactive_user_has_no_session_after_login_attempt(
        self, client, inactive_user
    ):
        client.post(
            "/login",
            data={"email": "inactive@test.com", "password": "InactivePass123!"},
        )
        with client.session_transaction() as sess:
            assert "user_id" not in sess

    def test_empty_email_and_password(self, client):
        response = do_login(client, "", "")
        assert response.status_code == 200
        html = response.data.decode()
        assert "Invalid email or password" in html

    def test_session_contains_user_id_after_login(self, client, regular_user):
        with client.session_transaction() as sess:
            assert "user_id" not in sess

        client.post(
            "/login",
            data={"email": "user@test.com", "password": "UserPass123!"},
        )

        with client.session_transaction() as sess:
            assert sess.get("user_id") == regular_user.id

    def test_session_contains_email_after_login(self, client, regular_user):
        client.post(
            "/login",
            data={"email": "user@test.com", "password": "UserPass123!"},
        )
        with client.session_transaction() as sess:
            assert sess.get("email") == "user@test.com"

    def test_admin_user_can_login(self, client, admin_user):
        response = do_login(client, "admin@test.com", "AdminPass123!")
        assert response.status_code == 200

    def test_login_already_authenticated_user(self, client, regular_user):
        # Logging in a second time should still work (session is cleared then reset)
        do_login(client, "user@test.com", "UserPass123!")
        response = do_login(client, "user@test.com", "UserPass123!")
        assert response.status_code == 200


class TestLogout:
    def test_logout_clears_session(self, client, regular_user):
        do_login(client, "user@test.com", "UserPass123!")

        with client.session_transaction() as sess:
            assert "user_id" in sess

        do_logout(client)

        with client.session_transaction() as sess:
            assert "user_id" not in sess

    def test_logout_redirects_to_index(self, client, regular_user):
        do_login(client, "user@test.com", "UserPass123!")
        response = client.post("/logout", follow_redirects=False)
        assert response.status_code == 302

    def test_logout_shows_success_message(self, client, regular_user):
        do_login(client, "user@test.com", "UserPass123!")
        response = do_logout(client)
        html = response.data.decode()
        assert "Logged out successfully" in html

    def test_logout_when_not_logged_in(self, client):
        # Logout without being logged in should not crash
        response = client.post("/logout", follow_redirects=True)
        assert response.status_code == 200

    def test_logout_requires_post(self, client):
        # GET /logout should not be a valid route
        response = client.get("/logout")
        assert response.status_code == 405


class TestIndexRoute:
    def test_index_redirects_unauthenticated(self, client):
        response = client.get("/", follow_redirects=False)
        assert response.status_code == 302
        assert "/login" in response.location

    def test_index_accessible_when_logged_in(self, client, admin_user):
        do_login(client, "admin@test.com", "AdminPass123!")
        response = client.get("/")
        assert response.status_code == 200

    def test_index_after_logout_redirects_again(self, client, regular_user):
        do_login(client, "user@test.com", "UserPass123!")
        do_logout(client)
        response = client.get("/", follow_redirects=False)
        assert response.status_code == 302
        assert "/login" in response.location


class TestSessionBackend:
    def test_filesystem_session_configured_with_cachelib(self):
        from unittest.mock import patch

        from cachelib.file import FileSystemCache
        from flask_session.cachelib import CacheLibSessionInterface

        import main

        with patch.object(main, "REDIS_URL", None):
            app = main.create_app(
                test_config={"TESTING": True, "RATELIMIT_ENABLED": False}
            )

        assert app.config["SESSION_TYPE"] == "cachelib"
        assert isinstance(app.config["SESSION_CACHELIB"], FileSystemCache)
        assert isinstance(app.session_interface, CacheLibSessionInterface)

    def test_redis_session_configured_when_redis_url_set(self):
        import redis
        from unittest.mock import patch

        from flask_session.redis import RedisSessionInterface

        import main

        with (
            patch.object(main, "REDIS_URL", "redis://redis:6379/0"),
            patch(
                "services.redis_client.get_redis_session", return_value=redis.Redis()
            ),
        ):
            app = main.create_app(
                test_config={"TESTING": True, "RATELIMIT_ENABLED": False}
            )

        assert app.config["SESSION_TYPE"] == "redis"
        assert isinstance(app.session_interface, RedisSessionInterface)


class TestSessionLifetime:
    """Admin UI sessions end ADMIN_SESSION_LIFETIME_SECONDS after login and when
    the password changes after login."""

    def _backdate(self, user, seconds=3600):
        from datetime import datetime, timedelta, timezone
        from models import db

        user.password_changed_at = datetime.now(timezone.utc) - timedelta(
            seconds=seconds
        )
        db.session.commit()

    def _assert_logged_out(self, client):
        response = client.get("/change_password", follow_redirects=False)
        assert response.status_code == 302
        assert "/login" in response.location
        with client.session_transaction() as sess:
            assert "user_id" not in sess

    def test_lifetime_is_eight_hours(self, app):
        from datetime import timedelta

        assert app.config["PERMANENT_SESSION_LIFETIME"] == timedelta(hours=8)

    @pytest.mark.parametrize("value", ["0", "-1"])
    def test_non_positive_lifetime_refuses_to_start(self, value):
        import os
        import subprocess
        import sys

        env = dict(os.environ, ADMIN_SESSION_LIFETIME_SECONDS=value)
        app_dir = os.path.dirname(os.path.dirname(os.path.abspath(__file__)))
        result = subprocess.run(
            [sys.executable, "-I", "-c", "import sys; sys.path.insert(0, sys.argv[1]); import config", app_dir],
            env=env,
            capture_output=True,
            text=True,
        )
        assert result.returncode != 0
        assert "ADMIN_SESSION_LIFETIME_SECONDS must be greater than 0" in result.stderr

    def test_login_stamps_auth_at(self, client, regular_user):
        import time

        before = int(time.time())
        do_login(client, "user@test.com", "UserPass123!")
        with client.session_transaction() as sess:
            assert before <= sess["auth_at"] <= int(time.time())

    def test_fresh_session_stays_logged_in(self, client, regular_user):
        do_login(client, "user@test.com", "UserPass123!")
        response = client.get("/change_password", follow_redirects=False)
        assert response.status_code == 200

    def test_session_older_than_lifetime_is_logged_out(self, app, client, regular_user):
        self._backdate(regular_user, seconds=10 * 3600)
        do_login(client, "user@test.com", "UserPass123!")
        lifetime = int(app.config["PERMANENT_SESSION_LIFETIME"].total_seconds())
        with client.session_transaction() as sess:
            sess["auth_at"] -= lifetime + 1
        self._assert_logged_out(client)

    def test_session_just_inside_lifetime_stays(self, app, client, regular_user):
        self._backdate(regular_user, seconds=10 * 3600)
        do_login(client, "user@test.com", "UserPass123!")
        lifetime = int(app.config["PERMANENT_SESSION_LIFETIME"].total_seconds())
        with client.session_transaction() as sess:
            sess["auth_at"] -= lifetime - 60
        assert client.get("/change_password", follow_redirects=False).status_code == 200

    def test_continuous_use_does_not_extend_session(self, app, client, regular_user):
        self._backdate(regular_user, seconds=10 * 3600)
        do_login(client, "user@test.com", "UserPass123!")
        lifetime = int(app.config["PERMANENT_SESSION_LIFETIME"].total_seconds())
        with client.session_transaction() as sess:
            sess["auth_at"] -= lifetime - 30
        # Using the session does not move auth_at forward
        assert client.get("/change_password", follow_redirects=False).status_code == 200
        with client.session_transaction() as sess:
            sess["auth_at"] -= 31
        self._assert_logged_out(client)

    def test_session_without_auth_at_is_logged_out(self, client, regular_user):
        do_login(client, "user@test.com", "UserPass123!")
        with client.session_transaction() as sess:
            del sess["auth_at"]
        self._assert_logged_out(client)

    def test_session_before_password_change_is_logged_out(self, client, regular_user):
        from datetime import datetime, timedelta, timezone
        from models import db

        self._backdate(regular_user)
        do_login(client, "user@test.com", "UserPass123!")
        regular_user.password_changed_at = datetime.now(timezone.utc) + timedelta(
            seconds=5
        )
        db.session.commit()
        self._assert_logged_out(client)
