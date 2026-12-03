"""
Shared authentication logic used by both the SSR admin blueprint and the JSON API.
"""

from datetime import datetime, timezone
from flask import session, current_app
from sqlalchemy import select
from models import db, User
from services.login_protection import (
    clear_login_failures,
    is_login_blocked,
    record_login_failure,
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


def logout() -> None:
    session.clear()
