"""GDPR export (Art. 15/20) of one account as a ZIP in object storage.

The export runs as the ``gdpr_export`` job on the ``photo`` queue. Every photo
and video object is read chunk by chunk, written into a streamed ZIP
(``services/zip_stream.stream_zip``) and uploaded part by part
(``storage.upload_stream``), so neither the archive nor a single object is
ever held in memory or on disk as a whole.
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

from models import (
    AuditLog,
    AuditLogType,
    Feedback,
    Image,
    Library,
    Notification,
    SupportTicket,
    User,
    Video,
    VideoProcessingStatus,
    db,
)
from services import storage
from services.audit import write_audit_log
from services.zip_stream import stream_zip

logger = logging.getLogger(__name__)

IMAGE_VARIANTS = ("originals", "previews", "thumbs")

# Error codes of a get_object on a key that does not exist
_MISSING_CODES = {"NoSuchKey", "404", "NotFound"}


class GdprExportUserMissing(Exception):
    """The user of a queued export no longer exists; the job is not retried."""


def _iso(value: datetime | None) -> str | None:
    return value.isoformat() if value else None


def build_s3_key(user_id: int) -> str:
    timestamp = datetime.now(timezone.utc).strftime("%Y-%m-%dT%H:%M:%S")
    return f"gdpr-exports/{user_id}/{timestamp}.zip"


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
    """
    media: list[tuple[str, str, str]] = []
    for img in images:
        filename = _member_basename(
            img.original_filename, _fallback_name(img.uuid, img.s3_key)
        )
        for variant in IMAGE_VARIANTS:
            media.append(
                (
                    f"photos/{img.library_id}/{variant}/{filename}",
                    img.storage_path(variant, user_id=user_id),
                    f"image {img.id} variant {variant}",
                )
            )
    for video in videos:
        filename = _member_basename(
            video.original_filename, _fallback_name(video.uuid, video.s3_key)
        )
        media.append(
            (
                f"videos/{video.library_id}/originals/{filename}",
                video.storage_path("originals", user_id=user_id),
                f"video {video.id} variant originals",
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


def run_gdpr_export(user_id: int, admin_id: int, s3_key: str) -> None:
    """Build the export of ``user_id``, upload it to ``s3_key`` and audit log it.

    A failing upload or object read raises (the job is retried); a user that
    no longer exists raises ``GdprExportUserMissing`` (not retried, the job
    ends failed and shows on /admin/workers). The audit row is only written
    after the archive is stored.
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
    # the bucket has no lifecycle rule: drop such leftovers of this key first.
    try:
        storage.abort_multipart_uploads(s3_key)
    except Exception:
        logger.warning("GDPR export: could not clean up unfinished uploads of user %d", user_id)
    storage.upload_stream(stream_zip(_entries(data)), s3_key, "application/zip")

    write_audit_log(
        AuditLogType.gdpr_export,
        creator_id=admin_id,
        related_object_type="user",
        related_object_id=str(user_id),
    )
    db.session.commit()

    logger.info(
        "GDPR export created for user %d: %s",
        user_id,
        s3_key,
        extra={"log_type": "audit"},
    )


def enqueue_gdpr_export(user_id: int, admin_id: int) -> tuple[str, str | None]:
    """Queue the export job; never raises.

    Returns ``("queued", s3_key)``, ``("already_queued", None)`` while a job
    for the same user is still waiting, or ``("error", None)``.
    """
    # Imported here: worker.py imports the services for the job bodies.
    from worker import gdpr_export_task, open_for_defer

    lock = f"gdpr-export-{user_id}"
    s3_key = build_s3_key(user_id)
    try:
        open_for_defer()
        gdpr_export_task.configure(lock=lock, queueing_lock=lock).defer(
            user_id=user_id, admin_id=admin_id, s3_key=s3_key
        )
    except AlreadyEnqueued:
        return "already_queued", None
    except Exception:
        logger.exception("Could not queue the GDPR export of user %s", user_id)
        return "error", None
    return "queued", s3_key
