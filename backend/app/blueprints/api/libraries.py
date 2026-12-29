from flask import Blueprint, request, jsonify, g, current_app, Response
from security import require_api_auth, require_api_role
from models import (
    db,
    User,
    Library,
    Image,
    ImageProcessingStatus,
    AuditLogType,
    GALLERY_PASSWORD_MIN_LENGTH,
    GALLERY_PASSWORD_MAX_LENGTH,
)
from services.audit import write_audit_log
from sqlalchemy import select, func
from datetime import datetime, timezone
import hashlib
import io
import secrets
import threading
from PIL import Image as PilImage
from services import storage
from services.covers import cover_url
from config import (
    WATERMARK_PREVIEW_CACHE_MAX_BYTES,
    WATERMARK_PREVIEW_CACHE_MAX_PER_LIBRARY,
)
from services.redis_client import cache_get_bytes, cache_set_bytes_capped, invalidate_public_library_cache
from services.images import (
    _build_placeholder_image,
    _create_watermarked_preview,
    _load_library_logo,
    abort_watermark_run,
    enqueue_apply_library_watermark,
    ImageTooLargeError,
    invalidate_watermark_previews,
    open_checked,
    pixel_limit_message,
    start_library_watermark_run,
    WATERMARK_LOGO_MAX_BYTES,
    WATERMARK_LOGO_MAGIC,
)

libraries_api = Blueprint("libraries_api", __name__, url_prefix="/libraries")

MAX_NAME_LENGTH = 255


PAGE_SIZE_DEFAULT = 20
PAGE_SIZE_MAX = 100


@libraries_api.route("", methods=["GET"])
@require_api_auth
@require_api_role("photographer")
def list_libraries():
    user_id = int(g.token_payload["sub"])

    page = max(1, request.args.get("page", 1, type=int))
    page_size = min(
        PAGE_SIZE_MAX, max(1, request.args.get("page_size", PAGE_SIZE_DEFAULT, type=int))
    )

    total = db.session.scalar(
        select(func.count(Library.id)).where(
            Library.user_id == user_id, Library.deleted_at.is_(None)
        )
    ) or 0

    libraries = (
        db.session.execute(
            select(Library)
            .where(Library.user_id == user_id, Library.deleted_at.is_(None))
            .order_by(Library.created_at.desc())
            .offset((page - 1) * page_size)
            .limit(page_size)
        )
        .scalars()
        .all()
    )
    user = db.session.get(User, user_id)
    return jsonify(
        {
            "libraries": [
                {**lib.to_dict(), "cover_url": cover_url(lib)} for lib in libraries
            ],
            "total": total,
            "page": page,
            "page_size": page_size,
            "has_more": page * page_size < total,
            "max_libraries": user.effective_limits["max_libraries"] if user else None,
        }
    )


@libraries_api.route("", methods=["POST"])
@require_api_auth
@require_api_role("photographer")
def create_library():
    user_id = int(g.token_payload["sub"])
    user = db.session.get(User, user_id)
    if user is None:
        return jsonify({"error": "User not found"}), 404

    data = request.get_json(silent=True) or {}
    name = (data.get("name") or "").strip()
    if not name:
        return jsonify({"error": "name is required"}), 400
    if len(name) > MAX_NAME_LENGTH:
        return (
            jsonify({"error": f"name must be {MAX_NAME_LENGTH} characters or fewer"}),
            400,
        )

    current_count = db.session.execute(
        select(db.func.count())
        .select_from(Library)
        .where(
            Library.user_id == user_id,
            Library.deleted_at.is_(None),
        )
    ).scalar()

    limits = user.effective_limits
    if current_count >= limits["max_libraries"]:
        return (
            jsonify(
                {
                    "error": f"Library limit reached ({limits['max_libraries']}). Delete an existing library to create a new one."
                }
            ),
            422,
        )

    library = Library(user_id=user_id, name=name)
    db.session.add(library)
    db.session.flush()
    write_audit_log(
        AuditLogType.library_created,
        creator_id=user_id,
        related_object_type="library",
        related_object_id=library.uuid,
    )
    db.session.commit()
    return jsonify(library.to_dict()), 201


@libraries_api.route("/uuid/<library_uuid>", methods=["GET"])
@require_api_auth
@require_api_role("photographer")
def get_library_by_uuid(library_uuid: str):
    user_id = int(g.token_payload["sub"])
    library = db.session.execute(
        select(Library).where(
            Library.uuid == library_uuid,
            Library.user_id == user_id,
            Library.deleted_at.is_(None),
        )
    ).scalar_one_or_none()
    if library is None:
        return jsonify({"error": "Library not found"}), 404
    return jsonify(library.to_dict())


@libraries_api.route("/<int:library_id>", methods=["PATCH"])
@require_api_auth
@require_api_role("photographer")
def update_library(library_id: int):
    user_id = int(g.token_payload["sub"])
    library = db.session.execute(
        select(Library).where(
            Library.id == library_id,
            Library.user_id == user_id,
            Library.deleted_at.is_(None),
        )
    ).scalar_one_or_none()
    if library is None:
        return jsonify({"error": "Library not found"}), 404

    data = request.get_json(silent=True) or {}

    if "name" in data:
        name = (data.get("name") or "").strip()
        if not name:
            return jsonify({"error": "name must not be empty"}), 400
        if len(name) > MAX_NAME_LENGTH:
            return (
                jsonify(
                    {"error": f"name must be {MAX_NAME_LENGTH} characters or fewer"}
                ),
                400,
            )
        library.name = name

    if "use_original_as_preview" in data:
        value = data["use_original_as_preview"]
        if not isinstance(value, bool):
            return jsonify({"error": "use_original_as_preview must be a boolean"}), 400
        library.use_original_as_preview = value

    if "download_enabled" in data:
        value = data["download_enabled"]
        if not isinstance(value, bool):
            return jsonify({"error": "download_enabled must be a boolean"}), 400
        library.download_enabled = value

    if "is_private" in data:
        value = data["is_private"]
        if not isinstance(value, bool):
            return jsonify({"error": "is_private must be a boolean"}), 400
        library.is_private = value

    if "public_upload_enabled" in data:
        value = data["public_upload_enabled"]
        if not isinstance(value, bool):
            return jsonify({"error": "public_upload_enabled must be a boolean"}), 400
        library.public_upload_enabled = value

    if "password" in data:
        password = data["password"]
        if password is not None:
            if not isinstance(password, str):
                return jsonify({"error": "password must be a string or null"}), 400
            password = password.strip()
            if not (
                GALLERY_PASSWORD_MIN_LENGTH
                <= len(password)
                <= GALLERY_PASSWORD_MAX_LENGTH
            ):
                error = (
                    f"Gallery password must be between {GALLERY_PASSWORD_MIN_LENGTH}"
                    f" and {GALLERY_PASSWORD_MAX_LENGTH} characters"
                )
                return jsonify({"error": error}), 400
        library.set_password(password)

    if "watermark_scale" in data:
        scale = data["watermark_scale"]
        if not isinstance(scale, (int, float)) or not (0.05 <= float(scale) <= 0.50):
            return (
                jsonify({"error": "watermark_scale must be between 0.05 and 0.50"}),
                400,
            )
        library.watermark_scale = float(scale)

    if "watermark_position" in data:
        if data["watermark_position"] not in VALID_WATERMARK_POSITIONS:
            return jsonify({"error": "invalid watermark_position"}), 400
        library.watermark_position = data["watermark_position"]

    write_audit_log(
        AuditLogType.library_edited,
        creator_id=user_id,
        related_object_type="library",
        related_object_id=library.uuid,
    )
    db.session.commit()
    invalidate_public_library_cache(library.uuid)
    return jsonify(library.to_dict())


VALID_WATERMARK_POSITIONS = {
    "bottom_right",
    "bottom_left",
    "top_right",
    "top_left",
    "center",
}


@libraries_api.route("/<int:library_id>/watermark", methods=["POST"])
@require_api_auth
@require_api_role("photographer")
def upload_watermark(library_id: int):
    user_id = int(g.token_payload["sub"])
    library = db.session.execute(
        select(Library).where(
            Library.id == library_id,
            Library.user_id == user_id,
            Library.deleted_at.is_(None),
        )
    ).scalar_one_or_none()
    if library is None:
        return jsonify({"error": "Library not found"}), 404

    if "file" not in request.files:
        return jsonify({"error": "No file provided"}), 400
    file = request.files["file"]
    if not file.filename:
        return jsonify({"error": "No file selected"}), 400

    content_type = file.content_type or ""
    if content_type != "image/png":
        return jsonify({"error": "Watermark must be a PNG image"}), 415

    file_data = file.read()
    if len(file_data) > WATERMARK_LOGO_MAX_BYTES:
        return jsonify({"error": "Watermark file too large (max 5 MB)"}), 413
    if not file_data.startswith(WATERMARK_LOGO_MAGIC):
        return jsonify({"error": "File content does not match its declared type"}), 415

    try:
        # Rejects a logo above the pixel limit from its header, before any decode
        logo = open_checked(file_data)
        logo.verify()
    except ImageTooLargeError:
        return jsonify({"error": pixel_limit_message("Watermark")}), 413
    except Exception:
        return jsonify({"error": "File is not a valid PNG image"}), 415

    # A fresh key per upload doubles as the logo version of the preview URL and cache key
    gcs_key = f"watermarks/{user_id}/{library_id}/watermark-{secrets.token_hex(4)}.png"
    old_key = library.watermark_gcs_key
    try:
        storage.upload_fileobj(io.BytesIO(file_data), gcs_key, "image/png")
    except Exception:
        current_app.logger.exception("Object storage upload failed for watermark key=%s", gcs_key)
        return jsonify({"error": "Storage error. Please try again."}), 502

    library.watermark_gcs_key = gcs_key
    if library.watermark_scale is None:
        library.watermark_scale = 0.2
    if library.watermark_position is None:
        library.watermark_position = "bottom_right"
    db.session.commit()
    if old_key and old_key != gcs_key:
        try:
            storage.delete_object(old_key)
        except Exception:
            current_app.logger.warning(
                "Failed to delete replaced watermark from object storage key=%s", old_key
            )
    invalidate_watermark_previews(library.id)
    return jsonify(library.to_dict()), 200


@libraries_api.route("/<int:library_id>/watermark", methods=["DELETE"])
@require_api_auth
@require_api_role("photographer")
def delete_watermark(library_id: int):
    user_id = int(g.token_payload["sub"])
    library = db.session.execute(
        select(Library).where(
            Library.id == library_id,
            Library.user_id == user_id,
            Library.deleted_at.is_(None),
        )
    ).scalar_one_or_none()
    if library is None:
        return jsonify({"error": "Library not found"}), 404

    if library.watermark_gcs_key:
        try:
            storage.delete_object(library.watermark_gcs_key)
        except Exception:
            current_app.logger.warning(
                "Failed to delete watermark from object storage key=%s", library.watermark_gcs_key
            )
        library.watermark_gcs_key = None
        db.session.commit()
    invalidate_watermark_previews(library.id)
    return jsonify(library.to_dict()), 200


WATERMARK_PREVIEW_CACHE_TTL = 3600
WATERMARK_PREVIEW_CACHE_CONTROL = "private, max-age=60"
# One uncached watermark preview render per process (see watermark_preview).
_PREVIEW_RENDER_SLOT = threading.BoundedSemaphore(1)


def _preview_response(preview_bytes: bytes) -> Response:
    """JPEG response with a content-hash ETag; 304 when If-None-Match matches."""
    digest = hashlib.sha256(preview_bytes).hexdigest()[:16]
    headers = {"ETag": f'"{digest}"', "Cache-Control": WATERMARK_PREVIEW_CACHE_CONTROL}
    if request.if_none_match.contains_weak(digest):
        return Response(status=304, headers=headers)
    return Response(preview_bytes, mimetype="image/jpeg", headers=headers)


@libraries_api.route("/<int:library_id>/watermark/preview", methods=["GET"])
@require_api_auth
@require_api_role("photographer")
def watermark_preview(library_id: int):
    user_id = int(g.token_payload["sub"])
    library = db.session.execute(
        select(Library).where(
            Library.id == library_id,
            Library.user_id == user_id,
            Library.deleted_at.is_(None),
        )
    ).scalar_one_or_none()
    if library is None:
        return jsonify({"error": "Library not found"}), 404

    if not library.watermark_gcs_key:
        return jsonify({"error": "No watermark logo configured for this library"}), 400

    try:
        scale = float(request.args.get("scale", library.watermark_scale or 0.2))
        scale = round(max(0.05, min(0.50, scale)), 2)
    except (TypeError, ValueError):
        return jsonify({"error": "Invalid scale parameter"}), 400

    position = request.args.get(
        "position", library.watermark_position or "bottom_right"
    )
    if position not in VALID_WATERMARK_POSITIONS:
        return jsonify({"error": "Invalid position parameter"}), 400

    sample_image = (
        db.session.execute(
            select(Image)
            .where(
                Image.library_id == library_id,
                Image.deleted_at.is_(None),
                Image.processing_status == ImageProcessingStatus.ready,
            )
            .order_by(Image.created_at.desc())
        )
        .scalars()
        .first()
    )

    sample_ref = str(sample_image.uuid) if sample_image is not None else "placeholder"
    logo_ref = hashlib.sha256(library.watermark_gcs_key.encode()).hexdigest()[:8]
    cache_key = f"watermark_preview:{library_id}:{sample_ref}:{logo_ref}:{scale:.2f}:{position}"
    preview_bytes = cache_get_bytes(cache_key)
    if preview_bytes is not None:
        return _preview_response(preview_bytes)

    # Decoding a full original takes several hundred MiB (64 MP limit). Gunicorn runs several
    # threads per process, so render one uncached preview at a time per process
    # to keep parallel slider requests from pushing the pod past its memory limit.
    with _PREVIEW_RENDER_SLOT:
        # A request that waited for the slot may find the same preview rendered meanwhile.
        preview_bytes = cache_get_bytes(cache_key)
        if preview_bytes is not None:
            return _preview_response(preview_bytes)

        if sample_image is not None:
            try:
                original_data = storage.get_object_bytes(sample_image.storage_path("originals", user_id=user_id))
            except Exception:
                current_app.logger.exception(
                    "Failed to fetch sample image for watermark preview, library=%s", library_id
                )
                return jsonify({"error": "Could not load sample photo"}), 502

            try:
                pil_img = PilImage.open(io.BytesIO(original_data))
            except Exception:
                return jsonify({"error": "Could not open sample photo"}), 502
        else:
            pil_img = _build_placeholder_image()

        logo = _load_library_logo(library)
        if logo is None:
            return jsonify({"error": "Could not load watermark logo"}), 502

        preview_buf = _create_watermarked_preview(
            pil_img,
            logo=logo,
            logo_scale=scale,
            logo_position=position,
        )
        logo.close()
        pil_img.close()

        preview_bytes = preview_buf.getvalue()
        # Cache before releasing the slot so the next waiting request finds it.
        if len(preview_bytes) <= WATERMARK_PREVIEW_CACHE_MAX_BYTES:
            cache_set_bytes_capped(
                cache_key,
                preview_bytes,
                index_key=f"watermark_preview:{library_id}:index",
                max_entries=WATERMARK_PREVIEW_CACHE_MAX_PER_LIBRARY,
                ttl=WATERMARK_PREVIEW_CACHE_TTL,
            )
    return _preview_response(preview_bytes)


@libraries_api.route("/<int:library_id>/watermark/apply", methods=["POST"])
@require_api_auth
@require_api_role("photographer")
def apply_watermark(library_id: int):
    """Start a background run that rewrites the previews of every photo.

    Returns 202 with the run's progress; 409 while another run is active.
    """
    user_id = int(g.token_payload["sub"])
    library = db.session.execute(
        select(Library).where(
            Library.id == library_id,
            Library.user_id == user_id,
            Library.deleted_at.is_(None),
        )
    ).scalar_one_or_none()
    if library is None:
        return jsonify({"error": "Library not found"}), 404

    state = start_library_watermark_run(library)
    if state is None:
        return (
            jsonify(
                {
                    "error": "A watermark run is already in progress",
                    "watermark_run": library.watermark_run_state(),
                }
            ),
            409,
        )

    run_id = library.watermark_run_id
    if not enqueue_apply_library_watermark(library.id, run_id):
        abort_watermark_run(library.id, run_id)
        return jsonify({"error": "Could not start the watermark run. Please try again."}), 503

    invalidate_watermark_previews(library.id)
    return jsonify({"watermark_run": state}), 202


@libraries_api.route("/<int:library_id>", methods=["DELETE"])
@require_api_auth
@require_api_role("photographer")
def delete_library(library_id: int):
    user_id = int(g.token_payload["sub"])
    library = db.session.execute(
        select(Library).where(
            Library.id == library_id,
            Library.user_id == user_id,
            Library.deleted_at.is_(None),
        )
    ).scalar_one_or_none()
    if library is None:
        return jsonify({"error": "Library not found"}), 404

    library.deleted_at = datetime.now(timezone.utc)
    write_audit_log(
        AuditLogType.library_deleted,
        creator_id=user_id,
        related_object_type="library",
        related_object_id=library.uuid,
    )
    db.session.commit()
    invalidate_public_library_cache(library.uuid)
    return "", 204
