from flask import Blueprint, request, jsonify, g, current_app
from security import require_api_auth, require_api_role
from models import (
    db,
    User,
    Library,
    Image,
    ImageProcessingStatus,
    ScanStatus,
    Video,
    VideoProcessingStatus,
    AuditLogType,
)
from services.audit import write_audit_log
from sqlalchemy import select, func, literal, union_all
from datetime import datetime, timezone
from services import storage
from services.covers import enqueue_library_cover
from services.quota import check_upload_allowed
from services.redis_client import cache_delete, invalidate_public_library_cache
from services.images import (
    invalidate_watermark_previews,
    validate_upload,
    process_and_store_image,
)


images_api = Blueprint("images_api", __name__, url_prefix="/libraries")


def _get_library(library_id: int, user_id: int) -> Library | None:
    return db.session.execute(
        select(Library).where(
            Library.id == library_id,
            Library.user_id == user_id,
            Library.deleted_at.is_(None),
        )
    ).scalar_one_or_none()


PAGE_SIZE_DEFAULT = 20
PAGE_SIZE_MAX = 50


def _photo_variants(image: Image) -> tuple[str, ...]:
    """Variants whose URLs the photographer gets: previews and thumbs only once they exist.

    A photo rejected by the upload check has none (its objects are deleted, the
    original sits in quarantine/).
    """
    if image.scan_status == ScanStatus.rejected:
        return ()
    if image.processing_status == ImageProcessingStatus.ready:
        return ("originals", "previews", "thumbs")
    return ("originals",)


def _photo_dict(image: Image, user_id: int, urls: dict | None = None) -> dict:
    """Photo as the photographer sees it: preview and thumbnail only once they exist.

    *urls* is a ``storage.presign_many`` result that holds this photo's URLs; without it
    each URL is presigned on its own.
    """

    def url(variant: str) -> str:
        path = image.storage_path(variant, user_id=user_id)
        return urls[(path, None)] if urls is not None else storage.get_presigned_url(path)

    variants = _photo_variants(image)
    return image.to_dict(
        original_url=url("originals") if "originals" in variants else None,
        preview_url=url("previews") if "previews" in variants else None,
        thumb_url=url("thumbs") if "thumbs" in variants else None,
    )


def _media_count(library_id: int) -> int:
    """Total non-deleted images + videos for a library."""
    img = db.session.scalar(
        select(func.count(Image.id)).where(Image.library_id == library_id, Image.deleted_at.is_(None))
    ) or 0
    vid = db.session.scalar(
        select(func.count(Video.id)).where(Video.library_id == library_id, Video.deleted_at.is_(None))
    ) or 0
    return img + vid


def _media_page(library_id: int, offset: int, limit: int) -> list:
    """Return a page of Image/Video objects sorted by created_at desc (union query)."""
    image_q = select(
        Image.id.label("id"),
        literal("photo").label("media_type"),
        Image.created_at.label("created_at"),
    ).where(Image.library_id == library_id, Image.deleted_at.is_(None))

    video_q = select(
        Video.id.label("id"),
        literal("video").label("media_type"),
        Video.created_at.label("created_at"),
    ).where(Video.library_id == library_id, Video.deleted_at.is_(None))

    combined = union_all(image_q, video_q).subquery()
    rows = db.session.execute(
        select(combined.c.id, combined.c.media_type)
        .order_by(combined.c.created_at.desc())
        .offset(offset)
        .limit(limit)
    ).all()

    photo_ids = [r.id for r in rows if r.media_type == "photo"]
    video_ids = [r.id for r in rows if r.media_type == "video"]

    images_by_id = {}
    if photo_ids:
        images_by_id = {
            img.id: img
            for img in db.session.execute(select(Image).where(Image.id.in_(photo_ids))).scalars()
        }
    videos_by_id = {}
    if video_ids:
        videos_by_id = {
            v.id: v
            for v in db.session.execute(select(Video).where(Video.id.in_(video_ids))).scalars()
        }

    result = []
    for row in rows:
        if row.media_type == "photo":
            obj = images_by_id.get(row.id)
        else:
            obj = videos_by_id.get(row.id)
        if obj is not None:
            result.append((row.media_type, obj))
    return result


@images_api.route("/<int:library_id>/images", methods=["GET"])
@require_api_auth
@require_api_role("photographer")
def list_images(library_id: int):
    user_id = int(g.token_payload["sub"])
    library = _get_library(library_id, user_id)
    if library is None:
        return jsonify({"error": "Library not found"}), 404

    page = max(1, request.args.get("page", 1, type=int))
    page_size = min(
        PAGE_SIZE_MAX,
        max(1, request.args.get("page_size", PAGE_SIZE_DEFAULT, type=int)),
    )

    user = db.session.get(User, user_id)
    total = _media_count(library_id)
    items = _media_page(library_id, (page - 1) * page_size, page_size)

    # Collect every URL of the page first: one cache MGET + one pipelined write.
    requests = []
    for media_type, obj in items:
        if media_type == "photo":
            variants = _photo_variants(obj)
        elif obj.processing_status == VideoProcessingStatus.ready:
            variants = ("originals", "thumbs")
        else:
            continue
        requests.extend((obj.storage_path(v, user_id=user_id), None) for v in variants)
    urls = storage.presign_many(requests)

    def url(obj, variant):
        return urls[(obj.storage_path(variant, user_id=user_id), None)]

    media_dicts = []
    for media_type, obj in items:
        if media_type == "photo":
            media_dicts.append(_photo_dict(obj, user_id, urls))
        else:
            orig_url = thumb_url = None
            if obj.processing_status == VideoProcessingStatus.ready:
                orig_url = url(obj, "originals")
                thumb_url = url(obj, "thumbs")
            media_dicts.append(obj.to_dict(original_url=orig_url, thumb_url=thumb_url))

    return jsonify(
        {
            "images": media_dicts,
            "total": total,
            "page": page,
            "page_size": page_size,
            "has_more": page * page_size < total,
            "max_images_per_library": (
                user.effective_limits["max_images_per_library"] if user else None
            ),
        }
    )


@images_api.route("/<int:library_id>/images", methods=["POST"])
@require_api_auth
@require_api_role("photographer")
def upload_image(library_id: int):
    user_id = int(g.token_payload["sub"])
    library = _get_library(library_id, user_id)
    if library is None:
        return jsonify({"error": "Library not found"}), 404

    user = db.session.get(User, user_id)
    if user is None:
        return jsonify({"error": "User not found"}), 404

    if "file" not in request.files:
        return jsonify({"error": "No file provided"}), 400

    file = request.files["file"]
    if not file.filename:
        return jsonify({"error": "No file selected"}), 400

    content_type = file.content_type or ""
    file_data = file.read()

    try:
        validate_upload(file_data, content_type)
    except ValueError as exc:
        msg = str(exc)
        if "Only JPEG" in msg:
            return jsonify({"error": msg}), 415
        if "too large" in msg:
            return jsonify({"error": msg}), 413
        return jsonify({"error": msg}), 415

    err = check_upload_allowed(user, library, len(file_data), is_external=False)
    if err:
        return err

    try:
        image = process_and_store_image(
            library, user, file_data, file.filename, content_type, is_external=False
        )
    except Exception:
        current_app.logger.exception("Object storage upload failed for library=%s", library_id)
        return jsonify({"error": "Storage error. Please try again."}), 502

    return jsonify(_photo_dict(image, user_id)), 201


@images_api.route("/<int:library_id>/images/<int:image_id>", methods=["GET"])
@require_api_auth
@require_api_role("photographer")
def get_image(library_id: int, image_id: int):
    """One photo with its processing status (the upload widget waits for its preview)."""
    user_id = int(g.token_payload["sub"])
    library = _get_library(library_id, user_id)
    if library is None:
        return jsonify({"error": "Library not found"}), 404

    image = db.session.execute(
        select(Image).where(
            Image.id == image_id,
            Image.library_id == library_id,
            Image.deleted_at.is_(None),
        )
    ).scalar_one_or_none()
    if image is None:
        return jsonify({"error": "Image not found"}), 404
    return jsonify(_photo_dict(image, user_id))


@images_api.route("/<int:library_id>/images/<int:image_id>", methods=["DELETE"])
@require_api_auth
@require_api_role("photographer")
def delete_image(library_id: int, image_id: int):
    user_id = int(g.token_payload["sub"])
    library = _get_library(library_id, user_id)
    if library is None:
        return jsonify({"error": "Library not found"}), 404

    image = db.session.execute(
        select(Image).where(
            Image.id == image_id,
            Image.library_id == library_id,
            Image.deleted_at.is_(None),
        )
    ).scalar_one_or_none()
    if image is None:
        return jsonify({"error": "Image not found"}), 404

    image.deleted_at = datetime.now(timezone.utc)
    write_audit_log(
        AuditLogType.picture_deleted,
        creator_id=user_id,
        related_object_type="image",
        related_object_id=image.uuid,
    )
    db.session.commit()
    invalidate_public_library_cache(library.uuid)
    invalidate_watermark_previews(library.id)
    cache_delete(f"user:storage:{user_id}")
    enqueue_library_cover(library.id)
    return "", 204
