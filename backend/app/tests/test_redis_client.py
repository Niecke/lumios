"""
Unit tests for the shared Redis client module.

Tests exercise both the "Redis available" and "Redis unavailable" (REDIS_URL=None)
code paths using mock objects — no real Redis server is needed.
"""

import os
import sys

os.environ.setdefault("POSTGRES_PASSWORD", "test_password")
os.environ.setdefault("SECRET_KEY", "test-secret-key-at-least-32-chars-long!")
os.environ.setdefault("JWT_SECRET", "test-secret-key-at-least-32-chars-long!")
os.environ.setdefault("DEBUG", "true")

sys.path.insert(0, os.path.join(os.path.dirname(__file__), "..", "app"))

from unittest.mock import patch, MagicMock
import json


# ---------------------------------------------------------------------------
# Tests with REDIS_URL = None (no Redis)
# ---------------------------------------------------------------------------


class TestNoRedis:
    """When REDIS_URL is not set, all helpers should return None / no-op."""

    def test_get_redis_returns_none(self):
        import services.redis_client as mod

        # Reset module state
        mod._client = None
        mod._pool = None
        with patch.object(mod, "REDIS_URL", None):
            assert mod.get_redis() is None

    def test_get_redis_session_returns_none(self):
        import services.redis_client as mod

        mod._client = None
        mod._pool = None
        with patch.object(mod, "REDIS_URL", None):
            assert mod.get_redis_session() is None

    def test_cache_get_returns_none(self):
        import services.redis_client as mod

        with patch.object(mod, "get_redis", return_value=None):
            assert mod.cache_get("any_key") is None

    def test_cache_set_noop(self):
        import services.redis_client as mod

        with patch.object(mod, "get_redis", return_value=None):
            # Should not raise
            mod.cache_set("key", {"data": 1}, ttl=60)

    def test_cache_delete_noop(self):
        import services.redis_client as mod

        with patch.object(mod, "get_redis", return_value=None):
            mod.cache_delete("key")

    def test_cache_version_returns_zero(self):
        import services.redis_client as mod

        with patch.object(mod, "get_redis", return_value=None):
            assert mod.cache_version("ver") == 0

    def test_cache_bump_version_noop(self):
        import services.redis_client as mod

        with patch.object(mod, "get_redis", return_value=None):
            mod.cache_bump_version("ver")

    def test_cache_delete_indexed_noop(self):
        import services.redis_client as mod

        with patch.object(mod, "get_redis", return_value=None):
            mod.cache_delete_indexed("idx")

    def test_public_library_cache_key_uses_version_zero(self):
        import services.redis_client as mod

        with patch.object(mod, "get_redis", return_value=None):
            assert mod.public_library_cache_key("abc", 2, 50) == "public:library:abc:v0:p2:s50"
            mod.invalidate_public_library_cache("abc")


# ---------------------------------------------------------------------------
# Tests with a mock Redis client
# ---------------------------------------------------------------------------


class TestWithRedis:
    """When REDIS_URL is set, helpers should delegate to the Redis client."""

    def _make_mock_redis(self):
        mock = MagicMock()
        return mock

    def test_cache_get_hit(self):
        import services.redis_client as mod

        mock_r = self._make_mock_redis()
        mock_r.get.return_value = json.dumps({"count": 42})

        with patch.object(mod, "get_redis", return_value=mock_r):
            result = mod.cache_get("test:key")
            assert result == {"count": 42}
            mock_r.get.assert_called_once_with("test:key")

    def test_cache_get_miss(self):
        import services.redis_client as mod

        mock_r = self._make_mock_redis()
        mock_r.get.return_value = None

        with patch.object(mod, "get_redis", return_value=mock_r):
            assert mod.cache_get("missing") is None

    def test_cache_get_handles_exception(self):
        import services.redis_client as mod

        mock_r = self._make_mock_redis()
        mock_r.get.side_effect = ConnectionError("Redis down")

        with patch.object(mod, "get_redis", return_value=mock_r):
            assert mod.cache_get("key") is None

    def test_cache_set_stores_json(self):
        import services.redis_client as mod

        mock_r = self._make_mock_redis()

        with patch.object(mod, "get_redis", return_value=mock_r):
            mod.cache_set("key", {"data": True}, ttl=120)
            mock_r.setex.assert_called_once_with(
                "key", 120, json.dumps({"data": True})
            )

    def test_cache_set_handles_exception(self):
        import services.redis_client as mod

        mock_r = self._make_mock_redis()
        mock_r.setex.side_effect = ConnectionError("Redis down")

        with patch.object(mod, "get_redis", return_value=mock_r):
            # Should not raise
            mod.cache_set("key", "value", ttl=60)

    def test_cache_delete_calls_redis(self):
        import services.redis_client as mod

        mock_r = self._make_mock_redis()

        with patch.object(mod, "get_redis", return_value=mock_r):
            mod.cache_delete("mykey")
            mock_r.delete.assert_called_once_with("mykey")

    def test_cache_version_miss_returns_zero(self):
        import services.redis_client as mod

        mock_r = self._make_mock_redis()
        mock_r.get.return_value = None

        with patch.object(mod, "get_redis", return_value=mock_r):
            assert mod.cache_version("ver") == 0
            mock_r.get.assert_called_once_with("ver")

    def test_cache_version_hit_returns_int(self):
        import services.redis_client as mod

        mock_r = self._make_mock_redis()
        mock_r.get.return_value = b"3"

        with patch.object(mod, "get_redis", return_value=mock_r):
            assert mod.cache_version("ver") == 3

    def test_cache_version_read_error_returns_none(self):
        import services.redis_client as mod

        mock_r = self._make_mock_redis()
        mock_r.get.side_effect = ConnectionError("Redis down")

        with patch.object(mod, "get_redis", return_value=mock_r):
            assert mod.cache_version("ver") is None

    def test_public_library_cache_key_none_on_version_read_error(self):
        import services.redis_client as mod

        mock_r = self._make_mock_redis()
        mock_r.get.side_effect = ConnectionError("Redis down")

        with patch.object(mod, "get_redis", return_value=mock_r):
            assert mod.public_library_cache_key("abc", 1, 100) is None

    def test_cache_bump_version_runs_atomic_script(self):
        import services.redis_client as mod

        mock_r = self._make_mock_redis()

        with patch.object(mod, "get_redis", return_value=mock_r), patch.object(
            mod, "time"
        ) as fake_time:
            fake_time.time.return_value = 1700000000.123
            mod.cache_bump_version("ver", ttl=600)
            mock_r.eval.assert_called_once_with(
                mod._BUMP_VERSION_LUA, 1, "ver", 600, 1700000000123
            )
            mock_r.scan.assert_not_called()
        # a new counter is seeded with the time, never restarted at 1
        assert "INCR" in mod._BUMP_VERSION_LUA
        assert "SET" in mod._BUMP_VERSION_LUA
        assert "EXPIRE" in mod._BUMP_VERSION_LUA

    def test_cache_bump_version_handles_exception(self):
        import services.redis_client as mod

        mock_r = self._make_mock_redis()
        mock_r.eval.side_effect = ConnectionError("Redis down")

        with patch.object(mod, "get_redis", return_value=mock_r):
            # Should not raise
            mod.cache_bump_version("ver")

    def test_cache_delete_indexed_runs_atomic_script(self):
        import services.redis_client as mod

        mock_r = self._make_mock_redis()

        with patch.object(mod, "get_redis", return_value=mock_r):
            mod.cache_delete_indexed("wp:7:index")
            mock_r.eval.assert_called_once_with(
                mod._DELETE_INDEXED_LUA, 1, "wp:7:index"
            )
            # members are read and deleted inside the script, not client-side
            mock_r.zrange.assert_not_called()
            mock_r.delete.assert_not_called()
            mock_r.scan.assert_not_called()
        assert "ZRANGE" in mod._DELETE_INDEXED_LUA
        assert "DEL" in mod._DELETE_INDEXED_LUA

    def test_cache_delete_indexed_handles_exception(self):
        import services.redis_client as mod

        mock_r = self._make_mock_redis()
        mock_r.eval.side_effect = ConnectionError("Redis down")

        with patch.object(mod, "get_redis", return_value=mock_r):
            # Should not raise
            mod.cache_delete_indexed("wp:7:index")

    def test_public_library_cache_key_contains_version(self):
        import services.redis_client as mod

        mock_r = self._make_mock_redis()
        mock_r.get.return_value = b"4"

        with patch.object(mod, "get_redis", return_value=mock_r):
            key = mod.public_library_cache_key("abc", 1, 100)
            mock_r.get.assert_called_once_with("public:library:abc:ver")
        assert key == "public:library:abc:v4:p1:s100"

    def test_invalidate_public_library_cache_bumps_version(self):
        import services.redis_client as mod

        mock_r = self._make_mock_redis()

        with patch.object(mod, "get_redis", return_value=mock_r):
            mod.invalidate_public_library_cache("abc")
            args = mock_r.eval.call_args.args
            assert args[:4] == (
                mod._BUMP_VERSION_LUA,
                1,
                "public:library:abc:ver",
                mod.PUBLIC_LIBRARY_CACHE_VERSION_TTL,
            )
        assert mod.PUBLIC_LIBRARY_CACHE_VERSION_TTL > 300

    def test_cache_set_string_value(self):
        """cache_set should handle plain string values (e.g. presigned URLs)."""
        import services.redis_client as mod

        mock_r = self._make_mock_redis()

        with patch.object(mod, "get_redis", return_value=mock_r):
            mod.cache_set("presigned:abc", "https://example.com/signed", ttl=1800)
            mock_r.setex.assert_called_once_with(
                "presigned:abc", 1800, json.dumps("https://example.com/signed")
            )

    def test_cache_get_string_value(self):
        """cache_get should return plain string values."""
        import services.redis_client as mod

        mock_r = self._make_mock_redis()
        mock_r.get.return_value = json.dumps("https://example.com/signed")

        with patch.object(mod, "get_redis", return_value=mock_r):
            result = mod.cache_get("presigned:abc")
            assert result == "https://example.com/signed"


# ---------------------------------------------------------------------------
# Binary helpers and the single shared pool
# ---------------------------------------------------------------------------


class TestSharedPool:
    def test_all_getters_share_one_client(self):
        import services.redis_client as mod

        mod._client = None
        mod._pool = None
        with patch.object(mod, "REDIS_URL", "redis://localhost:6379/0"):
            client = mod.get_redis()
            assert mod.get_redis_bytes() is client
            assert mod.get_redis_session() is client
            assert client.connection_pool.connection_kwargs.get("decode_responses") in (None, False)
        mod._client = None
        mod._pool = None


class TestBinaryCache:
    def test_cache_get_bytes_returns_none_when_no_redis(self):
        import services.redis_client as mod

        with patch.object(mod, "get_redis_bytes", return_value=None):
            assert mod.cache_get_bytes("k") is None

    def test_cache_set_bytes_noop_when_no_redis(self):
        import services.redis_client as mod

        with patch.object(mod, "get_redis_bytes", return_value=None):
            mod.cache_set_bytes("k", b"\xff\xd8")
            mod.cache_set_bytes_capped("k", b"x", "idx", 5)

    def test_cache_get_bytes_hit(self):
        import services.redis_client as mod

        mock_r = MagicMock()
        mock_r.get.return_value = b"\xff\xd8\xff"
        with patch.object(mod, "get_redis_bytes", return_value=mock_r):
            assert mod.cache_get_bytes("k") == b"\xff\xd8\xff"

    def test_cache_get_bytes_miss(self):
        import services.redis_client as mod

        mock_r = MagicMock()
        mock_r.get.return_value = None
        with patch.object(mod, "get_redis_bytes", return_value=mock_r):
            assert mod.cache_get_bytes("k") is None

    def test_cache_get_bytes_handles_exception(self):
        import services.redis_client as mod

        mock_r = MagicMock()
        mock_r.get.side_effect = ConnectionError("down")
        with patch.object(mod, "get_redis_bytes", return_value=mock_r):
            assert mod.cache_get_bytes("k") is None

    def test_cache_set_bytes_stores_raw_bytes(self):
        import services.redis_client as mod

        mock_r = MagicMock()
        with patch.object(mod, "get_redis_bytes", return_value=mock_r):
            mod.cache_set_bytes("k", b"\xff\xd8", ttl=60)
            mock_r.setex.assert_called_once_with("k", 60, b"\xff\xd8")

    def test_cache_set_bytes_handles_exception(self):
        import services.redis_client as mod

        mock_r = MagicMock()
        mock_r.setex.side_effect = ConnectionError("down")
        with patch.object(mod, "get_redis_bytes", return_value=mock_r):
            mod.cache_set_bytes("k", b"x")

    def test_capped_evicts_oldest_over_limit(self):
        import services.redis_client as mod

        mock_r = MagicMock()
        pipe = mock_r.pipeline.return_value
        pipe.execute.return_value = [True, 1, 0, True, [b"old1", b"old2"]]
        with patch.object(mod, "get_redis_bytes", return_value=mock_r):
            mod.cache_set_bytes_capped("k", b"x", "idx", max_entries=3, ttl=60)
        pipe.setex.assert_called_once_with("k", 60, b"x")
        pipe.zrange.assert_called_once_with("idx", 0, -4)
        # expired-by-TTL entries are dropped before the cap is applied
        (idx, lo, hi), _ = pipe.zremrangebyscore.call_args
        assert (idx, lo) == ("idx", 0) and hi > 0
        pipe.delete.assert_called_once_with(b"old1", b"old2")
        pipe.zrem.assert_called_once_with("idx", b"old1", b"old2")

    def test_capped_keeps_everything_under_limit(self):
        import services.redis_client as mod

        mock_r = MagicMock()
        pipe = mock_r.pipeline.return_value
        pipe.execute.return_value = [True, 1, 0, True, []]
        with patch.object(mod, "get_redis_bytes", return_value=mock_r):
            mod.cache_set_bytes_capped("k", b"x", "idx", max_entries=3)
        pipe.delete.assert_not_called()
        pipe.zrem.assert_not_called()

    def test_capped_handles_exception(self):
        import services.redis_client as mod

        mock_r = MagicMock()
        mock_r.pipeline.side_effect = ConnectionError("down")
        with patch.object(mod, "get_redis_bytes", return_value=mock_r):
            mod.cache_set_bytes_capped("k", b"x", "idx", 3)


class TestBatchCache:
    """cache_get_many / cache_set_many: one MGET, one pipeline."""

    def test_get_many_empty_input_skips_redis(self):
        import services.redis_client as mod

        mock_r = MagicMock()
        with patch.object(mod, "get_redis", return_value=mock_r):
            assert mod.cache_get_many([]) == []
        mock_r.mget.assert_not_called()

    def test_get_many_no_redis_returns_misses(self):
        import services.redis_client as mod

        with patch.object(mod, "get_redis", return_value=None):
            assert mod.cache_get_many(["a", "b"]) == [None, None]

    def test_get_many_all_hits(self):
        import services.redis_client as mod

        mock_r = MagicMock()
        mock_r.mget.return_value = [json.dumps("u1").encode(), json.dumps("u2").encode()]
        with patch.object(mod, "get_redis", return_value=mock_r):
            assert mod.cache_get_many(["a", "b"]) == ["u1", "u2"]
        mock_r.mget.assert_called_once_with(["a", "b"])
        mock_r.get.assert_not_called()

    def test_get_many_all_misses(self):
        import services.redis_client as mod

        mock_r = MagicMock()
        mock_r.mget.return_value = [None, None]
        with patch.object(mod, "get_redis", return_value=mock_r):
            assert mod.cache_get_many(["a", "b"]) == [None, None]

    def test_get_many_mixed(self):
        import services.redis_client as mod

        mock_r = MagicMock()
        mock_r.mget.return_value = [None, json.dumps({"x": 1}).encode(), None]
        with patch.object(mod, "get_redis", return_value=mock_r):
            assert mod.cache_get_many(["a", "b", "c"]) == [None, {"x": 1}, None]

    def test_get_many_handles_exception(self):
        import services.redis_client as mod

        mock_r = MagicMock()
        mock_r.mget.side_effect = ConnectionError("Redis down")
        with patch.object(mod, "get_redis", return_value=mock_r):
            assert mod.cache_get_many(["a", "b"]) == [None, None]

    def test_set_many_uses_one_pipeline(self):
        import services.redis_client as mod

        mock_r = MagicMock()
        pipe = mock_r.pipeline.return_value
        with patch.object(mod, "get_redis", return_value=mock_r):
            mod.cache_set_many({"a": "u1", "b": {"x": 1}}, ttl=90)
        mock_r.pipeline.assert_called_once_with(transaction=False)
        assert pipe.setex.call_args_list == [
            (("a", 90, json.dumps("u1")),),
            (("b", 90, json.dumps({"x": 1})),),
        ]
        pipe.execute.assert_called_once_with()
        mock_r.setex.assert_not_called()

    def test_set_many_empty_is_noop(self):
        import services.redis_client as mod

        mock_r = MagicMock()
        with patch.object(mod, "get_redis", return_value=mock_r):
            mod.cache_set_many({}, ttl=90)
        mock_r.pipeline.assert_not_called()

    def test_set_many_no_redis_is_noop(self):
        import services.redis_client as mod

        with patch.object(mod, "get_redis", return_value=None):
            mod.cache_set_many({"a": "u1"}, ttl=90)

    def test_set_many_handles_exception(self):
        import services.redis_client as mod

        mock_r = MagicMock()
        mock_r.pipeline.return_value.execute.side_effect = ConnectionError("down")
        with patch.object(mod, "get_redis", return_value=mock_r):
            # Should not raise
            mod.cache_set_many({"a": "u1"}, ttl=90)
