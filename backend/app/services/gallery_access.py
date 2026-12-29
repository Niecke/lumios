"""
Access to password-protected galleries.

After a customer entered the gallery password the browser holds a signed cookie
for that one gallery: its path is the gallery's public API prefix, and its value
names the gallery and a fingerprint of the password hash, so changing the
password ends every open access. It is a browser session cookie, and the server
also refuses it after ``GALLERY_ACCESS_MAX_AGE`` (browsers with session restore
keep session cookies for a long time).

A cookie rather than a header because "Download all" is a plain link.
"""

import hashlib
import hmac

from flask import Response, current_app, request
from itsdangerous import BadData, URLSafeTimedSerializer

from config import DEBUG
from models import Library

GALLERY_ACCESS_COOKIE = "gallery_access"
GALLERY_ACCESS_MAX_AGE = 7 * 24 * 3600
_SALT = "gallery-access"


def _serializer() -> URLSafeTimedSerializer:
    return URLSafeTimedSerializer(current_app.config["SECRET_KEY"], salt=_SALT)


def _fingerprint(library: Library) -> str:
    return hashlib.sha256(library.password_hash.encode()).hexdigest()[:16]


def has_gallery_access(library: Library) -> bool:
    """True for a gallery without password or with a valid cookie of this request."""
    if not library.has_password:
        return True
    value = request.cookies.get(GALLERY_ACCESS_COOKIE)
    if not value:
        return False
    try:
        data = _serializer().loads(value, max_age=GALLERY_ACCESS_MAX_AGE)
        uuid, fingerprint = data
        return uuid == library.uuid and hmac.compare_digest(
            fingerprint, _fingerprint(library)
        )
    except (BadData, TypeError, ValueError):
        return False


def grant_gallery_access(response: Response, library: Library) -> None:
    """Set the access cookie of this gallery (no max-age: ends with the browser)."""
    response.set_cookie(
        GALLERY_ACCESS_COOKIE,
        _serializer().dumps([library.uuid, _fingerprint(library)]),
        path=f"/api/v1/public/libraries/{library.uuid}",
        httponly=True,
        samesite="Lax",
        secure=not DEBUG,
    )
