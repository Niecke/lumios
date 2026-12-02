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
