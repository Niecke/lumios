"""Video upload service — init presigned upload, finalize, processing (run by the video worker)."""

from __future__ import annotations

import io
import logging
import os
import re
import subprocess
import tempfile
import uuid as uuid_module
from datetime import datetime, timedelta, timezone
from typing import TYPE_CHECKING

from PIL import Image as PilImage

from config import (
    ALLOWED_VIDEO_TYPES,
    MAX_VIDEO_FILE_SIZE,
    VIDEO_EXTENSIONS,
    VIDEO_JOB_TIMEOUT_SECONDS,
)
from sqlalchemy import select
from sqlalchemy.orm import selectinload

from models import db, Video, VideoProcessingStatus, AuditLogType, ScanStatus
from services.audit import write_audit_log
from services import storage
from services.storage import sanitize_filename
from services.metrics import record_upload
from services.scan import (
    VIDEO_FORMAT_WHITELIST,
    VIDEO_HEADER_BYTES,
    quarantine_video,
    scan_video_header,
    scan_video_probe,
)
from services.redis_client import cache_delete, invalidate_public_library_cache, cache_get, cache_set, get_redis

if TYPE_CHECKING:
    from models import Library, User

logger = logging.getLogger(__name__)

THUMB_SIZE = 600

# Lifetime of the presigned PUT URL handed out by init. A row still `uploading`
# after it can no longer receive its file: the quota ignores it, and the
# expire_unfinalized_videos job deletes it once the grace period has passed too
# (the grace lets a PUT that started just before expiry still be finalized).
VIDEO_UPLOAD_URL_TTL_SECONDS = 3600
VIDEO_UPLOAD_EXPIRY_GRACE_SECONDS = 900


def stale_upload_cutoff(now: datetime | None = None) -> datetime:
    """Naive UTC time before which an `uploading` row's upload URL has expired."""
    now = now or datetime.now(timezone.utc)
    if now.tzinfo is not None:
        now = now.astimezone(timezone.utc).replace(tzinfo=None)
    return now - timedelta(seconds=VIDEO_UPLOAD_URL_TTL_SECONDS)


def expired_upload_cutoff(now: datetime | None = None) -> datetime:
    """Naive UTC time before which an `uploading` row is past URL TTL + grace.

    Such a row is deleted by expire_unfinalized_uploads and finalize rejects it.
    """
    return stale_upload_cutoff(now) - timedelta(
        seconds=VIDEO_UPLOAD_EXPIRY_GRACE_SECONDS
    )


def _naive_utc(value: datetime) -> datetime:
    if value.tzinfo is not None:
        value = value.astimezone(timezone.utc).replace(tzinfo=None)
    return value


def upload_url_expired(video: "Video", now: datetime | None = None) -> bool:
    """True once the presigned PUT URL of this video has expired."""
    return _naive_utc(video.created_at) < stale_upload_cutoff(now)


def upload_expired_for_good(video: "Video", now: datetime | None = None) -> bool:
    """True once the row is past URL TTL + grace and may no longer be finalized."""
    return _naive_utc(video.created_at) < expired_upload_cutoff(now)


def select_video_for_finalize(*conditions):
    """SELECT of one video for finalize, row-locked until the finalize commits.

    The lock serialises finalize with expire_unfinalized_uploads: the job skips a
    locked row, and a finalize waiting on the job's lock finds the row gone.
    populate_existing re-reads the status after waiting on the lock.
    """
    return (
        select(Video)
        .where(*conditions)
        .with_for_update()
        .execution_options(populate_existing=True)
    )

STEP_DOWNLOADING = "Downloading"
STEP_PROBING = "Probing & thumbnail"
STEP_UPLOADING = "Uploading thumbnail"
STEP_SAVING = "Saving metadata"

# Current step of a running video job, for the admin Workers page. Kept in Redis
# so the web app sees what a worker pod does; without Redis it lives in this
# process only, so the web app cannot see a worker's steps then.
STEP_TTL_SECONDS = 3600
_steps_in_memory: dict[str, str] = {}


def _step_key(video_uuid: str) -> str:
    return f"worker:video-step:{video_uuid}"


def set_video_step(video_uuid: str, step: str) -> None:
    if get_redis() is None:
        _steps_in_memory[video_uuid] = step
    else:
        cache_set(_step_key(video_uuid), step, ttl=STEP_TTL_SECONDS)


def clear_video_step(video_uuid: str) -> None:
    _steps_in_memory.pop(video_uuid, None)
    cache_delete(_step_key(video_uuid))


def get_video_step(video_uuid: str) -> str | None:
    if get_redis() is None:
        return _steps_in_memory.get(video_uuid)
    return cache_get(_step_key(video_uuid))


def validate_video_init(content_type: str, size: int, filename: str) -> None:
    """Raise ValueError with a user-facing message on any rejection."""
    if content_type not in ALLOWED_VIDEO_TYPES:
        raise ValueError("Only MP4, MOV, WebM, and M4V videos are allowed")
    if size > MAX_VIDEO_FILE_SIZE:
        raise ValueError(_too_large_message())
    if not filename:
        raise ValueError("Filename is required")


def init_video_upload(
    library: "Library",
    owner: "User",
    filename: str,
    content_type: str,
    size: int,
    is_external: bool = False,
) -> tuple["Video", str]:
    """Create a Video DB row (status=uploading) and return a presigned PUT URL.

    The URL signs the staging key (``uploads/``), never the served
    ``originals/`` key: it stays valid for an hour, so a second PUT after the
    upload check must not be able to replace what customers download.
    process_video writes the bytes it checked to ``originals/``.
    """
    ext = VIDEO_EXTENSIONS.get(content_type, "mp4")
    video_uuid = str(uuid_module.uuid4())
    s3_key = f"{video_uuid}.{ext}"
    upload_path = f"photos/{owner.id}/{library.id}/uploads/{s3_key}"

    upload_url = storage.create_presigned_put_url(
        upload_path, content_type, size, expires_in=VIDEO_UPLOAD_URL_TTL_SECONDS
    )

    video = Video(
        uuid=video_uuid,
        library_id=library.id,
        s3_key=s3_key,
        original_filename=sanitize_filename(filename, fallback=f"upload.{ext}"),
        content_type=content_type,
        size=size,
        processing_status=VideoProcessingStatus.uploading,
        scan_status=ScanStatus.pending,
        is_external=is_external,
    )
    db.session.add(video)
    db.session.flush()

    write_audit_log(
        AuditLogType.video_uploaded,
        creator_id=None if is_external else owner.id,
        related_object_type="video",
        related_object_id=video.uuid,
    )
    db.session.commit()
    return video, upload_url


EXPIRE_BATCH_SIZE = 100


def upload_source_key(video: "Video") -> str:
    """Key the client PUT the video to: the staging key while it awaits the check.

    Rows from before the upload check (``clean`` by server default) were
    presigned on ``originals/`` directly.
    """
    if video.scan_status == ScanStatus.pending:
        return video.storage_path("uploads")
    return video.storage_path("originals")


def expire_unfinalized_uploads(now: datetime | None = None) -> int:
    """Hard-delete `uploading` rows whose upload URL expired more than the grace ago.

    Soft-deleted rows are included. The original object (if a PUT ever landed) is
    deleted first; if that fails the row stays and the next run tries again.
    Rows are taken in batches of EXPIRE_BATCH_SIZE with `FOR UPDATE SKIP LOCKED`
    and each batch is committed on its own: a row a finalize holds is skipped
    (it is no longer `uploading` afterwards), and a finalize that waits on this
    job's lock finds the row gone and answers 404.
    Returns the number of deleted rows.
    """
    cutoff = expired_upload_cutoff(now)

    deleted = 0
    last_id = 0
    libraries: dict[int, tuple[str, int]] = {}
    while True:
        videos = (
            db.session.execute(
                select(Video)
                .where(
                    Video.processing_status == VideoProcessingStatus.uploading,
                    Video.created_at < cutoff,
                    Video.id > last_id,
                )
                .order_by(Video.id)
                .limit(EXPIRE_BATCH_SIZE)
                .with_for_update(skip_locked=True)
                .options(selectinload(Video.library))
            )
            .scalars()
            .all()
        )
        if not videos:
            break
        last_id = videos[-1].id

        for video in videos:
            try:
                for variant in ("uploads", "originals"):
                    storage.delete_object(video.storage_path(variant))
            except Exception:
                logger.warning(
                    "Could not delete object of unfinalized video %s, retrying next run",
                    video.uuid,
                )
                continue
            library = video.library
            libraries[library.id] = (library.uuid, library.user_id)
            db.session.delete(video)
            deleted += 1

        db.session.commit()

    for library_uuid, user_id in libraries.values():
        invalidate_public_library_cache(library_uuid)
        cache_delete(f"user:storage:{user_id}")

    logger.info("Expired %d unfinalized video upload(s)", deleted)
    return deleted


def _too_large_message() -> str:
    limit_mb = MAX_VIDEO_FILE_SIZE // (1024 * 1024)
    return f"File too large (max {limit_mb} MB)"


def finalize_video_upload(video: "Video") -> None:
    """Verify the uploaded object and its real size, then enqueue processing.

    The presigned PUT URL signs the declared Content-Length, but the size is
    still read from storage here so the check does not depend on the storage
    provider enforcing that header. An object
    larger than declared or than MAX_VIDEO_FILE_SIZE is deleted and the video row
    soft-deleted (so the still valid PUT URL cannot be reused for this row).
    """
    original_path = upload_source_key(video)
    real_size = storage.get_object_size(original_path)
    if real_size is None:
        raise ValueError("Video not found in storage — upload may have failed")

    if real_size > video.size or real_size > MAX_VIDEO_FILE_SIZE:
        logger.warning(
            "Rejecting video %s: stored size %d, declared %d, max %d",
            video.uuid, real_size, video.size, MAX_VIDEO_FILE_SIZE,
        )
        try:
            storage.delete_object(original_path)
        except Exception:
            logger.exception("Could not delete oversized video object of %s", video.uuid)
        video.deleted_at = datetime.now(timezone.utc)
        db.session.commit()
        invalidate_public_library_cache(video.library.uuid)
        cache_delete(f"user:storage:{video.library.user_id}")
        if real_size > MAX_VIDEO_FILE_SIZE:
            raise ValueError(_too_large_message())
        raise ValueError("Uploaded file does not match the declared size")

    video.size = real_size
    video.processing_status = VideoProcessingStatus.processing
    db.session.commit()

    # Imported here: worker.py imports this module for the job body.
    from procrastinate.exceptions import AlreadyEnqueued
    from worker import open_for_defer, process_video_task

    open_for_defer()
    # queueing_lock: a second finalize cannot queue a duplicate while one is waiting.
    # lock: jobs of one video never run concurrently.
    try:
        process_video_task.configure(
            lock=f"video-{video.uuid}", queueing_lock=f"video-{video.uuid}"
        ).defer(video_uuid=video.uuid)
    except AlreadyEnqueued:
        # A concurrent finalize already queued the job and counted the upload.
        return
    except Exception:
        # No job exists: go back to uploading so the client can call finalize again.
        db.session.rollback()
        video.processing_status = VideoProcessingStatus.uploading
        db.session.commit()
        raise
    record_upload("video", "customer" if video.is_external else "photographer", video.size)


def process_video(video_uuid: str) -> None:
    """Download video from storage, check it, extract the thumbnail, update the DB row.

    The upload check (services.scan) runs on the downloaded file before the
    thumbnail: a rejected video is quarantined and gets no thumbnail; a clean
    one becomes ``clean`` together with ``ready``.

    Safe to run again: a video that is already ready or rejected is left alone. Errors
    propagate so the worker can retry the job; marking the video failed after
    the last attempt is the worker's job (worker.process_video_task).
    """
    from sqlalchemy import select

    video = db.session.execute(
        select(Video).where(Video.uuid == video_uuid)
    ).scalar_one_or_none()
    if video is None:
        raise ValueError(f"Video {video_uuid} not found")

    if video.deleted_at is not None:
        logger.info("Video %s is deleted; skipping processing", video_uuid)
        return

    if video.processing_status == VideoProcessingStatus.ready:
        return
    if video.scan_status == ScanStatus.rejected:
        return

    try:
        _process_video(video)
    finally:
        clear_video_step(video_uuid)


def _process_video(video: "Video") -> None:
    set_video_step(video.uuid, STEP_DOWNLOADING)
    source_path = upload_source_key(video)
    original_path = video.storage_path("originals")
    thumb_path = video.storage_path("thumbs")
    staged = source_path != original_path

    ext = video.s3_key.rsplit(".", 1)[-1]
    tmp_fd, tmp_path = tempfile.mkstemp(suffix=f".{ext}")
    try:
        # Download full video to temp file
        # Never take more than the size checked on finalize: the presigned PUT
        # URL stays valid for a while and could replace the object afterwards.
        max_bytes = min(video.size, MAX_VIDEO_FILE_SIZE)
        written = 0
        with os.fdopen(tmp_fd, "wb") as tmp:
            for chunk in storage.iter_object_chunks(source_path):
                written += len(chunk)
                if written > max_bytes:
                    raise ValueError("Video object larger than its recorded size")
                tmp.write(chunk)

        # Extract frame and probe metadata; a pending video is checked first
        set_video_step(video.uuid, STEP_PROBING)
        verdict = None
        if video.scan_status == ScanStatus.pending:
            with open(tmp_path, "rb") as fh:
                verdict = scan_video_header(fh.read(VIDEO_HEADER_BYTES), video.content_type)
            if verdict.ok:
                info = _extract_video_info(tmp_path, check=True)
                verdict = info.get("scan")
        else:
            info = _extract_video_info(tmp_path)

        if verdict is not None and not verdict.ok:
            quarantine_video(video, verdict.reason, tmp_path)
            return

        if staged:
            # Store exactly the bytes that were checked: the staging object can
            # still be replaced through its presigned URL, the served key cannot.
            with open(tmp_path, "rb") as fh:
                storage.upload_fileobj(fh, original_path, video.content_type)
    finally:
        if os.path.exists(tmp_path):
            os.unlink(tmp_path)

    pil_frame: PilImage.Image = info["frame"]

    # Resize to THUMB_SIZE for thumbnail
    thumb_img = pil_frame.copy()
    thumb_img.thumbnail((THUMB_SIZE, THUMB_SIZE))
    if thumb_img.mode != "RGB":
        thumb_img = thumb_img.convert("RGB")
    thumb_buf = io.BytesIO()
    thumb_img.save(thumb_buf, format="JPEG", quality=85)
    thumb_buf.seek(0)
    thumb_img.close()
    pil_frame.close()

    set_video_step(video.uuid, STEP_UPLOADING)
    storage.upload_fileobj(thumb_buf, thumb_path, "image/jpeg")

    set_video_step(video.uuid, STEP_SAVING)
    video.width = info.get("width")
    video.height = info.get("height")
    video.duration_ms = info.get("duration_ms")
    video.video_codec = info.get("video_codec")
    video.audio_codec = info.get("audio_codec")
    video.bitrate = info.get("bitrate")
    video.hevc_warning = bool(info.get("hevc_warning"))
    video.processing_status = VideoProcessingStatus.ready
    video.scan_status = ScanStatus.clean
    db.session.commit()

    if staged:
        try:
            storage.delete_object(source_path)
        except Exception:
            logger.warning("Could not delete the staging object of video %s", video.uuid)

    invalidate_public_library_cache(video.library.uuid)
    cache_delete(f"user:storage:{video.library.user_id}")


# Input options of every ffmpeg call (they must come before -i): read local
# files only (no http, concat or other protocols a crafted file could point to)
# and open only the allowed containers.
FFMPEG_INPUT_OPTIONS = (
    "-protocol_whitelist", "file",
    "-format_whitelist", VIDEO_FORMAT_WHITELIST,
)


def _extract_video_info(tmp_path: str, check: bool = False) -> dict:
    """Extract one frame and metadata from a video file using imageio-ffmpeg.

    With ``check`` the probe output is checked first (services.scan) and the
    result is returned under ``"scan"``; a rejected video returns only that,
    no frame is extracted. A timeout raises subprocess.TimeoutExpired, which
    is not a verdict: the job is retried.
    """
    import imageio_ffmpeg

    ffmpeg_exe = imageio_ffmpeg.get_ffmpeg_exe()

    # Parse metadata from ffmpeg -i stderr
    info_proc = subprocess.run(
        [ffmpeg_exe, *FFMPEG_INPUT_OPTIONS, "-i", tmp_path, "-hide_banner"],
        capture_output=True,
        text=True,
        timeout=VIDEO_JOB_TIMEOUT_SECONDS,
    )
    stderr = info_proc.stderr
    verdict = None
    if check:
        if info_proc.returncode < 0:
            # Killed by a signal (e.g. OOM): the output is partial, not a
            # verdict. Raise so the job is retried.
            raise RuntimeError(
                f"ffmpeg terminated by signal {-info_proc.returncode}"
            )
        verdict = scan_video_probe(stderr)
        if not verdict.ok:
            return {"scan": verdict}

    video_match = re.search(r"Video:\s+(\w+)", stderr)
    video_codec = video_match.group(1).lower() if video_match else None
    hevc_warning = video_codec in ("hevc", "h265")

    audio_match = re.search(r"Audio:\s+(\w+)", stderr)
    audio_codec = audio_match.group(1).lower() if audio_match else None

    bitrate_match = re.search(r"bitrate:\s+(\d+)\s+kb/s", stderr)
    bitrate = int(bitrate_match.group(1)) * 1000 if bitrate_match else None

    duration_match = re.search(r"Duration:\s+(\d+):(\d+):(\d+)\.(\d+)", stderr)
    duration_ms = None
    if duration_match:
        h, m, s, cs = (int(x) for x in duration_match.groups())
        duration_ms = ((h * 3600 + m * 60 + s) * 1000) + cs * 10

    # Extract frame at 1s, fall back to 0s for short clips
    frame_jpeg = _extract_frame_jpeg(ffmpeg_exe, tmp_path, seek_seconds=1)
    if not frame_jpeg:
        frame_jpeg = _extract_frame_jpeg(ffmpeg_exe, tmp_path, seek_seconds=0)
    if not frame_jpeg:
        raise ValueError("Could not extract video frame")

    pil_frame = PilImage.open(io.BytesIO(frame_jpeg)).convert("RGB")
    width, height = pil_frame.size

    return {
        "frame": pil_frame,
        "width": width,
        "height": height,
        "duration_ms": duration_ms,
        "video_codec": video_codec,
        "audio_codec": audio_codec,
        "bitrate": bitrate,
        "hevc_warning": hevc_warning,
        "scan": verdict,
    }


def _extract_frame_jpeg(ffmpeg_exe: str, tmp_path: str, seek_seconds: int) -> bytes:
    proc = subprocess.run(
        [
            ffmpeg_exe,
            "-ss", str(seek_seconds),
            *FFMPEG_INPUT_OPTIONS,
            "-i", tmp_path,
            "-vframes", "1",
            "-f", "image2",
            "-vcodec", "mjpeg",
            "pipe:1",
            "-hide_banner",
            "-loglevel", "error",
        ],
        capture_output=True,
        timeout=VIDEO_JOB_TIMEOUT_SECONDS,
    )
    return proc.stdout if proc.stdout else b""
