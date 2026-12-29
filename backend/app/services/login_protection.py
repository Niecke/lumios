"""
Failed password login protection.

Failed attempts are counted per client IP in Redis (``failed_logins:ip:<ip>``).
Other password checks count separately under their own ``scope``
(``failed_logins:<scope>:<ip>``, e.g. ``gallery:<uuid>``), so a lockout there
never affects logins.
Once ``FAILED_LOGIN_MAX_ATTEMPTS`` is reached the IP is blocked until the key
expires after ``FAILED_LOGIN_BLOCK_MINUTES``. Without Redis (or when Redis
errors) an in-process tracker is used instead.
"""

import ipaddress
import threading
import time

from flask import request

from config import (
    FAILED_LOGIN_BLOCK_MINUTES,
    FAILED_LOGIN_MAX_ATTEMPTS,
    TRUSTED_PROXY_COUNT,
)
from services.metrics import record_login_lockout
from services.redis_client import get_redis

_KEY_PREFIX = "failed_logins:"
_LOGIN_SCOPE = "ip"

# full key -> (failure count, expiry as time.monotonic())
_in_memory_failures: dict[str, tuple[int, float]] = {}
_lock = threading.Lock()


def get_client_ip() -> str:
    """Client IP as seen by the outermost trusted proxy.

    Each proxy appends the peer address to the right of ``X-Forwarded-For``, so
    the leading entries are client-controlled. Only the entry ``TRUSTED_PROXY_COUNT``
    positions from the right is trustworthy. An entry that is not an IP address
    (a client reaching the backend without the proxy can send anything) is
    ignored in favour of the peer address: it would otherwise be a free-form
    limiter key and could overflow ``audit_logs.ip_address``. An IPv6 address
    with a zone ID (``fe80::1%eth0``) is ignored too: the zone ID is free text
    of any length and would give a fresh key per request.
    """
    entries = [
        e.strip()
        for e in request.headers.get("X-Forwarded-For", "").split(",")
        if e.strip()
    ]
    if len(entries) >= TRUSTED_PROXY_COUNT:
        candidate = entries[-TRUSTED_PROXY_COUNT]
        try:
            addr = ipaddress.ip_address(candidate)
        except ValueError:
            addr = None
        if addr is not None and not getattr(addr, "scope_id", None):
            return str(addr)
    return request.remote_addr or ""


def _key(ip: str, scope: str) -> str:
    return f"{_KEY_PREFIX}{scope}:{ip}"


def _memory_state(key: str) -> tuple[int, int]:
    """Return (count, remaining seconds); drops expired entries."""
    entry = _in_memory_failures.get(key)
    if entry is None:
        return 0, 0
    count, expires = entry
    remaining = int(expires - time.monotonic() + 0.999)
    if remaining <= 0:
        del _in_memory_failures[key]
        return 0, 0
    return count, remaining


def is_login_blocked(
    ip: str | None = None, *, scope: str = _LOGIN_SCOPE
) -> tuple[bool, int]:
    """Return ``(blocked, remaining_seconds)`` for the given (or current) client IP."""
    key = _key(get_client_ip() if ip is None else ip, scope)
    r = get_redis()
    if r is not None:
        try:
            count = int(r.get(key) or 0)
            if count >= FAILED_LOGIN_MAX_ATTEMPTS:
                ttl = r.ttl(key)
                if ttl and ttl > 0:
                    return True, ttl
            return False, 0
        except Exception:
            pass
    with _lock:
        count, remaining = _memory_state(key)
    if count >= FAILED_LOGIN_MAX_ATTEMPTS:
        return True, remaining
    return False, 0


def record_login_failure(ip: str | None = None, *, scope: str = _LOGIN_SCOPE) -> int:
    """Count one failed attempt and return the new failure count.

    Only lockouts of the login scope are counted in the lockout metric."""
    key = _key(get_client_ip() if ip is None else ip, scope)
    window = FAILED_LOGIN_BLOCK_MINUTES * 60
    r = get_redis()
    if r is not None:
        try:
            count = int(r.incr(key))
            # nx: never leave a counter without TTL, but keep the window start
            r.expire(key, window, nx=True)
            if count == FAILED_LOGIN_MAX_ATTEMPTS:
                r.expire(key, window)
                if scope == _LOGIN_SCOPE:
                    record_login_lockout()
            return count
        except Exception:
            pass
    with _lock:
        now = time.monotonic()
        for stale in [k for k, (_, exp) in _in_memory_failures.items() if exp <= now]:
            del _in_memory_failures[stale]
        count, _ = _memory_state(key)
        count += 1
        previous = _in_memory_failures.get(key)
        if previous is None or count == FAILED_LOGIN_MAX_ATTEMPTS:
            expires = time.monotonic() + window
        else:
            expires = previous[1]
        _in_memory_failures[key] = (count, expires)
    if count == FAILED_LOGIN_MAX_ATTEMPTS and scope == _LOGIN_SCOPE:
        record_login_lockout()
    return count


def clear_login_failures(
    ip: str | None = None, *, scope: str = _LOGIN_SCOPE
) -> None:
    """Reset the failure counter after a successful login.

    Trade-off: an attacker owning a valid account can interleave a login to reset
    the counter; the per-second rate limiter still bounds the guess rate.
    """
    key = _key(get_client_ip() if ip is None else ip, scope)
    with _lock:
        _in_memory_failures.pop(key, None)
    r = get_redis()
    if r is not None:
        try:
            r.delete(key)
        except Exception:
            pass
