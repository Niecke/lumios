"""
Shared Redis client with connection pooling.

All Redis consumers in the app should import from here instead of
creating their own ``redis.from_url()`` clients.  When ``REDIS_URL``
is not configured the helpers return ``None`` / silently no-op so the
rest of the application keeps working without Redis.
"""

import json
import logging
import time

import redis as _redis_lib

from config import REDIS_URL

logger = logging.getLogger(__name__)

# -- connection pool (lazy, created on first call) --------------------------

# One pool for the whole backend.  It does NOT use ``decode_responses``:
# flask-session and the binary preview cache store raw bytes, so every
# consumer gets ``bytes`` back and decodes where it needs text.
_pool: _redis_lib.ConnectionPool | None = None
_client: _redis_lib.Redis | None = None


def get_redis() -> _redis_lib.Redis | None:
    """Return the shared Redis client (binary responses, pooled).

    Returns ``None`` when ``REDIS_URL`` is not set.
    """
    global _pool, _client
    if not REDIS_URL:
        return None
    if _client is None:
        _pool = _redis_lib.ConnectionPool.from_url(REDIS_URL)
        _client = _redis_lib.Redis(connection_pool=_pool)
    return _client


def get_redis_bytes() -> _redis_lib.Redis | None:
    """Return the shared Redis client for raw ``bytes`` values."""
    return get_redis()


def get_redis_session() -> _redis_lib.Redis | None:
    """Return the shared Redis client for flask-session (binary pickle data)."""
    return get_redis()


# -- lightweight cache helpers ----------------------------------------------


def cache_get(key: str):
    """Return the cached JSON value for *key*, or ``None`` on miss."""
    r = get_redis()
    if r is None:
        return None
    try:
        raw = r.get(key)
        return json.loads(raw) if raw else None
    except Exception:
        return None


def cache_set(key: str, value, ttl: int = 300) -> None:
    """Store a JSON-serialisable *value* under *key* with a TTL (seconds)."""
    r = get_redis()
    if r is None:
        return
    try:
        r.setex(key, ttl, json.dumps(value))
    except Exception:
        pass


def cache_delete(key: str) -> None:
    """Delete a single cache key."""
    r = get_redis()
    if r is None:
        return
    try:
        r.delete(key)
    except Exception:
        pass


def cache_version(key: str) -> int:
    """Return the integer version stored under *key*, or ``0`` on miss / no Redis / error."""
    r = get_redis()
    if r is None:
        return 0
    try:
        raw = r.get(key)
        return int(raw) if raw else 0
    except Exception:
        return 0


def cache_bump_version(key: str, ttl: int = 86400) -> None:
    """Increment the version under *key* and (re)set its TTL (seconds).

    Readers put the version into their cache keys, so a bump makes every
    entry written under the old version unreachable; those expire by TTL.
    """
    r = get_redis()
    if r is None:
        return
    try:
        pipe = r.pipeline()
        pipe.incr(key)
        pipe.expire(key, ttl)
        pipe.execute()
    except Exception:
        pass


def cache_delete_indexed(index_key: str) -> None:
    """Delete every key tracked in the sorted set *index_key*, and the index.

    Pairs with :func:`cache_set_bytes_capped`, which maintains the index.
    """
    r = get_redis()
    if r is None:
        return
    try:
        members = r.zrange(index_key, 0, -1)
        if members:
            r.delete(*members, index_key)
    except Exception:
        pass


# -- public library page cache ----------------------------------------------

# Page TTL of the public library cache is 300 s; the version key lives much
# longer, so an idle library's counter restarts at 0 only after all its old
# pages have long expired.
PUBLIC_LIBRARY_CACHE_VERSION_TTL = 86400


def _public_library_version_key(library_uuid) -> str:
    return f"public:library:{library_uuid}:ver"


def public_library_cache_key(library_uuid, page: int, page_size: int) -> str:
    """Cache key of one page of the public library response (versioned)."""
    version = cache_version(_public_library_version_key(library_uuid))
    return f"public:library:{library_uuid}:v{version}:p{page}:s{page_size}"


def invalidate_public_library_cache(library_uuid) -> None:
    """Make all cached pages of a public library stale (one ``INCR``)."""
    cache_bump_version(
        _public_library_version_key(library_uuid), ttl=PUBLIC_LIBRARY_CACHE_VERSION_TTL
    )


# -- binary cache helpers ---------------------------------------------------


def cache_get_bytes(key: str) -> bytes | None:
    """Return the raw bytes stored under *key*, or ``None`` on miss / no Redis."""
    r = get_redis_bytes()
    if r is None:
        return None
    try:
        return r.get(key)
    except Exception:
        return None


def cache_set_bytes(key: str, value: bytes, ttl: int = 3600) -> None:
    """Store raw *value* under *key* with a TTL (seconds)."""
    r = get_redis_bytes()
    if r is None:
        return
    try:
        r.setex(key, ttl, value)
    except Exception:
        pass


def cache_set_bytes_capped(
    key: str, value: bytes, index_key: str, max_entries: int, ttl: int = 3600
) -> None:
    """Store *value* and keep at most *max_entries* keys tracked in *index_key*.

    *index_key* is a sorted set (score = insertion time) of the keys of one
    group, e.g. all cached previews of a library.  When the group grows past
    *max_entries* the oldest keys are deleted, so the group cannot fill Redis.
    """
    r = get_redis_bytes()
    if r is None:
        return
    try:
        pipe = r.pipeline()
        now = time.time()
        pipe.setex(key, ttl, value)
        pipe.zadd(index_key, {key: now})
        # entries whose key already expired by TTL must not count toward the cap
        pipe.zremrangebyscore(index_key, 0, now - ttl)
        pipe.expire(index_key, ttl)
        # everything except the newest max_entries keys
        pipe.zrange(index_key, 0, -(max_entries + 1))
        old = pipe.execute()[-1]
        if old:
            trim = r.pipeline()
            trim.delete(*old)
            trim.zrem(index_key, *old)
            trim.execute()
    except Exception:
        pass
