"""
Tests for the admin blueprint: users, user_create, user_delete, user_edit.
"""

import json

import pytest
from datetime import datetime, timezone, timedelta
from html import unescape
from unittest.mock import patch
from conftest import do_login
from config import ACCOUNT_RETENTION_DAYS
from models import db, User, AgbUpdate, AuditLog, AuditLogType
from sqlalchemy import select, func


def html_text(response):
    """Decode response body and unescape HTML entities (e.g. &#34; → ")."""
    return unescape(response.data.decode())


# ---------------------------------------------------------------------------
# Helpers
# ---------------------------------------------------------------------------


def login_admin(client, admin_user):
    do_login(client, "admin@test.com", "AdminPass123!")


def login_regular(client, regular_user):
    do_login(client, "user@test.com", "UserPass123!")


# ---------------------------------------------------------------------------
# Dashboard
# ---------------------------------------------------------------------------


class TestAdminDashboard:
    def test_users_requires_login(self, client):
        response = client.get("/admin/users", follow_redirects=False)
        assert response.status_code == 302
        assert "/login" in response.location

    def test_users_requires_admin_role(self, client, regular_user):
        login_regular(client, regular_user)
        response = client.get("/admin/users", follow_redirects=True)
        # Should redirect to index with error flash, not show users
        assert response.status_code == 200
        html = html_text(response)
        assert "Access denied." in html

    def test_users_accessible_to_admin(self, client, admin_user):
        login_admin(client, admin_user)
        response = client.get("/admin/users")
        assert response.status_code == 200

    def test_users_lists_users(self, client, admin_user, regular_user):
        login_admin(client, admin_user)
        response = client.get("/admin/users")
        html = response.data.decode()
        assert "admin@test.com" in html
        assert "user@test.com" in html

    def test_users_lists_soft_deleted_users(self, client, admin_user, regular_user):
        deleted_at = datetime.now(timezone.utc)
        regular_user.deleted_at = deleted_at
        regular_user.active = False
        db.session.commit()
        login_admin(client, admin_user)

        response = client.get("/admin/users")
        html = html_text(response)

        assert response.status_code == 200
        assert "user@test.com" in html
        assert "Deleted" in html
        assert deleted_at.strftime("%Y-%m-%d") in html
        purge_date = deleted_at + timedelta(days=ACCOUNT_RETENTION_DAYS)
        assert f"purged after {purge_date.strftime('%Y-%m-%d')}" in html
        # Only the GDPR export is offered for a deleted user
        assert f"/admin/user_gdpr_export/{regular_user.id}" in html
        assert f"/admin/user_edit/{regular_user.id}" not in html
        assert f"/admin/set_password/{regular_user.id}" not in html
        assert f"/admin/user_delete/{regular_user.id}" not in html

    def test_users_active_user_has_no_deleted_badge(
        self, client, admin_user, regular_user
    ):
        login_admin(client, admin_user)
        response = client.get("/admin/users")
        html = html_text(response)
        assert "user@test.com" in html
        assert "Deleted" not in html
        assert "purged after" not in html
        assert f"/admin/user_delete/{regular_user.id}" in html


# ---------------------------------------------------------------------------
# User create
# ---------------------------------------------------------------------------


class TestAdminUserCreate:
    def test_user_create_requires_login(self, client):
        response = client.get("/admin/user_create", follow_redirects=False)
        assert response.status_code == 302
        assert "/login" in response.location

    def test_user_create_get_shows_form(self, client, admin_user):
        login_admin(client, admin_user)
        response = client.get("/admin/user_create")
        assert response.status_code == 200
        html = response.data.decode()
        assert "email" in html.lower()
        assert "password" in html.lower()

    def test_user_create_post_valid_creates_user(self, client, admin_user):
        login_admin(client, admin_user)
        response = client.post(
            "/admin/user_create",
            data={
                "email": "newuser@test.com",
                "password": "NewUserPass1!",
                "active": "on",
            },
            follow_redirects=True,
        )
        assert response.status_code == 200
        html = html_text(response)
        assert 'User "newuser@test.com" created successfully!' in html

        # Verify the user actually exists in the database
        from sqlalchemy import select

        user = db.session.execute(
            select(User).where(User.email == "newuser@test.com")
        ).scalar_one_or_none()
        assert user is not None
        assert user.active is True

    def test_user_create_post_inactive_user(self, client, admin_user):
        login_admin(client, admin_user)
        client.post(
            "/admin/user_create",
            data={"email": "inactive_new@test.com", "password": "SomePass1!"},
            follow_redirects=True,
        )
        from sqlalchemy import select

        user = db.session.execute(
            select(User).where(User.email == "inactive_new@test.com")
        ).scalar_one_or_none()
        assert user is not None
        assert user.active is False  # 'active' not in form data

    def test_user_create_duplicate_email_shows_error(
        self, client, admin_user, regular_user
    ):
        login_admin(client, admin_user)
        response = client.post(
            "/admin/user_create",
            data={"email": "user@test.com", "password": "SomePass1!"},
            follow_redirects=True,
        )
        html = response.data.decode()
        assert "Email already exists!" in html

    def test_user_create_password_too_short_shows_error(self, client, admin_user):
        login_admin(client, admin_user)
        response = client.post(
            "/admin/user_create",
            data={"email": "short@test.com", "password": "short"},
            follow_redirects=True,
        )
        # Should stay on the create page with a validation error
        assert response.status_code == 200
        html = response.data.decode()
        # The ValueError message from set_password is flashed
        assert "Password needs to be longer than" in html or "error" in html.lower()

    def test_user_create_preserves_email_on_password_error(self, client, admin_user):
        login_admin(client, admin_user)
        response = client.post(
            "/admin/user_create",
            data={"email": "preserved@test.com", "password": "sh"},
            follow_redirects=True,
        )
        html = response.data.decode()
        assert "preserved@test.com" in html

    def test_user_create_requires_admin_role(self, client, regular_user):
        login_regular(client, regular_user)
        response = client.get("/admin/user_create", follow_redirects=True)
        html = html_text(response)
        assert "Access denied." in html


# ---------------------------------------------------------------------------
# User delete
# ---------------------------------------------------------------------------


class TestAdminUserDelete:
    def test_user_delete_requires_login(self, client, regular_user):
        response = client.post(
            f"/admin/user_delete/{regular_user.id}", follow_redirects=False
        )
        assert response.status_code == 302
        assert "/login" in response.location

    def test_user_delete_requires_admin_role(self, client, regular_user):
        login_regular(client, regular_user)
        response = client.post(
            f"/admin/user_delete/{regular_user.id}", follow_redirects=True
        )
        html = html_text(response)
        assert "Access denied." in html

    def test_user_delete_mails_the_cancellation_in_the_users_language(
        self, client, admin_user, regular_user
    ):
        regular_user.language = "en"
        db.session.commit()
        login_admin(client, admin_user)
        with patch("blueprints.admin.notify_account_cancellation") as mock_mail:
            client.post(f"/admin/user_delete/{regular_user.id}", follow_redirects=True)
        mock_mail.assert_called_once_with(regular_user.email, "en")

    def test_user_create_mails_the_registration_without_language(
        self, client, admin_user
    ):
        login_admin(client, admin_user)
        with patch("blueprints.admin.notify_registration") as mock_mail:
            client.post(
                "/admin/user_create",
                data={"email": "lang@test.com", "password": "NewUserPass1!"},
                follow_redirects=True,
            )
        mock_mail.assert_called_once_with("lang@test.com", None)

    def test_user_delete_removes_user(self, client, admin_user, regular_user):
        user_id = regular_user.id
        login_admin(client, admin_user)
        response = client.post(f"/admin/user_delete/{user_id}", follow_redirects=True)
        assert response.status_code == 200
        html = response.data.decode()
        assert "deleted!" in html

        # Confirm user is soft-deleted
        user = db.session.get(User, user_id)
        assert user is not None
        assert user.deleted_at is not None
        assert user.active is False

    def test_user_delete_unknown_id_shows_error(self, client, admin_user):
        login_admin(client, admin_user)
        response = client.post("/admin/user_delete/99999", follow_redirects=True)
        html = response.data.decode()
        assert "unknown" in html

    def test_user_delete_system_user_blocked(self, client, admin_user):
        protected = User(email="system@test.com", active=True, is_system=True)
        protected.set_password("ProtectedPass1!")
        db.session.add(protected)
        db.session.commit()

        login_admin(client, admin_user)
        response = client.post(
            f"/admin/user_delete/{protected.id}", follow_redirects=True
        )
        html = response.data.decode()
        assert "System users cannot be deleted." in html
        # Confirm user still exists
        assert db.session.get(User, protected.id) is not None

    def test_user_delete_already_deleted_user_blocked(
        self, client, admin_user, regular_user
    ):
        deleted_at = datetime.now(timezone.utc) - timedelta(days=3)
        regular_user.deleted_at = deleted_at
        regular_user.active = False
        db.session.commit()
        audit_count = db.session.execute(
            select(func.count(AuditLog.id)).where(
                AuditLog.audit_type == AuditLogType.user_deleted
            )
        ).scalar_one()
        login_admin(client, admin_user)

        with patch("blueprints.admin.notify_account_cancellation") as mock_mail:
            response = client.post(
                f"/admin/user_delete/{regular_user.id}", follow_redirects=True
            )

        html = html_text(response)
        assert 'User "user@test.com" is already deleted.' in html
        mock_mail.assert_not_called()
        db.session.expire_all()
        user = db.session.get(User, regular_user.id)
        assert user.deleted_at == deleted_at.replace(tzinfo=None)
        assert (
            db.session.execute(
                select(func.count(AuditLog.id)).where(
                    AuditLog.audit_type == AuditLogType.user_deleted
                )
            ).scalar_one()
            == audit_count
        )

    def test_user_delete_requires_post(self, client, admin_user, regular_user):
        login_admin(client, admin_user)
        response = client.get(f"/admin/user_delete/{regular_user.id}")
        assert response.status_code == 405


# ---------------------------------------------------------------------------
# Set password
# ---------------------------------------------------------------------------


class TestAdminSetPassword:
    def test_set_password_deleted_user_blocked(self, client, admin_user, regular_user):
        regular_user.deleted_at = datetime.now(timezone.utc)
        regular_user.active = False
        db.session.commit()
        login_admin(client, admin_user)

        response = client.get(
            f"/admin/set_password/{regular_user.id}", follow_redirects=False
        )
        assert response.status_code == 302
        assert response.location.endswith("/admin/users")

        response = client.post(
            f"/admin/set_password/{regular_user.id}",
            data={
                "new_password": "NewPassword1!",
                "confirm_password": "NewPassword1!",
            },
            follow_redirects=True,
        )
        html = html_text(response)
        assert 'User "user@test.com" is deleted and cannot be edited.' in html
        db.session.expire_all()
        user = db.session.get(User, regular_user.id)
        assert user.verify_password("UserPass123!")
        assert (
            db.session.execute(
                select(func.count(AuditLog.id)).where(
                    AuditLog.audit_type == AuditLogType.password_set_by_admin
                )
            ).scalar_one()
            == 0
        )


# ---------------------------------------------------------------------------
# User edit
# ---------------------------------------------------------------------------


class TestAdminUserEdit:
    def test_user_edit_requires_login(self, client):
        response = client.get("/admin/user_edit/1", follow_redirects=False)
        assert response.status_code == 302
        assert "/login" in response.location

    def test_user_edit_requires_admin_role(self, client, regular_user):
        login_regular(client, regular_user)
        response = client.get(
            f"/admin/user_edit/{regular_user.id}", follow_redirects=True
        )
        html = html_text(response)
        assert "Access denied." in html

    def test_user_edit_get_shows_form(self, client, admin_user, regular_user):
        login_admin(client, admin_user)
        response = client.get(f"/admin/user_edit/{regular_user.id}")
        assert response.status_code == 200
        html = response.data.decode()
        assert "password" in html.lower()
        assert "active" in html.lower()

    def test_user_edit_get_shows_email_as_readonly(
        self, client, admin_user, regular_user
    ):
        login_admin(client, admin_user)
        response = client.get(f"/admin/user_edit/{regular_user.id}")
        html = response.data.decode()
        assert "user@test.com" in html
        # email field must be disabled, not a writable input
        assert "disabled" in html

    def test_user_edit_unknown_id_redirects_with_error(self, client, admin_user):
        login_admin(client, admin_user)
        response = client.get("/admin/user_edit/99999", follow_redirects=True)
        html = html_text(response)
        assert "unknown" in html

    def test_user_edit_deleted_user_blocked(self, client, admin_user, regular_user):
        regular_user.deleted_at = datetime.now(timezone.utc)
        regular_user.active = False
        db.session.commit()
        login_admin(client, admin_user)

        response = client.get(
            f"/admin/user_edit/{regular_user.id}", follow_redirects=False
        )
        assert response.status_code == 302
        assert response.location.endswith("/admin/users")

        response = client.post(
            f"/admin/user_edit/{regular_user.id}",
            data={"password": "NewPassword1!", "active": "on"},
            follow_redirects=True,
        )
        html = html_text(response)
        assert 'User "user@test.com" is deleted and cannot be edited.' in html
        db.session.expire_all()
        user = db.session.get(User, regular_user.id)
        assert user.active is False
        assert user.verify_password("UserPass123!")

    def test_user_edit_changes_password(self, client, admin_user, regular_user):
        login_admin(client, admin_user)
        client.post(
            f"/admin/user_edit/{regular_user.id}",
            data={"password": "NewPassword1!", "active": "on"},
            follow_redirects=True,
        )
        db.session.refresh(regular_user)
        assert regular_user.verify_password("NewPassword1!")

    def test_user_edit_old_password_no_longer_works(
        self, client, admin_user, regular_user
    ):
        login_admin(client, admin_user)
        client.post(
            f"/admin/user_edit/{regular_user.id}",
            data={"password": "NewPassword1!", "active": "on"},
            follow_redirects=True,
        )
        db.session.refresh(regular_user)
        assert not regular_user.verify_password("UserPass123!")

    def test_user_edit_blank_password_keeps_existing(
        self, client, admin_user, regular_user
    ):
        login_admin(client, admin_user)
        client.post(
            f"/admin/user_edit/{regular_user.id}",
            data={"password": "", "active": "on"},
            follow_redirects=True,
        )
        db.session.refresh(regular_user)
        assert regular_user.verify_password("UserPass123!")

    def test_user_edit_deactivates_user(self, client, admin_user, regular_user):
        login_admin(client, admin_user)
        client.post(
            f"/admin/user_edit/{regular_user.id}",
            data={"password": ""},  # 'active' absent → False
            follow_redirects=True,
        )
        db.session.refresh(regular_user)
        assert regular_user.active is False

    def test_user_edit_activates_user(self, client, admin_user, inactive_user):
        login_admin(client, admin_user)
        client.post(
            f"/admin/user_edit/{inactive_user.id}",
            data={"password": "", "active": "on"},
            follow_redirects=True,
        )
        db.session.refresh(inactive_user)
        assert inactive_user.active is True

    def test_user_edit_does_not_change_email(self, client, admin_user, regular_user):
        login_admin(client, admin_user)
        client.post(
            f"/admin/user_edit/{regular_user.id}",
            data={"email": "hacked@evil.com", "password": "", "active": "on"},
            follow_redirects=True,
        )
        db.session.refresh(regular_user)
        assert regular_user.email == "user@test.com"

    def test_user_edit_system_user_email_change_blocked(self, client, admin_user):
        system = User(email="system@test.com", active=True, is_system=True)
        system.set_password("SystemPass1!")
        db.session.add(system)
        db.session.commit()

        login_admin(client, admin_user)
        response = client.post(
            f"/admin/user_edit/{system.id}",
            data={"email": "changed@evil.com", "password": "", "active": "on"},
            follow_redirects=True,
        )
        html = html_text(response)
        assert "email of a system user cannot be changed" in html
        db.session.refresh(system)
        assert system.email == "system@test.com"

    def test_user_edit_short_password_shows_error(
        self, client, admin_user, regular_user
    ):
        login_admin(client, admin_user)
        response = client.post(
            f"/admin/user_edit/{regular_user.id}",
            data={"password": "short", "active": "on"},
            follow_redirects=True,
        )
        assert response.status_code == 200
        html = response.data.decode()
        assert "Password needs to be longer than" in html

    def test_user_edit_short_password_does_not_change_password(
        self, client, admin_user, regular_user
    ):
        login_admin(client, admin_user)
        client.post(
            f"/admin/user_edit/{regular_user.id}",
            data={"password": "short", "active": "on"},
            follow_redirects=True,
        )
        db.session.refresh(regular_user)
        assert regular_user.verify_password("UserPass123!")

    def test_user_edit_success_shows_flash(self, client, admin_user, regular_user):
        login_admin(client, admin_user)
        response = client.post(
            f"/admin/user_edit/{regular_user.id}",
            data={"password": "", "active": "on"},
            follow_redirects=True,
        )
        html = html_text(response)
        assert "updated successfully!" in html


# ---------------------------------------------------------------------------
# GDPR export
# ---------------------------------------------------------------------------


class TestAdminGdprExport:

    def test_gdpr_export_requires_login(self, client, regular_user):
        resp = client.post(
            f"/admin/user_gdpr_export/{regular_user.id}",
            follow_redirects=False,
        )
        assert resp.status_code == 302
        assert "/login" in resp.location

    def test_gdpr_export_requires_admin_role(self, client, regular_user):
        login_regular(client, regular_user)
        resp = client.post(
            f"/admin/user_gdpr_export/{regular_user.id}",
            follow_redirects=True,
        )
        assert resp.status_code == 200
        html = html_text(resp)
        assert "Access denied." in html

    def test_gdpr_export_unknown_user_shows_error(self, client, admin_user):
        login_admin(client, admin_user)
        resp = client.post(
            "/admin/user_gdpr_export/99999",
            follow_redirects=True,
        )
        assert resp.status_code == 200
        html = html_text(resp)
        assert "not found" in html

    def _patch_enqueue(self, monkeypatch, result):
        calls = []

        def fake_enqueue(user_id, admin_id):
            calls.append((user_id, admin_id))
            return result

        monkeypatch.setattr(
            "blueprints.admin.gdpr_export.enqueue_gdpr_export", fake_enqueue
        )
        return calls

    def test_gdpr_export_queues_job_and_flashes_key(
        self, client, admin_user, regular_user, monkeypatch
    ):
        prefix = f"gdpr-exports/{regular_user.id}/2026-01-01T00:00:00"
        calls = self._patch_enqueue(monkeypatch, ("queued", prefix))
        login_admin(client, admin_user)

        resp = client.post(
            f"/admin/user_gdpr_export/{regular_user.id}",
            follow_redirects=True,
        )
        assert resp.status_code == 200
        assert calls == [(regular_user.id, admin_user.id)]
        html = html_text(resp)
        assert f"GDPR export queued, it will be stored at: {prefix}-part01.zip" in html
        assert f"{prefix}-part02.zip" in html

    def test_gdpr_export_already_queued_flash(
        self, client, admin_user, regular_user, monkeypatch
    ):
        self._patch_enqueue(monkeypatch, ("already_queued", None))
        login_admin(client, admin_user)

        resp = client.post(
            f"/admin/user_gdpr_export/{regular_user.id}",
            follow_redirects=True,
        )
        assert resp.status_code == 200
        assert "A GDPR export for this user is already queued." in html_text(resp)

    def test_gdpr_export_queue_error_flash(
        self, client, admin_user, regular_user, monkeypatch
    ):
        self._patch_enqueue(monkeypatch, ("error", None))
        login_admin(client, admin_user)

        resp = client.post(
            f"/admin/user_gdpr_export/{regular_user.id}",
            follow_redirects=True,
        )
        assert resp.status_code == 200
        assert "could not be queued" in html_text(resp)

    def test_gdpr_export_unknown_user_does_not_queue(
        self, client, admin_user, monkeypatch
    ):
        calls = self._patch_enqueue(monkeypatch, ("queued", "x"))
        login_admin(client, admin_user)
        client.post("/admin/user_gdpr_export/99999", follow_redirects=True)
        assert calls == []

    @pytest.mark.parametrize(
        "status", [("queued", "k"), ("already_queued", None), ("error", None)]
    )
    def test_gdpr_export_route_writes_no_audit_log(
        self, client, admin_user, regular_user, monkeypatch, status
    ):
        # The job writes the row after a successful upload, never the route.
        self._patch_enqueue(monkeypatch, status)
        login_admin(client, admin_user)
        client.post(
            f"/admin/user_gdpr_export/{regular_user.id}", follow_redirects=True
        )
        assert _audit_entries(AuditLogType.gdpr_export) == []

    def test_gdpr_export_works_for_soft_deleted_user(
        self, client, admin_user, regular_user, monkeypatch
    ):
        regular_user.deleted_at = datetime.now(timezone.utc)
        db.session.commit()
        prefix = f"gdpr-exports/{regular_user.id}/2026-01-01T00:00:00"
        calls = self._patch_enqueue(monkeypatch, ("queued", prefix))
        login_admin(client, admin_user)

        resp = client.post(
            f"/admin/user_gdpr_export/{regular_user.id}",
            follow_redirects=True,
        )
        assert resp.status_code == 200
        assert calls == [(regular_user.id, admin_user.id)]
        assert "GDPR export queued" in html_text(resp)

    def test_gdpr_export_requires_post(self, client, admin_user):
        login_admin(client, admin_user)
        resp = client.get(f"/admin/user_gdpr_export/{admin_user.id}")
        assert resp.status_code == 405

    def test_user_edit_shows_agb_acceptance_info(
        self, client, admin_user, regular_user
    ):
        regular_user.agb_version = "1.0"
        regular_user.agb_accepted_at = datetime(2026, 1, 1, tzinfo=timezone.utc)
        db.session.commit()

        login_admin(client, admin_user)
        response = client.get(f"/admin/user_edit/{regular_user.id}")
        html = response.data.decode()
        assert "1.0" in html
        assert "2026-01-01" in html


# ---------------------------------------------------------------------------
# Notify AGB
# ---------------------------------------------------------------------------


class TestNotifyAgb:
    def test_notify_agb_requires_login(self, client):
        response = client.get("/admin/notify_agb", follow_redirects=False)
        assert response.status_code == 302
        assert "/login" in response.location

    def test_notify_agb_requires_admin_role(self, client, regular_user):
        login_regular(client, regular_user)
        response = client.get("/admin/notify_agb", follow_redirects=True)
        html = html_text(response)
        assert "Access denied." in html

    def test_notify_agb_get_shows_form(self, client, admin_user):
        login_admin(client, admin_user)
        response = client.get("/admin/notify_agb")
        assert response.status_code == 200
        html = response.data.decode()
        assert "agb_version" in html
        assert "effective_date" in html

    def test_notify_agb_post_creates_agb_update_record(self, client, admin_user):
        login_admin(client, admin_user)
        effective = (datetime.now(timezone.utc) + timedelta(days=30)).date().isoformat()
        with patch("blueprints.admin.notify_agb_change"):
            response = client.post(
                "/admin/notify_agb",
                data={
                    "agb_version": "2.0",
                    "summary": "Updated data processing terms.",
                    "effective_date": effective,
                },
                follow_redirects=True,
            )
        assert response.status_code == 200
        html = html_text(response)
        assert "Terms of Service notice sent to" in html

        update = db.session.execute(
            select(AgbUpdate).where(AgbUpdate.version == "2.0")
        ).scalar_one_or_none()
        assert update is not None
        assert update.applied_at is None
        assert update.summary == "Updated data processing terms."

    def test_notify_agb_post_missing_fields_shows_error(self, client, admin_user):
        login_admin(client, admin_user)
        response = client.post(
            "/admin/notify_agb",
            data={"agb_version": "2.0"},
            follow_redirects=True,
        )
        html = html_text(response)
        assert "Please enter the version, summary and effective date." in html

    def test_notify_agb_post_invalid_date_shows_error(self, client, admin_user):
        login_admin(client, admin_user)
        with patch("blueprints.admin.notify_agb_change") as mock_mail:
            response = client.post(
                "/admin/notify_agb",
                data={
                    "agb_version": "2.0",
                    "summary": "Updated terms.",
                    "effective_date": "2026-13-40",
                },
                follow_redirects=True,
            )
        assert "Invalid date. Format: YYYY-MM-DD." in html_text(response)
        assert db.session.execute(select(func.count(AgbUpdate.id))).scalar_one() == 0
        mock_mail.assert_not_called()

    def test_notify_agb_post_sends_emails_to_active_users(
        self, client, admin_user, regular_user
    ):
        login_admin(client, admin_user)
        regular_user.language = "en"
        db.session.commit()
        effective = (datetime.now(timezone.utc) + timedelta(days=30)).date().isoformat()
        with patch("blueprints.admin.notify_agb_change") as mock_mail:
            client.post(
                "/admin/notify_agb",
                data={
                    "agb_version": "2.0",
                    "summary": "Test change.",
                    "effective_date": effective,
                },
                follow_redirects=True,
            )
        assert mock_mail.called
        called_emails = {call.args[0] for call in mock_mail.call_args_list}
        assert regular_user.email in called_emails
        (call,) = [c for c in mock_mail.call_args_list if c.args[0] == regular_user.email]
        assert call.args[1:] == ("2.0", "Test change.", effective, "en")

    def test_notify_agb_get_shows_existing_updates(self, client, admin_user):
        agb_update = AgbUpdate(
            version="1.5",
            summary="Minor wording change.",
            effective_at=datetime.now(timezone.utc) + timedelta(days=30),
        )
        db.session.add(agb_update)
        db.session.commit()

        login_admin(client, admin_user)
        response = client.get("/admin/notify_agb")
        html = response.data.decode()
        assert "1.5" in html


# ---------------------------------------------------------------------------
# User create sets AGB fields
# ---------------------------------------------------------------------------


class TestUserCreateAgbFields:
    def test_admin_created_user_has_agb_fields_set(self, client, admin_user):
        login_admin(client, admin_user)
        client.post(
            "/admin/user_create",
            data={
                "email": "agbtest@test.com",
                "password": "AgbTestPass1!",
                "active": "on",
            },
            follow_redirects=True,
        )
        user = db.session.execute(
            select(User).where(User.email == "agbtest@test.com")
        ).scalar_one_or_none()
        assert user is not None
        assert user.agb_accepted_at is not None
        assert user.agb_version is not None


# ---------------------------------------------------------------------------
# System page
# ---------------------------------------------------------------------------


def _remote_response(commit):
    from unittest.mock import MagicMock

    resp = MagicMock()
    resp.json.return_value = {"commit": commit, "version": "v1", "built_at": "t"}
    return resp


class TestAdminSystem:
    @pytest.fixture(autouse=True)
    def _no_network(self):
        from unittest.mock import patch

        with patch("services.system.storage._client"), patch(
            "services.system.requests.get", side_effect=OSError("down")
        ) as get:
            self.http_get = get
            yield

    def test_system_requires_login(self, client):
        response = client.get("/admin/system", follow_redirects=False)
        assert response.status_code == 302
        assert "/login" in response.location

    def test_system_requires_admin_role(self, client, regular_user):
        login_regular(client, regular_user)
        response = client.get("/admin/system", follow_redirects=True)
        assert response.status_code == 200
        assert "Access denied." in html_text(response)

    def test_system_accessible_to_admin(self, client, admin_user):
        login_admin(client, admin_user)
        assert client.get("/admin/system").status_code == 200

    def test_system_renders_checks_and_builds(self, client, admin_user):
        import platform
        from unittest.mock import patch

        login_admin(client, admin_user)
        with patch("services.system.storage._client") as s3, patch(
            "services.system.requests.get", side_effect=OSError("down")
        ):
            s3.head_bucket.return_value = {}
            html = html_text(client.get("/admin/system"))
        assert "PostgreSQL" in html
        assert "Redis" in html
        assert "Object storage" in html
        assert " ms" in html
        assert platform.python_version() in html
        assert "Gunicorn" in html
        assert "Backend" in html
        assert "Frontend" in html
        assert "unreachable" in html

    def test_system_handles_failing_dependency(self, client, admin_user):
        from unittest.mock import patch

        login_admin(client, admin_user)
        with patch("services.system.storage._client") as s3, patch(
            "services.system.requests.get", side_effect=OSError("down")
        ):
            s3.head_bucket.side_effect = RuntimeError("bucket gone")
            response = client.get("/admin/system")
        assert response.status_code == 200
        html = html_text(response)
        assert "A dependency is failing" in html
        assert "bucket gone" in html

    def test_system_handles_failing_database(self, client, admin_user):
        from unittest.mock import patch

        login_admin(client, admin_user)
        real_execute = db.session.execute

        def fail_select_one(stmt, *a, **kw):
            if str(stmt) == "SELECT 1":
                raise RuntimeError("db gone")
            return real_execute(stmt, *a, **kw)

        with patch("services.system.storage._client"), patch(
            "services.system.requests.get", side_effect=OSError("down")
        ), patch.object(db.session, "execute", side_effect=fail_select_one):
            response = client.get("/admin/system")
        assert response.status_code == 200
        assert "A dependency is failing" in html_text(response)

    def test_system_unreachable_component_warns(self, client, admin_user):
        from unittest.mock import patch

        login_admin(client, admin_user)
        with patch("services.system.storage._client"), patch(
            "services.system.requests.get", side_effect=OSError("down")
        ):
            html = html_text(client.get("/admin/system"))
        assert "A component is unreachable" in html

    def test_system_detects_commit_mismatch(self, client, admin_user):
        from unittest.mock import patch

        login_admin(client, admin_user)
        with patch("services.system.storage._client"), patch(
            "services.system.requests.get", return_value=_remote_response("other")
        ):
            html = html_text(client.get("/admin/system"))
        assert "not on the same commit" in html

    def test_system_matching_commits_show_no_warning(self, client, admin_user):
        from unittest.mock import patch
        from config import GIT_HASH

        login_admin(client, admin_user)
        with patch("services.system.storage._client"), patch(
            "services.system.requests.get", return_value=_remote_response(GIT_HASH)
        ):
            html = html_text(client.get("/admin/system"))
        assert "not on the same commit" not in html

    def test_system_flags_overdue_job(self, client, admin_user):
        from datetime import datetime, timedelta, timezone
        from unittest.mock import patch
        from models import db, JobRun

        db.session.add(
            JobRun(
                job_name="purge-audit-logs",
                ran_at=datetime.now(timezone.utc) - timedelta(hours=40),
                status="success",
            )
        )
        db.session.add(
            JobRun(
                job_name="purge-deleted-accounts",
                ran_at=datetime.now(timezone.utc) - timedelta(hours=1),
                status="success",
            )
        )
        db.session.add(
            JobRun(
                job_name="purge-notifications",
                ran_at=datetime.now(timezone.utc) - timedelta(hours=1),
                status="success",
            )
        )
        db.session.commit()
        login_admin(client, admin_user)
        with patch("services.system.storage._client"), patch(
            "services.system.requests.get", side_effect=OSError("down")
        ):
            html = html_text(client.get("/admin/system"))
        assert html.count(">overdue<") == 1
        assert "on time" in html

    def test_system_flags_failed_job(self, client, admin_user):
        from datetime import datetime, timezone
        from unittest.mock import patch
        from models import db, JobRun

        db.session.add(
            JobRun(
                job_name="purge-audit-logs",
                ran_at=datetime.now(timezone.utc),
                status="failed",
                error_message="boom",
            )
        )
        db.session.commit()
        login_admin(client, admin_user)
        with patch("services.system.storage._client"), patch(
            "services.system.requests.get", side_effect=OSError("down")
        ):
            html = html_text(client.get("/admin/system"))
        assert ">failed<" in html
        assert "boom" in html

    def _backup_status(self, db_status="ok", overdue=False, detail=""):
        archives = [
            {"name": "lumios-postgres-20261102T030000.tar", "created": "2026-11-02 03:00", "size": 2048}
        ]
        database = {
            "name": "backup-database", "status": db_status, "detail": detail,
            "last_backup": "2026-11-02 03:00", "age_hours": 40.0 if overdue else 2.0,
            "is_overdue": overdue, "total_size": 4096, "archive_count": 2,
            "archives": archives,
        }
        photos = {
            "name": "backup-photos", "status": "ok", "detail": "",
            "last_backup": "2026-11-02 04:00", "age_hours": 1.0, "is_overdue": False,
            "total_size": 1048576, "file_count": 7,
        }
        return {"database": database, "photos": photos}

    def test_system_renders_backups_section(self, client, admin_user):
        from unittest.mock import patch

        login_admin(client, admin_user)
        with patch("services.system.get_backup_status", return_value=self._backup_status()):
            html = html_text(client.get("/admin/system"))
        assert "Backups" in html
        assert "Database Archives" in html
        assert "lumios-postgres-20261102T030000.tar" in html
        assert "2.0 kB" in html
        assert "7 files" in html
        assert "on time" in html

    def test_system_flags_overdue_backup(self, client, admin_user):
        from unittest.mock import patch

        login_admin(client, admin_user)
        with patch("services.system.get_backup_status", return_value=self._backup_status(overdue=True)):
            html = html_text(client.get("/admin/system"))
        assert "overdue" in html

    def test_verdict_warns_on_backup_problem(self):
        from services.system import _verdict

        ok = [{"status": "ok"}]
        assert _verdict(ok, False, [], False, self._backup_status())[0] == "ok"
        overdue = self._backup_status(overdue=True)
        assert _verdict(ok, False, [], False, overdue) == (
            "warning", "A backup is overdue or unavailable")
        down = self._backup_status(db_status="unavailable")
        assert _verdict(ok, False, [], False, down)[0] == "warning"

    def test_system_handles_unavailable_backup(self, client, admin_user):
        from unittest.mock import patch

        login_admin(client, admin_user)
        status = self._backup_status(db_status="unavailable", detail="ClientError: AccessDenied")
        with patch("services.system.get_backup_status", return_value=status):
            response = client.get("/admin/system")
        assert response.status_code == 200
        html = html_text(response)
        assert "unavailable" in html
        assert "ClientError: AccessDenied" in html

    def test_system_shows_backups_not_configured(self, client, admin_user):
        login_admin(client, admin_user)
        html = html_text(client.get("/admin/system"))
        assert "not configured" in html

    def test_dashboard_shows_backup_status(self, client, admin_user):
        from unittest.mock import patch

        login_admin(client, admin_user)
        with patch("blueprints.admin.get_backup_summary", return_value=list(self._backup_status().values())):
            html = html_text(client.get("/"))
        assert "backup-database" in html
        assert "backup-photos" in html
        assert "7 files" in html

    def test_dashboard_status_card(self, client, admin_user):
        from config import GIT_HASH

        login_admin(client, admin_user)
        response = client.get("/")
        self.http_get.assert_not_called()
        html = response.get_data(as_text=True)
        assert 'id="system-status-card"' in html
        assert "status-dot" in html
        assert GIT_HASH[:8] in html
        assert "/admin/system" in html

    def test_footer_shows_version_and_commit(self, client, admin_user):
        from unittest.mock import patch
        from config import APP_VERSION, GIT_HASH

        login_admin(client, admin_user)
        with patch("services.system.storage._client"), patch(
            "services.system.requests.get", side_effect=OSError("down")
        ):
            html = html_text(client.get("/admin/system"))
        assert f"{APP_VERSION} · {GIT_HASH[:8]}" in html


# ---------------------------------------------------------------------------
# POST /admin/user_activate/<id>, /admin/user_resend_activation/<id>
# ---------------------------------------------------------------------------


@pytest.fixture
def pending_user():
    user = User(
        email="pending@test.com",
        active=False,
        activation_pending=True,
        activation_token="old-token",
        activation_token_created_at=datetime.now(timezone.utc),
    )
    user.set_password("PendingPass123!")
    db.session.add(user)
    db.session.commit()
    return user


def _beta_slots_used():
    return db.session.scalar(
        select(func.count(User.id)).where(
            db.or_(User.active.is_(True), User.activation_pending.is_(True)),
            User.deleted_at.is_(None),
        )
    )


def _audit_entries(audit_type):
    return (
        db.session.execute(select(AuditLog).where(AuditLog.audit_type == audit_type))
        .scalars()
        .all()
    )


class TestAdminUserActivate:
    def test_requires_login(self, client, pending_user):
        response = client.post(f"/admin/user_activate/{pending_user.id}")
        assert response.status_code == 302
        assert "/login" in response.location

    def test_requires_admin_role(self, client, regular_user, pending_user):
        login_regular(client, regular_user)
        response = client.post(
            f"/admin/user_activate/{pending_user.id}", follow_redirects=True
        )
        assert "Access denied." in html_text(response)
        assert db.session.get(User, pending_user.id).activation_pending is True

    def test_requires_post(self, client, admin_user, pending_user):
        login_admin(client, admin_user)
        assert client.get(f"/admin/user_activate/{pending_user.id}").status_code == 405

    def test_success(self, client, admin_user, pending_user):
        login_admin(client, admin_user)
        response = client.post(
            f"/admin/user_activate/{pending_user.id}", follow_redirects=True
        )
        assert "activated!" in response.data.decode()
        user = db.session.get(User, pending_user.id)
        assert user.active is True
        assert user.activation_pending is False
        assert user.activation_token is None
        (entry,) = _audit_entries(AuditLogType.user_activated)
        assert entry.creator_id == admin_user.id
        assert entry.related_object_id == str(pending_user.id)

    def test_activated_user_can_log_in(self, client, admin_user, pending_user):
        login_admin(client, admin_user)
        client.post(f"/admin/user_activate/{pending_user.id}")
        res = client.post(
            "/api/v1/auth/login",
            json={"email": "pending@test.com", "password": "PendingPass123!"},
        )
        assert res.status_code == 200

    def test_already_active_rejected(self, client, admin_user, regular_user):
        login_admin(client, admin_user)
        response = client.post(
            f"/admin/user_activate/{regular_user.id}", follow_redirects=True
        )
        assert "not pending activation" in response.data.decode()
        assert _audit_entries(AuditLogType.user_activated) == []

    def test_system_user_rejected(self, client, admin_user):
        system = User(
            email="system@test.com",
            active=False,
            activation_pending=True,
            activation_token="sys-token",
            is_system=True,
        )
        db.session.add(system)
        db.session.commit()
        login_admin(client, admin_user)
        response = client.post(
            f"/admin/user_activate/{system.id}", follow_redirects=True
        )
        assert "System users cannot be activated." in response.data.decode()
        assert db.session.get(User, system.id).activation_pending is True

    def test_unknown_user_shows_error(self, client, admin_user):
        login_admin(client, admin_user)
        response = client.post("/admin/user_activate/99999", follow_redirects=True)
        assert "unknown" in response.data.decode()

    def test_via_edit_form(self, client, admin_user, pending_user):
        login_admin(client, admin_user)
        client.post(
            f"/admin/user_edit/{pending_user.id}",
            data={"active": "on", "subscription": "free"},
        )
        user = db.session.get(User, pending_user.id)
        assert user.active is True
        assert user.activation_pending is False
        assert user.activation_token is None
        (entry,) = _audit_entries(AuditLogType.user_activated)
        assert entry.creator_id == admin_user.id
        assert _audit_entries(AuditLogType.user_reactivated) == []

    def test_beta_slots_unchanged(self, client, admin_user, pending_user):
        login_admin(client, admin_user)
        before = _beta_slots_used()
        client.post(f"/admin/user_activate/{pending_user.id}")
        assert _beta_slots_used() == before

    def test_token_never_shown(self, client, admin_user, pending_user):
        login_admin(client, admin_user)
        for url in ("/admin/users", f"/admin/user_edit/{pending_user.id}"):
            html = client.get(url).data.decode()
            assert "old-token" not in html
            assert f"/admin/user_activate/{pending_user.id}" in html
            assert f"/admin/user_resend_activation/{pending_user.id}" in html


class TestDashboardBetaSlots:
    @staticmethod
    def _slots_used(client) -> str:
        html = html_text(client.get("/"))
        return html.split('data-stat="beta-slots">')[1].split("</div>")[0].strip()

    def test_expired_pending_user_not_counted(self, client, admin_user):
        login_admin(client, admin_user)
        before = self._slots_used(client)
        used, maximum = (int(x) for x in before.split(" / "))

        expired = User(
            email="expired@test.com",
            active=False,
            activation_pending=True,
            activation_token="expired-token",
            activation_token_created_at=datetime.now(timezone.utc)
            - timedelta(hours=73),
        )
        db.session.add(expired)
        db.session.commit()
        assert self._slots_used(client) == before

        fresh = User(
            email="fresh@test.com",
            active=False,
            activation_pending=True,
            activation_token="fresh-token",
            activation_token_created_at=datetime.now(timezone.utc),
        )
        db.session.add(fresh)
        db.session.commit()
        assert self._slots_used(client) == f"{used + 1} / {maximum}"


class TestAdminUserResendActivation:
    def test_requires_login(self, client, pending_user):
        response = client.post(f"/admin/user_resend_activation/{pending_user.id}")
        assert response.status_code == 302
        assert "/login" in response.location

    def test_requires_admin_role(self, client, regular_user, pending_user):
        login_regular(client, regular_user)
        with patch("blueprints.admin.notify_activation_email") as mock_mail:
            response = client.post(
                f"/admin/user_resend_activation/{pending_user.id}",
                follow_redirects=True,
            )
        assert "Access denied." in html_text(response)
        mock_mail.assert_not_called()

    def test_requires_post(self, client, admin_user, pending_user):
        login_admin(client, admin_user)
        response = client.get(f"/admin/user_resend_activation/{pending_user.id}")
        assert response.status_code == 405

    def test_success(self, client, admin_user, pending_user):
        login_admin(client, admin_user)
        with patch("blueprints.admin.notify_activation_email") as mock_mail:
            client.post(f"/admin/user_resend_activation/{pending_user.id}")
        user = db.session.get(User, pending_user.id)
        assert user.activation_token not in (None, "old-token")
        assert user.activation_pending is True
        mock_mail.assert_called_once_with(user.id)
        (entry,) = _audit_entries(AuditLogType.activation_token_resent)
        assert entry.creator_id == admin_user.id

    def test_old_token_stops_working(self, client, admin_user, pending_user):
        login_admin(client, admin_user)
        with patch("blueprints.admin.notify_activation_email"):
            client.post(f"/admin/user_resend_activation/{pending_user.id}")
        res = client.post("/api/v1/auth/activate", json={"token": "old-token"})
        assert res.status_code != 200

    def test_already_active_rejected(self, client, admin_user, regular_user):
        login_admin(client, admin_user)
        with patch("blueprints.admin.notify_activation_email") as mock_mail:
            response = client.post(
                f"/admin/user_resend_activation/{regular_user.id}",
                follow_redirects=True,
            )
        assert "not pending activation" in response.data.decode()
        mock_mail.assert_not_called()

    def test_system_user_rejected(self, client, admin_user):
        system = User(
            email="system@test.com",
            active=False,
            activation_pending=True,
            activation_token="sys-token",
            is_system=True,
        )
        db.session.add(system)
        db.session.commit()
        login_admin(client, admin_user)
        with patch("blueprints.admin.notify_activation_email") as mock_mail:
            client.post(f"/admin/user_resend_activation/{system.id}")
        mock_mail.assert_not_called()
        assert db.session.get(User, system.id).activation_token == "sys-token"

    def test_beta_slots_unchanged(self, client, admin_user, pending_user):
        login_admin(client, admin_user)
        before = _beta_slots_used()
        with patch("blueprints.admin.notify_activation_email"):
            client.post(f"/admin/user_resend_activation/{pending_user.id}")
        assert _beta_slots_used() == before


# ---------------------------------------------------------------------------
# GET /admin/workers, POST /admin/workers/jobs/<id>/retry|discard
# ---------------------------------------------------------------------------

VIDEO_UUID = "22222222-2222-2222-2222-222222222222"


def _add_job(queue="video", task="process_video", status="todo", attempts=None, video_uuid=VIDEO_UUID):
    """Insert a job; the status goes through UPDATE so the queue's triggers write the events."""
    from sqlalchemy import text

    if attempts is None:
        # Procrastinate counts a run when the job finishes, so a finished job has attempts >= 1
        attempts = 1 if status in ("succeeded", "failed") else 0
    job_id = db.session.execute(
        text(
            "INSERT INTO procrastinate_jobs (queue_name, task_name, args, attempts) "
            "VALUES (:q, :t, CAST(:a AS jsonb), :n) RETURNING id"
        ),
        {"q": queue, "t": task, "a": json.dumps({"video_uuid": video_uuid}), "n": attempts},
    ).scalar_one()
    if status == "doing":
        db.session.execute(
            text("UPDATE procrastinate_jobs SET status = 'doing' WHERE id = :id"), {"id": job_id}
        )
    elif status in ("failed", "succeeded"):
        db.session.execute(
            text("UPDATE procrastinate_jobs SET status = 'doing' WHERE id = :id"), {"id": job_id}
        )
        db.session.execute(
            text("UPDATE procrastinate_jobs SET status = CAST(:s AS procrastinate_job_status) WHERE id = :id"),
            {"s": status, "id": job_id},
        )
    db.session.commit()
    return job_id


def _job_status(job_id):
    from sqlalchemy import text

    return db.session.execute(
        text("SELECT status::text FROM procrastinate_jobs WHERE id = :id"), {"id": job_id}
    ).scalar_one_or_none()


def _beat(queue, seconds_ago, hostname=None):
    from models import WorkerHeartbeat

    db.session.add(
        WorkerHeartbeat(
            hostname=hostname or f"worker-{queue}-0",
            queue_name=queue,
            last_heartbeat=datetime.now(timezone.utc) - timedelta(seconds=seconds_ago),
        )
    )
    db.session.commit()


def _failed_video():
    from models import Library, Video, VideoProcessingStatus

    user = User(email="photo@test.com", active=True)
    db.session.add(user)
    db.session.commit()
    lib = Library(user_id=user.id, name="Lib")
    db.session.add(lib)
    db.session.commit()
    video = Video(
        uuid=VIDEO_UUID,
        library_id=lib.id,
        s3_key=f"{VIDEO_UUID}.mp4",
        original_filename="clip.mp4",
        content_type="video/mp4",
        size=1000,
        processing_status=VideoProcessingStatus.failed,
    )
    db.session.add(video)
    db.session.commit()
    return video


class TestAdminWorkers:
    def test_workers_requires_login(self, client):
        response = client.get("/admin/workers", follow_redirects=False)
        assert response.status_code == 302
        assert "/login" in response.location

    def test_workers_requires_admin_role(self, client, regular_user):
        login_regular(client, regular_user)
        response = client.get("/admin/workers", follow_redirects=True)
        assert response.status_code == 200
        assert "Access denied." in html_text(response)

    def test_workers_accessible_to_admin(self, client, admin_user):
        login_admin(client, admin_user)
        response = client.get("/admin/workers")
        assert response.status_code == 200
        html = html_text(response)
        for queue in ("default", "video", "photo", "export"):
            assert f'id="pipeline-{queue}"' in html
        assert "No job is running." in html
        assert "No failed jobs." in html

    def test_workers_lists_rejected_uploads(self, client, admin_user):
        from models import (
            Image, ImageProcessingStatus, Library, ScanStatus, User, Video,
            VideoProcessingStatus,
        )

        owner = User(email="rejected@test.com", active=True)
        db.session.add(owner)
        db.session.commit()
        lib = Library(user_id=owner.id, name="Lib")
        db.session.add(lib)
        db.session.commit()
        img = Image(
            library_id=lib.id, s3_key="bad.jpg", original_filename="bad.jpg",
            content_type="image/jpeg", size=1,
            processing_status=ImageProcessingStatus.failed,
            scan_status=ScanStatus.rejected, scan_reason="undecodable",
        )
        vid = Video(
            library_id=lib.id, s3_key="bad.mp4", original_filename="bad.mp4",
            content_type="video/mp4", size=1,
            processing_status=VideoProcessingStatus.failed,
            scan_status=ScanStatus.rejected, scan_reason="no_video_stream",
        )
        deleted = Image(
            library_id=lib.id, s3_key="gone.jpg", original_filename="gone.jpg",
            content_type="image/jpeg", size=1,
            scan_status=ScanStatus.rejected, scan_reason="type_mismatch",
            deleted_at=datetime.now(timezone.utc),
        )
        db.session.add_all([img, vid, deleted])
        db.session.commit()

        login_admin(client, admin_user)
        html = html_text(client.get("/admin/workers"))

        assert 'id="rejected-uploads-table"' in html
        assert img.uuid in html and "undecodable" in html
        assert vid.uuid in html and "no_video_stream" in html
        assert deleted.uuid not in html

    def test_workers_without_rejected_uploads(self, client, admin_user):
        login_admin(client, admin_user)
        assert "No rejected uploads." in html_text(client.get("/admin/workers"))

    def test_workers_renders_pipeline_overview(self, client, admin_user):
        from sqlalchemy import text

        _add_job(status="todo")
        queued = _add_job(status="todo", video_uuid="q2")
        db.session.execute(
            text(
                "UPDATE procrastinate_events SET at = now() - interval '5 minutes' "
                "WHERE job_id = :id"
            ),
            {"id": queued},
        )
        _add_job(status="failed")
        _add_job(status="succeeded")
        _beat("video", 4)
        _beat("default", 120)
        login_admin(client, admin_user)

        html = html_text(client.get("/admin/workers"))

        video_row = html.split('id="pipeline-video"')[1].split("</tr>")[0]
        assert "1 alive" in video_row
        assert "last heartbeat 4 s ago" in video_row
        assert "badge-error\">1</span>" in video_row  # failed
        assert "5 min" in video_row  # oldest queued
        default_row = html.split('id="pipeline-default"')[1].split("</tr>")[0]
        assert "0 alive" in default_row
        assert "2 min ago" in default_row
        photo_row = html.split('id="pipeline-photo"')[1].split("</tr>")[0]
        assert "none seen" in photo_row
        assert "—" in photo_row

    def test_workers_renders_running_jobs_with_current_step(self, client, admin_user):
        from services.videos import clear_video_step, set_video_step

        job_id = _add_job(status="doing")
        set_video_step(VIDEO_UUID, "Probing & thumbnail")
        login_admin(client, admin_user)
        try:
            html = html_text(client.get("/admin/workers"))
        finally:
            clear_video_step(VIDEO_UUID)

        row = html.split('id="running-jobs-table"')[1].split("</tr>", 2)[1]
        assert f"<td>{job_id}</td>" in row
        assert "process_video" in row
        assert VIDEO_UUID in row
        assert "UTC" in row
        assert "Probing & thumbnail" in row

    def test_workers_shows_library_id_as_cover_job_target(self, client, admin_user):
        from sqlalchemy import text

        job_id = db.session.execute(
            text(
                "INSERT INTO procrastinate_jobs (queue_name, task_name, args, attempts) "
                "VALUES ('photo', 'generate_library_cover', CAST(:a AS jsonb), 0) RETURNING id"
            ),
            {"a": json.dumps({"library_id": 4711})},
        ).scalar_one()
        for status in ("doing", "failed"):
            db.session.execute(
                text(
                    "UPDATE procrastinate_jobs SET status = CAST(:s AS procrastinate_job_status), "
                    "attempts = 3 WHERE id = :id"
                ),
                {"s": status, "id": job_id},
            )
        db.session.commit()
        login_admin(client, admin_user)

        html = html_text(client.get("/admin/workers"))

        row = html.split('id="failed-jobs-table"')[1].split("</tr>", 2)[1]
        assert f"<td>{job_id}</td>" in row
        assert "4711" in row
        assert "generate_library_cover" in row

    def test_workers_shows_image_id_as_photo_job_target(self, client, admin_user):
        from sqlalchemy import text

        job_id = db.session.execute(
            text(
                "INSERT INTO procrastinate_jobs (queue_name, task_name, args, attempts) "
                "VALUES ('photo', 'process_photo', CAST(:a AS jsonb), 0) RETURNING id"
            ),
            {"a": json.dumps({"image_id": 8642, "run_id": None})},
        ).scalar_one()
        for status in ("doing", "failed"):
            db.session.execute(
                text(
                    "UPDATE procrastinate_jobs SET status = CAST(:s AS procrastinate_job_status), "
                    "attempts = 3 WHERE id = :id"
                ),
                {"s": status, "id": job_id},
            )
        db.session.commit()
        login_admin(client, admin_user)

        html = html_text(client.get("/admin/workers"))

        row = html.split('id="failed-jobs-table"')[1].split("</tr>", 2)[1]
        assert f"<td>{job_id}</td>" in row
        assert "8642" in row
        assert "process_photo" in row

    def test_workers_renders_failed_jobs(self, client, admin_user):
        from models import WorkerJobError

        single = _add_job(status="failed", attempts=1, video_uuid="single")
        job_id = _add_job(status="failed", attempts=3)
        db.session.add(
            WorkerJobError(
                job_id=job_id,
                queue_name="video",
                task_name="process_video",
                error_message="ValueError: Could not extract video frame",
            )
        )
        db.session.commit()
        login_admin(client, admin_user)

        html = html_text(client.get("/admin/workers"))

        row = html.split('id="failed-jobs-table"')[1].split("</tr>", 2)[1]
        assert f"<td>{job_id}</td>" in row
        assert VIDEO_UUID in row
        assert "<td>3</td>" in row  # runs: first run plus two retries
        assert "ValueError: Could not extract video frame" in row
        assert f"/admin/workers/jobs/{job_id}/retry" in row
        assert f"/admin/workers/jobs/{job_id}/discard" in row
        single_row = html.split('id="failed-jobs-table"')[1].split("</tr>", 3)[2]
        assert f"<td>{single}</td>" in single_row
        assert "<td>1</td>" in single_row

    def test_workers_page_has_no_inline_handlers(self, client, admin_user):
        # The CSP has no 'unsafe-inline': inline handlers are blocked, so the
        # discard confirmation is a data attribute handled by static/js/confirm.js.
        import re

        job_id = _add_job(status="failed", attempts=2)
        login_admin(client, admin_user)

        html = html_text(client.get("/admin/workers"))

        assert not re.search(r"\son[a-z]+\s*=", html)
        assert f'data-confirm="Discard job {job_id}?' in html
        assert "js/confirm.js" in html

    def test_workers_page_shows_no_payload_beyond_ids(self, client, admin_user):
        from sqlalchemy import text

        job_id = _add_job(status="failed")
        db.session.execute(
            text("UPDATE procrastinate_jobs SET args = CAST(:a AS jsonb) WHERE id = :id"),
            {"a": json.dumps({"video_uuid": VIDEO_UUID, "secret": "hunter2"}), "id": job_id},
        )
        db.session.commit()
        login_admin(client, admin_user)
        assert "hunter2" not in html_text(client.get("/admin/workers"))

    def test_workers_finished_empty_state(self, client, admin_user):
        login_admin(client, admin_user)
        html = html_text(client.get("/admin/workers"))
        assert "No finished jobs." in html.split('id="finished-jobs-table"')[1]

    def test_workers_finished_renders_job_details(self, client, admin_user):
        job_id = _add_job(status="succeeded", attempts=1)
        login_admin(client, admin_user)

        html = html_text(client.get("/admin/workers"))

        row = html.split('id="finished-jobs-table"')[1].split("</tr>", 2)[1]
        assert f"<td>{job_id}</td>" in row
        assert "process_video" in row
        assert VIDEO_UUID in row
        assert "UTC" in row
        assert "<td>1</td>" in row
        assert "retried" not in row

    def test_workers_finished_duration(self, client, admin_user):
        from sqlalchemy import text

        job_id = _add_job(status="succeeded")
        db.session.execute(
            text("UPDATE procrastinate_events SET at = now() - interval '20 seconds' "
                 "WHERE job_id = :id AND type = 'started'"),
            {"id": job_id},
        )
        db.session.commit()
        login_admin(client, admin_user)

        html = html_text(client.get("/admin/workers"))

        row = html.split('id="finished-jobs-table"')[1].split("</tr>", 2)[1]
        assert "20." in row and " s</td>" in row

    def test_workers_finished_order_newest_first(self, client, admin_user):
        first = _add_job(status="succeeded", video_uuid="aaa")
        second = _add_job(status="succeeded", video_uuid="bbb")
        login_admin(client, admin_user)

        html = html_text(client.get("/admin/workers")).split('id="finished-jobs-table"')[1]

        assert html.index(f"<td>{second}</td>") < html.index(f"<td>{first}</td>")

    def test_workers_finished_filters(self, client, admin_user):
        video = _add_job(status="succeeded", video_uuid="vid-1")
        mail = _add_job(queue="default", task="send_activation_email", status="succeeded", video_uuid="mail-1")
        login_admin(client, admin_user)

        def table(query):
            return html_text(client.get(f"/admin/workers{query}")).split('id="finished-jobs-table"')[1]

        by_pipeline = table("?pipeline=video")
        assert f"<td>{video}</td>" in by_pipeline and f"<td>{mail}</td>" not in by_pipeline
        by_task = table("?task=send_activation_email")
        assert f"<td>{mail}</td>" in by_task and f"<td>{video}</td>" not in by_task
        combined = table("?pipeline=default&task=process_video")
        assert "No finished jobs." in combined
        both = table("?pipeline=default&task=send_activation_email")
        assert f"<td>{mail}</td>" in both and f"<td>{video}</td>" not in both

    def test_workers_finished_retried_marker(self, client, admin_user):
        plain = _add_job(status="succeeded", attempts=1, video_uuid="plain")
        retried = _add_job(status="succeeded", attempts=2, video_uuid="again")
        login_admin(client, admin_user)

        html = html_text(client.get("/admin/workers")).split('id="finished-jobs-table"')[1]

        rows = {r.split("</td>")[0]: r for r in html.split("<tr>")[1:]}
        plain_row = rows[f"\n                <td>{plain}"]
        retried_row = rows[f"\n                <td>{retried}"]
        assert "<td>1</td>" in plain_row and "retried" not in plain_row
        assert "<td>2 " in retried_row
        assert '<span class="badge badge-warning">retried</span>' in retried_row

    def test_workers_finished_target_does_not_leak_payload(self, client, admin_user):
        from sqlalchemy import text

        job_id = _add_job(status="succeeded")
        db.session.execute(
            text("UPDATE procrastinate_jobs SET args = CAST(:a AS jsonb) WHERE id = :id"),
            {"a": json.dumps({"video_uuid": VIDEO_UUID, "secret": "hunter2"}), "id": job_id},
        )
        db.session.commit()
        login_admin(client, admin_user)
        html = html_text(client.get("/admin/workers"))
        assert VIDEO_UUID in html.split('id="finished-jobs-table"')[1]
        assert "hunter2" not in html

    def test_workers_finished_respects_retention(self, client, admin_user):
        from sqlalchemy import text

        old = _add_job(status="succeeded", video_uuid="old")
        recent = _add_job(status="succeeded", video_uuid="recent")
        db.session.execute(
            text("UPDATE procrastinate_events SET at = now() - interval '31 days' WHERE job_id = :id"),
            {"id": old},
        )
        db.session.commit()
        login_admin(client, admin_user)

        html = html_text(client.get("/admin/workers")).split('id="finished-jobs-table"')[1]

        assert f"<td>{recent}</td>" in html
        assert f"<td>{old}</td>" not in html

    def test_workers_finished_excludes_job_without_succeeded_event(self, client, admin_user):
        from sqlalchemy import text

        orphan = _add_job(status="succeeded", video_uuid="orphan")
        db.session.execute(
            text("DELETE FROM procrastinate_events WHERE job_id = :id"), {"id": orphan}
        )
        db.session.commit()
        login_admin(client, admin_user)

        html = html_text(client.get("/admin/workers")).split('id="finished-jobs-table"')[1]

        assert f"<td>{orphan}</td>" not in html

    def test_workers_finished_capped_at_limit(self, client, admin_user):
        from services.workers import FINISHED_JOBS_LIMIT, _finished_jobs

        ids = [_add_job(status="succeeded", video_uuid=f"v{i}") for i in range(FINISHED_JOBS_LIMIT + 5)]

        jobs = _finished_jobs(datetime.now(timezone.utc))

        assert [j["id"] for j in jobs] == sorted(ids, reverse=True)[:FINISHED_JOBS_LIMIT]

    def test_workers_finished_filter_form_reset_link(self, client, admin_user):
        login_admin(client, admin_user)
        plain = html_text(client.get("/admin/workers"))
        filtered = html_text(client.get("/admin/workers?pipeline=video"))
        assert ">Reset</a>" not in plain
        assert ">Reset</a>" in filtered
        assert '<option value="video" selected>' in filtered

    def test_worker_job_retry_action(self, client, admin_user):
        from models import VideoProcessingStatus, WorkerJobError

        video = _failed_video()
        job_id = _add_job(status="failed")
        db.session.add(
            WorkerJobError(
                job_id=job_id, queue_name="video", task_name="process_video", error_message="x"
            )
        )
        db.session.commit()
        login_admin(client, admin_user)

        response = client.post(f"/admin/workers/jobs/{job_id}/retry", follow_redirects=False)

        assert response.status_code == 302
        assert response.location.endswith("/admin/workers")
        assert _job_status(job_id) == "todo"
        db.session.refresh(video)
        assert video.processing_status == VideoProcessingStatus.processing
        assert db.session.get(WorkerJobError, job_id) is None
        (entry,) = _audit_entries(AuditLogType.worker_job_retried)
        assert entry.creator_id == admin_user.id
        assert entry.related_object_type == "worker_job"
        assert entry.related_object_id == str(job_id)

    def test_worker_job_discard_action(self, client, admin_user):
        from sqlalchemy import text

        job_id = _add_job(status="failed")
        assert db.session.execute(
            text("SELECT count(*) FROM procrastinate_events WHERE job_id = :id"), {"id": job_id}
        ).scalar_one()
        login_admin(client, admin_user)

        response = client.post(f"/admin/workers/jobs/{job_id}/discard", follow_redirects=False)

        assert response.status_code == 302
        assert _job_status(job_id) is None
        assert db.session.execute(
            text("SELECT count(*) FROM procrastinate_events WHERE job_id = :id"), {"id": job_id}
        ).scalar_one() == 0
        (entry,) = _audit_entries(AuditLogType.worker_job_discarded)
        assert entry.creator_id == admin_user.id
        assert entry.related_object_id == str(job_id)

    @pytest.mark.parametrize("action", ["retry", "discard"])
    def test_worker_job_action_ignores_jobs_that_are_not_failed(self, client, admin_user, action):
        job_id = _add_job(status="todo")
        login_admin(client, admin_user)

        response = client.post(f"/admin/workers/jobs/{job_id}/{action}", follow_redirects=True)

        assert "is not a failed job" in html_text(response)
        assert _job_status(job_id) == "todo"
        assert _audit_entries(AuditLogType.worker_job_retried) == []
        assert _audit_entries(AuditLogType.worker_job_discarded) == []

    @pytest.mark.parametrize("action", ["retry", "discard"])
    def test_worker_job_actions_require_login(self, client, action):
        job_id = _add_job(status="failed")
        response = client.post(f"/admin/workers/jobs/{job_id}/{action}")
        assert response.status_code == 302
        assert "/login" in response.location
        assert _job_status(job_id) == "failed"

    @pytest.mark.parametrize("action", ["retry", "discard"])
    def test_worker_job_actions_require_admin(self, client, regular_user, action):
        job_id = _add_job(status="failed")
        login_regular(client, regular_user)

        response = client.post(f"/admin/workers/jobs/{job_id}/{action}", follow_redirects=True)

        assert "Access denied." in html_text(response)
        assert _job_status(job_id) == "failed"
        assert _audit_entries(AuditLogType.worker_job_retried) == []
        assert _audit_entries(AuditLogType.worker_job_discarded) == []

    def test_dashboard_renders_worker_status_card(self, client, admin_user):
        _add_job(status="failed")
        _add_job(status="doing", video_uuid="b")
        _add_job(status="todo", video_uuid="c")
        _beat("default", 1)
        _beat("video", 1)
        _beat("photo", 1)
        _beat("export", 1)
        login_admin(client, admin_user)

        html = html_text(client.get("/"))

        card = html.split('id="worker-status-card"')[1].split("</div>\n</div>")[0]
        assert "status-dot-warning" in card
        assert "Failed jobs need attention" in card
        assert "1 running" in card and "1 queued" in card and "1 failed" in card
        assert 'href="/admin/workers"' in card

    def test_dashboard_card_is_red_without_live_workers(self, client, admin_user):
        login_admin(client, admin_user)
        html = html_text(client.get("/"))
        card = html.split('id="worker-status-card"')[1].split("</div>\n</div>")[0]
        assert "status-dot-error" in card
        assert "No worker is alive for default" in card

    def test_verdict_warns_about_a_job_waiting_too_long(self, app):
        from sqlalchemy import text

        from services.workers import QUEUE_STALE_SECONDS, get_workers_status

        job_id = _add_job(queue="default", task="recover_stalled_jobs")
        db.session.execute(
            text("UPDATE procrastinate_jobs SET scheduled_at = :at WHERE id = :id"),
            {
                "at": datetime.now(timezone.utc) - timedelta(seconds=QUEUE_STALE_SECONDS + 60),
                "id": job_id,
            },
        )
        db.session.commit()
        _beat("default", 1)
        _beat("video", 1)
        _beat("photo", 1)
        _beat("export", 1)

        status = get_workers_status()

        assert status["pipelines"]["default"]["oldest_queued_age"] > QUEUE_STALE_SECONDS
        assert status["verdict"] == "warning"
        assert status["summary"] == "A job has been waiting for a long time"

    def test_verdict_requires_pod_for_idle_photo_queue(self, app):
        from services.workers import get_workers_status

        _beat("default", 1)
        _beat("video", 1)

        status = get_workers_status()

        assert status["pipelines"]["photo"]["alive"] == 0
        assert status["verdict"] == "error"
        assert status["summary"] == "No worker is alive for photo"

    def test_verdict_requires_pod_for_idle_export_queue(self, app):
        from services.workers import get_workers_status

        _beat("default", 1)
        _beat("video", 1)
        _beat("photo", 1)

        status = get_workers_status()

        assert status["verdict"] == "error"
        assert status["summary"] == "No worker is alive for export"

    def test_verdict_requires_pod_for_photo_queue_with_work(self, app):
        from services.workers import get_workers_status

        _add_job(queue="photo", task="process_photo")
        _beat("default", 1)
        _beat("video", 1)

        status = get_workers_status()

        assert status["verdict"] == "error"
        assert status["summary"] == "No worker is alive for photo"

    def test_worker_job_retry_fails_cleanly_on_queueing_lock_conflict(self, client, admin_user):
        from sqlalchemy import text

        from models import VideoProcessingStatus

        video = _failed_video()
        failed_id = _add_job(status="failed")
        # A newer job for the same video holds the lock `retry_job_by_id` needs
        db.session.execute(
            text(
                "UPDATE procrastinate_jobs SET queueing_lock = :l WHERE id = :id"
            ),
            {"l": f"video-{VIDEO_UUID}", "id": failed_id},
        )
        db.session.commit()
        todo_id = _add_job(status="todo")
        db.session.execute(
            text("UPDATE procrastinate_jobs SET queueing_lock = :l WHERE id = :id"),
            {"l": f"video-{VIDEO_UUID}", "id": todo_id},
        )
        db.session.commit()
        login_admin(client, admin_user)

        response = client.post(f"/admin/workers/jobs/{failed_id}/retry", follow_redirects=True)

        assert f"Job {failed_id} could not be changed." in html_text(response)
        assert _job_status(failed_id) == "failed"
        assert _job_status(todo_id) == "todo"
        db.session.refresh(video)
        assert video.processing_status == VideoProcessingStatus.failed
        assert _audit_entries(AuditLogType.worker_job_retried) == []

    def test_nav_links_to_workers(self, client, admin_user):
        login_admin(client, admin_user)
        assert 'href="/admin/workers"' in html_text(client.get("/admin/system"))


# ---------------------------------------------------------------------------
# Password changes revoke other sessions and tokens
# ---------------------------------------------------------------------------


class TestPasswordChangeRevokesSessions:
    @pytest.fixture(autouse=True)
    def isolated_sessions(self, app, tmp_path, monkeypatch):
        """These tests keep several sessions alive at once. The shared test
        session cache prunes random entries once it holds more than its
        threshold, so give them a private one."""
        from cachelib.file import FileSystemCache

        monkeypatch.setattr(
            app.session_interface, "cache", FileSystemCache(str(tmp_path), mode=0o600)
        )

    def _backdate(self, user):
        user.password_changed_at = datetime.now(timezone.utc) - timedelta(hours=1)
        db.session.commit()

    def _login_earlier(self, client, email, password):
        """Log in and move the login time into the past, as for a session
        that existed before the password change."""
        do_login(client, email, password)
        with client.session_transaction() as sess:
            sess["auth_at"] -= 60

    def _logged_in(self, client):
        return client.get("/change_password", follow_redirects=False).status_code == 200

    def test_self_change_keeps_own_session_and_ends_others(self, app, admin_user):
        self._backdate(admin_user)
        own, other = app.test_client(), app.test_client()
        self._login_earlier(own, "admin@test.com", "AdminPass123!")
        self._login_earlier(other, "admin@test.com", "AdminPass123!")

        response = own.post(
            "/change_password",
            data={
                "current_password": "AdminPass123!",
                "new_password": "NewAdminPass1!",
                "confirm_password": "NewAdminPass1!",
            },
            follow_redirects=False,
        )
        assert response.status_code == 302

        assert self._logged_in(own)
        assert not self._logged_in(other)
        with other.session_transaction() as sess:
            assert "user_id" not in sess

    def test_self_change_revokes_copied_session_cookie(self, app, admin_user):
        """A copy of the admin's own session cookie (e.g. a stolen one) stops
        working once the admin changes the password: the session id changes."""
        self._backdate(admin_user)
        own, thief = app.test_client(), app.test_client()
        self._login_earlier(own, "admin@test.com", "AdminPass123!")
        cookie = own.get_cookie(app.config["SESSION_COOKIE_NAME"])
        thief.set_cookie(cookie.key, cookie.value)
        assert self._logged_in(thief)

        response = own.post(
            "/change_password",
            data={
                "current_password": "AdminPass123!",
                "new_password": "NewAdminPass1!",
                "confirm_password": "NewAdminPass1!",
            },
            follow_redirects=False,
        )
        assert response.status_code == 302

        assert own.get_cookie(app.config["SESSION_COOKIE_NAME"]).value != cookie.value
        assert self._logged_in(own)
        response = thief.get("/change_password", follow_redirects=False)
        assert response.status_code == 302
        assert "/login" in response.location

    def test_self_change_does_not_restart_lifetime(self, app, admin_user):
        """The absolute lifetime still counts from login after a password change."""
        admin_user.password_changed_at = datetime.now(timezone.utc) - timedelta(hours=10)
        db.session.commit()
        own = app.test_client()
        do_login(own, "admin@test.com", "AdminPass123!")
        lifetime = int(app.config["PERMANENT_SESSION_LIFETIME"].total_seconds())
        with own.session_transaction() as sess:
            sess["auth_at"] -= lifetime - 30
            login_time = sess["auth_at"]

        own.post(
            "/change_password",
            data={
                "current_password": "AdminPass123!",
                "new_password": "NewAdminPass1!",
                "confirm_password": "NewAdminPass1!",
            },
        )
        with own.session_transaction() as sess:
            assert sess["auth_at"] == login_time
            # Move past the lifetime counted from login
            sess["auth_at"] -= 31
        response = own.get("/change_password", follow_redirects=False)
        assert response.status_code == 302
        assert "/login" in response.location

    def test_self_change_failure_keeps_other_sessions(self, app, admin_user):
        self._backdate(admin_user)
        own, other = app.test_client(), app.test_client()
        self._login_earlier(own, "admin@test.com", "AdminPass123!")
        self._login_earlier(other, "admin@test.com", "AdminPass123!")

        own.post(
            "/change_password",
            data={
                "current_password": "WrongPass123!",
                "new_password": "NewAdminPass1!",
                "confirm_password": "NewAdminPass1!",
            },
        )
        assert self._logged_in(other)

    def test_set_password_ends_user_session_and_jwt(
        self, app, client, admin_user, regular_user
    ):
        import jwt as pyjwt
        from config import JWT_SECRET
        from models import Role

        photographer = db.session.execute(
            select(Role).where(Role.name == "photographer")
        ).scalar_one_or_none() or Role(name="photographer")
        regular_user.roles.append(photographer)
        self._backdate(regular_user)
        self._backdate(admin_user)

        user_client = app.test_client()
        self._login_earlier(user_client, "user@test.com", "UserPass123!")
        now = datetime.now(timezone.utc)
        token = pyjwt.encode(
            {
                "sub": str(regular_user.id),
                "email": regular_user.email,
                "roles": ["photographer"],
                "iat": now - timedelta(minutes=1),
                "exp": now + timedelta(minutes=59),
            },
            JWT_SECRET,
            algorithm="HS256",
        )
        headers = {"Authorization": f"Bearer {token}"}
        assert client.get("/api/v1/auth/me", headers=headers).status_code == 200
        assert self._logged_in(user_client)

        login_admin(client, admin_user)
        response = client.post(
            f"/admin/set_password/{regular_user.id}",
            data={"new_password": "NewUserPass1!", "confirm_password": "NewUserPass1!"},
            follow_redirects=False,
        )
        assert response.status_code == 302

        res = client.get("/api/v1/auth/me", headers=headers)
        assert res.status_code == 401
        assert res.get_json() == {"error": "Session expired"}
        assert not self._logged_in(user_client)
        # The admin who set it is not affected
        assert self._logged_in(client)

    def test_set_own_password_keeps_own_session(self, client, admin_user):
        self._backdate(admin_user)
        self._login_earlier(client, "admin@test.com", "AdminPass123!")
        client.post(
            f"/admin/set_password/{admin_user.id}",
            data={"new_password": "NewAdminPass1!", "confirm_password": "NewAdminPass1!"},
        )
        assert self._logged_in(client)

    def test_user_edit_password_ends_user_session(
        self, app, client, admin_user, regular_user
    ):
        self._backdate(regular_user)
        user_client = app.test_client()
        self._login_earlier(user_client, "user@test.com", "UserPass123!")
        assert self._logged_in(user_client)

        login_admin(client, admin_user)
        response = client.post(
            f"/admin/user_edit/{regular_user.id}",
            data={
                "email": regular_user.email,
                "password": "NewUserPass1!",
                "active": "on",
                "subscription": "free",
            },
            follow_redirects=False,
        )
        assert response.status_code == 302
        assert not self._logged_in(user_client)
