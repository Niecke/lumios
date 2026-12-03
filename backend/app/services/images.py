"""Image processing service — shared between authenticated and public upload paths."""

from __future__ import annotations

import io
import logging
import os
import uuid as uuid_module
import zlib
from datetime import datetime, timezone

from flask import current_app
from PIL import Image as PilImage, ImageDraw, ImageFont, ImageOps
from procrastinate.exceptions import AlreadyEnqueued
from sqlalchemy import func, select, update

import piexif

from models import db, Image, ImageProcessingStatus, Library, AuditLogType, ScanStatus
from services.audit import write_audit_log
from services import storage
from services.storage import sanitize_filename
from services.covers import enqueue_library_cover
from services.metrics import record_upload
from services.redis_client import cache_delete, cache_delete_indexed, invalidate_public_library_cache

logger = logging.getLogger(__name__)

# Type-only imports to avoid circular dependency at runtime
from typing import TYPE_CHECKING
if TYPE_CHECKING:
    from models import User

_DEJAVU_FONT = os.path.join(
    os.path.dirname(os.path.dirname(os.path.abspath(__file__))),
    "fonts", "DejaVuSans-Bold.ttf",
)

ALLOWED_CONTENT_TYPES = {"image/jpeg", "image/png", "image/webp"}
MAX_FILE_SIZE = 20 * 1024 * 1024  # 20 MB
THUMB_SIZE = 600  # longest side in pixels
# Largest accepted image (width * height), checked from the header before any
# pixel is decoded. 64 MP leaves room for 61 MP full-frame bodies (9504x6336).
# The photo worker decodes an accepted photo in full, so this also bounds its
# memory (see process_photo and charts/lumios/values.yaml).
MAX_IMAGE_PIXELS = 64_000_000
# Every later Image.open in the process raises DecompressionBombError above
# twice this (and warns above it) instead of Pillow's default of about 179 MP.
PilImage.MAX_IMAGE_PIXELS = MAX_IMAGE_PIXELS
PREVIEW_MAX_BYTES = 10 * 1024 * 1024  # 10 MB
WATERMARK_TEXT = "lumios.at"
WATERMARK_OPACITY = 80  # 0-255
WATERMARK_LOGO_MAX_BYTES = 5 * 1024 * 1024  # 5 MB max for logo PNG uploads
WATERMARK_LOGO_MAGIC = b"\x89PNG\r\n\x1a\n"

# Magic byte signatures for allowed image formats
MAGIC_BYTES = {
    "image/jpeg": b"\xff\xd8\xff",
    "image/png": b"\x89PNG\r\n\x1a\n",
    "image/webp": b"RIFF",
}

# File extension per allowed content type
EXTENSIONS = {"image/jpeg": "jpg", "image/png": "png", "image/webp": "webp"}

PREVIEW_MAX_PX = 2048  # max longest side of the preview, scaled before watermarking
PREVIEW_QUALITY = 85  # JPEG quality of the first preview encode

# EXIF Orientation values that rotate by 90/270 degrees (width and height swap)
_ORIENTATION_SWAPS_AXES = frozenset({5, 6, 7, 8})


def invalidate_watermark_previews(library_id: int) -> None:
    """Drop all cached watermark previews (and their index) of a library."""
    cache_delete_indexed(f"watermark_preview:{library_id}:index")


class ImageTooLargeError(ValueError):
    """The image has more pixels than MAX_IMAGE_PIXELS."""


def pixel_limit_message(subject: str = "Image") -> str:
    """User-facing rejection message; contains "too large" so the routes answer 413."""
    return f"{subject} dimensions too large (max {MAX_IMAGE_PIXELS // 1_000_000} megapixels)"


def check_pixel_limit(img: PilImage.Image) -> None:
    """Raise ImageTooLargeError when an opened (not yet decoded) image is too large.

    Image.open reads only the header, so img.size is known without decoding pixels.
    """
    w, h = img.size
    if w * h > MAX_IMAGE_PIXELS:
        raise ImageTooLargeError(pixel_limit_message())


def open_checked(data: bytes) -> PilImage.Image:
    """Open image bytes lazily and enforce the pixel limit before any decode.

    Raises ImageTooLargeError above the limit (also when Pillow's own
    DecompressionBombError fires while reading the header); other errors of
    Image.open propagate unchanged.
    """
    try:
        img = PilImage.open(io.BytesIO(data))
    except PilImage.DecompressionBombError:
        raise ImageTooLargeError(pixel_limit_message())
    try:
        check_pixel_limit(img)
    except ImageTooLargeError:
        img.close()
        raise
    return img


def validate_upload(file_data: bytes, content_type: str) -> None:
    """Raise ValueError with a user-facing message on any rejection."""
    if content_type not in ALLOWED_CONTENT_TYPES:
        raise ValueError("Only JPEG, PNG, and WebP images are allowed")
    if len(file_data) > MAX_FILE_SIZE:
        raise ValueError("File too large (max 20 MB)")
    expected_magic = MAGIC_BYTES[content_type]
    if not file_data.startswith(expected_magic):
        raise ValueError("File content does not match its declared type")
    if content_type == "image/webp" and file_data[8:12] != b"WEBP":
        raise ValueError("File content does not match its declared type")
    try:
        img = open_checked(file_data)
    except ImageTooLargeError:
        raise
    except Exception:
        raise ValueError("File is not a valid image")
    try:
        img.verify()
    except PilImage.DecompressionBombError:
        raise ImageTooLargeError(pixel_limit_message())
    except Exception:
        raise ValueError("File is not a valid image")
    if content_type in _STRIPPERS:
        # Fail closed: a file whose metadata cannot be removed is not stored
        strip = _STRIPPERS[content_type]
        try:
            strip(file_data)
        except ValueError:
            raise ValueError("File is not a valid image")


# JPEG markers kept as they are needed to render the image: SOF0-3/5-7/9-11/13-15,
# DHT, DAC, DQT, DNL, DRI, EXP, APP0 (JFIF) and APP14 (Adobe colour transform)
_JPEG_KEEP_MARKERS = frozenset(
    {0xC0, 0xC1, 0xC2, 0xC3, 0xC5, 0xC6, 0xC7, 0xC9, 0xCA, 0xCB, 0xCD, 0xCE, 0xCF}
    | {0xC4, 0xCC, 0xDB, 0xDC, 0xDD, 0xDF, 0xE0, 0xEE}
)
_JPEG_APP1 = 0xE1
_JPEG_APP2 = 0xE2
_JPEG_SOS = 0xDA
_JPEG_EOI = 0xD9


def _strip_jpeg_metadata(file_data: bytes) -> bytes:
    """Rewrite a JPEG with an allowlist of segments, keeping only the EXIF Orientation.

    Kept: image structure segments, JFIF (APP0), ICC profile (APP2), Adobe (APP14)
    and an EXIF APP1 holding only the Orientation tag. Everything else (other EXIF
    data, thumbnail, XMP, IPTC, comments, other APPn) is dropped.

    Data after the first EOI following the scan is truncated. Raises ValueError
    when the segment structure cannot be parsed (or there is no EOI), so the
    caller rejects the upload instead of storing metadata unchanged.
    """
    n = len(file_data)
    if n < 4 or file_data[:2] != b"\xff\xd8":
        raise ValueError("Not a complete JPEG file")

    out = [b"\xff\xd8"]
    pos = 2
    seen_sos = False
    while True:
        if pos + 2 > n or file_data[pos] != 0xFF:
            raise ValueError("Malformed JPEG marker")
        while pos + 1 < n and file_data[pos + 1] == 0xFF:  # fill bytes
            pos += 1
        if pos + 2 > n:
            raise ValueError("Malformed JPEG marker")
        marker = file_data[pos + 1]
        pos += 2
        if marker == _JPEG_EOI:
            # Anything after this first EOI (second image of an MPO / gain map,
            # motion photo trailer, padding) is dropped
            if not seen_sos:
                raise ValueError("Unexpected end of JPEG")
            out.append(b"\xff\xd9")
            return b"".join(out)
        if marker in (0x00, 0x01, 0xD8) or 0xD0 <= marker <= 0xD7:
            raise ValueError("Unexpected JPEG marker")
        if pos + 2 > n:
            raise ValueError("Truncated JPEG segment")
        length = int.from_bytes(file_data[pos:pos + 2], "big")
        end = pos + length
        if length < 2 or end > n:
            raise ValueError("Malformed JPEG segment length")
        payload = file_data[pos + 2:end]

        if marker == _JPEG_SOS:
            # Header and entropy-coded data up to the next real marker, verbatim
            scan_end = end
            while True:
                idx = file_data.find(b"\xff", scan_end)
                if idx == -1 or idx + 1 >= n:
                    raise ValueError("Truncated JPEG scan")
                nxt = file_data[idx + 1]
                if nxt == 0x00 or 0xD0 <= nxt <= 0xD7:
                    scan_end = idx + 2
                    continue
                scan_end = idx
                break
            out.append(file_data[pos - 2:scan_end])
            seen_sos = True
            pos = scan_end
            continue

        if marker in _JPEG_KEEP_MARKERS:
            out.append(file_data[pos - 2:end])
        elif marker == _JPEG_APP2 and payload.startswith(b"ICC_PROFILE\x00"):
            out.append(file_data[pos - 2:end])
        elif marker == _JPEG_APP1 and payload.startswith(b"Exif\x00\x00"):
            kept = _orientation_only_exif(payload[6:])
            if kept is not None:
                body = b"Exif\x00\x00" + kept
                out.append(b"\xff\xe1" + (len(body) + 2).to_bytes(2, "big") + body)
        pos = end


_WEBP_METADATA_CHUNKS = (b"EXIF", b"XMP ")
_WEBP_VP8X_EXIF_FLAG = 0x08
_WEBP_VP8X_XMP_FLAG = 0x04


def _orientation_only_exif(exif_data: bytes) -> bytes | None:
    """Build an EXIF payload holding only the Orientation tag, or None if absent.

    Raises ValueError when the EXIF data cannot be parsed or rewritten, so the
    caller rejects the upload instead of storing metadata unchanged.
    """
    try:
        if exif_data.startswith(b"Exif\x00\x00"):
            exif_data = exif_data[6:]
        orientation = piexif.load(b"Exif\x00\x00" + exif_data)["0th"].get(
            piexif.ImageIFD.Orientation
        )
        if orientation is None:
            return None
        clean = piexif.dump({"0th": {piexif.ImageIFD.Orientation: orientation}})
        return clean[6:]
    except Exception:
        raise ValueError("Malformed EXIF data")


def _strip_webp_metadata(file_data: bytes) -> bytes:
    """Remove the EXIF and XMP chunks from a WebP, keeping only the EXIF Orientation.

    Raises ValueError when the RIFF structure cannot be parsed, so the caller
    rejects the upload instead of storing metadata unchanged.
    """
    if file_data[:4] != b"RIFF" or file_data[8:12] != b"WEBP":
        raise ValueError("Not a WebP file")
    riff_end = 8 + int.from_bytes(file_data[4:8], "little")
    if riff_end > len(file_data):
        raise ValueError("Truncated WebP file")

    chunks: list[bytes] = []
    exif_chunk: bytes | None = None
    vp8x_index: int | None = None
    pos = 12
    while pos < riff_end:
        if pos + 8 > riff_end:
            raise ValueError("Malformed WebP chunk")
        fourcc = file_data[pos:pos + 4]
        size = int.from_bytes(file_data[pos + 4:pos + 8], "little")
        end = pos + 8 + size + (size & 1)
        if end > riff_end:
            raise ValueError("Malformed WebP chunk")
        if fourcc == b"EXIF":
            kept = _orientation_only_exif(file_data[pos + 8:pos + 8 + size])
            if kept is not None:
                exif_chunk = b"EXIF" + len(kept).to_bytes(4, "little") + kept + (b"\x00" * (len(kept) & 1))
        elif fourcc not in _WEBP_METADATA_CHUNKS:
            chunk = bytearray(file_data[pos:end])
            if fourcc == b"VP8X" and size >= 1:
                chunk[8] &= ~(_WEBP_VP8X_EXIF_FLAG | _WEBP_VP8X_XMP_FLAG) & 0xFF
                vp8x_index = len(chunks)
            chunks.append(bytes(chunk))
        pos = end

    if exif_chunk is not None:
        if vp8x_index is None:
            # Simple-format WebP has no VP8X, so there is nowhere to flag EXIF
            exif_chunk = None
        else:
            vp8x = bytearray(chunks[vp8x_index])
            vp8x[8] |= _WEBP_VP8X_EXIF_FLAG
            chunks[vp8x_index] = bytes(vp8x)
            chunks.append(exif_chunk)

    body = b"WEBP" + b"".join(chunks)
    return b"RIFF" + len(body).to_bytes(4, "little") + body


_PNG_SIGNATURE = b"\x89PNG\r\n\x1a\n"
# Chunks needed to render the image; every other chunk (tIME, eXIf, tEXt, zTXt,
# iTXt, vendor chunks) is dropped. eXIf is handled separately (Orientation only).
# This also drops the APNG chunks (acTL, fcTL, fdAT): an animated PNG is stored as
# its static default frame. This is intended.
_PNG_KEPT_CHUNKS = frozenset({
    b"IHDR", b"PLTE", b"IDAT", b"IEND", b"tRNS", b"gAMA", b"cHRM",
    b"sRGB", b"iCCP", b"sBIT", b"pHYs", b"bKGD",
})


def _png_chunk(chunk_type: bytes, data: bytes) -> bytes:
    crc = zlib.crc32(chunk_type + data) & 0xFFFFFFFF
    return len(data).to_bytes(4, "big") + chunk_type + data + crc.to_bytes(4, "big")


def _strip_png_metadata(file_data: bytes) -> bytes:
    """Rewrite a PNG keeping only the rendering chunks and the EXIF Orientation.

    Raises ValueError when the chunk structure is malformed (bad length or CRC,
    missing IHDR/IDAT/IEND, data after IEND), so the caller rejects the upload
    instead of storing metadata unchanged.
    """
    if not file_data.startswith(_PNG_SIGNATURE):
        raise ValueError("Not a PNG file")

    chunks: list[bytes] = []
    pos = len(_PNG_SIGNATURE)
    total = len(file_data)
    first = True
    has_idat = False
    ended = False
    while pos < total:
        if pos + 12 > total:
            raise ValueError("Truncated PNG chunk")
        length = int.from_bytes(file_data[pos:pos + 4], "big")
        chunk_type = file_data[pos + 4:pos + 8]
        end = pos + 12 + length
        if end > total:
            raise ValueError("Malformed PNG chunk length")
        data = file_data[pos + 8:pos + 8 + length]
        expected_crc = int.from_bytes(file_data[pos + 8 + length:end], "big")
        if zlib.crc32(chunk_type + data) & 0xFFFFFFFF != expected_crc:
            raise ValueError("Corrupt PNG chunk CRC")
        if first and chunk_type != b"IHDR":
            raise ValueError("PNG does not start with IHDR")
        first = False

        if chunk_type == b"IEND":
            if length != 0:
                raise ValueError("Malformed IEND chunk")
            ended = True
        if chunk_type == b"IDAT":
            has_idat = True
        if chunk_type == b"eXIf":
            kept = _orientation_only_exif(data)
            if kept is not None:
                chunks.append(_png_chunk(b"eXIf", kept))
        elif chunk_type in _PNG_KEPT_CHUNKS:
            chunks.append(file_data[pos:end])
        pos = end
        if ended:
            break

    if not ended or pos != total:
        raise ValueError("PNG is truncated or has data after IEND")
    if not has_idat:
        raise ValueError("PNG has no image data")
    return _PNG_SIGNATURE + b"".join(chunks)


def _build_watermark_tile() -> PilImage.Image:
    """Build a small RGBA tile with the watermark pattern, created once at import."""
    font_size = 40
    try:
        font = ImageFont.truetype(_DEJAVU_FONT, font_size)
    except OSError:
        font = ImageFont.load_default(size=font_size)

    tmp = PilImage.new("RGBA", (1, 1))
    draw = ImageDraw.Draw(tmp)
    bbox = draw.textbbox((0, 0), WATERMARK_TEXT, font=font)
    text_w = bbox[2] - bbox[0]
    text_h = bbox[3] - bbox[1]
    tmp.close()

    tile_w = text_w + font_size * 3
    tile_h = (text_h + font_size * 4) * 2
    tile = PilImage.new("RGBA", (tile_w, tile_h), (0, 0, 0, 0))
    draw = ImageDraw.Draw(tile)

    y1 = font_size * 2
    draw.text(
        (0, y1), WATERMARK_TEXT, font=font, fill=(255, 255, 255, WATERMARK_OPACITY)
    )
    y2 = y1 + text_h + font_size * 4
    draw.text(
        (tile_w // 2, y2),
        WATERMARK_TEXT,
        font=font,
        fill=(255, 255, 255, WATERMARK_OPACITY),
    )

    tile = tile.rotate(30, resample=PilImage.Resampling.BILINEAR, expand=True)
    return tile


_WATERMARK_TILE = _build_watermark_tile()
# RGB colour and alpha mask of the tile: pasting them onto an opaque RGB photo
# gives the same result as alpha_composite, without an RGBA copy of the photo
_WATERMARK_TILE_RGB = _WATERMARK_TILE.convert("RGB")
_WATERMARK_TILE_MASK = _WATERMARK_TILE.getchannel("A")

_PLACEHOLDER_W = 1200
_PLACEHOLDER_H = 800


def _build_placeholder_image() -> PilImage.Image:
    """Return a neutral gradient RGBA image used when no library photo is available."""
    img = PilImage.new("RGBA", (_PLACEHOLDER_W, _PLACEHOLDER_H))
    pixels = img.load()
    assert pixels is not None
    sky_top = (135, 180, 220)
    sky_bottom = (195, 218, 235)
    ground_top = (120, 130, 100)
    ground_bottom = (80, 90, 65)
    mid = _PLACEHOLDER_H // 2
    for y in range(_PLACEHOLDER_H):
        if y < mid:
            t = y / max(mid - 1, 1)
            r = int(sky_top[0] + t * (sky_bottom[0] - sky_top[0]))
            g = int(sky_top[1] + t * (sky_bottom[1] - sky_top[1]))
            b = int(sky_top[2] + t * (sky_bottom[2] - sky_top[2]))
        else:
            t = (y - mid) / max(_PLACEHOLDER_H - mid - 1, 1)
            r = int(ground_top[0] + t * (ground_bottom[0] - ground_top[0]))
            g = int(ground_top[1] + t * (ground_bottom[1] - ground_top[1]))
            b = int(ground_top[2] + t * (ground_bottom[2] - ground_top[2]))
        for x in range(_PLACEHOLDER_W):
            pixels[x, y] = (r, g, b, 255)
    return img


def _apply_logo_watermark(
    preview: PilImage.Image,
    logo: PilImage.Image,
    logo_scale: float,
    logo_position: str,
) -> PilImage.Image:
    """Composite a logo onto the preview (in place) at the given position and scale.

    An RGBA preview gets alpha_composite; an RGB preview gets the logo pasted
    through its alpha channel, which is the same for an opaque photo.
    """
    img_w, img_h = preview.size
    logo_w = max(1, int(img_w * logo_scale))
    logo_h = max(1, int(logo.height * logo_w / logo.width))
    logo_resized = logo.resize((logo_w, logo_h), PilImage.Resampling.LANCZOS)

    margin = max(4, int(min(img_w, img_h) * 0.02))
    positions = {
        "bottom_right": (img_w - logo_w - margin, img_h - logo_h - margin),
        "bottom_left": (margin, img_h - logo_h - margin),
        "top_right": (img_w - logo_w - margin, margin),
        "top_left": (margin, margin),
        "center": ((img_w - logo_w) // 2, (img_h - logo_h) // 2),
    }
    x, y = positions.get(logo_position, positions["bottom_right"])
    x = max(0, min(x, img_w - logo_w))
    y = max(0, min(y, img_h - logo_h))

    if preview.mode == "RGBA":
        preview.alpha_composite(logo_resized, dest=(x, y))
    else:
        preview.paste(logo_resized, (x, y), logo_resized)
    logo_resized.close()
    return preview


def _apply_watermark(
    preview: PilImage.Image,
    logo: PilImage.Image | None,
    logo_scale: float,
    logo_position: str,
) -> None:
    """Watermark an RGB image in place: the library logo, or the text tile pattern."""
    if logo is not None:
        _apply_logo_watermark(preview, logo, logo_scale, logo_position)
        return
    w, h = preview.size
    tw, th = _WATERMARK_TILE.size
    for ty in range(-th, h, th):
        for tx in range(-tw, w, tw):
            preview.paste(_WATERMARK_TILE_RGB, (tx, ty), _WATERMARK_TILE_MASK)


def _create_watermarked_preview(
    pil_img: PilImage.Image,
    logo: PilImage.Image | None = None,
    logo_scale: float = 0.2,
    logo_position: str = "bottom_right",
    consume: bool = False,
) -> io.BytesIO:
    """Create the watermarked JPEG preview shown to customers.

    The photo is scaled to at most PREVIEW_MAX_PX on the long edge (aspect ratio
    kept, never upscaled) before the watermark is drawn, so the watermark keeps
    its size relative to the preview. It is saved at PREVIEW_QUALITY; should that
    exceed PREVIEW_MAX_BYTES, lower qualities are tried and the last one is kept.

    The watermark is drawn on an RGB image in place, so no RGBA copy of the
    photo is made. With ``consume`` the caller hands ``pil_img`` over: an RGB
    image that needs no scaling is watermarked as it is, any other one is closed
    once converted or scaled (photo worker memory).
    """
    icc_profile = pil_img.info.get("icc_profile")

    def _save_jpeg(img: PilImage.Image, quality: int) -> io.BytesIO:
        buf = io.BytesIO()
        # comment="" keeps a PNG text comment out of the JPEG COM marker
        save_kwargs: dict = {"format": "JPEG", "quality": quality, "comment": b""}
        if icc_profile:
            save_kwargs["icc_profile"] = icc_profile
        img.save(buf, **save_kwargs)
        return buf

    def _replace(old: PilImage.Image, new: PilImage.Image) -> PilImage.Image:
        # Close the image being replaced, unless it is the caller's and not handed over
        if old is not pil_img or consume:
            old.close()
        return new

    preview = pil_img
    # Other modes (alpha, palette, CMYK, 16-bit) are converted at full size, as
    # before, so resizing never sees a mode it cannot filter
    if preview.mode not in ("RGB", "L"):
        preview = _replace(preview, preview.convert("RGB"))
    w, h = preview.size
    if max(w, h) > PREVIEW_MAX_PX:
        factor = PREVIEW_MAX_PX / max(w, h)
        size = (max(1, round(w * factor)), max(1, round(h * factor)))
        preview = _replace(
            preview,
            preview.resize(size, PilImage.Resampling.LANCZOS, reducing_gap=3.0),
        )
    if preview.mode != "RGB":
        preview = _replace(preview, preview.convert("RGB"))
    elif preview is pil_img and not consume:
        preview = pil_img.copy()  # the caller keeps an unmarked image

    try:
        _apply_watermark(preview, logo, logo_scale, logo_position)
        for quality in (PREVIEW_QUALITY, 80, 70, 60):
            buf = _save_jpeg(preview, quality=quality)
            if buf.tell() <= PREVIEW_MAX_BYTES:
                break
    finally:
        preview.close()  # a copy, or the caller's image handed over with consume

    buf.seek(0)
    return buf


def _load_library_logo(library: "Library") -> PilImage.Image | None:
    """Download the library's watermark logo from object storage and return it as RGBA."""
    if not library.watermark_gcs_key:
        return None
    try:
        data = storage.get_object_bytes(library.watermark_gcs_key)
        with open_checked(data) as logo:
            return logo.convert("RGBA")
    except Exception:
        current_app.logger.warning(
            "Failed to load watermark logo for library %s", library.id
        )
        return None


_STRIPPERS = {
    "image/jpeg": _strip_jpeg_metadata,
    "image/png": _strip_png_metadata,
    "image/webp": _strip_webp_metadata,
}


def _header_size(file_data: bytes) -> tuple[int, int]:
    """Display size of a photo from its header only (no pixel decode).

    Width and height are swapped when the EXIF Orientation rotates the photo by
    90 or 270 degrees, so they match the previews the worker writes.
    """
    # open_checked: second pixel-limit guard for callers that skip validate_upload
    with open_checked(file_data) as img:
        width, height = img.size
        try:
            if img.format == "JPEG":
                # The EXIF APP1 segment is part of the JPEG header
                orientation = img.getexif().get(0x0112)
            else:
                # PNG/WebP: getexif() loads (decodes) the whole image when the
                # EXIF is not in the header. Only an EXIF chunk read with the
                # header counts; a PNG with eXIf after IDAT gets no swap, the
                # worker still writes upright derivatives.
                raw = img.info.get("exif")
                orientation = None
                if raw:
                    exif = PilImage.Exif()
                    exif.load(raw)
                    orientation = exif.get(0x0112)
        except Exception:
            orientation = None
    if orientation in _ORIENTATION_SWAPS_AXES:
        return height, width
    return width, height


def process_and_store_image(
    library: "Library",
    owner: "User",
    file_data: bytes,
    filename: str,
    content_type: str,
    is_external: bool = False,
) -> Image:
    """Store an uploaded photo and queue its preview job.

    Only the (metadata-stripped) original is stored here; the ``photo`` worker
    builds the thumbnail and the watermarked preview (``process_photo``). The
    image starts as ``processing``. S3 path always uses owner.id (photographer).
    Propagates storage exceptions.
    """
    width, height = _header_size(file_data)
    file_data = _STRIPPERS[content_type](file_data)

    ext = EXTENSIONS[content_type]
    photo_uuid = str(uuid_module.uuid4())
    s3_key = f"{photo_uuid}.{ext}"
    original_path = f"photos/{owner.id}/{library.id}/originals/{s3_key}"

    storage.upload_fileobj(io.BytesIO(file_data), original_path, content_type)

    image = Image(
        uuid=photo_uuid,
        library_id=library.id,
        s3_key=s3_key,
        original_filename=sanitize_filename(filename, fallback=f"upload.{ext}"),
        content_type=content_type,
        size=len(file_data),
        width=width,
        height=height,
        is_external=is_external,
        processing_status=ImageProcessingStatus.processing,
        scan_status=ScanStatus.pending,
    )
    db.session.add(image)
    db.session.flush()

    write_audit_log(
        AuditLogType.picture_uploaded,
        creator_id=None if is_external else owner.id,
        related_object_type="image",
        related_object_id=image.uuid,
    )
    db.session.commit()
    invalidate_public_library_cache(library.uuid)
    invalidate_watermark_previews(library.id)
    cache_delete(f"user:storage:{owner.id}")
    if not enqueue_process_photo(image.id):
        # The image stays "processing"; the admin sees the queue error in the
        # logs and the photographer can upload the photo again.
        logger.error("Image %s was stored but its preview job was not queued", image.id)
    record_upload("image", "customer" if is_external else "photographer", len(file_data))
    return image


# Priority of the jobs of a watermark run: below uploads (default 0), so a run
# over a large gallery never holds back the new photos of other photographers
WATERMARK_RUN_JOB_PRIORITY = -1


def enqueue_process_photo(
    image_id: int, run_id: str | None = None, library_id: int | None = None
) -> bool:
    """Queue the preview job of one photo; never raises.

    Without ``run_id`` (upload) a second call while the job still waits is a
    no-op. A watermark run (``run_id``, with its ``library_id`` so the result is
    counted even if the image row disappears) uses its own queueing lock, so a
    waiting upload job never swallows the job the run counts; ``lock`` keeps
    the two from running at the same time. Run jobs get a lower priority than
    uploads. Returns False when the job was not queued.
    """
    # Imported here: worker.py imports the services for the job bodies.
    from worker import open_for_defer, process_photo_task

    queueing_lock = (
        f"photo-{image_id}" if run_id is None else f"photo-{image_id}-run-{run_id}"
    )
    options: dict = {"lock": f"photo-{image_id}", "queueing_lock": queueing_lock}
    kwargs: dict = {"image_id": image_id, "run_id": run_id}
    if run_id is not None:
        options["priority"] = WATERMARK_RUN_JOB_PRIORITY
        kwargs["library_id"] = library_id
    try:
        open_for_defer()
        process_photo_task.configure(**options).defer(**kwargs)
    except AlreadyEnqueued:
        pass
    except Exception:
        logger.exception("Could not queue the preview job of image %s", image_id)
        return False
    return True


def _to_8bit(pil_img: PilImage.Image) -> PilImage.Image:
    """Scale a 16/32-bit integer image (16-bit grayscale PNG) to 8-bit L.

    point() keeps the I;16 mode (values 0-255), so the result is converted to L
    explicitly.

    A plain convert("RGB") clips every value above 255 to white. Other modes
    are returned as they are; the input is closed when a new image is made.
    """
    if pil_img.mode == "I;16" or pil_img.mode == "I":
        scaled = pil_img.point(lambda v: v / 256, "L")
    elif pil_img.mode.startswith("I;16"):
        as_int = pil_img.convert("I")
        scaled = as_int.point(lambda v: v / 256, "L")
        as_int.close()
    else:
        return pil_img
    pil_img.close()
    if scaled.mode != "L":
        as_l = scaled.convert("L")
        scaled.close()
        scaled = as_l
    return scaled


def _build_thumbnail(pil_img: PilImage.Image) -> io.BytesIO:
    """600 px JPEG thumbnail (ICC profile kept, no comment).

    Resized straight from the photo (reduce first, like Image.thumbnail), so no
    full-size copy is made.
    """
    icc_profile = pil_img.info.get("icc_profile")
    w, h = pil_img.size
    if max(w, h) > THUMB_SIZE:
        factor = THUMB_SIZE / max(w, h)
        size = (max(1, round(w * factor)), max(1, round(h * factor)))
        thumb_img = pil_img.resize(
            size, PilImage.Resampling.BICUBIC, reducing_gap=2.0
        )
    else:
        thumb_img = pil_img.copy()
    try:
        if thumb_img.mode not in ("RGB", "L", "CMYK"):
            converted = thumb_img.convert("RGB")
            thumb_img.close()
            thumb_img = converted
        thumb_buf = io.BytesIO()
        thumb_save_kwargs: dict = {"format": "JPEG", "quality": 85, "comment": b""}
        if icc_profile:
            thumb_save_kwargs["icc_profile"] = icc_profile
        thumb_img.save(thumb_buf, **thumb_save_kwargs)
    finally:
        thumb_img.close()
    thumb_buf.seek(0)
    return thumb_buf


def process_photo(image_id: int, run_id: str | None = None) -> None:
    """Build the thumbnail and the watermarked preview of one photo (worker body).

    A ``pending`` photo is checked first (services.scan): a rejected one is
    quarantined and the job ends without derivatives; a clean one becomes
    ``clean`` together with ``ready``. Idempotent: without ``run_id`` a
    ``ready`` image is left alone; within a watermark run the preview is
    rewritten under the same key. A deleted, missing or rejected image (or a
    deleted library) returns quietly. Errors propagate so the job is retried.
    Needs an app context.
    """
    image = db.session.get(Image, image_id)
    if image is None or image.deleted_at is not None:
        return
    if image.scan_status == ScanStatus.rejected:
        return
    library = db.session.get(Library, image.library_id)
    if library is None or library.deleted_at is not None:
        return
    was_ready = image.processing_status == ImageProcessingStatus.ready
    if run_id is None and was_ready:
        return

    user_id = library.user_id
    original_data = storage.get_object_bytes(image.storage_path("originals", user_id=user_id))
    if image.scan_status == ScanStatus.pending:
        # Imported here: services.scan imports this module.
        from services.scan import quarantine_image, scan_image_bytes

        verdict = scan_image_bytes(original_data, image.content_type)
        if not verdict.ok:
            del original_data
            quarantine_image(image, library, verdict.reason)
            return
    pil_img = None
    logo = None
    try:
        pil_img = PilImage.open(io.BytesIO(original_data))
        # In place: an upright photo is not copied, a rotated one only briefly
        ImageOps.exif_transpose(pil_img, in_place=True)
        pil_img = _to_8bit(pil_img)
        # A watermark run only changes the preview; the thumbnail of a ready
        # photo stays as it is.
        thumb_buf = None if (run_id is not None and was_ready) else _build_thumbnail(pil_img)
        logo = _load_library_logo(library)
        preview_buf = _create_watermarked_preview(
            pil_img,
            logo=logo,
            logo_scale=library.watermark_scale or 0.2,
            logo_position=library.watermark_position or "bottom_right",
            consume=True,  # the decoded photo is not needed after the preview
        )
    finally:
        if logo is not None:
            logo.close()
        if pil_img is not None:
            pil_img.close()
    del original_data

    if thumb_buf is not None:
        storage.upload_fileobj(thumb_buf, image.storage_path("thumbs", user_id=user_id), "image/jpeg")
    storage.upload_fileobj(preview_buf, image.storage_path("previews", user_id=user_id), "image/jpeg")

    image.processing_status = ImageProcessingStatus.ready
    image.scan_status = ScanStatus.clean
    db.session.commit()
    invalidate_public_library_cache(library.uuid)
    invalidate_watermark_previews(library.id)
    enqueue_library_cover(library.id)


def mark_photo_failed(
    image_id: int, run_id: str | None = None, library_id: int | None = None
) -> None:
    """Final outcome of a preview job that used up its runs (app context required).

    Outside a watermark run the image becomes ``failed``, but only while it is
    still ``processing``: the job may have committed ``ready`` before its worker
    died or a later step raised, and such a photo keeps its derivatives. Within
    a run its old preview still exists, so the image keeps its status and only
    the run counts the failure. ``library_id`` (set on run jobs) counts it even
    when the image row is gone; jobs queued without it look the library up from
    the image.
    """
    if run_id is None:
        db.session.execute(
            update(Image)
            .where(
                Image.id == image_id,
                Image.processing_status == ImageProcessingStatus.processing,
            )
            .values(processing_status=ImageProcessingStatus.failed)
        )
        db.session.commit()
        return
    image = db.session.get(Image, image_id)
    if library_id is None:
        if image is None:
            return
        library_id = image.library_id
    record_watermark_run_result(library_id, run_id, ok=False)


def record_watermark_run_result(library_id: int, run_id: str, ok: bool) -> None:
    """Count one finished image of a watermark run; results of an older run are ignored."""
    column = Library.watermark_run_done if ok else Library.watermark_run_failed
    db.session.execute(
        update(Library)
        .where(Library.id == library_id, Library.watermark_run_id == run_id)
        .values({column: column + 1})
    )
    db.session.commit()


def uncount_watermark_run_failure(library_id: int, run_id: str) -> bool:
    """Take back one counted failure of a run whose failed job is retried.

    The retried job counts again at its new final outcome, so a photo that
    failed and then succeeds moves from ``failed`` to ``done`` instead of
    counting twice, and the run stays active until the job ends. Returns False
    when nothing was taken back (another run, or no failure counted).
    """
    result = db.session.execute(
        update(Library)
        .where(
            Library.id == library_id,
            Library.watermark_run_id == run_id,
            Library.watermark_run_failed > 0,
        )
        .values(watermark_run_failed=Library.watermark_run_failed - 1)
    )
    db.session.commit()
    return result.rowcount > 0


def _image_count(library_id: int) -> int:
    """Photos a watermark run covers: not deleted, not rejected (no preview)."""
    return db.session.scalar(
        select(func.count(Image.id)).where(
            Image.library_id == library_id,
            Image.deleted_at.is_(None),
            Image.scan_status != ScanStatus.rejected,
        )
    ) or 0


def start_library_watermark_run(library: "Library") -> dict | None:
    """Start a new watermark run for a library and return its state.

    Returns None (and changes nothing) while another run is active. A run that
    started more than WATERMARK_RUN_STALE_AFTER ago is not active
    (Library.watermark_run_state): a lost job must never block re-applying the
    watermark for good.
    """
    locked = db.session.execute(
        select(Library)
        .where(Library.id == library.id)
        .with_for_update()
        .execution_options(populate_existing=True)
    ).scalar_one()
    state = locked.watermark_run_state()
    now = datetime.now(timezone.utc)
    if state is not None and state["active"]:
        db.session.commit()  # release the row lock
        return None

    locked.watermark_run_id = str(uuid_module.uuid4())
    locked.watermark_run_total = _image_count(locked.id)
    locked.watermark_run_done = 0
    locked.watermark_run_failed = 0
    locked.watermark_run_started_at = now
    db.session.commit()
    return locked.watermark_run_state()


def abort_watermark_run(library_id: int, run_id: str) -> None:
    """End a run whose fan-out failed for good: what is not done counts as failed."""
    db.session.execute(
        update(Library)
        .where(Library.id == library_id, Library.watermark_run_id == run_id)
        .values(
            watermark_run_failed=func.greatest(
                Library.watermark_run_total - Library.watermark_run_done, 0
            )
        )
    )
    db.session.commit()


def enqueue_apply_library_watermark(library_id: int, run_id: str) -> bool:
    """Queue the fan-out job of a watermark run; never raises.

    Returns False when it was not queued, also when a fan-out job of an earlier
    run still waits (that one would ignore the new run id).
    """
    from worker import apply_library_watermark_task, open_for_defer

    lock = f"library-watermark-{library_id}"
    try:
        open_for_defer()
        apply_library_watermark_task.configure(lock=lock, queueing_lock=lock).defer(
            library_id=library_id, run_id=run_id
        )
    except AlreadyEnqueued:
        logger.warning("A watermark fan-out job of library %s is still waiting", library_id)
        return False
    except Exception:
        logger.exception("Could not queue the watermark run of library %s", library_id)
        return False
    return True


def apply_library_watermark(library_id: int, run_id: str) -> int:
    """Fan a watermark run out to one ``process_photo`` job per photo (worker body).

    Returns the number of photos in the run. A superseded run (another run id on
    the library) or a deleted library does nothing.
    """
    library = db.session.get(Library, library_id)
    if library is None or library.deleted_at is not None:
        return 0
    if library.watermark_run_id != run_id:
        return 0

    image_ids = list(
        db.session.execute(
            select(Image.id)
            .where(
                Image.library_id == library_id,
                Image.deleted_at.is_(None),
                Image.scan_status != ScanStatus.rejected,
            )
            .order_by(Image.id)
        ).scalars()
    )
    # Photos may have been added or deleted since the run started. The counters
    # start again too: a retried fan-out queues every photo again, also those an
    # earlier attempt already counted (the photo worker runs one job at a time,
    # so no job of this run is running while the fan-out runs).
    db.session.execute(
        update(Library)
        .where(Library.id == library_id, Library.watermark_run_id == run_id)
        .values(
            watermark_run_total=len(image_ids),
            watermark_run_done=0,
            watermark_run_failed=0,
        )
    )
    db.session.commit()

    for image_id in image_ids:
        if not enqueue_process_photo(image_id, run_id=run_id, library_id=library_id):
            record_watermark_run_result(library_id, run_id, ok=False)
    invalidate_watermark_previews(library_id)
    return len(image_ids)
