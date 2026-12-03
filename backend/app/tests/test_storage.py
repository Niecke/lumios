import os
import subprocess
import sys
from unittest.mock import MagicMock

import pytest
from botocore.exceptions import BotoCoreError, ClientError, EndpointConnectionError

from services import storage


def _not_found():
    return ClientError({"Error": {"Code": "404", "Message": "Not Found"}}, "HeadBucket")


@pytest.fixture
def fake_client(app, monkeypatch):
    client = MagicMock()
    monkeypatch.setattr(storage, "_client", client)
    monkeypatch.setattr(storage, "_check_client", client)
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


def test_check_bucket_heads_configured_bucket_and_never_creates(fake_client, monkeypatch):
    monkeypatch.setattr(storage, "DEBUG", False)

    storage.check_bucket()

    fake_client.head_bucket.assert_called_once_with(Bucket=storage.S3_BUCKET)
    fake_client.create_bucket.assert_not_called()
    fake_client.put_bucket_cors.assert_not_called()


@pytest.mark.parametrize("debug", [True, False])
def test_check_bucket_raises_on_missing_bucket_without_creating(fake_client, monkeypatch, debug):
    monkeypatch.setattr(storage, "DEBUG", debug)
    fake_client.head_bucket.side_effect = _not_found()

    with pytest.raises(ClientError):
        storage.check_bucket()

    fake_client.create_bucket.assert_not_called()
    fake_client.put_bucket_cors.assert_not_called()


def test_check_bucket_raises_when_endpoint_unreachable(fake_client, monkeypatch):
    monkeypatch.setattr(storage, "DEBUG", False)
    fake_client.head_bucket.side_effect = EndpointConnectionError(endpoint_url="http://s3:7070")

    with pytest.raises(BotoCoreError):
        storage.check_bucket()


def test_check_client_has_short_timeouts_and_no_retries():
    config = storage._check_client.meta.config

    assert config.connect_timeout == storage.CHECK_TIMEOUT_SECONDS == 10
    assert config.read_timeout == 10
    assert config.retries["total_max_attempts"] == 1
    # The regular client keeps botocore's defaults.
    assert storage._client.meta.config.connect_timeout == 60


def test_check_bucket_sets_dev_cors_only_in_debug(fake_client, monkeypatch):
    monkeypatch.setattr(storage, "DEBUG", True)

    storage.check_bucket()

    fake_client.put_bucket_cors.assert_called_once()
    assert fake_client.put_bucket_cors.call_args.kwargs["Bucket"] == storage.S3_BUCKET


def test_storage_code_never_creates_buckets():
    app_dir = os.path.dirname(os.path.dirname(os.path.abspath(__file__)))
    repo_dir = os.path.dirname(os.path.dirname(app_dir))
    offenders = []
    for root in (app_dir, os.path.join(repo_dir, "pentest")):
        for dirpath, dirnames, filenames in os.walk(root):
            dirnames[:] = [d for d in dirnames if d not in ("tests", "__pycache__", ".venv")]
            for name in filenames:
                if not name.endswith(".py") or name.startswith("test_"):
                    continue
                path = os.path.join(dirpath, name)
                with open(path, encoding="utf-8") as fh:
                    if "create_bucket" in fh.read():
                        offenders.append(path)
    assert offenders == []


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


def test_presigned_put_url_signs_content_length(app, monkeypatch):
    # A real client: the point is that botocore puts content-length into the
    # signed headers, so storage refuses a body of another size.
    import boto3
    from botocore.config import Config

    public = boto3.client(
        "s3",
        endpoint_url="http://s3.invalid:7070",
        aws_access_key_id="key",
        aws_secret_access_key="secret",
        region_name="auto",
        config=Config(signature_version="s3v4"),
    )
    monkeypatch.setattr(storage, "_public_client", public)

    url = storage.create_presigned_put_url("photos/1/2/originals/v.mp4", "video/mp4", 4321)

    signed = url.split("X-Amz-SignedHeaders=", 1)[1].split("&", 1)[0]
    assert signed.split("%3B") == ["content-length", "content-type", "host"]


def test_get_object_size_returns_content_length(fake_client):
    fake_client.head_object.return_value = {"ContentLength": 12345}

    assert storage.get_object_size("photos/1/2/originals/v.mp4") == 12345
    fake_client.head_object.assert_called_once_with(
        Bucket=storage.S3_BUCKET, Key="photos/1/2/originals/v.mp4"
    )


def test_get_object_size_returns_none_for_missing_object(fake_client):
    fake_client.head_object.side_effect = _not_found()

    assert storage.get_object_size("photos/1/2/originals/v.mp4") is None


def _paginate(fake_client, pages):
    paginator = MagicMock()
    paginator.paginate.return_value = pages
    fake_client.get_paginator.return_value = paginator
    return paginator


def test_delete_prefix_deletes_every_page(fake_client):
    paginator = _paginate(
        fake_client,
        [
            {"Contents": [{"Key": "gdpr-exports/12/a.zip"}, {"Key": "gdpr-exports/12/b.zip"}]},
            {"Contents": [{"Key": "gdpr-exports/12/c.zip"}]},
        ],
    )
    fake_client.delete_objects.return_value = {}

    assert storage.delete_prefix("gdpr-exports/12/") == 3

    fake_client.get_paginator.assert_called_once_with("list_objects_v2")
    paginator.paginate.assert_called_once_with(
        Bucket=storage.S3_BUCKET, Prefix="gdpr-exports/12/"
    )
    calls = fake_client.delete_objects.call_args_list
    assert len(calls) == 2
    assert calls[0].kwargs == {
        "Bucket": storage.S3_BUCKET,
        "Delete": {
            "Objects": [{"Key": "gdpr-exports/12/a.zip"}, {"Key": "gdpr-exports/12/b.zip"}],
            "Quiet": True,
        },
    }
    assert calls[1].kwargs["Delete"]["Objects"] == [{"Key": "gdpr-exports/12/c.zip"}]


def test_delete_prefix_empty_listing(fake_client):
    _paginate(fake_client, [{"KeyCount": 0}])

    assert storage.delete_prefix("gdpr-exports/12/") == 0
    fake_client.delete_objects.assert_not_called()


def test_delete_prefix_counts_only_deleted_keys(fake_client):
    _paginate(
        fake_client,
        [{"Contents": [{"Key": "gdpr-exports/12/a.zip"}, {"Key": "gdpr-exports/12/b.zip"}]}],
    )
    fake_client.delete_objects.return_value = {
        "Errors": [{"Key": "gdpr-exports/12/b.zip", "Code": "AccessDenied"}]
    }

    assert storage.delete_prefix("gdpr-exports/12/") == 1


def test_delete_prefix_logs_every_failed_key(fake_client, caplog):
    _paginate(
        fake_client,
        [{"Contents": [{"Key": "gdpr-exports/12/a.zip"}, {"Key": "gdpr-exports/12/b.zip"}]}],
    )
    fake_client.delete_objects.return_value = {
        "Errors": [
            {"Key": "gdpr-exports/12/a.zip", "Code": "AccessDenied"},
            {"Key": "gdpr-exports/12/b.zip", "Code": "InternalError"},
        ]
    }

    with caplog.at_level("WARNING"):
        assert storage.delete_prefix("gdpr-exports/12/") == 0

    assert "gdpr-exports/12/a.zip" in caplog.text
    assert "gdpr-exports/12/b.zip" in caplog.text


def test_delete_prefix_falls_back_to_single_deletes(fake_client):
    _paginate(
        fake_client,
        [{"Contents": [{"Key": "gdpr-exports/12/a.zip"}, {"Key": "gdpr-exports/12/b.zip"}]}],
    )
    fake_client.delete_objects.side_effect = ClientError(
        {"Error": {"Code": "NotImplemented"}}, "DeleteObjects"
    )
    fake_client.delete_object.side_effect = [
        None,
        ClientError({"Error": {"Code": "AccessDenied"}}, "DeleteObject"),
    ]

    assert storage.delete_prefix("gdpr-exports/12/") == 1

    assert [c.kwargs["Key"] for c in fake_client.delete_object.call_args_list] == [
        "gdpr-exports/12/a.zip",
        "gdpr-exports/12/b.zip",
    ]


@pytest.mark.parametrize("prefix", ["", "/", "gdpr-exports/12"])
def test_delete_prefix_rejects_unsafe_prefix(fake_client, prefix):
    with pytest.raises(ValueError):
        storage.delete_prefix(prefix)
    fake_client.get_paginator.assert_not_called()


# ---------------------------------------------------------------------------
# upload_stream
# ---------------------------------------------------------------------------


def _multipart_client(fake_client):
    fake_client.create_multipart_upload.return_value = {"UploadId": "up-1"}
    fake_client.upload_part.side_effect = lambda **kw: {"ETag": f"etag-{kw['PartNumber']}"}
    return fake_client


def test_upload_stream_small_input_uses_put_object(fake_client):
    storage.upload_stream([b"abc", b"def"], "k.zip", "application/zip", part_size=10)

    fake_client.put_object.assert_called_once()
    kwargs = fake_client.put_object.call_args.kwargs
    assert kwargs["Key"] == "k.zip"
    assert bytes(kwargs["Body"]) == b"abcdef"
    assert kwargs["ContentType"] == "application/zip"
    fake_client.create_multipart_upload.assert_not_called()
    fake_client.upload_part.assert_not_called()
    fake_client.complete_multipart_upload.assert_not_called()


def test_upload_stream_empty_input_puts_empty_object(fake_client):
    storage.upload_stream(iter(()), "k.zip", "application/zip", part_size=10)

    fake_client.put_object.assert_called_once()
    assert bytes(fake_client.put_object.call_args.kwargs["Body"]) == b""
    fake_client.create_multipart_upload.assert_not_called()


def test_upload_stream_multipart_splits_into_exact_parts(fake_client):
    client = _multipart_client(fake_client)
    chunks = [b"0123", b"456789abcdefghijklmnop", b"q", b"rstuvwxyzABCDE"]
    data = b"".join(chunks)

    storage.upload_stream(chunks, "big.zip", "application/zip", part_size=10)

    client.create_multipart_upload.assert_called_once()
    create = client.create_multipart_upload.call_args.kwargs
    assert create["Key"] == "big.zip"
    assert create["ContentType"] == "application/zip"

    calls = [c.kwargs for c in client.upload_part.call_args_list]
    bodies = [bytes(c["Body"]) for c in calls]
    assert len(data) == 41
    assert [c["PartNumber"] for c in calls] == [1, 2, 3, 4, 5]
    assert all(c["UploadId"] == "up-1" for c in calls)
    assert [len(b) for b in bodies] == [10, 10, 10, 10, 1]
    assert b"".join(bodies) == data

    complete = client.complete_multipart_upload.call_args.kwargs
    assert complete["UploadId"] == "up-1"
    assert complete["MultipartUpload"] == {
        "Parts": [{"ETag": f"etag-{n}", "PartNumber": n} for n in (1, 2, 3, 4, 5)]
    }
    client.put_object.assert_not_called()
    client.abort_multipart_upload.assert_not_called()


def test_upload_stream_exact_multiple_has_no_empty_last_part(fake_client):
    client = _multipart_client(fake_client)

    storage.upload_stream([b"x" * 20], "k", "application/zip", part_size=10)

    assert client.upload_part.call_count == 2
    client.complete_multipart_upload.assert_called_once()


def test_upload_stream_aborts_when_upload_part_fails(fake_client):
    client = _multipart_client(fake_client)
    client.upload_part.side_effect = RuntimeError("boom")

    with pytest.raises(RuntimeError, match="boom"):
        storage.upload_stream([b"x" * 25], "k", "application/zip", part_size=10)

    client.abort_multipart_upload.assert_called_once()
    assert client.abort_multipart_upload.call_args.kwargs["UploadId"] == "up-1"
    client.complete_multipart_upload.assert_not_called()


def test_upload_stream_aborts_when_chunk_iterator_fails(fake_client):
    client = _multipart_client(fake_client)

    def chunks():
        yield b"x" * 15
        raise OSError("source broke")

    with pytest.raises(OSError, match="source broke"):
        storage.upload_stream(chunks(), "k", "application/zip", part_size=10)

    client.abort_multipart_upload.assert_called_once()
    client.complete_multipart_upload.assert_not_called()
    client.put_object.assert_not_called()


def test_upload_stream_iterator_failure_before_multipart_uploads_nothing(fake_client):
    def chunks():
        yield b"abc"
        raise OSError("source broke")

    with pytest.raises(OSError):
        storage.upload_stream(chunks(), "k", "application/zip", part_size=10)

    fake_client.put_object.assert_not_called()
    fake_client.create_multipart_upload.assert_not_called()
    fake_client.abort_multipart_upload.assert_not_called()


def test_upload_stream_abort_failure_still_raises_original(fake_client):
    client = _multipart_client(fake_client)
    client.complete_multipart_upload.side_effect = RuntimeError("complete failed")
    client.abort_multipart_upload.side_effect = RuntimeError("abort failed")

    with pytest.raises(RuntimeError, match="complete failed"):
        storage.upload_stream([b"x" * 15], "k", "application/zip", part_size=10)


def test_upload_stream_fails_fast_at_the_part_limit(fake_client, monkeypatch):
    client = _multipart_client(fake_client)
    monkeypatch.setattr(storage, "UPLOAD_STREAM_MAX_PARTS", 3)
    pulled = []

    def chunks():
        for i in range(10):
            pulled.append(i)
            yield b"x" * 10

    with pytest.raises(ValueError, match="more than 3 parts"):
        storage.upload_stream(chunks(), "k", "application/zip", part_size=10)

    assert client.upload_part.call_count == 3
    # Stops at the limit, not after reading the whole stream
    assert len(pulled) == 4
    client.abort_multipart_upload.assert_called_once()
    client.complete_multipart_upload.assert_not_called()


# ---------------------------------------------------------------------------
# abort_multipart_uploads
# ---------------------------------------------------------------------------


def test_abort_multipart_uploads_aborts_every_key_with_the_prefix(fake_client):
    paginator = fake_client.get_paginator.return_value
    paginator.paginate.return_value = [
        {"Uploads": [{"Key": "exp/1-part01.zip", "UploadId": "a"}]},
        {
            "Uploads": [
                {"Key": "exp/other.zip", "UploadId": "b"},
                {"Key": "exp/1-part02.zip", "UploadId": "c"},
            ]
        },
        {},
    ]

    assert storage.abort_multipart_uploads("exp/1-part") == 2

    fake_client.get_paginator.assert_called_once_with("list_multipart_uploads")
    assert paginator.paginate.call_args.kwargs["Prefix"] == "exp/1-part"
    aborted = [
        (c.kwargs["Key"], c.kwargs["UploadId"])
        for c in fake_client.abort_multipart_upload.call_args_list
    ]
    assert aborted == [("exp/1-part01.zip", "a"), ("exp/1-part02.zip", "c")]


def test_abort_multipart_uploads_none_open(fake_client):
    fake_client.get_paginator.return_value.paginate.return_value = [{}]

    assert storage.abort_multipart_uploads("exp/1.zip") == 0
    fake_client.abort_multipart_upload.assert_not_called()


def test_list_keys_returns_all_pages(fake_client):
    paginator = fake_client.get_paginator.return_value
    paginator.paginate.return_value = [
        {"Contents": [{"Key": "exp/1-part01.zip"}]},
        {"Contents": [{"Key": "exp/1-part02.zip"}, {"Key": "exp/2.zip"}]},
        {},
    ]

    assert storage.list_keys("exp/1-part") == ["exp/1-part01.zip", "exp/1-part02.zip"]
    fake_client.get_paginator.assert_called_with("list_objects_v2")
    assert paginator.paginate.call_args.kwargs["Prefix"] == "exp/1-part"


# ---------------------------------------------------------------------------
# sanitize_filename
# ---------------------------------------------------------------------------


@pytest.mark.parametrize(
    "name",
    ["../../a.jpg", "..\\a.jpg", "a\x00.jpg", "C:\\x\\a.jpg", "sub/dir/a.jpg", "  a.jpg  ", "a\n.jpg"],
)
def test_sanitize_filename_reduces_to_plain_name(name):
    assert storage.sanitize_filename(name) == "a.jpg"


@pytest.mark.parametrize("name", ["", None, "..", "../", "...", "\x00", "a/..", " . "])
def test_sanitize_filename_falls_back_when_empty(name):
    assert storage.sanitize_filename(name, fallback="upload.jpg") == "upload.jpg"
    assert storage.sanitize_filename(name) == "file"


def test_sanitize_filename_falls_back_when_truncated_to_dots():
    assert storage.sanitize_filename("." * 300 + "a", fallback="upload.jpg") == "upload.jpg"


def test_sanitize_filename_truncation_leaves_no_trailing_space():
    result = storage.sanitize_filename("a" * 250 + " " * 10 + ".jpg")
    assert result == "a" * 250 + ".jpg"


def test_sanitize_filename_truncates_keeping_extension():
    result = storage.sanitize_filename("a" * 300 + ".jpg")
    assert len(result) == 255
    assert result.endswith(".jpg")


def test_sanitize_filename_hard_cuts_overlong_extension():
    result = storage.sanitize_filename("a." + "b" * 300)
    assert len(result) == 255


def test_sanitize_filename_keeps_unicode():
    assert storage.sanitize_filename("Hochzeit Müller 😀.jpg") == "Hochzeit Müller 😀.jpg"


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
