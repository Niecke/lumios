"""Upload quota check shared by every image and video upload endpoint."""

from flask import jsonify
from sqlalchemy import select, func, or_
from models import db, User, Library, Image, Video, VideoProcessingStatus
from services.videos import (
    stale_upload_cutoff,
    upload_expired_for_good,
    upload_url_expired,
)


def _video_counts():
    """Condition for videos that count toward the quota.

    A row still `uploading` after its presigned URL expired can no longer get
    its file, so it does not hold quota any more.
    """
    return or_(
        Video.processing_status != VideoProcessingStatus.uploading,
        Video.created_at >= stale_upload_cutoff(),
    )


def check_upload_allowed(
    owner: User, library: Library, incoming_size: int, is_external: bool = False
):
    """Return an error response tuple if the upload does not fit, else None.

    Images and videos both count toward the library media limit and the owner's
    storage cap. The upload is rejected if it would push storage over the cap.
    """
    limits = owner.effective_limits

    # TODO: rename max_images_per_library to max_media in a later release
    current_count = (
        db.session.scalar(
            select(func.count(Image.id)).where(
                Image.library_id == library.id, Image.deleted_at.is_(None)
            )
        )
        or 0
    ) + (
        db.session.scalar(
            select(func.count(Video.id)).where(
                Video.library_id == library.id,
                Video.deleted_at.is_(None),
                _video_counts(),
            )
        )
        or 0
    )

    if current_count >= limits["max_images_per_library"]:
        return (
            jsonify(
                {
                    "error": f"Media limit reached ({limits['max_images_per_library']}) for this library."
                }
            ),
            422,
        )

    image_storage = (
        db.session.scalar(
            select(func.coalesce(func.sum(Image.size), 0))
            .join(Image.library)
            .where(
                Library.user_id == owner.id,
                Image.deleted_at.is_(None),
                Library.deleted_at.is_(None),
            )
        )
        or 0
    )
    video_storage = (
        db.session.scalar(
            select(func.coalesce(func.sum(Video.size), 0))
            .join(Video.library)
            .where(
                Library.user_id == owner.id,
                Video.deleted_at.is_(None),
                Library.deleted_at.is_(None),
                _video_counts(),
            )
        )
        or 0
    )

    if image_storage + video_storage + incoming_size > limits["max_storage_bytes"]:
        limit_mb = limits["max_storage_bytes"] // (1024 * 1024)
        target = "this library" if is_external else "your subscription"
        return (
            jsonify({"error": f"Storage limit reached ({limit_mb} MB) for {target}."}),
            422,
        )

    return None


def check_finalize_allowed(owner: User, library: Library, video: Video):
    """Return an error response tuple if this `uploading` video may not be finalized.

    Past URL TTL + grace the row is as good as deleted (404). Between TTL and
    TTL + grace the row no longer holds quota (see _video_counts), so the quota
    is checked again for its size: otherwise a stale row would free its space
    for a new upload and then count again once finalized.
    """
    if upload_expired_for_good(video):
        return jsonify({"error": "Video not found"}), 404
    if upload_url_expired(video):
        return check_upload_allowed(
            owner, library, video.size, is_external=video.is_external
        )
    return None
