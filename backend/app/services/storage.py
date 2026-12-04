"""
S3-compatible object storage service.
Uses boto3 — works with Versity Gateway locally and any S3-compatible backend in production.
"""

import hashlib
import logging
import os
import re
import unicodedata
from typing import Iterable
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


UPLOAD_STREAM_PART_SIZE = 8 * 1024 * 1024
# S3 allows at most 10,000 parts per multipart upload.
UPLOAD_STREAM_MAX_PARTS = 10_000


def upload_stream(
    chunks: Iterable[bytes],
    key: str,
    content_type: str,
    part_size: int = UPLOAD_STREAM_PART_SIZE,
) -> None:
    """Upload a stream of byte chunks of unknown length, one part at a time.

    At most one part plus one incoming chunk is held in memory. Input smaller
    than ``part_size`` is sent with a single ``put_object``; anything larger
    becomes a multipart upload whose parts (except the last) are exactly
    ``part_size`` bytes. If anything fails after the multipart upload was
    created, it is aborted and the exception re-raised. A stream that needs
    more than ``UPLOAD_STREAM_MAX_PARTS`` parts (about 78 GiB at the default
    part size) fails with ``ValueError`` as soon as the limit is reached.

    The multipart calls are made by hand: boto3's ``upload_fileobj`` buffers up
    to ten parts of a non-seekable stream and does not let us lower that.
    """
    buf = bytearray()
    upload_id: str | None = None
    parts: list[dict] = []

    def _send_part(body: bytes | bytearray) -> None:
        number = len(parts) + 1
        if number > UPLOAD_STREAM_MAX_PARTS:
            raise ValueError(
                f"upload_stream: more than {UPLOAD_STREAM_MAX_PARTS} parts of "
                f"{part_size} bytes, the object is too large"
            )
        response = _client.upload_part(
            Bucket=S3_BUCKET,
            Key=key,
            PartNumber=number,
            UploadId=upload_id,
            Body=body,
        )
        parts.append({"ETag": response["ETag"], "PartNumber": number})

    try:
        for chunk in chunks:
            buf += chunk
            while len(buf) >= part_size:
                if upload_id is None:
                    upload_id = _client.create_multipart_upload(
                        Bucket=S3_BUCKET, Key=key, ContentType=content_type
                    )["UploadId"]
                # Split without copying the part: the tail moves to a new
                # buffer, the truncated old one is sent as it is.
                rest = buf[part_size:]
                del buf[part_size:]
                body, buf = buf, rest
                _send_part(body)
                del body

        if upload_id is None:
            _client.put_object(
                Bucket=S3_BUCKET, Key=key, Body=bytes(buf), ContentType=content_type
            )
            return

        if buf:
            _send_part(buf)
        _client.complete_multipart_upload(
            Bucket=S3_BUCKET,
            Key=key,
            UploadId=upload_id,
            MultipartUpload={"Parts": parts},
        )
    except BaseException:
        if upload_id is not None:
            try:
                _client.abort_multipart_upload(
                    Bucket=S3_BUCKET, Key=key, UploadId=upload_id
                )
            except Exception:
                logging.getLogger(__name__).warning(
                    "Could not abort the multipart upload of %s", key
                )
        raise


def abort_multipart_uploads(prefix: str) -> int:
    """Abort every unfinished multipart upload of a key starting with ``prefix``; returns the count."""
    aborted = 0
    paginator = _client.get_paginator("list_multipart_uploads")
    for page in paginator.paginate(Bucket=S3_BUCKET, Prefix=prefix):
        for upload in page.get("Uploads", []):
            key = upload.get("Key", "")
            if not key.startswith(prefix):
                continue
            _client.abort_multipart_upload(
                Bucket=S3_BUCKET, Key=key, UploadId=upload["UploadId"]
            )
            aborted += 1
    return aborted


def list_keys(prefix: str) -> list[str]:
    """Keys of all objects whose key starts with ``prefix``."""
    keys: list[str] = []
    paginator = _client.get_paginator("list_objects_v2")
    for page in paginator.paginate(Bucket=S3_BUCKET, Prefix=prefix):
        keys.extend(
            obj["Key"] for obj in page.get("Contents", []) if obj["Key"].startswith(prefix)
        )
    return keys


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


def sanitize_filename(name: str, fallback: str = "file", max_length: int = 255) -> str:
    """Reduce a client-supplied filename to a safe plain name.

    Control characters are dropped, backslashes count as path separators and
    only the last path component is kept. A name that is empty or consists
    only of dots becomes ``fallback``. Names longer than ``max_length``
    characters are shortened, keeping the extension where possible."""
    clean = re.sub(r"[\x00-\x1f\x7f]", "", name or "")
    clean = os.path.basename(clean.replace("\\", "/")).strip()
    if not clean.strip("."):
        return fallback
    if len(clean) > max_length:
        base, ext = os.path.splitext(clean)
        if len(ext) >= max_length:
            clean = clean[:max_length]
        else:
            clean = base[: max_length - len(ext)].rstrip() + ext
        clean = clean.strip()
        if not clean.strip("."):
            return fallback
    return clean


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


def create_presigned_put_url(
    key: str, content_type: str, content_length: int, expires_in: int = 3600
) -> str:
    """Generate a presigned PUT URL for direct browser-to-storage upload.

    Content-Length is part of the signature, so storage refuses a body of any
    other size: a re-used URL can only write an object of the declared size.
    """
    return _public_client.generate_presigned_url(
        "put_object",
        Params={
            "Bucket": S3_BUCKET,
            "Key": key,
            "ContentType": content_type,
            "ContentLength": content_length,
        },
        ExpiresIn=expires_in,
        HttpMethod="PUT",
    )


def get_object_size(key: str) -> int | None:
    """Return the stored size of an object in bytes, or None if it does not exist."""
    try:
        response = _client.head_object(Bucket=S3_BUCKET, Key=key)
    except ClientError:
        return None
    return int(response["ContentLength"])


def delete_object(key: str) -> None:
    _client.delete_object(Bucket=S3_BUCKET, Key=key)


def copy_object(src_key: str, dst_key: str) -> None:
    """Copy an object within the bucket (server-side, the bytes never pass through us)."""
    _client.copy_object(
        Bucket=S3_BUCKET,
        Key=dst_key,
        CopySource={"Bucket": S3_BUCKET, "Key": src_key},
    )


def delete_prefix(prefix: str) -> int:
    """Delete every object whose key starts with prefix; return the number of keys deleted.

    The prefix must end in "/" so that "gdpr-exports/12/" never matches
    "gdpr-exports/123/". One DeleteObjects call per listing page (at most 1000 keys,
    the same limit as DeleteObjects).
    """
    if not prefix or not prefix.endswith("/") or prefix == "/":
        raise ValueError("prefix must be non-empty and end in '/'")
    log = logging.getLogger(__name__)
    deleted = 0
    paginator = _client.get_paginator("list_objects_v2")
    for page in paginator.paginate(Bucket=S3_BUCKET, Prefix=prefix):
        keys = [obj["Key"] for obj in page.get("Contents", [])]
        if not keys:
            continue
        try:
            response = _client.delete_objects(
                Bucket=S3_BUCKET,
                Delete={"Objects": [{"Key": k} for k in keys], "Quiet": True},
            )
        except ClientError as exc:
            # Some S3-compatible backends reject DeleteObjects (e.g. its checksum
            # header): fall back to one DeleteObject call per key.
            log.warning(
                "delete_prefix: DeleteObjects rejected under %s (%s), deleting key by key",
                prefix,
                exc.response.get("Error", {}).get("Code"),
            )
            for key in keys:
                try:
                    _client.delete_object(Bucket=S3_BUCKET, Key=key)
                    deleted += 1
                except ClientError as key_exc:
                    log.warning(
                        "delete_prefix: key %s not deleted: %s",
                        key,
                        key_exc.response.get("Error", {}).get("Code"),
                    )
            continue
        errors = response.get("Errors", []) if isinstance(response, dict) else []
        for error in errors:
            # Keys hold only ids; logged so an operator can delete them by hand.
            log.warning(
                "delete_prefix: key %s not deleted: %s",
                error.get("Key"),
                error.get("Code"),
            )
        deleted += len(keys) - len(errors)
    return deleted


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
