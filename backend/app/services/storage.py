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
    DEBUG,
)


def _make_client(endpoint_url: str):
    return boto3.client(
        "s3",
        endpoint_url=endpoint_url,
        aws_access_key_id=S3_ACCESS_KEY,
        aws_secret_access_key=S3_SECRET_KEY,
        region_name=os.getenv("S3_REGION", "auto"),
        config=Config(
            signature_version="s3v4",
            s3={"addressing_style": "path"},
            request_checksum_calculation="when_required",
            response_checksum_validation="when_required",
        ),
    )


_client = _make_client(S3_ENDPOINT_URL)
_public_client = _make_client(S3_PUBLIC_ENDPOINT_URL)


_bucket_verified = False


def ensure_bucket() -> None:
    global _bucket_verified
    if _bucket_verified:
        return
    logger = logging.getLogger(__name__)
    try:
        _client.head_bucket(Bucket=S3_BUCKET)
    except ClientError:
        logger.warning("Bucket %s not found, creating it", S3_BUCKET)
        _client.create_bucket(Bucket=S3_BUCKET)
    if DEBUG:
        _set_bucket_cors_for_dev()
    _bucket_verified = True


def _set_bucket_cors_for_dev() -> None:
    """Configure CORS on the local dev bucket so the browser can PUT directly via presigned URL."""
    logger = logging.getLogger(__name__)
    try:
        _client.put_bucket_cors(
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


def _presign_cache_key(key: str) -> str:
    return f"presigned:{hashlib.sha256(key.encode()).hexdigest()[:16]}"


def _presign_dl_cache_key(key: str, filename: str) -> str:
    raw = f"{key}:{filename}"
    return f"presigned_dl:{hashlib.sha256(raw.encode()).hexdigest()[:16]}"


def _presign_cache_ttl(expires_in: int) -> int:
    return min(expires_in // 2, 1800)


def _sign(key: str, disposition_filename: str | None = None, expires_in: int = 3600) -> str:
    """Sign a GET URL; with *disposition_filename* the response is an attachment."""
    params = {"Bucket": S3_BUCKET, "Key": key}
    if disposition_filename is not None:
        params["ResponseContentDisposition"] = format_content_disposition(disposition_filename)
    return _public_client.generate_presigned_url(
        "get_object",
        Params=params,
        ExpiresIn=expires_in,
    )


def get_presigned_url(key: str, expires_in: int = 3600) -> str:
    from services.redis_client import cache_get, cache_set

    cache_key = _presign_cache_key(key)
    cached = cache_get(cache_key)
    if cached is not None:
        return cached

    url = _sign(key, expires_in=expires_in)
    cache_set(cache_key, url, ttl=_presign_cache_ttl(expires_in))
    return url


def presign_many(
    requests: list[tuple[str, str | None]], expires_in: int = 3600
) -> dict[tuple[str, str | None], str]:
    """Presign many GET URLs with one cache ``MGET`` and one pipelined write.

    Each request is ``(key, None)`` for a plain URL (as ``get_presigned_url``)
    or ``(key, filename)`` for a download URL (as ``get_presigned_download_url``).
    The cache entries are shared with those two functions.  Returns a mapping
    from each request to its URL.
    """
    from services.redis_client import cache_get_many, cache_set_many

    unique = list(dict.fromkeys(requests))
    if not unique:
        return {}
    cache_keys = [
        _presign_cache_key(key) if filename is None else _presign_dl_cache_key(key, filename)
        for key, filename in unique
    ]
    cached = cache_get_many(cache_keys)

    result: dict[tuple[str, str | None], str] = {}
    misses: dict[str, str] = {}
    for request, cache_key, value in zip(unique, cache_keys, cached):
        if value is not None:
            result[request] = value
            continue
        key, filename = request
        url = _sign(key, disposition_filename=filename, expires_in=expires_in)
        result[request] = url
        misses[cache_key] = url
    if misses:
        cache_set_many(misses, ttl=_presign_cache_ttl(expires_in))
    return result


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

    cache_key = _presign_dl_cache_key(key, filename)
    cached = cache_get(cache_key)
    if cached is not None:
        return cached

    url = _sign(key, disposition_filename=filename, expires_in=expires_in)
    cache_set(cache_key, url, ttl=_presign_cache_ttl(expires_in))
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
