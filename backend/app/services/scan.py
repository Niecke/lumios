"""Structural upload checks run by the photo and video workers (#523).

The checks are structural only: the stored file must be what its content type
claims, stay within the pixel limits and decode completely (photos), or be an
allowed container with a video stream (videos). There is no virus scanner, no
content moderation and no external service.

The ``scan_*`` functions are pure: they return a ``ScanResult`` verdict and never
touch the database or the object storage. A verdict (``ok=False``) is final and
leads to ``quarantine_image`` / ``quarantine_video``. Infrastructure errors (S3,
a timeout, memory) are not verdicts: they propagate, so the worker retries the
job, and the file stays ``pending`` (download blocked) if the retries run out.
"""

from __future__ import annotations

import logging
import re
import warnings
from dataclasses import dataclass
from typing import TYPE_CHECKING

from PIL import Image as PilImage

from models import (
    AuditLogType,
    ImageProcessingStatus,
    Notification,
    NotificationType,
    ScanStatus,
    VideoProcessingStatus,
    db,
)
from services import storage
from services.audit import write_audit_log
from services.covers import enqueue_library_cover
from services.images import (
    MAGIC_BYTES,
    ImageTooLargeError,
    invalidate_watermark_previews,
    open_checked,
)
from services.redis_client import cache_delete, invalidate_public_library_cache

if TYPE_CHECKING:
    from models import Image, Library, Video

logger = logging.getLogger(__name__)

# Reason codes stored in images.scan_reason / videos.scan_reason (max 32 chars).
# The SPA translates them (media.rejected.<reason>), keep both in step.
REASON_TYPE_MISMATCH = "type_mismatch"
REASON_TOO_MANY_PIXELS = "too_many_pixels"
REASON_DECOMPRESSION_BOMB = "decompression_bomb"
REASON_UNDECODABLE = "undecodable"
REASON_FORMAT_NOT_ALLOWED = "format_not_allowed"
REASON_NO_VIDEO_STREAM = "no_video_stream"

# Pillow format name of each allowed image content type
_PIL_FORMATS = {"image/jpeg": "JPEG", "image/png": "PNG", "image/webp": "WEBP"}

# ISO base media files (MP4, M4V, MOV) start with a box: 4 bytes size, then its
# type. ftyp comes first in every current file; old QuickTime files may begin
# with one of the other top-level atoms. ffmpeg's probe checks the container.
_ISO_BMFF_TYPES = frozenset({"video/mp4", "video/x-m4v", "video/quicktime"})
_ISO_BMFF_FIRST_BOXES = frozenset({b"ftyp", b"moov", b"mdat", b"wide", b"free", b"skip", b"pnot"})
_EBML_MAGIC = b"\x1a\x45\xdf\xa3"  # Matroska / WebM
VIDEO_HEADER_BYTES = 16

# ffmpeg demuxer names (the "Input #0, <names>, from" line) of the allowed video
# types: MP4/M4V/MOV and WebM. Also passed to ffmpeg as -format_whitelist.
ALLOWED_VIDEO_DEMUXERS = ("mov,mp4,m4a,3gp,3g2,mj2", "matroska,webm")
VIDEO_FORMAT_WHITELIST = ",".join(ALLOWED_VIDEO_DEMUXERS)

_INPUT_RE = re.compile(r"^Input #0, (.+), from ", re.MULTILINE)
# Cover art of an audio file is printed as a video stream with "(attached pic)";
# it does not make the file a video.
_VIDEO_STREAM_RE = re.compile(
    r"^\s*Stream #0:\d+\S*: Video: (?![^\n]*\(attached pic\))", re.MULTILINE
)


@dataclass(frozen=True)
class ScanResult:
    ok: bool
    reason: str | None = None


CLEAN = ScanResult(ok=True)


def _reject(reason: str) -> ScanResult:
    return ScanResult(ok=False, reason=reason)


def scan_image_bytes(data: bytes, content_type: str) -> ScanResult:
    """Check a stored photo: magic bytes, pixel limits and a full decode.

    Pillow's DecompressionBombWarning is turned into an error for the check: a
    header above the pixel limit is ``too_many_pixels``, Pillow's guard firing
    while the pixels are decoded is ``decompression_bomb``. A MemoryError is not
    a verdict and propagates.
    """
    expected_magic = MAGIC_BYTES.get(content_type)
    if expected_magic is None or not data.startswith(expected_magic):
        return _reject(REASON_TYPE_MISMATCH)
    if content_type == "image/webp" and data[8:12] != b"WEBP":
        return _reject(REASON_TYPE_MISMATCH)

    with warnings.catch_warnings():
        warnings.simplefilter("error", PilImage.DecompressionBombWarning)
        try:
            img = open_checked(data)
        except (ImageTooLargeError, PilImage.DecompressionBombWarning):
            # Pillow's guard at open looks at the header size; its limit is
            # MAX_IMAGE_PIXELS (services/images.py), so this is the pixel limit.
            return _reject(REASON_TOO_MANY_PIXELS)
        except MemoryError:
            raise
        except Exception:
            return _reject(REASON_UNDECODABLE)
        try:
            if img.format != _PIL_FORMATS[content_type]:
                return _reject(REASON_TYPE_MISMATCH)
            img.load()
        except (PilImage.DecompressionBombError, PilImage.DecompressionBombWarning):
            return _reject(REASON_DECOMPRESSION_BOMB)
        except MemoryError:
            raise
        except Exception:
            # Decoding bytes in memory is deterministic: a decoder error is a
            # property of the file, never worth a retry.
            return _reject(REASON_UNDECODABLE)
        finally:
            img.close()
    return CLEAN


def scan_video_header(first_bytes: bytes, content_type: str) -> ScanResult:
    """Check the first bytes of a stored video against its declared content type."""
    if content_type in _ISO_BMFF_TYPES:
        if len(first_bytes) >= 8 and first_bytes[4:8] in _ISO_BMFF_FIRST_BOXES:
            return CLEAN
        return _reject(REASON_TYPE_MISMATCH)
    if content_type == "video/webm":
        if first_bytes.startswith(_EBML_MAGIC):
            return CLEAN
        return _reject(REASON_TYPE_MISMATCH)
    return _reject(REASON_TYPE_MISMATCH)


def scan_video_probe(ffmpeg_stderr: str) -> ScanResult:
    """Check the ``ffmpeg -i`` output of a video: allowed container, a video stream.

    ffmpeg runs with -format_whitelist, so a file in another format has no
    "Input #0" line at all (ffmpeg refuses to open it); that is a rejection too.
    """
    match = _INPUT_RE.search(ffmpeg_stderr or "")
    if match is None or match.group(1) not in ALLOWED_VIDEO_DEMUXERS:
        return _reject(REASON_FORMAT_NOT_ALLOWED)
    if _VIDEO_STREAM_RE.search(ffmpeg_stderr) is None:
        return _reject(REASON_NO_VIDEO_STREAM)
    return CLEAN


def _delete_quietly(key: str) -> None:
    try:
        storage.delete_object(key)
    except Exception:
        # The quarantine copy exists and the row is rejected, so nothing serves
        # this object any more; purge-deleted-accounts removes it with the library.
        logger.warning("Could not delete %s of a rejected upload", key, exc_info=True)


def _record_rejection(
    kind: str, obj_uuid: str, library: "Library", reason: str
) -> None:
    write_audit_log(
        AuditLogType.upload_rejected,
        creator_id=None,
        related_object_type=kind,
        related_object_id=obj_uuid,
    )
    db.session.add(
        Notification(
            type=NotificationType.upload_rejected,
            user_id=library.user_id,
            related_object=library.uuid,
        )
    )


def quarantine_image(image: "Image", library: "Library", reason: str) -> None:
    """Reject a photo: keep its original under quarantine/, remove it from the gallery.

    Order: copy the original, commit the verdict, then delete the original,
    preview and thumbnail, so a crash never loses the original. The audit entry
    and the photographer's notification are committed with the verdict.
    """
    uid = library.user_id
    original_key = image.storage_path("originals", user_id=uid)
    storage.copy_object(original_key, image.storage_path("quarantine", user_id=uid))

    image.scan_status = ScanStatus.rejected
    image.scan_reason = reason
    image.processing_status = ImageProcessingStatus.failed
    _record_rejection("image", image.uuid, library, reason)
    db.session.commit()
    logger.warning("Image %s rejected by the upload check: %s", image.uuid, reason)

    for variant in ("originals", "previews", "thumbs"):
        _delete_quietly(image.storage_path(variant, user_id=uid))

    invalidate_public_library_cache(library.uuid)
    invalidate_watermark_previews(library.id)
    cache_delete(f"user:storage:{uid}")
    enqueue_library_cover(library.id)


def quarantine_video(video: "Video", reason: str, local_path: str) -> None:
    """Reject a video: keep its original under quarantine/, remove it from the gallery.

    ``local_path`` is the downloaded file that was checked; it is what goes to
    quarantine/ (the staging object could have been replaced meanwhile).
    Same order as quarantine_image; videos are not part of the library cover.
    """
    library = video.library
    uid = library.user_id
    with open(local_path, "rb") as fh:
        storage.upload_fileobj(
            fh, video.storage_path("quarantine", user_id=uid), video.content_type
        )

    video.scan_status = ScanStatus.rejected
    video.scan_reason = reason
    video.processing_status = VideoProcessingStatus.failed
    _record_rejection("video", video.uuid, library, reason)
    db.session.commit()
    logger.warning("Video %s rejected by the upload check: %s", video.uuid, reason)

    for variant in ("uploads", "originals", "thumbs"):
        _delete_quietly(video.storage_path(variant, user_id=uid))

    invalidate_public_library_cache(library.uuid)
    cache_delete(f"user:storage:{uid}")
