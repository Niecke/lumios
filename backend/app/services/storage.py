"""
S3-compatible object storage service.
Uses boto3 — works with Versity Gateway locally and any S3-compatible backend in production.
"""

import hashlib
import logging
import os
import re
import unicodedata
from urllib.parse import quote

import boto3
from botocore.config import Config
from botocore.exceptions import ClientError
from config import (
    S3_ENDPOINT_URL,
    S3_PUBLIC_ENDPOINT_URL,
    S3_ACCESS_KEY,
    S3_SECRET_KEY,
    S3_BUCKET,
    S3_REGION,
    DEBUG,
)


def _make_client(endpoint_url: str, **config_overrides):
    return boto3.client(
        "s3",
        endpoint_url=endpoint_url,
        aws_access_key_id=S3_ACCESS_KEY,
        aws_secret_access_key=S3_SECRET_KEY,
        region_name=S3_REGION,
        config=Config(
            signature_version="s3v4",
            s3={"addressing_style": "path"},
            request_checksum_calculation="when_required",
            response_checksum_validation="when_required",
            **config_overrides,
        ),
    )


_client = _make_client(S3_ENDPOINT_URL)
_public_client = _make_client(S3_PUBLIC_ENDPOINT_URL)

# The startup check must give up quickly on an endpoint that drops packets:
# botocore's defaults (60 s connect timeout, several retries) would outlast the
# backend's startup probe before the error is logged. check-storage retries
# itself, so botocore does not.
CHECK_TIMEOUT_SECONDS = 10
_check_client = _make_client(
    S3_ENDPOINT_URL,
    connect_timeout=CHECK_TIMEOUT_SECONDS,
    read_timeout=CHECK_TIMEOUT_SECONDS,
    retries={"total_max_attempts": 1},
)


def check_bucket() -> None:
    """Check that the configured bucket exists and is reachable with our key.

    Never creates a bucket: the bucket, its key and its region are set up by
    the operator. Errors (``ClientError``, ``BotoCoreError``) propagate to the
    caller; the ``check-storage`` CLI command runs this at startup. Uses a
    client with short timeouts and no botocore retries."""
    _check_client.head_bucket(Bucket=S3_BUCKET)
    if DEBUG:
        _set_bucket_cors_for_dev()


def _set_bucket_cors_for_dev() -> None:
    """Configure CORS on the local dev bucket so the browser can PUT directly via presigned URL.

    Best effort, on the short-timeout check client so a stalled request does
    not hold up startup."""
    logger = logging.getLogger(__name__)
    try:
        _check_client.put_bucket_cors(
            Bucket=S3_BUCKET,
            CORSConfiguration={
                "CORSRules": [
                    {
                        "AllowedHeaders": ["*"],
                        "AllowedMethods": ["GET", "PUT", "HEAD"],
                        "AllowedOrigins": ["*"],
                        "ExposeHeaders": ["ETag"],
                        "MaxAgeSeconds": 3600,
                    }
                ]
            },
        )
    except Exception as exc:
        logger.warning("Could not set bucket CORS (non-fatal): %s", exc)


def upload_fileobj(file_obj, key: str, content_type: str) -> None:
    _client.upload_fileobj(
        file_obj,
        S3_BUCKET,
        key,
        ExtraArgs={"ContentType": content_type},
    )


def get_presigned_url(key: str, expires_in: int = 3600) -> str:
    from services.redis_client import cache_get, cache_set

    cache_key = f"presigned:{hashlib.sha256(key.encode()).hexdigest()[:16]}"
    cached = cache_get(cache_key)
    if cached is not None:
        return cached

    url = _public_client.generate_presigned_url(
        "get_object",
        Params={"Bucket": S3_BUCKET, "Key": key},
        ExpiresIn=expires_in,
    )
    cache_set(cache_key, url, ttl=min(expires_in // 2, 1800))
    return url


def format_content_disposition(filename: str, disposition: str = "attachment") -> str:
    """Build a safe Content-Disposition value (RFC 6266 / RFC 8187).

    Control characters and path components are dropped, ``filename`` carries an
    ASCII-only fallback and ``filename*`` the percent-encoded UTF-8 original."""
    clean = re.sub(r"[\x00-\x1f\x7f]", "", filename or "")
    clean = os.path.basename(clean.replace("\\", "/")).strip()
    if not clean.strip("."):
        clean = ""

    ascii_name = unicodedata.normalize("NFKD", clean).encode("ascii", "ignore").decode("ascii")
    ascii_name = ascii_name.replace('"', "").replace("\\", "").strip()
    if not ascii_name.strip("."):
        ascii_name = "download"
    elif ascii_name.startswith("."):
        ascii_name = "download" + ascii_name

    value = f'{disposition}; filename="{ascii_name}"'
    if clean and clean != ascii_name:
        value += f"; filename*=UTF-8''{quote(clean, safe='!#$&+-.^_`|~')}"
    return value


def get_presigned_download_url(key: str, filename: str, expires_in: int = 3600) -> str:
    """Presigned URL that sets Content-Disposition: attachment so the browser
    saves the file directly instead of opening it in a new tab."""
    from services.redis_client import cache_get, cache_set

    raw = f"{key}:{filename}"
    cache_key = f"presigned_dl:{hashlib.sha256(raw.encode()).hexdigest()[:16]}"
    cached = cache_get(cache_key)
    if cached is not None:
        return cached

    url = _public_client.generate_presigned_url(
        "get_object",
        Params={
            "Bucket": S3_BUCKET,
            "Key": key,
            "ResponseContentDisposition": format_content_disposition(filename),
        },
        ExpiresIn=expires_in,
    )
    cache_set(cache_key, url, ttl=min(expires_in // 2, 1800))
    return url


def create_presigned_put_url(key: str, content_type: str, expires_in: int = 3600) -> str:
    """Generate a presigned PUT URL for direct browser-to-storage upload."""
    return _public_client.generate_presigned_url(
        "put_object",
        Params={"Bucket": S3_BUCKET, "Key": key, "ContentType": content_type},
        ExpiresIn=expires_in,
        HttpMethod="PUT",
    )


def object_exists(key: str) -> bool:
    """Return True if the object exists in the bucket."""
    try:
        _client.head_object(Bucket=S3_BUCKET, Key=key)
        return True
    except ClientError:
        return False


def delete_object(key: str) -> None:
    _client.delete_object(Bucket=S3_BUCKET, Key=key)


def get_object_bytes(key: str) -> bytes:
    """Download an object from object storage and return its raw bytes."""
    response = _client.get_object(Bucket=S3_BUCKET, Key=key)
    return response["Body"].read()


def iter_object_chunks(key: str, chunk_size: int = 65536):
    """Yield successive byte chunks of an object body without buffering it whole."""
    response = _client.get_object(Bucket=S3_BUCKET, Key=key)
    body = response["Body"]
    try:
        for chunk in body.iter_chunks(chunk_size):
            if chunk:
                yield chunk
    finally:
        body.close()
