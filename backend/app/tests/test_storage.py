import os
import subprocess
import sys
from unittest.mock import MagicMock

import pytest
from botocore.exceptions import ClientError

from services import storage


def _not_found():
    return ClientError({"Error": {"Code": "404", "Message": "Not Found"}}, "HeadBucket")


@pytest.fixture
def fake_client(app, monkeypatch):
    client = MagicMock()
    monkeypatch.setattr(storage, "_client", client)
    monkeypatch.setattr(storage, "_bucket_verified", False)
    return client


def test_default_s3_endpoint(app, monkeypatch):
    env = {k: v for k, v in os.environ.items() if k != "S3_ENDPOINT_URL"}
    app_dir = os.path.dirname(os.path.dirname(os.path.abspath(__file__)))
    result = subprocess.run(
        [sys.executable, "-I", "-c", "import sys; sys.path.insert(0, sys.argv[1]); import config; print(config.S3_ENDPOINT_URL)", app_dir],
        env=env,
        capture_output=True,
        text=True,
        check=True,
    )
    assert result.stdout.strip() == "http://s3:7070"


def test_ensure_bucket_creates_missing_bucket_and_sets_cors(fake_client, monkeypatch):
    monkeypatch.setattr(storage, "DEBUG", True)
    fake_client.head_bucket.side_effect = _not_found()

    storage.ensure_bucket()

    fake_client.create_bucket.assert_called_once_with(Bucket=storage.S3_BUCKET)
    fake_client.put_bucket_cors.assert_called_once()


def test_ensure_bucket_skips_create_and_cors_when_not_debug(fake_client, monkeypatch):
    monkeypatch.setattr(storage, "DEBUG", False)

    storage.ensure_bucket()

    fake_client.create_bucket.assert_not_called()
    fake_client.put_bucket_cors.assert_not_called()


def test_ensure_bucket_is_cached_after_first_call(fake_client, monkeypatch):
    monkeypatch.setattr(storage, "DEBUG", False)

    storage.ensure_bucket()
    storage.ensure_bucket()

    fake_client.head_bucket.assert_called_once()


def test_set_bucket_cors_swallows_errors(fake_client):
    fake_client.put_bucket_cors.side_effect = RuntimeError("not supported")

    storage._set_bucket_cors_for_dev()  # must not raise


def test_format_content_disposition_ascii():
    assert storage.format_content_disposition("photo.jpg") == 'attachment; filename="photo.jpg"'


def test_format_content_disposition_with_quotes():
    value = storage.format_content_disposition('my "photo".jpg')
    assert value == 'attachment; filename="my photo.jpg"; filename*=UTF-8\'\'my%20%22photo%22.jpg'


def test_format_content_disposition_unicode():
    value = storage.format_content_disposition("schöne küche.jpg")
    assert value.startswith('attachment; filename="schone kuche.jpg"; ')
    assert "filename*=UTF-8''sch%C3%B6ne%20k%C3%BCche.jpg" in value

    value = storage.format_content_disposition("日本語.png")
    assert value.startswith('attachment; filename="download.png"; ')
    assert "filename*=UTF-8''%E6%97%A5%E6%9C%AC%E8%AA%9E.png" in value


def test_format_content_disposition_crlf_and_path_traversal():
    value = storage.format_content_disposition("photo\r\nInjected: true.jpg")
    assert "\r" not in value and "\n" not in value
    assert 'filename="photoInjected: true.jpg"' in value

    assert storage.format_content_disposition("../../etc/passwd") == 'attachment; filename="passwd"'
    assert storage.format_content_disposition("C:\\evil\\photo.jpg") == 'attachment; filename="photo.jpg"'
    assert storage.format_content_disposition("/abs/photo.jpg") == 'attachment; filename="photo.jpg"'
    assert "\x00" not in storage.format_content_disposition("a\x00b.jpg")


@pytest.mark.parametrize("name", ["", "   ", "..", "...", "a/", None])
def test_format_content_disposition_empty_fallback(name):
    assert storage.format_content_disposition(name) == 'attachment; filename="download"'


def test_format_content_disposition_keeps_extension_fallback():
    assert storage.format_content_disposition(".jpg").startswith('attachment; filename="download.jpg"')


def test_get_presigned_download_url_formats_disposition(app, monkeypatch):
    public = MagicMock()
    public.generate_presigned_url.return_value = "https://signed"
    monkeypatch.setattr(storage, "_public_client", public)
    monkeypatch.setattr("services.redis_client.cache_get", lambda k: None)
    monkeypatch.setattr("services.redis_client.cache_set", lambda *a, **kw: None)

    assert storage.get_presigned_download_url("k", 'a "b".jpg') == "https://signed"
    params = public.generate_presigned_url.call_args.kwargs["Params"]
    assert params["ResponseContentDisposition"] == storage.format_content_disposition('a "b".jpg')


# ---------------------------------------------------------------------------
# presign_many: one cache MGET, one pipelined write for a page of URLs
# ---------------------------------------------------------------------------


class _FakeCache:
    """In-memory stand-in for cache_get_many / cache_set_many that records calls."""

    def __init__(self, data=None):
        self.data = dict(data or {})
        self.get_calls = []
        self.set_calls = []

    def get_many(self, keys):
        self.get_calls.append(list(keys))
        return [self.data.get(k) for k in keys]

    def set_many(self, items, ttl=300):
        self.set_calls.append((dict(items), ttl))
        self.data.update(items)


@pytest.fixture
def presign_env(app, monkeypatch):
    public = MagicMock()
    public.generate_presigned_url.side_effect = (
        lambda op, Params, ExpiresIn: f"https://signed/{Params['Key']}"
        + (f"?dl={Params['ResponseContentDisposition']}" if "ResponseContentDisposition" in Params else "")
    )
    monkeypatch.setattr(storage, "_public_client", public)
    cache = _FakeCache()
    monkeypatch.setattr("services.redis_client.cache_get_many", cache.get_many)
    monkeypatch.setattr("services.redis_client.cache_set_many", cache.set_many)
    return public, cache


def test_presign_many_empty_request_does_nothing(presign_env):
    public, cache = presign_env
    assert storage.presign_many([]) == {}
    assert cache.get_calls == [] and cache.set_calls == []
    public.generate_presigned_url.assert_not_called()


def test_presign_many_all_misses_signs_each_and_writes_once(presign_env):
    public, cache = presign_env
    reqs = [("a.jpg", None), ("b.jpg", None), ("a.jpg", "Photo.jpg")]

    urls = storage.presign_many(reqs, expires_in=3600)

    assert urls[("a.jpg", None)] == "https://signed/a.jpg"
    assert urls[("b.jpg", None)] == "https://signed/b.jpg"
    assert urls[("a.jpg", "Photo.jpg")].startswith("https://signed/a.jpg?dl=")
    assert len(cache.get_calls) == 1
    assert public.generate_presigned_url.call_count == 3
    assert len(cache.set_calls) == 1
    items, ttl = cache.set_calls[0]
    assert ttl == 1800
    assert set(items) == {
        storage._presign_cache_key("a.jpg"),
        storage._presign_cache_key("b.jpg"),
        storage._presign_dl_cache_key("a.jpg", "Photo.jpg"),
    }


def test_presign_many_all_hits_neither_signs_nor_writes(presign_env):
    public, cache = presign_env
    cache.data = {
        storage._presign_cache_key("a.jpg"): "https://cached/a",
        storage._presign_dl_cache_key("a.jpg", "A.jpg"): "https://cached/dl-a",
    }

    urls = storage.presign_many([("a.jpg", None), ("a.jpg", "A.jpg")])

    assert urls == {("a.jpg", None): "https://cached/a", ("a.jpg", "A.jpg"): "https://cached/dl-a"}
    assert len(cache.get_calls) == 1
    assert cache.set_calls == []
    public.generate_presigned_url.assert_not_called()


def test_presign_many_mixed_signs_and_writes_only_misses(presign_env):
    public, cache = presign_env
    cache.data = {storage._presign_cache_key("a.jpg"): "https://cached/a"}

    urls = storage.presign_many([("a.jpg", None), ("b.jpg", None)])

    assert urls == {("a.jpg", None): "https://cached/a", ("b.jpg", None): "https://signed/b.jpg"}
    public.generate_presigned_url.assert_called_once()
    assert cache.set_calls == [({storage._presign_cache_key("b.jpg"): "https://signed/b.jpg"}, 1800)]


def test_presign_many_signs_duplicates_once(presign_env):
    public, cache = presign_env
    urls = storage.presign_many([("a.jpg", None), ("a.jpg", None)])
    assert urls == {("a.jpg", None): "https://signed/a.jpg"}
    public.generate_presigned_url.assert_called_once()
    assert cache.get_calls == [[storage._presign_cache_key("a.jpg")]]


def test_presign_many_ttl_follows_expiry(presign_env):
    _, cache = presign_env
    storage.presign_many([("a.jpg", None)], expires_in=600)
    assert cache.set_calls[0][1] == 300


def test_presign_many_download_params_match_single_path(presign_env):
    public, _ = presign_env
    storage.presign_many([("k", 'a "b".jpg')], expires_in=900)
    kwargs = public.generate_presigned_url.call_args.kwargs
    assert public.generate_presigned_url.call_args.args == ("get_object",)
    assert kwargs["ExpiresIn"] == 900
    assert kwargs["Params"] == {
        "Bucket": storage.S3_BUCKET,
        "Key": "k",
        "ResponseContentDisposition": storage.format_content_disposition('a "b".jpg'),
    }


def test_presign_many_shares_cache_entries_with_single_helpers(app, monkeypatch):
    """A URL cached by get_presigned_url / get_presigned_download_url is a hit
    for presign_many and vice versa (same keys, same JSON value, same TTL)."""
    public = MagicMock()
    public.generate_presigned_url.return_value = "https://signed"
    monkeypatch.setattr(storage, "_public_client", public)

    store = {}
    redis = MagicMock()
    redis.get.side_effect = lambda k: store.get(k)
    redis.setex.side_effect = lambda k, ttl, v: store.__setitem__(k, v)
    redis.mget.side_effect = lambda keys: [store.get(k) for k in keys]
    pipe = redis.pipeline.return_value
    pipe.setex.side_effect = lambda k, ttl, v: store.__setitem__(k, v)
    monkeypatch.setattr("services.redis_client.get_redis", lambda: redis)

    assert storage.get_presigned_url("a.jpg") == "https://signed"
    assert storage.get_presigned_download_url("a.jpg", "A.jpg") == "https://signed"
    assert set(store) == {"presigned:" + _sha16("a.jpg"), "presigned_dl:" + _sha16("a.jpg:A.jpg")}
    redis.setex.assert_any_call("presigned:" + _sha16("a.jpg"), 1800, '"https://signed"')
    public.generate_presigned_url.reset_mock()

    storage.presign_many([("a.jpg", None), ("a.jpg", "A.jpg"), ("b.jpg", None)])
    public.generate_presigned_url.assert_called_once()  # only b.jpg
    pipe.setex.assert_called_once_with("presigned:" + _sha16("b.jpg"), 1800, '"https://signed"')
    public.generate_presigned_url.reset_mock()

    assert storage.get_presigned_url("b.jpg") == "https://signed"
    public.generate_presigned_url.assert_not_called()


def test_presign_many_fails_open_when_redis_raises(app, monkeypatch):
    public = MagicMock()
    public.generate_presigned_url.return_value = "https://signed"
    monkeypatch.setattr(storage, "_public_client", public)
    redis = MagicMock()
    redis.mget.side_effect = ConnectionError("down")
    redis.pipeline.side_effect = ConnectionError("down")
    monkeypatch.setattr("services.redis_client.get_redis", lambda: redis)

    assert storage.presign_many([("a.jpg", None)]) == {("a.jpg", None): "https://signed"}


def test_presign_many_without_redis_still_signs(app, monkeypatch):
    public = MagicMock()
    public.generate_presigned_url.return_value = "https://signed"
    monkeypatch.setattr(storage, "_public_client", public)
    monkeypatch.setattr("services.redis_client.get_redis", lambda: None)

    assert storage.presign_many([("a.jpg", None), ("a.jpg", "A.jpg")]) == {
        ("a.jpg", None): "https://signed",
        ("a.jpg", "A.jpg"): "https://signed",
    }


def _sha16(raw: str) -> str:
    import hashlib

    return hashlib.sha256(raw.encode()).hexdigest()[:16]
