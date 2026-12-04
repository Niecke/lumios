"""
Tests for Flask CLI commands (commands.py).

Covers the purge-deleted-accounts command (purge-notifications further below):
- accounts past retention window are hard-deleted
- accounts within retention window are kept
- active (non-deleted) accounts are untouched
- all associated DB rows are removed (libraries, images, notifications, tickets)
- Object storage delete_object is called for each image variant
- Object storage failures do not abort DB deletion
- videos, feedback, watermarks and GDPR exports are removed too
- each account is committed separately; one failing account does not block the others
"""

import pytest
from datetime import datetime, timezone, timedelta
from unittest.mock import MagicMock, patch

from botocore.exceptions import (
    ClientError,
    ConnectTimeoutError,
    EndpointConnectionError,
    NoCredentialsError,
    ParamValidationError,
    ReadTimeoutError,
)

from models import (
    db,
    User,
    Library,
    Image,
    Video,
    Feedback,
    Notification,
    NotificationType,
    SupportTicket,
    SupportTicketComment,
    Role,
    roles_users,
    AgbUpdate,
    AuditLog,
    AuditLogType,
    JobRun,
)
from sqlalchemy import select

import commands as commands_module
from services import storage as storage_module


# ---------------------------------------------------------------------------
# Helpers
# ---------------------------------------------------------------------------


def _soft_deleted_user(email: str, deleted_days_ago: int) -> User:
    user = User(email=email, active=False)
    user.set_password("TestPass123!")
    user.deleted_at = datetime.now(timezone.utc) - timedelta(days=deleted_days_ago)
    db.session.add(user)
    db.session.commit()
    return user


def _active_user(email: str) -> User:
    user = User(email=email, active=True)
    user.set_password("TestPass123!")
    db.session.add(user)
    db.session.commit()
    return user


def _make_library(user: User) -> Library:
    lib = Library(user_id=user.id, name="Test Library")
    db.session.add(lib)
    db.session.commit()
    return lib


def _make_image(library: Library) -> Image:
    img = Image(
        library_id=library.id,
        s3_key="abc123.jpg",
        original_filename="photo.jpg",
        content_type="image/jpeg",
        size=1024,
    )
    db.session.add(img)
    db.session.commit()
    return img


def _make_video(library: Library) -> Video:
    video = Video(
        library_id=library.id,
        s3_key="vid123.mp4",
        original_filename="clip.mp4",
        content_type="video/mp4",
        size=2048,
    )
    db.session.add(video)
    db.session.commit()
    return video


def _make_feedback(user: User) -> Feedback:
    fb = Feedback(user_id=user.id, rating=4, body="Nice")
    db.session.add(fb)
    db.session.commit()
    return fb


@pytest.fixture(autouse=True)
def _no_s3_prefix_delete():
    """No test in this module talks to S3 through delete_prefix."""
    with patch("services.storage.delete_prefix", return_value=0) as mock:
        yield mock


@pytest.fixture(autouse=True)
def _no_s3_multipart_abort():
    """No test in this module talks to S3 through abort_multipart_uploads."""
    with patch("services.storage.abort_multipart_uploads", return_value=0) as mock:
        yield mock


def _add_gdpr_export_job(user_id: int, status: str = "todo") -> None:
    from sqlalchemy import text

    job_id = db.session.execute(
        text(
            "INSERT INTO procrastinate_jobs (queue_name, task_name, lock, args) "
            "VALUES ('photo', 'gdpr_export', :lock, '{}'::jsonb) RETURNING id"
        ),
        {"lock": f"gdpr-export-{user_id}"},
    ).scalar_one()
    if status != "todo":
        db.session.execute(
            text("UPDATE procrastinate_jobs SET status = 'doing' WHERE id = :id"),
            {"id": job_id},
        )
    if status in ("failed", "succeeded"):
        db.session.execute(
            text("UPDATE procrastinate_jobs SET status = :s WHERE id = :id"),
            {"s": status, "id": job_id},
        )
    db.session.commit()


def _run_command(app):
    with patch("services.storage.delete_object"):
        runner = app.test_cli_runner()
        return runner.invoke(args=["purge-deleted-accounts"])


# ---------------------------------------------------------------------------
# Retention boundary
# ---------------------------------------------------------------------------


class TestRetentionBoundary:
    def test_purges_account_deleted_exactly_30_days_ago(self, app):
        user = _soft_deleted_user("old@test.com", deleted_days_ago=30)
        user_id = user.id

        with patch("services.storage.delete_object"):
            result = app.test_cli_runner().invoke(args=["purge-deleted-accounts"])

        assert result.exit_code == 0
        assert db.session.get(User, user_id) is None

    def test_purges_account_deleted_more_than_30_days_ago(self, app):
        user = _soft_deleted_user("older@test.com", deleted_days_ago=60)
        user_id = user.id

        with patch("services.storage.delete_object"):
            result = app.test_cli_runner().invoke(args=["purge-deleted-accounts"])

        assert result.exit_code == 0
        assert db.session.get(User, user_id) is None

    def test_keeps_account_deleted_29_days_ago(self, app):
        user = _soft_deleted_user("recent@test.com", deleted_days_ago=29)
        user_id = user.id

        result = _run_command(app)

        assert result.exit_code == 0
        assert db.session.get(User, user_id) is not None

    def test_keeps_active_user(self, app):
        user = _active_user("active@test.com")
        user_id = user.id

        result = _run_command(app)

        assert result.exit_code == 0
        assert db.session.get(User, user_id) is not None

    def test_no_accounts_exits_cleanly(self, app):
        with patch("services.storage.delete_object") as mock_del:
            result = app.test_cli_runner().invoke(args=["purge-deleted-accounts"])

        assert result.exit_code == 0
        mock_del.assert_not_called()


# ---------------------------------------------------------------------------
# Expired pending accounts
# ---------------------------------------------------------------------------


def _pending_user(
    email: str, created_hours_ago: float | None, is_system: bool = False
) -> User:
    user = User(
        email=email,
        active=False,
        activation_pending=True,
        activation_token=f"token-{email}",
        activation_token_created_at=(
            None
            if created_hours_ago is None
            else datetime.now(timezone.utc) - timedelta(hours=created_hours_ago)
        ),
        is_system=is_system,
    )
    user.set_password("TestPass123!")
    db.session.add(user)
    db.session.commit()
    return user


def _last_job_run() -> JobRun:
    return db.session.execute(
        select(JobRun)
        .where(JobRun.job_name == "purge-deleted-accounts")
        .order_by(JobRun.id.desc())
    ).scalars().first()


class TestExpiredPendingAccounts:
    def test_purges_expired_pending_user_and_roles(self, app):
        role = Role(name="photographer", description="Photographer")
        db.session.add(role)
        db.session.commit()
        user = _pending_user("expired@test.com", created_hours_ago=73)
        user.roles = [role]
        db.session.commit()
        user_id = user.id

        result = _run_command(app)

        assert result.exit_code == 0
        db.session.expire_all()
        assert db.session.get(User, user_id) is None
        assert (
            db.session.execute(
                select(roles_users).where(roles_users.c.user_id == user_id)
            ).first()
            is None
        )
        assert _last_job_run().records_affected == 1

    def test_keeps_fresh_legacy_active_and_system_users(self, app):
        kept = [
            _pending_user("fresh@test.com", created_hours_ago=71).id,
            _pending_user("legacy@test.com", created_hours_ago=None).id,
            _pending_user("system@test.com", created_hours_ago=500, is_system=True).id,
            _active_user("active@test.com").id,
        ]

        result = _run_command(app)

        assert result.exit_code == 0
        db.session.expire_all()
        for user_id in kept:
            assert db.session.get(User, user_id) is not None
        run = _last_job_run()
        assert run.status == "success"
        assert run.records_affected == 0

    def test_counts_soft_deleted_and_expired_pending_once(self, app):
        deleted = _soft_deleted_user("gone@test.com", deleted_days_ago=40)
        expired = _pending_user("expired@test.com", created_hours_ago=100)
        # Soft-deleted and expired pending at once: purged once, counted once
        both = _pending_user("both@test.com", created_hours_ago=100)
        both.deleted_at = datetime.now(timezone.utc) - timedelta(days=40)
        db.session.commit()
        ids = [deleted.id, expired.id, both.id]

        result = _run_command(app)

        assert result.exit_code == 0
        db.session.expire_all()
        for user_id in ids:
            assert db.session.get(User, user_id) is None
        assert _last_job_run().records_affected == 3


# ---------------------------------------------------------------------------
# DB cascade deletion
# ---------------------------------------------------------------------------


class TestDbCascade:
    def test_deletes_libraries_and_images(self, app):
        user = _soft_deleted_user("cascade@test.com", deleted_days_ago=31)
        lib = _make_library(user)
        img = _make_image(lib)
        lib_id, img_id = lib.id, img.id

        result = _run_command(app)

        assert result.exit_code == 0
        assert db.session.get(Library, lib_id) is None
        assert db.session.get(Image, img_id) is None

    def test_deletes_soft_deleted_libraries(self, app):
        user = _soft_deleted_user("softlib@test.com", deleted_days_ago=31)
        lib = _make_library(user)
        lib.deleted_at = datetime.now(timezone.utc)
        db.session.commit()
        lib_id = lib.id

        result = _run_command(app)

        assert result.exit_code == 0
        assert db.session.get(Library, lib_id) is None

    def test_deletes_notifications(self, app):
        user = _soft_deleted_user("notif@test.com", deleted_days_ago=31)
        notif = Notification(
            user_id=user.id,
            type=NotificationType.library_marked,
        )
        db.session.add(notif)
        db.session.commit()
        notif_id = notif.id

        result = _run_command(app)

        assert result.exit_code == 0
        assert db.session.get(Notification, notif_id) is None

    def test_deletes_support_tickets_and_comments(self, app):
        user = _soft_deleted_user("ticket@test.com", deleted_days_ago=31)
        ticket = SupportTicket(
            user_id=user.id, subject="Help", body="Please help"
        )
        db.session.add(ticket)
        db.session.commit()
        comment = SupportTicketComment(ticket_id=ticket.id, body="On it!")
        db.session.add(comment)
        db.session.commit()
        ticket_id, comment_id = ticket.id, comment.id

        result = _run_command(app)

        assert result.exit_code == 0
        assert db.session.get(SupportTicket, ticket_id) is None
        assert db.session.get(SupportTicketComment, comment_id) is None

    def test_removes_role_assignments(self, app):
        role = Role(name="photographer", description="Photographer")
        db.session.add(role)
        db.session.commit()

        user = _soft_deleted_user("roled@test.com", deleted_days_ago=31)
        user.roles.append(role)
        db.session.commit()
        user_id = user.id

        result = _run_command(app)

        assert result.exit_code == 0
        assert db.session.get(User, user_id) is None
        remaining = db.session.execute(
            select(roles_users).where(roles_users.c.user_id == user_id)
        ).fetchall()
        assert remaining == []


# ---------------------------------------------------------------------------
# Object storage deletion
# ---------------------------------------------------------------------------


class TestGcsDeletion:
    def test_deletes_all_variants(self, app):
        user = _soft_deleted_user("gcs@test.com", deleted_days_ago=31)
        lib = _make_library(user)
        img = _make_image(lib)

        with patch("services.storage.delete_object") as mock_del:
            app.test_cli_runner().invoke(args=["purge-deleted-accounts"])

        deleted_keys = {c.args[0] for c in mock_del.call_args_list}
        assert deleted_keys == {
            img.storage_path("originals"),
            img.storage_path("previews"),
            img.storage_path("thumbs"),
            # always included: deleting a missing key is a no-op
            img.storage_path("quarantine"),
        }

    def test_deletes_quarantine_copies_of_rejected_uploads(self, app):
        from models import ScanStatus

        user = _soft_deleted_user("quarantine@test.com", deleted_days_ago=31)
        lib = _make_library(user)
        img = _make_image(lib)
        img.scan_status = ScanStatus.rejected
        video = _make_video(lib)
        video.scan_status = ScanStatus.rejected
        db.session.commit()
        keys = {img.storage_path("quarantine"), video.storage_path("quarantine")}

        with patch("services.storage.delete_object") as mock_del:
            app.test_cli_runner().invoke(args=["purge-deleted-accounts"])

        assert keys <= {c.args[0] for c in mock_del.call_args_list}
        assert all("/quarantine/" in k for k in keys)

    def test_deletes_library_cover(self, app):
        user = _soft_deleted_user("cover@test.com", deleted_days_ago=31)
        lib = _make_library(user)
        lib.cover_key = f"photos/{user.id}/{lib.id}/covers/cover-abcd1234.jpg"
        db.session.commit()

        with patch("services.storage.delete_object") as mock_del:
            app.test_cli_runner().invoke(args=["purge-deleted-accounts"])

        assert lib.cover_key in {c.args[0] for c in mock_del.call_args_list}

    def test_cover_delete_failure_does_not_abort_purge(self, app):
        user = _soft_deleted_user("coverfail@test.com", deleted_days_ago=31)
        lib = _make_library(user)
        lib.cover_key = f"photos/{user.id}/{lib.id}/covers/cover-abcd1234.jpg"
        db.session.commit()

        with patch("services.storage.delete_object", side_effect=Exception("S3 error")):
            app.test_cli_runner().invoke(args=["purge-deleted-accounts"])

        assert db.session.execute(select(Library).where(Library.user_id == user.id)).first() is None

    def test_gcs_failure_does_not_abort_db_deletion(self, app):
        user = _soft_deleted_user("gcsfail@test.com", deleted_days_ago=31)
        lib = _make_library(user)
        img = _make_image(lib)
        user_id, lib_id, img_id = user.id, lib.id, img.id

        with patch(
            "services.storage.delete_object", side_effect=Exception("GCS error")
        ):
            result = app.test_cli_runner().invoke(args=["purge-deleted-accounts"])

        assert result.exit_code == 0
        assert db.session.get(User, user_id) is None
        assert db.session.get(Library, lib_id) is None
        assert db.session.get(Image, img_id) is None

    def test_no_gcs_calls_when_library_has_no_images(self, app):
        user = _soft_deleted_user("noimg@test.com", deleted_days_ago=31)
        _make_library(user)

        with patch("services.storage.delete_object") as mock_del:
            app.test_cli_runner().invoke(args=["purge-deleted-accounts"])

        mock_del.assert_not_called()


# ---------------------------------------------------------------------------
# Videos, feedback, watermarks, GDPR exports
# ---------------------------------------------------------------------------


class TestPurgeOtherUserData:
    def test_deletes_video_rows_and_objects(self, app):
        user = _soft_deleted_user("video@test.com", deleted_days_ago=31)
        lib = _make_library(user)
        video = _make_video(lib)
        user_id, lib_id, video_id = user.id, lib.id, video.id
        keys = {
            video.storage_path(variant) for variant in ("uploads", "originals", "thumbs")
        }

        with patch("services.storage.delete_object") as mock_del:
            result = app.test_cli_runner().invoke(args=["purge-deleted-accounts"])

        assert result.exit_code == 0, result.output
        assert db.session.get(Video, video_id) is None
        assert db.session.get(Library, lib_id) is None
        assert db.session.get(User, user_id) is None
        assert keys <= {c.args[0] for c in mock_del.call_args_list}
        assert f"photos/{user_id}/{lib_id}/thumbs/vid123.jpg" in keys

    def test_video_delete_failure_does_not_abort_purge(self, app):
        user = _soft_deleted_user("videofail@test.com", deleted_days_ago=31)
        lib = _make_library(user)
        video = _make_video(lib)
        user_id, video_id = user.id, video.id

        with patch("services.storage.delete_object", side_effect=Exception("S3 error")):
            result = app.test_cli_runner().invoke(args=["purge-deleted-accounts"])

        assert result.exit_code == 0, result.output
        assert db.session.get(Video, video_id) is None
        assert db.session.get(User, user_id) is None

    def test_deletes_feedback(self, app):
        user = _soft_deleted_user("feedback@test.com", deleted_days_ago=31)
        fb = _make_feedback(user)
        user_id, fb_id = user.id, fb.id

        result = _run_command(app)

        assert result.exit_code == 0, result.output
        assert db.session.get(Feedback, fb_id) is None
        assert db.session.get(User, user_id) is None

    def test_keeps_feedback_of_active_user(self, app):
        _soft_deleted_user("gone@test.com", deleted_days_ago=31)
        active = _active_user("stays@test.com")
        fb_id = _make_feedback(active).id

        result = _run_command(app)

        assert result.exit_code == 0, result.output
        assert db.session.get(Feedback, fb_id) is not None

    def test_deletes_watermark(self, app):
        user = _soft_deleted_user("wm@test.com", deleted_days_ago=31)
        lib = _make_library(user)
        lib.watermark_gcs_key = "watermarks/1/2/watermark-x.png"
        db.session.commit()

        with patch("services.storage.delete_object") as mock_del:
            result = app.test_cli_runner().invoke(args=["purge-deleted-accounts"])

        assert result.exit_code == 0, result.output
        assert "watermarks/1/2/watermark-x.png" in {
            c.args[0] for c in mock_del.call_args_list
        }

    def test_deletes_gdpr_exports(self, app, _no_s3_prefix_delete):
        user = _soft_deleted_user("export@test.com", deleted_days_ago=31)
        user_id = user.id

        result = _run_command(app)

        assert result.exit_code == 0, result.output
        assert [c.args[0] for c in _no_s3_prefix_delete.call_args_list] == [
            f"gdpr-exports/{user_id}/",
            f"photos/{user_id}/",
            f"watermarks/{user_id}/",
        ]

    def test_aborts_unfinished_gdpr_export_uploads(
        self, app, _no_s3_multipart_abort
    ):
        user = _soft_deleted_user("multipart@test.com", deleted_days_ago=31)
        user_id = user.id

        result = _run_command(app)

        assert result.exit_code == 0, result.output
        _no_s3_multipart_abort.assert_called_once_with(f"gdpr-exports/{user_id}/")

    def test_multipart_abort_failure_does_not_abort_purge(
        self, app, _no_s3_multipart_abort, _no_s3_prefix_delete
    ):
        user = _soft_deleted_user("abortfail@test.com", deleted_days_ago=31)
        user_id = user.id
        _no_s3_multipart_abort.side_effect = Exception("S3 error")

        result = _run_command(app)

        assert result.exit_code == 0, result.output
        assert db.session.get(User, user_id) is None
        assert f"gdpr-exports/{user_id}/" in {
            c.args[0] for c in _no_s3_prefix_delete.call_args_list
        }

    def test_gdpr_export_delete_failure_does_not_abort_purge(
        self, app, _no_s3_prefix_delete
    ):
        user = _soft_deleted_user("exportfail@test.com", deleted_days_ago=31)
        user_id = user.id
        _no_s3_prefix_delete.side_effect = Exception("S3 error")

        result = _run_command(app)

        assert result.exit_code == 0, result.output
        assert db.session.get(User, user_id) is None


# ---------------------------------------------------------------------------
# Per-user commit
# ---------------------------------------------------------------------------


class TestPerUserCommit:
    def test_failing_account_does_not_block_others(self, app):
        import commands

        first = _soft_deleted_user("first@test.com", deleted_days_ago=40)
        _make_feedback(first)
        second = _soft_deleted_user("second@test.com", deleted_days_ago=35)
        first_id, second_id = first.id, second.id
        real_purge = commands._purge_user

        def purge(user):
            if user.id == first_id:
                # Partial work before the failure must be rolled back.
                db.session.execute(
                    commands.delete(Feedback).where(Feedback.user_id == user.id)
                )
                raise RuntimeError("boom")
            real_purge(user)

        with (
            patch("commands._purge_user", side_effect=purge),
            patch("commands.sentry_sdk") as sentry,
        ):
            result = _run_command(app)

        assert result.exit_code == 1
        db.session.expire_all()
        assert db.session.get(User, first_id) is not None
        assert db.session.execute(
            select(Feedback).where(Feedback.user_id == first_id)
        ).first() is not None
        assert db.session.get(User, second_id) is None

        run = db.session.execute(
            select(JobRun).where(JobRun.job_name == "purge-deleted-accounts")
        ).scalar_one()
        assert run.status == "error"
        assert run.records_affected == 1
        assert run.error_message == "1 account(s) failed: boom"
        sentry.capture_exception.assert_called_once()
        sentry.flush.assert_called_once_with(timeout=2.0)

    @pytest.mark.parametrize("status", ["todo", "doing"])
    def test_skips_account_with_pending_gdpr_export(
        self, app, status, _no_s3_prefix_delete
    ):
        busy = _soft_deleted_user("busy@test.com", deleted_days_ago=31)
        other = _soft_deleted_user("other@test.com", deleted_days_ago=31)
        busy_id, other_id = busy.id, other.id
        _add_gdpr_export_job(busy_id, status)

        result = _run_command(app)

        assert result.exit_code == 0, result.output
        db.session.expire_all()
        assert db.session.get(User, busy_id) is not None
        assert db.session.get(User, other_id) is None
        assert f"gdpr-exports/{busy_id}/" not in {
            c.args[0] for c in _no_s3_prefix_delete.call_args_list
        }
        run = db.session.execute(
            select(JobRun).where(JobRun.job_name == "purge-deleted-accounts")
        ).scalar_one()
        assert run.status == "success"
        assert run.records_affected == 1

    @pytest.mark.parametrize("status", ["succeeded", "failed"])
    def test_finished_gdpr_export_does_not_block_purge(self, app, status):
        user = _soft_deleted_user("done@test.com", deleted_days_ago=31)
        user_id = user.id
        _add_gdpr_export_job(user_id, status)

        result = _run_command(app)

        assert result.exit_code == 0, result.output
        assert db.session.get(User, user_id) is None

    def test_job_run_write_failure_exits_1_and_reports(self, app):
        _soft_deleted_user("bookkeeping@test.com", deleted_days_ago=31)
        boom = RuntimeError("db gone")

        with (
            patch("commands._record_purge_result", side_effect=boom),
            patch("commands.sentry_sdk") as sentry,
        ):
            result = _run_command(app)

        assert result.exit_code == 1
        sentry.capture_exception.assert_called_once_with(boom)
        sentry.flush.assert_called_once_with(timeout=2.0)

    def test_success_records_job_run_with_count(self, app):
        _soft_deleted_user("a@test.com", deleted_days_ago=31)
        _soft_deleted_user("b@test.com", deleted_days_ago=31)

        result = _run_command(app)

        assert result.exit_code == 0, result.output
        run = db.session.execute(
            select(JobRun).where(JobRun.job_name == "purge-deleted-accounts")
        ).scalar_one()
        assert run.status == "success"
        assert run.records_affected == 2


# ---------------------------------------------------------------------------
# apply-agb-acceptance command
# ---------------------------------------------------------------------------


def _agb_update(version: str, effective_days_offset: int) -> AgbUpdate:
    """Create an AgbUpdate with effective_at = now + offset days."""
    update = AgbUpdate(
        version=version,
        summary=f"Changes for {version}",
        effective_at=datetime.now(timezone.utc) + timedelta(days=effective_days_offset),
    )
    db.session.add(update)
    db.session.commit()
    return update


def _run_apply_agb(app):
    runner = app.test_cli_runner()
    return runner.invoke(args=["apply-agb-acceptance"])


class TestApplyAgbAcceptance:
    def test_applies_past_due_update_to_active_users(self, app):
        user = _active_user("agb1@test.com")
        update = _agb_update("2.0", effective_days_offset=-1)

        result = _run_apply_agb(app)

        assert result.exit_code == 0
        db.session.refresh(user)
        assert user.agb_version == "2.0"
        assert user.agb_accepted_at is not None

        db.session.refresh(update)
        assert update.applied_at is not None

    def test_does_not_apply_future_update(self, app):
        user = _active_user("agb2@test.com")
        _agb_update("3.0", effective_days_offset=10)

        result = _run_apply_agb(app)

        assert result.exit_code == 0
        db.session.refresh(user)
        assert user.agb_version != "3.0"

    def test_does_not_apply_already_applied_update(self, app):
        user = _active_user("agb3@test.com")
        user.agb_version = "1.0"
        update = _agb_update("2.0", effective_days_offset=-1)
        update.applied_at = datetime.now(timezone.utc)
        db.session.commit()

        result = _run_apply_agb(app)

        assert result.exit_code == 0
        db.session.refresh(user)
        assert user.agb_version == "1.0"

    def test_does_not_update_deleted_users(self, app):
        user = _soft_deleted_user("agb4@test.com", deleted_days_ago=5)
        _agb_update("2.0", effective_days_offset=-1)

        result = _run_apply_agb(app)

        assert result.exit_code == 0
        db.session.refresh(user)
        assert user.agb_version != "2.0"

    def test_no_pending_updates_exits_cleanly(self, app):
        result = _run_apply_agb(app)
        assert result.exit_code == 0

    def test_accepted_at_matches_effective_date(self, app):
        user = _active_user("agb5@test.com")
        effective = datetime.now(timezone.utc) - timedelta(hours=6)
        update = AgbUpdate(
            version="2.1",
            summary="Test",
            effective_at=effective,
        )
        db.session.add(update)
        db.session.commit()

        _run_apply_agb(app)

        db.session.refresh(user)
        assert user.agb_accepted_at is not None
        # The column is timezone-naive; strip tz for comparison
        effective_naive = effective.replace(tzinfo=None)
        diff = abs((user.agb_accepted_at - effective_naive).total_seconds())
        assert diff < 2


# ---------------------------------------------------------------------------
# purge-notifications
# ---------------------------------------------------------------------------


def _notification(user: User, seen_days_ago: int | None, created_days_ago: int = 0):
    now = datetime.now(timezone.utc)
    n = Notification(
        user_id=user.id,
        type=NotificationType.library_viewed,
        created_at=now - timedelta(days=created_days_ago),
        seen_at=None if seen_days_ago is None else now - timedelta(days=seen_days_ago),
    )
    db.session.add(n)
    db.session.commit()
    return n.id


def _run_purge_notifications(app):
    return app.test_cli_runner().invoke(args=["purge-notifications"])


class TestPurgeNotifications:
    def test_deletes_notification_seen_91_days_ago(self, app):
        user = _active_user("notif-old@test.com")
        nid = _notification(user, seen_days_ago=91, created_days_ago=100)

        result = _run_purge_notifications(app)

        assert result.exit_code == 0
        db.session.expire_all()
        assert db.session.get(Notification, nid) is None

    def test_keeps_notification_seen_89_days_ago(self, app):
        user = _active_user("notif-recent@test.com")
        nid = _notification(user, seen_days_ago=89, created_days_ago=200)

        result = _run_purge_notifications(app)

        assert result.exit_code == 0
        db.session.expire_all()
        assert db.session.get(Notification, nid) is not None

    def test_keeps_old_unseen_notification(self, app):
        user = _active_user("notif-unseen@test.com")
        nid = _notification(user, seen_days_ago=None, created_days_ago=200)

        result = _run_purge_notifications(app)

        assert result.exit_code == 0
        db.session.expire_all()
        assert db.session.get(Notification, nid) is not None

    def test_honours_configured_retention(self, app):
        user = _active_user("notif-config@test.com")
        old = _notification(user, seen_days_ago=8)
        recent = _notification(user, seen_days_ago=6)

        with patch("commands.NOTIFICATION_RETENTION_DAYS", 7):
            result = _run_purge_notifications(app)

        assert result.exit_code == 0
        db.session.expire_all()
        assert db.session.get(Notification, old) is None
        assert db.session.get(Notification, recent) is not None

    def test_records_successful_job_run(self, app):
        user = _active_user("notif-jobrun@test.com")
        _notification(user, seen_days_ago=120)
        _notification(user, seen_days_ago=95)
        _notification(user, seen_days_ago=10)
        _notification(user, seen_days_ago=None, created_days_ago=300)

        result = _run_purge_notifications(app)

        assert result.exit_code == 0
        runs = db.session.execute(
            select(JobRun).where(JobRun.job_name == "purge-notifications")
        ).scalars().all()
        assert len(runs) == 1
        assert runs[0].status == "success"
        assert runs[0].records_affected == 2
        assert db.session.scalar(select(db.func.count(Notification.id))) == 2

    def test_empty_table_exits_cleanly(self, app):
        result = _run_purge_notifications(app)

        assert result.exit_code == 0
        run = db.session.execute(
            select(JobRun).where(JobRun.job_name == "purge-notifications")
        ).scalar_one()
        assert run.status == "success"
        assert run.records_affected == 0

    def test_failure_records_error_job_run(self, app):
        with (
            patch("commands.delete", side_effect=RuntimeError("boom")),
            patch("commands.sentry_sdk"),
        ):
            result = _run_purge_notifications(app)

        assert result.exit_code == 1
        run = db.session.execute(
            select(JobRun).where(JobRun.job_name == "purge-notifications")
        ).scalar_one()
        assert run.status == "error"
        assert run.error_message == "boom"


# ---------------------------------------------------------------------------
# Sentry reporting on failure
# ---------------------------------------------------------------------------


class TestFailureReportedToSentry:
    @pytest.mark.parametrize(
        "command,target",
        [
            ("purge-deleted-accounts", "commands._purge_user"),
            ("purge-audit-logs", "commands.delete"),
            ("purge-notifications", "commands.delete"),
            ("apply-agb-acceptance", "services.agb.select"),
        ],
    )
    def test_failure_captures_and_flushes(self, app, command, target):
        if command == "purge-deleted-accounts":
            _soft_deleted_user("sentryfail@test.com", deleted_days_ago=31)
        boom = RuntimeError("boom")
        sentry_target = (
            "services.agb.sentry_sdk" if command == "apply-agb-acceptance" else "commands.sentry_sdk"
        )
        with (
            patch(target, side_effect=boom),
            patch(sentry_target) as sentry,
        ):
            result = app.test_cli_runner().invoke(args=[command])

        assert result.exit_code == 1
        sentry.capture_exception.assert_called_once_with(boom)
        sentry.flush.assert_called_once_with(timeout=2.0)


# ---------------------------------------------------------------------------
# create-admin-user / set-admin-password
# ---------------------------------------------------------------------------


def _invoke(app, args, stdin=""):
    return app.test_cli_runner().invoke(args=args, input=stdin)


def _reload(user_id):
    db.session.expire_all()
    return db.session.get(User, user_id)


def _admin_with_role(email="admin"):
    role = db.session.execute(select(Role).where(Role.name == "admin")).scalar_one_or_none()
    if role is None:
        role = Role(name="admin", description="Administrator")
        db.session.add(role)
    user = User(email=email, active=True)
    user.set_password("OldPassword1!")
    user.roles.append(role)
    db.session.add(user)
    db.session.commit()
    return user


def _password_from(output: str) -> str:
    return next(
        line.split(": ", 1)[1] for line in output.splitlines() if line.startswith("Password: ")
    )


class TestCreateAdminUser:
    def test_creates_admin_with_working_random_password(self, app):
        result = _invoke(app, ["create-admin-user", "--email", "new@test.com"])
        assert result.exit_code == 0
        password = _password_from(result.output)
        user = db.session.execute(select(User).where(User.email == "new@test.com")).scalar_one()
        assert user.active and user.account_type == "local"
        assert [r.name for r in user.roles] == ["admin"]
        assert user.verify_password(password)

    def test_each_password_differs_and_verifies(self, app):
        first = _password_from(_invoke(app, ["create-admin-user", "--email", "a@test.com"]).output)
        second = _password_from(_invoke(app, ["create-admin-user", "--email", "b@test.com"]).output)
        assert first != second
        a = db.session.execute(select(User).where(User.email == "a@test.com")).scalar_one()
        b = db.session.execute(select(User).where(User.email == "b@test.com")).scalar_one()
        assert a.verify_password(first) and b.verify_password(second)
        assert not a.verify_password(second)

    def test_existing_email_rejected_and_unchanged(self, app):
        user = _admin_with_role("dup@test.com")
        old_hash = user.auth_string
        result = _invoke(app, ["create-admin-user", "--email", "dup@test.com"])
        assert result.exit_code != 0
        assert "Password:" not in result.output
        assert _reload(user.id).auth_string == old_hash

    def test_existing_non_admin_email_rejected(self, app):
        user = _active_user("plain@test.com")
        result = _invoke(app, ["create-admin-user", "--email", "plain@test.com"])
        assert result.exit_code != 0
        assert _reload(user.id).roles == []

    def test_email_required(self, app):
        assert _invoke(app, ["create-admin-user"]).exit_code == 2


class TestSetAdminPassword:
    def test_resets_password_of_default_admin(self, app):
        user = _admin_with_role("admin")
        result = _invoke(app, ["set-admin-password"], "NewPassword1!\n")
        assert result.exit_code == 0
        user = _reload(user.id)
        assert user.verify_password("NewPassword1!")
        assert not user.verify_password("OldPassword1!")
        assert "NewPassword1!" not in result.output

    def test_second_run_replaces_first(self, app):
        user = _admin_with_role("admin")
        _invoke(app, ["set-admin-password"], "FirstPass123\n")
        _invoke(app, ["set-admin-password"], "SecondPass123\n")
        user = _reload(user.id)
        assert user.verify_password("SecondPass123")
        assert not user.verify_password("FirstPass123")

    def test_custom_email(self, app):
        user = _admin_with_role("boss@test.com")
        result = _invoke(app, ["set-admin-password", "--email", "boss@test.com"], "NewPassword1!\n")
        assert result.exit_code == 0
        assert _reload(user.id).verify_password("NewPassword1!")

    def test_admin_without_auth_string_gets_password(self, app):
        user = _admin_with_role("admin")
        user.auth_string = None
        db.session.commit()
        assert _invoke(app, ["set-admin-password"], "NewPassword1!\n").exit_code == 0
        assert _reload(user.id).verify_password("NewPassword1!")

    def test_short_password_rejected(self, app):
        user = _admin_with_role("admin")
        old_hash = user.auth_string
        result = _invoke(app, ["set-admin-password"], "short\n")
        assert result.exit_code != 0
        assert "short" not in result.output
        assert _reload(user.id).auth_string == old_hash

    def test_empty_stdin_rejected(self, app):
        user = _admin_with_role("admin")
        old_hash = user.auth_string
        assert _invoke(app, ["set-admin-password"], "").exit_code != 0
        assert _reload(user.id).auth_string == old_hash

    def test_unknown_email_rejected(self, app):
        result = _invoke(app, ["set-admin-password", "--email", "nobody@test.com"], "NewPassword1!\n")
        assert result.exit_code != 0
        assert db.session.execute(select(User).where(User.email == "nobody@test.com")).first() is None

    def test_user_without_admin_role_rejected(self, app):
        user = _active_user("plain@test.com")
        old_hash = user.auth_string
        result = _invoke(app, ["set-admin-password", "--email", "plain@test.com"], "NewPassword1!\n")
        assert result.exit_code != 0
        assert _reload(user.id).auth_string == old_hash

    def test_soft_deleted_admin_rejected(self, app):
        user = _admin_with_role("admin")
        user.deleted_at = datetime.now(timezone.utc)
        db.session.commit()
        old_hash = user.auth_string
        assert _invoke(app, ["set-admin-password"], "NewPassword1!\n").exit_code != 0
        assert _reload(user.id).auth_string == old_hash

    def test_audit_log_written_without_request_context(self, app):
        user = _admin_with_role("admin")
        _invoke(app, ["set-admin-password"], "NewPassword1!\n")
        entry = db.session.execute(
            select(AuditLog).where(AuditLog.audit_type == AuditLogType.password_set_by_admin)
        ).scalar_one()
        assert entry.creator_id == user.id
        assert entry.related_object_type == "user"
        assert entry.related_object_id == str(user.id)

    def test_tty_uses_hidden_prompt(self, app):
        user = _admin_with_role("admin")
        # CliRunner swaps sys.stdin while invoking, so replace the module's view of sys
        with patch("commands.sys") as fake_sys, patch(
            "commands.click.prompt", return_value="PromptPass123"
        ) as prompt:
            fake_sys.stdin.isatty.return_value = True
            result = _invoke(app, ["set-admin-password"])
        assert result.exit_code == 0
        kwargs = prompt.call_args.kwargs
        assert kwargs["hide_input"] is True and kwargs["confirmation_prompt"] is True
        assert _reload(user.id).verify_password("PromptPass123")

    def test_no_password_option(self, app):
        _admin_with_role("admin")
        result = _invoke(app, ["set-admin-password", "--password", "NewPassword1!"])
        assert result.exit_code == 2


# ---------------------------------------------------------------------------
# seed-test-data (the pentest seed is tested in pentest/test_seed.py)
# ---------------------------------------------------------------------------


class TestSeedTestData:
    def test_still_creates_exactly_its_two_users(self, app):
        result = _invoke(app, ["seed-test-data"])
        assert result.exit_code == 0, result.output
        # Leave out the system `admin` user the initial migration inserts.
        emails = {
            u.email
            for u in db.session.execute(select(User).where(User.is_system.is_(False))).scalars()
        }
        assert emails == {"photographer@test.com", "admin@test.com"}


# ---------------------------------------------------------------------------
# check-storage
# ---------------------------------------------------------------------------

def _missing_bucket():
    # A real HeadBucket 404 has no body: botocore reports the status as code.
    return ClientError(
        {
            "Error": {"Code": "404", "Message": "Not Found"},
            "ResponseMetadata": {"HTTPStatusCode": 404},
        },
        "HeadBucket",
    )


def _unavailable():
    return ClientError(
        {
            "Error": {"Code": "503", "Message": "secret-ish detail"},
            "ResponseMetadata": {"HTTPStatusCode": 503},
        },
        "HeadBucket",
    )


@pytest.fixture
def storage_client(app, monkeypatch):
    client = MagicMock()
    monkeypatch.setattr(storage_module, "_client", client)
    monkeypatch.setattr(storage_module, "_check_client", client)
    monkeypatch.setattr(storage_module, "DEBUG", False)
    monkeypatch.setattr(commands_module.time, "sleep", lambda _s: None)
    monkeypatch.setattr(commands_module, "S3_ENDPOINT_URL", "https://nbg1.example-objectstorage.com")
    monkeypatch.setattr(commands_module, "S3_BUCKET", "lumios-prod")
    monkeypatch.setattr(storage_module, "S3_BUCKET", "lumios-prod")
    return client


def _check_storage(app):
    return app.test_cli_runner().invoke(args=["check-storage"])


class TestCheckStorage:
    def test_exits_zero_when_bucket_exists(self, app, storage_client):
        result = _check_storage(app)

        assert result.exit_code == 0, result.output
        storage_client.head_bucket.assert_called_once_with(Bucket="lumios-prod")
        storage_client.create_bucket.assert_not_called()

    def test_missing_bucket_exits_one_at_once_naming_bucket_and_endpoint(
        self, app, storage_client
    ):
        storage_client.head_bucket.side_effect = _missing_bucket()

        result = _check_storage(app)

        assert result.exit_code == 1
        storage_client.head_bucket.assert_called_once()
        storage_client.create_bucket.assert_not_called()
        assert "lumios-prod" in result.output
        assert "https://nbg1.example-objectstorage.com" in result.output
        assert "(404)" in result.output

    @pytest.mark.parametrize("code,status", [("403", 403), ("AccessDenied", 403), ("400", 400)])
    def test_client_errors_are_not_retried(self, app, storage_client, code, status):
        storage_client.head_bucket.side_effect = ClientError(
            {"Error": {"Code": code}, "ResponseMetadata": {"HTTPStatusCode": status}},
            "HeadBucket",
        )

        result = _check_storage(app)

        assert result.exit_code == 1
        storage_client.head_bucket.assert_called_once()

    def test_server_errors_exit_one_after_retries_without_message(
        self, app, storage_client
    ):
        storage_client.head_bucket.side_effect = _unavailable()

        result = _check_storage(app)

        assert result.exit_code == 1
        assert storage_client.head_bucket.call_count == commands_module.STORAGE_CHECK_ATTEMPTS
        assert "lumios-prod" in result.output
        assert "(503)" in result.output
        assert "secret-ish detail" not in result.output

    @pytest.mark.parametrize(
        "code,status",
        [("SlowDown", 503), ("429", 429), ("TooManyRequests", 429)],
    )
    def test_throttling_is_retried(self, app, storage_client, code, status):
        storage_client.head_bucket.side_effect = [
            ClientError(
                {"Error": {"Code": code}, "ResponseMetadata": {"HTTPStatusCode": status}},
                "HeadBucket",
            ),
            {},
        ]

        result = _check_storage(app)

        assert result.exit_code == 0, result.output
        assert storage_client.head_bucket.call_count == 2

    def test_unreachable_endpoint_fails_with_error_class(self, app, storage_client):
        storage_client.head_bucket.side_effect = EndpointConnectionError(
            endpoint_url="https://nbg1.example-objectstorage.com"
        )

        result = _check_storage(app)

        assert result.exit_code == 1
        assert storage_client.head_bucket.call_count == commands_module.STORAGE_CHECK_ATTEMPTS
        assert "EndpointConnectionError" in result.output

    @pytest.mark.parametrize(
        "exc",
        [NoCredentialsError(), ParamValidationError(report="Invalid bucket name")],
    )
    def test_configuration_errors_are_not_retried(self, app, storage_client, exc):
        storage_client.head_bucket.side_effect = exc

        result = _check_storage(app)

        assert result.exit_code == 1
        storage_client.head_bucket.assert_called_once()
        assert "retrying" not in result.output
        assert type(exc).__name__ in result.output

    @pytest.mark.parametrize(
        "exc",
        [
            ConnectTimeoutError(endpoint_url="https://nbg1.example-objectstorage.com"),
            ReadTimeoutError(endpoint_url="https://nbg1.example-objectstorage.com"),
        ],
    )
    def test_timeouts_are_retried(self, app, storage_client, exc):
        storage_client.head_bucket.side_effect = [exc, {}]

        result = _check_storage(app)

        assert result.exit_code == 0, result.output
        assert storage_client.head_bucket.call_count == 2

    def test_recovers_when_bucket_answers_on_retry(self, app, storage_client):
        storage_client.head_bucket.side_effect = [_unavailable(), {}]

        result = _check_storage(app)

        assert result.exit_code == 0, result.output
        assert storage_client.head_bucket.call_count == 2
