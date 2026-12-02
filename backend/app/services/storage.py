"""
S3-compatible object storage service.
Uses boto3 — works with Versity Gateway locally and any S3-compatible backend in production.
"""

import hashlib
import logging
import os
import re
import tempfile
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


UPLOAD_STREAM_PART_SIZE = 8 * 1024 * 1024
# S3 allows at most 10,000 parts per multipart upload.
UPLOAD_STREAM_MAX_PARTS = 10_000
# The part size doubles after every this many parts, at most
# UPLOAD_STREAM_MAX_DOUBLINGS times: 8 MiB for parts 1-1000, 16 MiB for
# 1001-2000, ... up to 512 MiB from part 6001 on. 10,000 parts then hold
# about 2.4 TiB, far above the largest subscription plus its previews and
# thumbnails, while a small export still uses 8 MiB parts.
UPLOAD_STREAM_PARTS_PER_STEP = 1000
UPLOAD_STREAM_MAX_DOUBLINGS = 6


def _upload_part_size(number: int, part_size: int) -> int:
    """Size of part ``number`` (1-based) for a base ``part_size``."""
    doublings = min((number - 1) // UPLOAD_STREAM_PARTS_PER_STEP, UPLOAD_STREAM_MAX_DOUBLINGS)
    return part_size << doublings


def upload_stream(
    chunks: Iterable[bytes],
    key: str,
    content_type: str,
    part_size: int = UPLOAD_STREAM_PART_SIZE,
) -> None:
    """Upload a stream of byte chunks of unknown length, one part at a time.

    Each part is collected in a ``SpooledTemporaryFile`` that stays in memory
    up to ``part_size`` bytes and moves to a temporary file beyond that, so at
    most ``part_size`` bytes plus one incoming chunk are held in memory, while
    the parts themselves can grow (see ``UPLOAD_STREAM_PARTS_PER_STEP``) and
    the 10,000-part limit of S3 covers terabytes. Input smaller than
    ``part_size`` is sent with a single ``put_object``; anything larger
    becomes a multipart upload whose parts (except the last) are exactly
    ``_upload_part_size(n, part_size)`` bytes. If anything fails after the
    multipart upload was created, it is aborted and the exception re-raised.
    A stream that needs more than ``UPLOAD_STREAM_MAX_PARTS`` parts fails
    with ``ValueError`` as soon as the limit is reached.

    The multipart calls are made by hand: boto3's ``upload_fileobj`` buffers up
    to ten parts of a non-seekable stream and does not let us lower that.
    """
    upload_id: str | None = None
    parts: list[dict] = []

    def _new_spool():
        return tempfile.SpooledTemporaryFile(max_size=part_size)

    def _send_part(spool) -> None:
        number = len(parts) + 1
        if number > UPLOAD_STREAM_MAX_PARTS:
            raise ValueError(
                f"upload_stream: more than {UPLOAD_STREAM_MAX_PARTS} parts, "
                "the object is too large"
            )
        spool.seek(0)
        response = _client.upload_part(
            Bucket=S3_BUCKET,
            Key=key,
            PartNumber=number,
            UploadId=upload_id,
            Body=spool,
        )
        parts.append({"ETag": response["ETag"], "PartNumber": number})

    spool = _new_spool()
    target = _upload_part_size(1, part_size)
    try:
        for chunk in chunks:
            view = memoryview(chunk)
            while view:
                room = target - spool.tell()
                spool.write(view[:room])
                view = view[room:]
                if spool.tell() < target:
                    continue
                if upload_id is None:
                    upload_id = _client.create_multipart_upload(
                        Bucket=S3_BUCKET, Key=key, ContentType=content_type
                    )["UploadId"]
                _send_part(spool)
                spool.close()
                spool = _new_spool()
                target = _upload_part_size(len(parts) + 1, part_size)

        if upload_id is None:
            spool.seek(0)
            _client.put_object(
                Bucket=S3_BUCKET, Key=key, Body=spool, ContentType=content_type
            )
            return

        if spool.tell():
            _send_part(spool)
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
    finally:
        spool.close()


def abort_multipart_uploads(key: str) -> int:
    """Abort every unfinished multipart upload of exactly ``key``; returns the count."""
    aborted = 0
    paginator = _client.get_paginator("list_multipart_uploads")
    for page in paginator.paginate(Bucket=S3_BUCKET, Prefix=key):
        for upload in page.get("Uploads", []):
            if upload.get("Key") != key:
                continue
            _client.abort_multipart_upload(
                Bucket=S3_BUCKET, Key=key, UploadId=upload["UploadId"]
            )
            aborted += 1
    return aborted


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
