"""GDPR export (Art. 15/20) of one account as ZIP files in object storage.

The export runs as the ``gdpr_export`` job on the ``photo`` queue. Every photo
and video object is read chunk by chunk, written into a streamed ZIP
(``services/zip_stream.stream_zip``) and uploaded in 8 MiB parts
(``storage.upload_stream``), so neither an archive nor a single object is
ever held in memory or on disk as a whole. A large export is split into
several ZIPs (``<prefix>-part01.zip``, ``-part02.zip``, ...) of at most about
``GDPR_EXPORT_ARCHIVE_MAX_BYTES`` each; the JSON files go into the first one.
"""

from __future__ import annotations

import itertools
import json
import logging
import os
import re
from datetime import datetime, timezone
from typing import Callable, Iterable, Iterator

from botocore.exceptions import ClientError
from procrastinate.exceptions import AlreadyEnqueued
from sqlalchemy import select
from sqlalchemy.orm import selectinload

from config import GDPR_EXPORT_ARCHIVE_MAX_BYTES
from models import (
    AuditLog,
    AuditLogType,
    Feedback,
    Image,
    Library,
    Notification,
    ScanStatus,
    SupportTicket,
    User,
    Video,
    VideoProcessingStatus,
    db,
)
from services import storage
from services.audit import write_audit_log
from services.zip_stream import _unique_name, stream_zip

logger = logging.getLogger(__name__)

IMAGE_VARIANTS = ("originals", "previews", "thumbs")

# Error codes of a get_object on a key that does not exist
_MISSING_CODES = {"NoSuchKey", "404", "NotFound"}


class GdprExportUserMissing(Exception):
    """The user of a queued export no longer exists; the job is not retried."""


def _iso(value: datetime | None) -> str | None:
    return value.isoformat() if value else None


def build_key_prefix(user_id: int) -> str:
    """``gdpr-exports/<id>/<timestamp>``; the archives append ``-partNN.zip``."""
    timestamp = datetime.now(timezone.utc).strftime("%Y-%m-%dT%H:%M:%S")
    return f"gdpr-exports/{user_id}/{timestamp}"


def part_key(key_prefix: str, number: int) -> str:
    """Storage key of archive ``number`` (1-based) of an export."""
    return f"{key_prefix}-part{number:02d}.zip"


def _part_prefix(key_prefix: str) -> str:
    """Common prefix of every archive key of an export (and nothing else)."""
    return f"{key_prefix}-part"


def collect_export_data(user: User) -> dict:
    """All personal data of ``user`` as JSON-ready dicts, plus the media objects."""
    user_id = user.id
    user_data = {
        "id": user.id,
        "email": user.email,
        "active": user.active,
        "account_type": user.account_type,
        "subscription": user.subscription.value,
        "language": user.language,
        "created_at": _iso(user.created_at),
        "last_login": _iso(user.last_login),
        "deleted_at": _iso(user.deleted_at),
    }
    # auth_string (password hash / Google sub) intentionally excluded

    libraries = (
        db.session.execute(select(Library).where(Library.user_id == user_id))
        .scalars()
        .all()
    )
    libraries_data = [
        {
            "id": lib.id,
            "uuid": lib.uuid,
            "name": lib.name,
            "created_at": _iso(lib.created_at),
            "archived_at": _iso(lib.archived_at),
            "deleted_at": _iso(lib.deleted_at),
            "finished_at": _iso(lib.finished_at),
            "download_enabled": lib.download_enabled,
        }
        for lib in libraries
    ]

    library_ids = [lib.id for lib in libraries]
    images: list[Image] = []
    videos: list[Video] = []
    if library_ids:
        images = list(
            db.session.execute(
                select(Image).where(Image.library_id.in_(library_ids)).order_by(Image.id)
            )
            .scalars()
            .all()
        )
        videos = list(
            db.session.execute(
                select(Video).where(Video.library_id.in_(library_ids)).order_by(Video.id)
            )
            .scalars()
            .all()
        )
    images_data = [
        {
            "id": img.id,
            "uuid": img.uuid,
            "library_id": img.library_id,
            "original_filename": img.original_filename,
            "content_type": img.content_type,
            "size": img.size,
            "width": img.width,
            "height": img.height,
            "customer_state": img.customer_state.value,
            "created_at": _iso(img.created_at),
            "deleted_at": _iso(img.deleted_at),
        }
        for img in images
    ]
    videos_data = [
        {
            "id": video.id,
            "uuid": video.uuid,
            "library_id": video.library_id,
            "original_filename": video.original_filename,
            "content_type": video.content_type,
            "size": video.size,
            "width": video.width,
            "height": video.height,
            "duration_ms": video.duration_ms,
            "video_codec": video.video_codec,
            "audio_codec": video.audio_codec,
            "processing_status": video.processing_status.value,
            "customer_state": video.customer_state.value,
            "is_external": video.is_external,
            "created_at": _iso(video.created_at),
            "deleted_at": _iso(video.deleted_at),
        }
        for video in videos
    ]

    audit_logs = (
        db.session.execute(select(AuditLog).where(AuditLog.creator_id == user_id))
        .scalars()
        .all()
    )
    audit_logs_data = [
        {
            "id": str(log.id),
            "audit_type": log.audit_type.value,
            "audit_date": _iso(log.audit_date),
            "ip_address": log.ip_address,
            "related_object_type": log.related_object_type,
            "related_object_id": log.related_object_id,
        }
        for log in audit_logs
    ]

    tickets = (
        db.session.execute(
            select(SupportTicket)
            .where(SupportTicket.user_id == user_id)
            .options(selectinload(SupportTicket.comments))
        )
        .scalars()
        .all()
    )
    notifications = (
        db.session.execute(select(Notification).where(Notification.user_id == user_id))
        .scalars()
        .all()
    )
    feedbacks = (
        db.session.execute(select(Feedback).where(Feedback.user_id == user_id))
        .scalars()
        .all()
    )

    return {
        "json": {
            "user.json": user_data,
            "libraries.json": libraries_data,
            "images.json": images_data,
            "videos.json": videos_data,
            "audit_logs.json": audit_logs_data,
            "support_tickets.json": [t.to_dict() for t in tickets],
            "notifications.json": [n.to_dict() for n in notifications],
            "feedbacks.json": [f.to_dict() for f in feedbacks],
        },
        "media": _media_entries(user_id, images, videos),
    }


def _member_basename(filename: str | None, fallback: str) -> str:
    """``filename`` reduced to a safe last path component, else ``fallback``.

    Customer uploads choose ``original_filename`` freely, so slashes,
    backslashes and ``..`` must never reach a ZIP member name (zip-slip).
    """
    name = (filename or "").replace("\\", "/").rsplit("/", 1)[-1]
    name = re.sub(r"[\x00-\x1f\x7f]", "", name).strip()
    if not name.strip("."):
        return fallback
    return name


def _object_entry(
    entry_name: str, key: str, what: str
) -> tuple[str, Callable[[], Iterable[bytes]]] | None:
    """Open one object and read its first chunk before the entry is yielded.

    A missing object is skipped with a warning (``what`` names it by ids only,
    never the key). Any other error (throttling, a timeout, a reset, also
    after the first byte) propagates: the upload is aborted and the job
    retried, so an incomplete export never counts as a success. An empty
    object that exists gives an empty entry.
    """
    chunks = storage.iter_object_chunks(key)
    try:
        first = next(chunks, None)
    except ClientError as exc:
        code = str(exc.response.get("Error", {}).get("Code", ""))
        if code not in _MISSING_CODES:
            raise
        logger.warning("GDPR export: S3 object missing for %s, skipped", what)
        return None
    if first is None:
        chunks.close()
        return entry_name, lambda: []
    return entry_name, lambda: itertools.chain((first,), chunks)


def _entries(data: dict) -> Iterator[tuple[str, Callable[[], Iterable[bytes]]]]:
    for name, payload in data["json"].items():
        yield name, lambda payload=payload: [json.dumps(payload, indent=2).encode()]

    for entry_name, key, what in data["media"]:
        entry = _object_entry(entry_name, key, what)
        if entry is not None:
            yield entry


def _fallback_name(uuid: str, s3_key: str) -> str:
    """``<uuid>.<ext>`` for a file whose own name sanitises to nothing."""
    return uuid + os.path.splitext(s3_key or "")[1]


def _media_entries(
    user_id: int, images: list[Image], videos: list[Video]
) -> list[tuple[str, str, str]]:
    """``(member name, storage key, ids-only label)`` of every media object.

    Plain tuples, so the upload needs no ORM object (and no open transaction).
    Each photo or video gets one name, unique within its library folder, that
    all its variants share: ``originals/a (1).jpg`` and ``previews/a (1).jpg``
    are always the same photo, also when a variant of another one is missing.
    """
    media: list[tuple[str, str, str]] = []
    used: dict[str, int] = {}

    def unique(folder: str, filename: str) -> str:
        return _unique_name(f"{folder}/{filename}", used).rsplit("/", 1)[1]

    for img in images:
        filename = unique(
            f"photos/{img.library_id}",
            _member_basename(img.original_filename, _fallback_name(img.uuid, img.s3_key)),
        )
        # A rejected upload is stored only under quarantine/ (no preview or
        # thumbnail); it is still the user's data, so it is exported.
        variants = ("quarantine",) if img.scan_status == ScanStatus.rejected else IMAGE_VARIANTS
        for variant in variants:
            media.append(
                (
                    f"photos/{img.library_id}/{variant}/{filename}",
                    img.storage_path(variant, user_id=user_id),
                    f"image {img.id} variant {variant}",
                )
            )
    for video in videos:
        filename = unique(
            f"videos/{video.library_id}",
            _member_basename(video.original_filename, _fallback_name(video.uuid, video.s3_key)),
        )
        # The original of a rejected video is under quarantine/, that of a
        # video still waiting for its check under the uploads/ staging key.
        if video.scan_status == ScanStatus.rejected:
            folder, source = "quarantine", "quarantine"
        elif video.scan_status == ScanStatus.pending:
            folder, source = "originals", "uploads"
        else:
            folder, source = "originals", "originals"
        media.append(
            (
                f"videos/{video.library_id}/{folder}/{filename}",
                video.storage_path(source, user_id=user_id),
                f"video {video.id} variant {source}",
            )
        )
        if video.processing_status == VideoProcessingStatus.ready:
            thumb_name = os.path.splitext(filename)[0] + ".jpg"
            media.append(
                (
                    f"videos/{video.library_id}/thumbs/{thumb_name}",
                    video.storage_path("thumbs", user_id=user_id),
                    f"video {video.id} variant thumbs",
                )
            )
    return media


# Marks an entry that is not read from storage yet (see _upload_archives)
_UNFETCHED = object()


def _upload_archives(
    entries: Iterator[tuple[str, Callable[[], Iterable[bytes]]]],
    key_prefix: str,
    max_bytes: int,
    keep_first: int = 0,
) -> list[str]:
    """Stream ``entries`` into as many ZIPs as needed; returns their keys.

    An archive takes entries until its bytes written so far reach
    ``max_bytes``, so it ends at most one entry above that; the first
    ``keep_first`` entries always stay in the first archive. Member names are
    deduplicated across all archives, so unpacking them into one folder never
    overwrites a file. There is always at least one archive.

    The next entry (which opens its object) is only fetched once the archive
    is known to take it: at a split it waits until the finished archive is
    uploaded, so no half-read GET response sits idle during that upload.
    If an upload fails, the archives this run already stored are deleted (best
    effort) before the error propagates, so a failed export never leaves
    complete-looking but partial ZIPs at the announced keys.
    """
    used: dict[str, int] = {}
    keys: list[str] = []
    pending = _UNFETCHED
    written = 0
    taken = 0

    def archive_entries():
        nonlocal pending, taken
        while pending is not None:
            yield pending
            taken += 1
            pending = _UNFETCHED
            if written >= max_bytes and taken >= keep_first:
                return
            pending = next(entries, None)

    def counted(chunks: Iterable[bytes]) -> Iterator[bytes]:
        nonlocal written
        for chunk in chunks:
            written += len(chunk)
            yield chunk

    try:
        while True:
            if pending is _UNFETCHED:
                pending = next(entries, None)
            if pending is None and keys:
                return keys
            written = 0
            key = part_key(key_prefix, len(keys) + 1)
            storage.upload_stream(
                counted(stream_zip(archive_entries(), used=used)), key, "application/zip"
            )
            keys.append(key)
    except BaseException:
        for key in keys:
            try:
                storage.delete_object(key)
            except Exception:
                logger.warning("GDPR export: could not delete the stored part %s", key)
        raise


def _delete_stale_parts(key_prefix: str, keys: list[str], user_id: int) -> None:
    """Remove archives of an earlier, failed run that this run did not rewrite."""
    try:
        for key in storage.list_keys(_part_prefix(key_prefix)):
            if key not in keys:
                storage.delete_object(key)
    except Exception:
        logger.warning("GDPR export: could not remove stale parts of user %d", user_id)


def run_gdpr_export(user_id: int, admin_id: int, key_prefix: str) -> list[str]:
    """Build the export of ``user_id``, upload it as ZIPs and audit log it.

    The archives are stored at ``part_key(key_prefix, n)``; their keys are
    returned. A failing upload or object read raises (the job is retried); a
    user that no longer exists raises ``GdprExportUserMissing`` (not retried,
    the job ends failed and shows on /admin/workers). The audit row is only
    written after every archive is stored.
    """
    # db.session.get() returns soft-deleted users — intentional for GDPR
    user = db.session.get(User, user_id)
    if user is None:
        raise GdprExportUserMissing(f"user {user_id} no longer exists")

    data = collect_export_data(user)
    # End the read transaction before the (long) upload: it would otherwise
    # sit idle in transaction, holding ACCESS SHARE locks that block a
    # migration's ALTER TABLE (and every query queued behind it) and vacuum.
    db.session.rollback()
    # A run killed hard (SIGKILL, OOM) never aborts its multipart upload, and
    # the bucket has no lifecycle rule: drop such leftovers of this export first.
    try:
        storage.abort_multipart_uploads(_part_prefix(key_prefix))
    except Exception:
        logger.warning("GDPR export: could not clean up unfinished uploads of user %d", user_id)
    keys = _upload_archives(
        _entries(data),
        key_prefix,
        GDPR_EXPORT_ARCHIVE_MAX_BYTES,
        keep_first=len(data["json"]),
    )
    _delete_stale_parts(key_prefix, keys, user_id)

    write_audit_log(
        AuditLogType.gdpr_export,
        creator_id=admin_id,
        related_object_type="user",
        related_object_id=str(user_id),
    )
    db.session.commit()

    logger.info(
        "GDPR export created for user %d in %d file(s): %s",
        user_id,
        len(keys),
        ", ".join(keys),
        extra={"log_type": "audit"},
    )
    return keys


def enqueue_gdpr_export(user_id: int, admin_id: int) -> tuple[str, str | None]:
    """Queue the export job; never raises.

    Returns ``("queued", key_prefix)``, ``("already_queued", None)`` while a
    job for the same user is still waiting, or ``("error", None)``.
    """
    # Imported here: worker.py imports the services for the job bodies.
    from worker import gdpr_export_task, open_for_defer

    lock = f"gdpr-export-{user_id}"
    key_prefix = build_key_prefix(user_id)
    try:
        open_for_defer()
        gdpr_export_task.configure(lock=lock, queueing_lock=lock).defer(
            user_id=user_id, admin_id=admin_id, key_prefix=key_prefix
        )
    except AlreadyEnqueued:
        return "already_queued", None
    except Exception:
        logger.exception("Could not queue the GDPR export of user %s", user_id)
        return "error", None
    return "queued", key_prefix
