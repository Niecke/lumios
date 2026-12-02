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
# upload_stream
# ---------------------------------------------------------------------------


def _multipart_client(fake_client):
    """Body is a spooled file that is closed after the call: read it at call time."""
    fake_client.create_multipart_upload.return_value = {"UploadId": "up-1"}
    fake_client.part_bodies = []

    def upload_part(**kw):
        fake_client.part_bodies.append(kw["Body"].read())
        return {"ETag": f"etag-{kw['PartNumber']}"}

    fake_client.upload_part.side_effect = upload_part
    return fake_client


def _put_object_client(fake_client):
    fake_client.put_bodies = []
    fake_client.put_object.side_effect = lambda **kw: fake_client.put_bodies.append(
        kw["Body"].read()
    )
    return fake_client


def test_upload_stream_small_input_uses_put_object(fake_client):
    _put_object_client(fake_client)
    storage.upload_stream([b"abc", b"def"], "k.zip", "application/zip", part_size=10)

    fake_client.put_object.assert_called_once()
    kwargs = fake_client.put_object.call_args.kwargs
    assert kwargs["Key"] == "k.zip"
    assert fake_client.put_bodies == [b"abcdef"]
    assert kwargs["ContentType"] == "application/zip"
    fake_client.create_multipart_upload.assert_not_called()
    fake_client.upload_part.assert_not_called()
    fake_client.complete_multipart_upload.assert_not_called()


def test_upload_stream_empty_input_puts_empty_object(fake_client):
    _put_object_client(fake_client)
    storage.upload_stream(iter(()), "k.zip", "application/zip", part_size=10)

    fake_client.put_object.assert_called_once()
    assert fake_client.put_bodies == [b""]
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
    bodies = client.part_bodies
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


def test_abort_multipart_uploads_aborts_only_the_exact_key(fake_client):
    paginator = fake_client.get_paginator.return_value
    paginator.paginate.return_value = [
        {"Uploads": [{"Key": "exp/1.zip", "UploadId": "a"}]},
        {
            "Uploads": [
                {"Key": "exp/1.zip.other", "UploadId": "b"},
                {"Key": "exp/1.zip", "UploadId": "c"},
            ]
        },
        {},
    ]

    assert storage.abort_multipart_uploads("exp/1.zip") == 2

    fake_client.get_paginator.assert_called_once_with("list_multipart_uploads")
    assert paginator.paginate.call_args.kwargs["Prefix"] == "exp/1.zip"
    aborted = [c.kwargs["UploadId"] for c in fake_client.abort_multipart_upload.call_args_list]
    assert aborted == ["a", "c"]
    assert all(c.kwargs["Key"] == "exp/1.zip" for c in fake_client.abort_multipart_upload.call_args_list)


def test_abort_multipart_uploads_none_open(fake_client):
    fake_client.get_paginator.return_value.paginate.return_value = [{}]

    assert storage.abort_multipart_uploads("exp/1.zip") == 0
    fake_client.abort_multipart_upload.assert_not_called()


def test_upload_stream_part_size_grows_after_each_step(fake_client, monkeypatch):
    client = _multipart_client(fake_client)
    monkeypatch.setattr(storage, "UPLOAD_STREAM_PARTS_PER_STEP", 2)
    monkeypatch.setattr(storage, "UPLOAD_STREAM_MAX_DOUBLINGS", 2)
    data = bytes(range(256)) * 2  # 512 bytes
    chunks = [data[i : i + 7] for i in range(0, len(data), 7)]

    storage.upload_stream(chunks, "k", "application/zip", part_size=10)

    # 10, 10, then 20, 20, then capped at 40
    sizes = [len(b) for b in client.part_bodies]
    assert sizes[:6] == [10, 10, 20, 20, 40, 40]
    assert all(s == 40 for s in sizes[4:-1])
    assert 0 < sizes[-1] <= 40
    assert b"".join(client.part_bodies) == data
    client.complete_multipart_upload.assert_called_once()


def test_upload_part_size_schedule_covers_the_largest_subscription():
    from config import SUBSCRIPTION_LIMITS

    base = storage.UPLOAD_STREAM_PART_SIZE
    capacity = sum(
        storage._upload_part_size(n, base) for n in range(1, storage.UPLOAD_STREAM_MAX_PARTS + 1)
    )
    largest = max(limits["max_storage_bytes"] for limits in SUBSCRIPTION_LIMITS.values())
    # Originals plus previews and thumbnails stay well below twice the originals.
    assert capacity > 2 * largest
    # The first 1000 parts keep the base size; no part exceeds S3's 5 GiB limit.
    assert storage._upload_part_size(1000, base) == base
    assert storage._upload_part_size(storage.UPLOAD_STREAM_MAX_PARTS, base) <= 5 * 1024**3


def test_upload_stream_spills_large_parts_to_disk(fake_client, monkeypatch):
    """A part above the base size is not kept in memory."""
    client = _multipart_client(fake_client)
    monkeypatch.setattr(storage, "UPLOAD_STREAM_PARTS_PER_STEP", 1)
    rolled = []

    def upload_part(**kw):
        rolled.append(kw["Body"]._rolled)
        kw["Body"].read()
        return {"ETag": "e"}

    client.upload_part.side_effect = upload_part
    storage.upload_stream([b"x" * 35], "k", "application/zip", part_size=10)

    # Parts of 10 (in memory), 20 (on disk), then the last 5 bytes
    assert rolled == [False, True, False]
