"""
Flask CLI commands for background maintenance tasks.
Run via: flask <command-name>
"""

import secrets
import string
import sys
import time

import click
import sentry_sdk
from datetime import datetime, timezone, timedelta
from flask import current_app
from flask.cli import with_appcontext
from sqlalchemy import select, delete

from models import (
    db,
    User,
    Role,
    Library,
    Image,
    Notification,
    SupportTicket,
    SupportTicketComment,
    roles_users,
    JobRun,
    AuditLog,
    AuditLogType,
)
import services.storage as storage
from botocore.exceptions import (
    BotoCoreError,
    ClientError,
    ConnectionClosedError,
    ConnectTimeoutError,
    EndpointConnectionError,
    ReadTimeoutError,
)
from config import (
    ACCOUNT_RETENTION_DAYS,
    MIN_PASSWORD_LENGTH,
    NOTIFICATION_RETENTION_DAYS,
    S3_BUCKET,
    S3_ENDPOINT_URL,
)
from services.audit import write_audit_log

AUDIT_LOG_RETENTION_DAYS = 90


@click.command("purge-deleted-accounts")
@with_appcontext
def purge_deleted_accounts() -> None:
    """Hard-delete accounts soft-deleted more than ACCOUNT_RETENTION_DAYS days ago.

    For each qualifying user, removes all associated DB rows and object storage objects
    (photos, previews, thumbnails). Object storage failures are logged and skipped so that
    DB cleanup always completes.
    """
    cutoff = datetime.now(timezone.utc) - timedelta(days=ACCOUNT_RETENTION_DAYS)
    ran_at = datetime.now(timezone.utc)

    try:
        users = (
            db.session.execute(
                select(User).where(
                    User.deleted_at.isnot(None), User.deleted_at <= cutoff
                )
            )
            .scalars()
            .all()
        )

        if not users:
            current_app.logger.info(
                "purge-deleted-accounts: no accounts to purge",
                extra={"log_type": "cleanup"},
            )
            db.session.add(
                JobRun(
                    job_name="purge-deleted-accounts",
                    ran_at=ran_at,
                    status="success",
                    records_affected=0,
                )
            )
            db.session.commit()
            return

        current_app.logger.info(
            "purge-deleted-accounts: purging %d account(s) deleted before %s",
            len(users),
            cutoff.date(),
            extra={"log_type": "cleanup"},
        )

        for user in users:
            _purge_user(user)

        db.session.add(
            JobRun(
                job_name="purge-deleted-accounts",
                ran_at=ran_at,
                status="success",
                records_affected=len(users),
            )
        )
        db.session.commit()

        current_app.logger.info(
            "purge-deleted-accounts: complete",
            extra={"log_type": "cleanup"},
        )
    except Exception as exc:
        current_app.logger.exception(
            "purge-deleted-accounts: failed", extra={"log_type": "cleanup"}
        )
        sentry_sdk.capture_exception(exc)
        sentry_sdk.flush(timeout=2.0)
        db.session.rollback()
        db.session.add(
            JobRun(
                job_name="purge-deleted-accounts",
                ran_at=ran_at,
                status="error",
                error_message=str(exc),
            )
        )
        db.session.commit()
        raise SystemExit(1) from exc


@click.command("purge-audit-logs")
@with_appcontext
def purge_audit_logs() -> None:
    """Delete audit log entries older than 90 days."""
    cutoff = datetime.now(timezone.utc) - timedelta(days=AUDIT_LOG_RETENTION_DAYS)
    ran_at = datetime.now(timezone.utc)

    try:
        result = db.session.execute(
            delete(AuditLog).where(AuditLog.audit_date < cutoff)
        )
        count = result.rowcount

        current_app.logger.info(
            "purge-audit-logs: deleted %d row(s) older than %s",
            count,
            cutoff.date(),
            extra={"log_type": "cleanup"},
        )

        db.session.add(
            JobRun(
                job_name="purge-audit-logs",
                ran_at=ran_at,
                status="success",
                records_affected=count,
            )
        )
        db.session.commit()
    except Exception as exc:
        current_app.logger.exception(
            "purge-audit-logs: failed", extra={"log_type": "cleanup"}
        )
        sentry_sdk.capture_exception(exc)
        sentry_sdk.flush(timeout=2.0)
        db.session.rollback()
        db.session.add(
            JobRun(
                job_name="purge-audit-logs",
                ran_at=ran_at,
                status="error",
                error_message=str(exc),
            )
        )
        db.session.commit()
        raise SystemExit(1) from exc


@click.command("purge-notifications")
@with_appcontext
def purge_notifications() -> None:
    """Delete notifications seen more than NOTIFICATION_RETENTION_DAYS ago.

    Unseen notifications are kept, however old they are.
    """
    cutoff = datetime.now(timezone.utc) - timedelta(days=NOTIFICATION_RETENTION_DAYS)
    ran_at = datetime.now(timezone.utc)

    try:
        result = db.session.execute(
            delete(Notification).where(
                Notification.seen_at.is_not(None),
                Notification.seen_at < cutoff,
            )
        )
        count = result.rowcount

        current_app.logger.info(
            "purge-notifications: deleted %d seen notification(s) older than %s",
            count,
            cutoff.date(),
            extra={"log_type": "cleanup"},
        )

        db.session.add(
            JobRun(
                job_name="purge-notifications",
                ran_at=ran_at,
                status="success",
                records_affected=count,
            )
        )
        db.session.commit()
    except Exception as exc:
        current_app.logger.exception(
            "purge-notifications: failed", extra={"log_type": "cleanup"}
        )
        sentry_sdk.capture_exception(exc)
        sentry_sdk.flush(timeout=2.0)
        db.session.rollback()
        db.session.add(
            JobRun(
                job_name="purge-notifications",
                ran_at=ran_at,
                status="error",
                error_message=str(exc),
            )
        )
        db.session.commit()
        raise SystemExit(1) from exc


@click.command("apply-agb-acceptance")
@with_appcontext
def apply_agb_acceptance() -> None:
    """Apply pending AGB/AVV acceptance to all active users.

    Thin wrapper for manual runs; the `default` worker runs the same function
    daily (`apply_agb_acceptance` task in worker.py).
    """
    from services.agb import apply_agb_acceptance_now

    try:
        apply_agb_acceptance_now()
    except Exception as exc:
        raise SystemExit(1) from exc


STORAGE_CHECK_ATTEMPTS = 6
STORAGE_CHECK_RETRY_SECONDS = 5


def _storage_error_reason(exc: Exception) -> str:
    """The botocore error code or class name; never the message, which may
    carry request details."""
    if isinstance(exc, ClientError):
        code = exc.response.get("Error", {}).get("Code")
        if code:
            return str(code)
    return type(exc).__name__


_RETRYABLE_STORAGE_CODES = {
    "SlowDown",
    "Throttling",
    "ThrottlingException",
    "TooManyRequests",
    "RequestTimeout",
}
_RETRYABLE_STORAGE_EXCEPTIONS = (
    EndpointConnectionError,
    ConnectTimeoutError,
    ReadTimeoutError,
    ConnectionClosedError,
)


def _storage_error_is_retryable(exc: Exception) -> bool:
    """Connection errors, 5xx and throttling may pass; a 4xx (missing bucket,
    wrong key, wrong region) will not, so retrying it only delays the exit.
    Other botocore errors (missing credentials, invalid bucket name) are
    configuration errors and are not retried either."""
    if not isinstance(exc, ClientError):
        return isinstance(exc, _RETRYABLE_STORAGE_EXCEPTIONS)
    code = str(exc.response.get("Error", {}).get("Code", ""))
    if code in _RETRYABLE_STORAGE_CODES:
        return True
    status = exc.response.get("ResponseMetadata", {}).get("HTTPStatusCode")
    if status is None and code.isdigit():
        status = int(code)
    return status is None or status == 429 or status >= 500


@click.command("check-storage")
@with_appcontext
def check_storage() -> None:
    """Check that the configured S3 bucket exists and is reachable.

    Run by entrypoint.py before Gunicorn starts. Retries connection errors,
    5xx and throttling briefly so a slow object store does not fail a rollout,
    then exits 1; a 4xx answer exits 1 at once. Never creates a bucket.
    """
    reason = ""
    for attempt in range(1, STORAGE_CHECK_ATTEMPTS + 1):
        try:
            storage.check_bucket()
        except (ClientError, BotoCoreError) as exc:
            reason = _storage_error_reason(exc)
            if not _storage_error_is_retryable(exc):
                break
            if attempt < STORAGE_CHECK_ATTEMPTS:
                click.echo(
                    f"Object storage not ready ({reason}, attempt {attempt}/"
                    f"{STORAGE_CHECK_ATTEMPTS}) - retrying in {STORAGE_CHECK_RETRY_SECONDS}s",
                    err=True,
                )
                time.sleep(STORAGE_CHECK_RETRY_SECONDS)
            continue
        click.echo(f"Object storage OK: bucket '{S3_BUCKET}' at endpoint '{S3_ENDPOINT_URL}'")
        return

    message = (
        f"Object storage check failed: bucket '{S3_BUCKET}' at endpoint "
        f"'{S3_ENDPOINT_URL}' is missing or not reachable ({reason})"
    )
    current_app.logger.error(message)
    click.echo(message, err=True)
    raise SystemExit(1)


def _get_or_create_role(name: str, description: str) -> Role:
    role = db.session.execute(select(Role).where(Role.name == name)).scalar_one_or_none()
    if not role:
        role = Role(name=name, description=description)
        db.session.add(role)
        db.session.flush()
    return role


def _get_or_create_user(
    email: str, password: str, roles: list, active: bool = True, **fields
) -> User:
    user = db.session.execute(select(User).where(User.email == email)).scalar_one_or_none()
    if not user:
        user = User(email=email, active=active, **fields)
        user.set_password(password)
        user.roles = roles
        db.session.add(user)
    return user


@click.command("seed-test-data")
@with_appcontext
def seed_test_data() -> None:
    """Seed test fixtures for integration tests. Only runs when DEBUG=true.

    Creates:
      - roles: photographer, admin
      - photographer@test.com / TestPass123!  (active, photographer role)
      - admin@test.com / AdminPass123!        (active, admin role)
    """
    from config import DEBUG

    if not DEBUG:
        click.echo("ERROR: seed-test-data only runs when DEBUG=true", err=True)
        raise SystemExit(1)

    photographer_role = _get_or_create_role("photographer", "Photographer")
    admin_role = _get_or_create_role("admin", "Administrator")

    _get_or_create_user("photographer@test.com", "TestPass123!", [photographer_role])
    _get_or_create_user("admin@test.com", "AdminPass123!", [admin_role])

    db.session.commit()
    click.echo("Test data seeded: photographer@test.com, admin@test.com")


def _purge_user(user: User) -> None:
    libraries = (
        db.session.execute(select(Library).where(Library.user_id == user.id))
        .scalars()
        .all()
    )

    for library in libraries:
        _purge_library(library)

    db.session.execute(delete(Notification).where(Notification.user_id == user.id))

    tickets = (
        db.session.execute(
            select(SupportTicket).where(SupportTicket.user_id == user.id)
        )
        .scalars()
        .all()
    )
    for ticket in tickets:
        db.session.execute(
            delete(SupportTicketComment).where(
                SupportTicketComment.ticket_id == ticket.id
            )
        )
        db.session.delete(ticket)

    db.session.execute(delete(roles_users).where(roles_users.c.user_id == user.id))
    db.session.delete(user)

    current_app.logger.info(
        "purge-deleted-accounts: purged account %s",
        user.email,
        extra={"log_type": "audit"},
    )


def _purge_library(library: Library) -> None:
    images = (
        db.session.execute(select(Image).where(Image.library_id == library.id))
        .scalars()
        .all()
    )

    for image in images:
        for variant in ("originals", "previews", "thumbs"):
            key = image.storage_path(variant, user_id=library.user_id)
            try:
                storage.delete_object(key)
            except Exception as exc:
                current_app.logger.warning(
                    "purge-deleted-accounts: object storage delete failed for key %s: %s",
                    key,
                    exc,
                    extra={"log_type": "cleanup"},
                )
        db.session.delete(image)

    if library.cover_key:
        try:
            storage.delete_object(library.cover_key)
        except Exception as exc:
            current_app.logger.warning(
                "purge-deleted-accounts: object storage delete failed for key %s: %s",
                library.cover_key,
                exc,
                extra={"log_type": "cleanup"},
            )

    db.session.delete(library)


def _read_password() -> str:
    """Read a new password without echo: hidden prompt on a TTY, one line from stdin otherwise.

    The password is never taken from argv or the environment.
    """
    if sys.stdin.isatty():
        return click.prompt("New password", hide_input=True, confirmation_prompt=True)
    return sys.stdin.readline().rstrip("\r\n")


@click.command("create-admin-user")
@click.option("--email", required=True, help="Email address of the new admin user.")
@with_appcontext
def create_admin_user(email: str) -> None:
    """Create an active local user with the admin role and a random password.

    The password is printed once, to stdout. Fails if the email already exists.
    """
    email = email.strip()
    if not email:
        raise click.ClickException("Email must not be empty.")

    try:
        if db.session.execute(
            select(User).where(User.email == email)
        ).scalar_one_or_none():
            raise click.ClickException(f"A user with the email {email} already exists.")

        admin_role = db.session.execute(
            select(Role).where(Role.name == "admin")
        ).scalar_one_or_none()
        if not admin_role:
            admin_role = Role(name="admin", description="Administrator")
            db.session.add(admin_role)
            db.session.flush()

        alphabet = string.ascii_letters + string.digits
        password = "".join(secrets.choice(alphabet) for _ in range(20))

        user = User(email=email, active=True)
        user.set_password(password)
        user.roles.append(admin_role)
        db.session.add(user)
        db.session.flush()
        write_audit_log(
            AuditLogType.user_created,
            creator_id=user.id,
            related_object_type="user",
            related_object_id=str(user.id),
        )
        db.session.commit()
    except click.ClickException:
        db.session.rollback()
        raise
    except Exception as exc:
        current_app.logger.exception("create-admin-user: failed")
        sentry_sdk.capture_exception(exc)
        sentry_sdk.flush(timeout=2.0)
        db.session.rollback()
        raise SystemExit(1) from exc

    click.echo(f"Admin user {email} created.")
    click.echo(f"Password: {password}")
    click.echo("Store it now, it is not shown again.")


@click.command("set-admin-password")
@click.option(
    "--email",
    default="admin",
    show_default=True,
    help="Login of the existing admin user.",
)
@with_appcontext
def set_admin_password(email: str) -> None:
    """Set or reset the password of an existing admin user.

    The password is read from a hidden prompt (TTY) or one line of stdin; there
    is deliberately no option for it.
    """
    password = _read_password()
    if len(password) < MIN_PASSWORD_LENGTH:
        raise click.ClickException(
            f"The password must have at least {MIN_PASSWORD_LENGTH} characters."
        )

    try:
        user = db.session.execute(
            select(User).where(User.email == email, User.deleted_at.is_(None))
        ).scalar_one_or_none()
        if user is None:
            raise click.ClickException(f"No active account found for {email}.")
        if not any(role.name == "admin" for role in user.roles):
            raise click.ClickException(f"{email} does not have the admin role.")

        user.set_password(password)
        write_audit_log(
            AuditLogType.password_set_by_admin,
            creator_id=user.id,
            related_object_type="user",
            related_object_id=str(user.id),
        )
        db.session.commit()
    except click.ClickException:
        db.session.rollback()
        raise
    except Exception as exc:
        current_app.logger.exception("set-admin-password: failed")
        sentry_sdk.capture_exception(exc)
        sentry_sdk.flush(timeout=2.0)
        db.session.rollback()
        raise SystemExit(1) from exc

    click.echo(f"Password set for {email}.")
