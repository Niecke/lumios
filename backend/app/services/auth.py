"""
Shared authentication logic used by both the SSR admin blueprint and the JSON API.
"""

import time
from datetime import datetime, timedelta, timezone
from flask import session, current_app
from sqlalchemy import and_, or_, select
from models import db, User
from services.login_protection import (
    clear_login_failures,
    is_login_blocked,
    record_login_failure,
)
from services.metrics import record_login

# How long an activation link stays valid; a pending account whose token is
# older no longer holds a registration slot and is removed by the nightly purge.
ACTIVATION_TOKEN_LIFETIME = timedelta(hours=72)


def _activation_cutoff(now: datetime | None = None) -> datetime:
    """Naive UTC instant before which an activation token has expired.

    ``activation_token_created_at`` is a naive column holding UTC.
    """
    now = now or datetime.now(timezone.utc)
    if now.tzinfo is not None:
        now = now.astimezone(timezone.utc).replace(tzinfo=None)
    return now - ACTIVATION_TOKEN_LIFETIME


def occupies_registration_slot(now: datetime | None = None):
    """SQL condition: the user holds one of the ``MAX_USERS`` slots.

    Active users and activation-pending users whose token is still valid count.
    A pending row without a token timestamp (legacy, never expires in
    ``/activate``) counts as well. Combine with ``User.deleted_at.is_(None)``.
    """
    cutoff = _activation_cutoff(now)
    return or_(
        User.active.is_(True),
        and_(
            User.activation_pending.is_(True),
            or_(
                User.activation_token_created_at.is_(None),
                User.activation_token_created_at > cutoff,
            ),
        ),
    )


def expired_pending_users_filter(now: datetime | None = None) -> tuple:
    """SQL conditions for pending, never activated users whose token has expired."""
    cutoff = _activation_cutoff(now)
    return (
        User.activation_pending.is_(True),
        User.active.is_(False),
        User.is_system.is_(False),
        User.deleted_at.is_(None),
        User.activation_token_created_at.isnot(None),
        User.activation_token_created_at <= cutoff,
    )


class AuthError(Exception):
    def __init__(
        self, message: str, status: int = 401, retry_after: int | None = None
    ):
        super().__init__(message)
        self.message = message
        self.status = status
        self.retry_after = retry_after


def login_password(email: str, password: str, ip: str | None = None) -> User:
    """Verify credentials and return the User. Caller decides what to do with the session.

    Raises a 429 ``AuthError`` before any DB lookup or password hashing when the
    client IP is blocked after too many failed attempts.
    """
    try:
        user = _login_password(email, password, ip)
    except AuthError as e:
        record_login("locked" if e.status == 429 else "failure")
        raise
    record_login("success")
    return user


def _login_password(email: str, password: str, ip: str | None) -> User:
    blocked, remaining = is_login_blocked(ip)
    if blocked:
        minutes = max(1, (remaining + 59) // 60)
        raise AuthError(
            f"Too many failed login attempts. Please try again in {minutes} "
            f"minute{'s' if minutes > 1 else ''}.",
            status=429,
            retry_after=remaining,
        )

    user = db.session.execute(select(User).filter_by(email=email)).scalar_one_or_none()

    if user and user.deleted_at is None:
        # Check the password first: the account status is only revealed to
        # someone who knows it, so a wrong password never tells pending or
        # inactive accounts apart from unknown ones (#726).
        if user.verify_password(password):
            if user.activation_pending:
                raise AuthError(
                    "Your account is not yet activated. Please check your email for the activation link.",
                    status=403,
                )
            if not user.active:
                raise AuthError("Account is inactive", status=403)
            current_app.logger.info("Login: %s", email, extra={"log_type": "audit"})
            user.last_login = datetime.now(timezone.utc)
            db.session.commit()
            clear_login_failures(ip)
            return user

    record_login_failure(ip)
    current_app.logger.warning(
        "Login failed: %s", email or "<none>", extra={"log_type": "audit"}
    )
    raise AuthError("Invalid email or password")


def login_google(userinfo: dict) -> User:
    """Verify Google userinfo and return the User. Caller decides what to do with the session."""
    try:
        user = _login_google(userinfo)
    except AuthError:
        record_login("failure")
        raise
    record_login("success")
    return user


def _login_google(userinfo: dict) -> User:
    email = userinfo.get("email")
    google_sub = userinfo.get("sub")

    user = db.session.execute(select(User).filter_by(email=email)).scalar_one_or_none()

    if not user or user.account_type != "google":
        current_app.logger.warning(
            "Google login rejected: %s", email, extra={"log_type": "audit"}
        )
        raise AuthError("No account found for this Google address")

    if user.deleted_at is not None:
        raise AuthError("Account is inactive", status=403)

    if user.activation_pending:
        raise AuthError(
            "Your account is not yet activated. Please check your email for the activation link.",
            status=403,
        )

    if not user.active:
        raise AuthError("Account is inactive", status=403)

    if user.auth_string is None:
        user.auth_string = google_sub
    elif user.auth_string != google_sub:
        current_app.logger.warning(
            "Google sub mismatch: %s", email, extra={"log_type": "audit"}
        )
        raise AuthError("Google account mismatch")

    current_app.logger.info("Google login: %s", email, extra={"log_type": "audit"})
    user.last_login = datetime.now(timezone.utc)
    db.session.commit()
    return user


def set_session(user: User) -> None:
    """Populate the Flask session (SSR admin blueprint only)."""
    session.clear()
    session["user_id"] = user.id
    session["email"] = user.email
    # Login time: the session ends ADMIN_SESSION_LIFETIME_SECONDS after it and
    # when the password changes later (checked in main.load_current_user)
    session["auth_at"] = int(time.time())


def restamp_session() -> None:
    """Keep the current session valid after the password change its own user
    just made, while every other session (including copies of this cookie)
    is revoked: the session gets a new id (the old one is deleted from the
    store) and ``pw_auth_at`` is set to now. ``auth_at`` keeps the login time,
    so the absolute lifetime still counts from login."""
    current_app.session_interface.regenerate(session)
    session["pw_auth_at"] = int(time.time())


def logout() -> None:
    session.clear()
