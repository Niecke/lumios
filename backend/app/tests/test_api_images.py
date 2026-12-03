"""
Tests for the JSON API images endpoints: /api/v1/libraries/<id>/images/*

Coverage targets:
  POST   /api/v1/libraries/<id>/images          upload image
  - rejects disallowed content types
  - rejects spoofed content type (wrong magic bytes)
  - rejects corrupt image data
  - accepts valid JPEG
  - accepts valid PNG
  - strips private EXIF (GPS, serial numbers, MakerNote) from JPEG originals
  - rejects images above MAX_IMAGE_PIXELS from the header (413)
"""

import io
import os
import tempfile
import zlib
from unittest.mock import patch

import piexif
import pytest
from PIL import Image as PilImage, ImageOps, PngImagePlugin

from datetime import datetime, timezone

from sqlalchemy import select, text

from models import (
    db,
    User,
    Role,
    Library,
    Image,
    ImageProcessingStatus,
    Video,
    VideoProcessingStatus,
)
from services.token import create_token


# ---------------------------------------------------------------------------
# Helpers
# ---------------------------------------------------------------------------


def auth_header(token: str) -> dict:
    return {"Authorization": f"Bearer {token}"}


def make_token(user: User) -> str:
    return create_token(user.id, user.email, [r.name for r in user.roles])


def make_jpeg_bytes() -> bytes:
    """Create a minimal valid JPEG in memory."""
    buf = io.BytesIO()
    img = PilImage.new("RGB", (2, 2), color="red")
    img.save(buf, format="JPEG")
    return buf.getvalue()


def make_jpeg_with_private_exif() -> bytes:
    """Create a JPEG that contains GPS coordinates and a body serial number."""
    base = make_jpeg_bytes()
    exif_dict = {
        "0th": {},
        "Exif": {
            piexif.ExifIFD.BodySerialNumber: b"SN-12345678",
            piexif.ExifIFD.LensSerialNumber: b"LENS-99",
            piexif.ExifIFD.CameraOwnerName: b"John Doe",
            piexif.ExifIFD.MakerNote: b"\x00\x01some proprietary data",
        },
        "GPS": {
            piexif.GPSIFD.GPSLatitude: ((48, 1), (12, 1), (0, 1)),
            piexif.GPSIFD.GPSLatitudeRef: b"N",
            piexif.GPSIFD.GPSLongitude: ((16, 1), (22, 1), (0, 1)),
            piexif.GPSIFD.GPSLongitudeRef: b"E",
        },
        "1st": {},
        "thumbnail": None,
    }
    fd, tmp_path = tempfile.mkstemp(suffix=".jpg")
    try:
        os.write(fd, base)
        os.close(fd)
        piexif.insert(piexif.dump(exif_dict), tmp_path)
        with open(tmp_path, "rb") as f:
            return f.read()
    finally:
        os.unlink(tmp_path)


def _jpeg_segment(marker: int, payload: bytes) -> bytes:
    return bytes([0xFF, marker]) + (len(payload) + 2).to_bytes(2, "big") + payload


def _insert_after_soi(jpeg: bytes, *segments: bytes) -> bytes:
    return jpeg[:2] + b"".join(segments) + jpeg[2:]


def make_jpeg_with_private_metadata(orientation: int | None = None, size=(8, 4)) -> bytes:
    """JPEG with GPS, Make/Model, Artist, serials, owner, MakerNote, EXIF thumbnail,
    XMP (APP1), IPTC (APP13) and a COM comment."""
    thumb = io.BytesIO()
    PilImage.new("RGB", (2, 2), color="white").save(thumb, format="JPEG")
    zeroth = {
        piexif.ImageIFD.Make: b"SecretCam",
        piexif.ImageIFD.Model: b"X-1000",
        piexif.ImageIFD.Artist: b"Jane Photographer",
    }
    if orientation is not None:
        zeroth[piexif.ImageIFD.Orientation] = orientation
    exif_bytes = piexif.dump(
        {
            "0th": zeroth,
            "Exif": {
                piexif.ExifIFD.BodySerialNumber: b"SN-12345678",
                piexif.ExifIFD.LensSerialNumber: b"LENS-99",
                piexif.ExifIFD.CameraOwnerName: b"John Doe",
                piexif.ExifIFD.MakerNote: b"\x00\x01proprietary-maker-note",
            },
            "GPS": {
                piexif.GPSIFD.GPSLatitude: ((48, 1), (12, 1), (0, 1)),
                piexif.GPSIFD.GPSLatitudeRef: b"N",
            },
            "1st": {piexif.ImageIFD.Compression: 6},
            "thumbnail": thumb.getvalue(),
        }
    )
    buf = io.BytesIO()
    PilImage.new("RGB", size, color="red").save(buf, format="JPEG", exif=exif_bytes)
    return _insert_after_soi(
        buf.getvalue(),
        _jpeg_segment(0xE1, b"http://ns.adobe.com/xap/1.0/\x00<x:xmpmeta>xmp-secret-owner</x:xmpmeta>"),
        _jpeg_segment(0xED, b"Photoshop 3.0\x008BIM iptc-secret-keyword"),
        _jpeg_segment(0xFE, b"comment-secret"),
    )


PRIVATE_JPEG_STRINGS = [
    b"SecretCam", b"X-1000", b"Jane Photographer", b"SN-12345678", b"LENS-99",
    b"John Doe", b"proprietary-maker-note", b"xmp-secret-owner",
    b"iptc-secret-keyword", b"comment-secret", b"ns.adobe.com", b"Photoshop",
]


def jpeg_markers(data: bytes) -> list[int]:
    """Marker codes of the header segments up to and including the first SOS."""
    markers, pos = [], 2
    while pos < len(data):
        marker = data[pos + 1]
        markers.append(marker)
        if marker == 0xDA:
            break
        pos += 2 + int.from_bytes(data[pos + 2:pos + 4], "big")
    return markers


def make_png_bytes() -> bytes:
    """Create a minimal valid PNG in memory."""
    buf = io.BytesIO()
    img = PilImage.new("RGB", (2, 2), color="blue")
    img.save(buf, format="PNG")
    return buf.getvalue()


def make_png_bytes_sized(width: int, height: int) -> bytes:
    """A flat-colour PNG of the given size."""
    buf = io.BytesIO()
    PilImage.new("RGB", (width, height), color="blue").save(buf, format="PNG")
    return buf.getvalue()


def _private_exif_bytes(orientation: int | None = None) -> bytes:
    zeroth = {piexif.ImageIFD.Orientation: orientation} if orientation else {}
    return piexif.dump(
        {
            "0th": zeroth,
            "Exif": {piexif.ExifIFD.BodySerialNumber: b"SN-12345678"},
            "GPS": {
                piexif.GPSIFD.GPSLatitude: ((48, 1), (12, 1), (0, 1)),
                piexif.GPSIFD.GPSLatitudeRef: b"N",
            },
            "1st": {},
            "thumbnail": None,
        }
    )


def make_png_with_private_metadata(
    size=(2, 2), mode="RGB", orientation: int | None = None
) -> bytes:
    """Create a PNG with tEXt, zTXt, iTXt (XMP) and eXIf (GPS + serial) chunks."""
    info = PngImagePlugin.PngInfo()
    info.add_text("Author", "secret-author")
    info.add_text("Comment", "secret-ztxt" * 10, zip=True)
    info.add_itxt("XML:com.adobe.xmp", "<x:xmpmeta>secret-owner</x:xmpmeta>")
    buf = io.BytesIO()
    PilImage.new(mode, size, color="green").save(
        buf, format="PNG", pnginfo=info, exif=_private_exif_bytes(orientation)
    )
    return buf.getvalue()


def _raw_png_chunk(chunk_type: bytes, data: bytes) -> bytes:
    crc = zlib.crc32(chunk_type + data) & 0xFFFFFFFF
    return len(data).to_bytes(4, "big") + chunk_type + data + crc.to_bytes(4, "big")


def png_chunk_types(data: bytes) -> list[bytes]:
    types, pos = [], 8
    while pos < len(data):
        length = int.from_bytes(data[pos:pos + 4], "big")
        types.append(data[pos + 4:pos + 8])
        pos += 12 + length
    return types


def make_webp_bytes() -> bytes:
    """Create a minimal valid WebP in memory."""
    buf = io.BytesIO()
    img = PilImage.new("RGB", (2, 2), color="green")
    img.save(buf, format="WEBP")
    return buf.getvalue()


def make_webp_with_private_metadata() -> bytes:
    """Create a WebP that contains GPS + serial number EXIF and an XMP packet."""
    exif_bytes = piexif.dump(
        {
            "0th": {},
            "Exif": {piexif.ExifIFD.BodySerialNumber: b"SN-12345678"},
            "GPS": {
                piexif.GPSIFD.GPSLatitude: ((48, 1), (12, 1), (0, 1)),
                piexif.GPSIFD.GPSLatitudeRef: b"N",
            },
            "1st": {},
            "thumbnail": None,
        }
    )
    buf = io.BytesIO()
    PilImage.new("RGB", (2, 2), color="green").save(
        buf, format="WEBP", exif=exif_bytes, xmp=b"<x:xmpmeta>secret-owner</x:xmpmeta>"
    )
    return buf.getvalue()


def upload(client, library_id, token, data, filename, content_type):
    """POST a file upload to the images endpoint."""
    return client.post(
        f"/api/v1/libraries/{library_id}/images",
        data={"file": (io.BytesIO(data), filename, content_type)},
        headers=auth_header(token),
        content_type="multipart/form-data",
    )


def _cover_jobs():
    return db.session.execute(
        text(
            "SELECT queue_name, queueing_lock FROM procrastinate_jobs "
            "WHERE task_name = 'generate_library_cover'"
        )
    ).mappings().all()


def _photo_jobs():
    return db.session.execute(
        text(
            "SELECT queue_name, lock, queueing_lock, args FROM procrastinate_jobs "
            "WHERE task_name = 'process_photo'"
        )
    ).mappings().all()


def run_photo_job(mock_storage, image_id: int) -> list[bytes]:
    """Run the worker body for an uploaded photo; returns the derivatives it stored.

    The original stored by the upload (first upload_fileobj call) is served back
    as the object the worker downloads.
    """
    from services.images import process_photo

    original = mock_storage.upload_fileobj.call_args_list[0][0][0].getvalue()
    mock_storage.get_object_bytes.return_value = original
    before = len(mock_storage.upload_fileobj.call_args_list)
    process_photo(image_id)
    return [c[0][0].getvalue() for c in mock_storage.upload_fileobj.call_args_list[before:]]


# ---------------------------------------------------------------------------
# Fixtures
# ---------------------------------------------------------------------------


@pytest.fixture
def photographer_role():
    # The photographer role is seeded by a migration; reuse it.
    role = db.session.execute(
        select(Role).where(Role.name == "photographer")
    ).scalar_one_or_none()
    if role is None:
        role = Role(name="photographer", description="Photographer")
        db.session.add(role)
        db.session.commit()
    return role


@pytest.fixture
def photographer(photographer_role):
    user = User(email="photo@test.com", active=True)
    user.set_password("PhotoPass123!")
    user.roles.append(photographer_role)
    db.session.add(user)
    db.session.commit()
    return user


@pytest.fixture
def library(photographer):
    lib = Library(user_id=photographer.id, name="Test Library")
    db.session.add(lib)
    db.session.commit()
    return lib


# ---------------------------------------------------------------------------
# Upload validation
# ---------------------------------------------------------------------------


class TestUploadContentTypeValidation:
    """The endpoint must reject files whose content type is not allowed."""

    def test_rejects_text_plain(self, client, photographer, library):
        token = make_token(photographer)
        res = upload(client, library.id, token, b"hello", "file.txt", "text/plain")
        assert res.status_code == 415
        assert "Only JPEG, PNG, and WebP" in res.get_json()["error"]

    def test_rejects_application_pdf(self, client, photographer, library):
        token = make_token(photographer)
        res = upload(client, library.id, token, b"%PDF-1.4", "doc.pdf", "application/pdf")
        assert res.status_code == 415

    def test_rejects_image_gif(self, client, photographer, library):
        token = make_token(photographer)
        res = upload(client, library.id, token, b"GIF89a", "anim.gif", "image/gif")
        assert res.status_code == 415

    def test_rejects_image_svg(self, client, photographer, library):
        token = make_token(photographer)
        svg = b"<svg xmlns='http://www.w3.org/2000/svg'></svg>"
        res = upload(client, library.id, token, svg, "icon.svg", "image/svg+xml")
        assert res.status_code == 415


class TestUploadMagicByteValidation:
    """The endpoint must reject files where the magic bytes don't match the
    declared content type — even if Content-Type is in the allowlist."""

    def test_rejects_text_disguised_as_jpeg(self, client, photographer, library):
        token = make_token(photographer)
        res = upload(
            client, library.id, token,
            b"this is not a jpeg", "fake.jpg", "image/jpeg",
        )
        assert res.status_code == 415
        assert "does not match" in res.get_json()["error"]

    def test_rejects_text_disguised_as_png(self, client, photographer, library):
        token = make_token(photographer)
        res = upload(
            client, library.id, token,
            b"this is not a png", "fake.png", "image/png",
        )
        assert res.status_code == 415
        assert "does not match" in res.get_json()["error"]

    def test_rejects_png_bytes_with_jpeg_content_type(self, client, photographer, library):
        """Real PNG data, but Content-Type claims JPEG — magic bytes mismatch."""
        token = make_token(photographer)
        res = upload(
            client, library.id, token,
            make_png_bytes(), "photo.jpg", "image/jpeg",
        )
        assert res.status_code == 415
        assert "does not match" in res.get_json()["error"]

    def test_rejects_jpeg_bytes_with_png_content_type(self, client, photographer, library):
        """Real JPEG data, but Content-Type claims PNG — magic bytes mismatch."""
        token = make_token(photographer)
        res = upload(
            client, library.id, token,
            make_jpeg_bytes(), "photo.png", "image/png",
        )
        assert res.status_code == 415
        assert "does not match" in res.get_json()["error"]

    def test_rejects_text_disguised_as_webp(self, client, photographer, library):
        token = make_token(photographer)
        res = upload(
            client, library.id, token,
            b"this is not a webp", "fake.webp", "image/webp",
        )
        assert res.status_code == 415
        assert "does not match" in res.get_json()["error"]

    def test_rejects_webp_bytes_with_jpeg_content_type(self, client, photographer, library):
        token = make_token(photographer)
        res = upload(
            client, library.id, token,
            make_webp_bytes(), "photo.jpg", "image/jpeg",
        )
        assert res.status_code == 415
        assert "does not match" in res.get_json()["error"]

    def test_rejects_jpeg_bytes_with_webp_content_type(self, client, photographer, library):
        token = make_token(photographer)
        res = upload(
            client, library.id, token,
            make_jpeg_bytes(), "photo.webp", "image/webp",
        )
        assert res.status_code == 415
        assert "does not match" in res.get_json()["error"]

    def test_rejects_riff_non_webp_disguised_as_webp(self, client, photographer, library):
        token = make_token(photographer)
        res = upload(
            client, library.id, token,
            b"RIFF\x00\x00\x00\x00WAVE", "audio.webp", "image/webp",
        )
        assert res.status_code == 415
        assert "does not match" in res.get_json()["error"]

    def test_rejects_webp_magic_bytes_but_corrupt_body(self, client, photographer, library):
        token = make_token(photographer)
        corrupt = b"RIFF\x00\x00\x00\x00WEBP" + b"\x00" * 100
        res = upload(
            client, library.id, token,
            corrupt, "corrupt.webp", "image/webp",
        )
        assert res.status_code == 415
        assert "not a valid image" in res.get_json()["error"]

    def test_rejects_correct_magic_bytes_but_corrupt_body(
        self, client, photographer, library
    ):
        """File starts with JPEG magic bytes but the rest is garbage — Pillow rejects it."""
        token = make_token(photographer)
        corrupt = b"\xff\xd8\xff" + b"\x00" * 100
        res = upload(
            client, library.id, token,
            corrupt, "corrupt.jpg", "image/jpeg",
        )
        assert res.status_code == 415
        assert "not a valid image" in res.get_json()["error"]


class TestUploadValidImages:
    """Valid images with correct content types must be accepted (storage mocked)."""

    @patch("services.images.storage")
    def test_accepts_valid_jpeg(self, mock_storage, client, photographer, library):
        mock_storage.get_presigned_url.side_effect = lambda key: f"http://example.com/{key}"
        token = make_token(photographer)
        res = upload(
            client, library.id, token,
            make_jpeg_bytes(), "photo.jpg", "image/jpeg",
        )
        assert res.status_code == 201
        data = res.get_json()
        assert data["content_type"] == "image/jpeg"
        assert data["width"] == 2
        assert data["height"] == 2
        assert data["processing_status"] == "processing"
        # The upload check runs in the photo worker (#523)
        assert data["scan_status"] == "pending"
        assert data["scan_reason"] is None
        assert data["original_url"] is not None
        assert data["preview_url"] is None
        assert data["thumb_url"] is None
        mock_storage.check_bucket.assert_not_called()
        # Only the original is stored in the request; the worker writes the rest
        assert mock_storage.upload_fileobj.call_count == 1
        original_key = mock_storage.upload_fileobj.call_args_list[0][0][1]
        assert original_key.startswith(f"photos/{photographer.id}/{library.id}/originals/")
        assert original_key.endswith(".jpg")
        (job,) = _photo_jobs()
        assert job["queue_name"] == "photo"
        assert job["args"] == {"image_id": data["id"], "run_id": None}
        assert job["lock"] == job["queueing_lock"] == f"photo-{data['id']}"

        run_photo_job(mock_storage, data["id"])
        calls = mock_storage.upload_fileobj.call_args_list
        thumb_key = calls[1][0][1]
        preview_key = calls[2][0][1]
        assert preview_key.startswith(f"photos/{photographer.id}/{library.id}/previews/")
        assert preview_key.endswith(".jpg")
        assert thumb_key.startswith(f"photos/{photographer.id}/{library.id}/thumbs/")
        assert thumb_key.endswith(".jpg")

    @patch("services.images.storage")
    def test_accepts_valid_png(self, mock_storage, client, photographer, library):
        mock_storage.get_presigned_url.side_effect = lambda key: f"http://example.com/{key}"
        token = make_token(photographer)
        res = upload(
            client, library.id, token,
            make_png_bytes(), "photo.png", "image/png",
        )
        assert res.status_code == 201
        data = res.get_json()
        assert data["content_type"] == "image/png"
        assert data["original_url"] is not None
        assert data["preview_url"] is None
        assert data["thumb_url"] is None
        mock_storage.check_bucket.assert_not_called()
        assert mock_storage.upload_fileobj.call_count == 1
        original_key = mock_storage.upload_fileobj.call_args_list[0][0][1]
        assert original_key.startswith(f"photos/{photographer.id}/{library.id}/originals/")
        assert original_key.endswith(".png")

        run_photo_job(mock_storage, data["id"])
        calls = mock_storage.upload_fileobj.call_args_list
        thumb_key = calls[1][0][1]
        preview_key = calls[2][0][1]
        assert preview_key.startswith(f"photos/{photographer.id}/{library.id}/previews/")
        assert preview_key.endswith(".png")
        assert thumb_key.startswith(f"photos/{photographer.id}/{library.id}/thumbs/")
        assert thumb_key.endswith(".png")

    @patch("services.images.storage")
    def test_accepts_valid_webp(self, mock_storage, client, photographer, library):
        mock_storage.get_presigned_url.side_effect = lambda key: f"http://example.com/{key}"
        token = make_token(photographer)
        res = upload(
            client, library.id, token,
            make_webp_bytes(), "photo.webp", "image/webp",
        )
        assert res.status_code == 201
        data = res.get_json()
        assert data["content_type"] == "image/webp"
        assert data["width"] == 2
        assert data["height"] == 2
        assert mock_storage.upload_fileobj.call_count == 1
        calls = mock_storage.upload_fileobj.call_args_list
        assert calls[0][0][1].startswith(f"photos/{photographer.id}/{library.id}/originals/")
        assert calls[0][0][1].endswith(".webp")

        run_photo_job(mock_storage, data["id"])
        calls = mock_storage.upload_fileobj.call_args_list
        assert calls[1][0][1].endswith(".webp")
        assert calls[2][0][1].endswith(".webp")


def make_png_header_only(width: int, height: int) -> bytes:
    """A PNG whose IHDR claims width x height, with a tiny IDAT.

    Image.open only reads the header, so a test can claim any size without
    ever decoding (or allocating) the pixels.
    """
    ihdr = width.to_bytes(4, "big") + height.to_bytes(4, "big") + bytes([8, 2, 0, 0, 0])
    return (
        b"\x89PNG\r\n\x1a\n"
        + _raw_png_chunk(b"IHDR", ihdr)
        + _raw_png_chunk(b"IDAT", zlib.compress(b"\x00" * 16))
        + _raw_png_chunk(b"IEND", b"")
    )


class TestUploadPixelLimit:
    """Images above MAX_IMAGE_PIXELS are rejected from the header, before decoding."""

    def _image_count(self) -> int:
        return len(db.session.execute(select(Image)).scalars().all())

    def test_pillow_global_limit_is_set(self):
        import services.images as images_service

        assert images_service.MAX_IMAGE_PIXELS == 64_000_000
        assert PilImage.MAX_IMAGE_PIXELS == images_service.MAX_IMAGE_PIXELS

    @patch("services.images.MAX_IMAGE_PIXELS", 10_000)
    @patch("services.images.storage")
    def test_over_limit_png_rejected_413(self, mock_storage, client, photographer, library):
        png = make_png_bytes_sized(200, 200)
        res = upload(client, library.id, make_token(photographer), png, "big.png", "image/png")
        assert res.status_code == 413
        assert "dimensions too large" in res.get_json()["error"]
        mock_storage.upload_fileobj.assert_not_called()
        assert self._image_count() == 0

    @patch("services.images.storage")
    def test_real_header_above_64_megapixels_rejected(
        self, mock_storage, client, photographer, library
    ):
        # 8001 x 8001 = 64.016 MP: only the header claims it, no pixel is decoded
        png = make_png_header_only(8001, 8001)
        with patch.object(PilImage.Image, "load", autospec=True) as mock_load:
            res = upload(client, library.id, make_token(photographer), png, "big.png", "image/png")
        assert res.status_code == 413
        assert res.get_json()["error"] == "Image dimensions too large (max 64 megapixels)"
        mock_load.assert_not_called()
        mock_storage.upload_fileobj.assert_not_called()
        assert self._image_count() == 0

    @patch("services.images.storage")
    def test_header_above_pillow_bomb_limit_rejected_413(
        self, mock_storage, client, photographer, library
    ):
        # 20000 x 20000 = 400 MP: Image.open itself raises DecompressionBombError
        png = make_png_header_only(20_000, 20_000)
        res = upload(client, library.id, make_token(photographer), png, "bomb.png", "image/png")
        assert res.status_code == 413
        assert "dimensions too large" in res.get_json()["error"]
        mock_storage.upload_fileobj.assert_not_called()

    @patch("services.images.storage")
    def test_decompression_bomb_error_on_open_maps_to_413(
        self, mock_storage, client, photographer, library
    ):
        with patch(
            "services.images.PilImage.open",
            side_effect=PilImage.DecompressionBombError("bomb"),
        ):
            res = upload(
                client, library.id, make_token(photographer),
                make_png_bytes(), "bomb.png", "image/png",
            )
        assert res.status_code == 413
        assert "dimensions too large" in res.get_json()["error"]
        mock_storage.upload_fileobj.assert_not_called()

    @patch("services.images.MAX_IMAGE_PIXELS", 100 * 100)
    @patch("services.images.storage")
    def test_image_exactly_at_limit_accepted(self, mock_storage, client, photographer, library):
        res = upload(
            client, library.id, make_token(photographer),
            make_png_bytes_sized(100, 100), "edge.png", "image/png",
        )
        assert res.status_code == 201
        assert self._image_count() == 1

    def test_large_legitimate_header_passes_check(self):
        """8000 x 6000 (48 MP) is under the default limit; checked without decoding."""
        from services.images import open_checked

        with open_checked(make_png_header_only(8000, 6000)) as img:
            assert img.size == (8000, 6000)



class TestCoverJobTrigger:
    """Deletes queue a (debounced) cover job; uploads leave it to the preview job."""

    @patch("services.images.storage")
    def test_upload_queues_preview_job_not_cover(self, _storage, client, photographer, library):
        res = upload(
            client, library.id, make_token(photographer),
            make_jpeg_bytes(), "photo.jpg", "image/jpeg",
        )
        assert res.status_code == 201
        assert _cover_jobs() == []
        assert len(_photo_jobs()) == 1

    @patch("services.images.storage")
    def test_preview_job_queues_the_cover(self, mock_storage, client, photographer, library):
        res = upload(
            client, library.id, make_token(photographer),
            make_jpeg_bytes(), "photo.jpg", "image/jpeg",
        )
        run_photo_job(mock_storage, res.get_json()["id"])
        (job,) = _cover_jobs()
        assert job["queue_name"] == "photo"
        assert job["queueing_lock"] == f"library-cover-{library.id}"

    @patch("services.images.storage")
    def test_each_upload_gets_its_own_preview_job(self, _storage, client, photographer, library):
        for _ in range(2):
            res = upload(
                client, library.id, make_token(photographer),
                make_jpeg_bytes(), "photo.jpg", "image/jpeg",
            )
            assert res.status_code == 201
        assert len(_photo_jobs()) == 2

    @patch("services.images.storage")
    def test_upload_succeeds_when_enqueue_fails(self, _storage, client, photographer, library):
        with patch("worker.open_for_defer", side_effect=RuntimeError("queue down")):
            res = upload(
                client, library.id, make_token(photographer),
                make_jpeg_bytes(), "photo.jpg", "image/jpeg",
            )
        assert res.status_code == 201
        assert res.get_json()["processing_status"] == "processing"
        assert _photo_jobs() == []
        assert _cover_jobs() == []

    def test_delete_enqueues_cover_job(self, client, photographer, library):
        image = Image(
            library_id=library.id,
            s3_key="d.jpg",
            original_filename="d.jpg",
            content_type="image/jpeg",
            size=10,
        )
        db.session.add(image)
        db.session.commit()
        res = client.delete(
            f"/api/v1/libraries/{library.id}/images/{image.id}",
            headers=auth_header(make_token(photographer)),
        )
        assert res.status_code == 204
        assert len(_cover_jobs()) == 1


class TestWatermarkPreviewInvalidation:
    """Image changes must drop the library's cached watermark previews."""

    @patch("services.images.invalidate_watermark_previews")
    @patch("services.images.storage")
    def test_upload_invalidates_previews(
        self, _storage, mock_invalidate, client, photographer, library
    ):
        res = upload(
            client, library.id, make_token(photographer),
            make_jpeg_bytes(), "photo.jpg", "image/jpeg",
        )
        assert res.status_code == 201
        mock_invalidate.assert_called_once_with(library.id)

    @patch("blueprints.api.images.invalidate_watermark_previews")
    def test_delete_invalidates_previews(self, mock_invalidate, client, photographer, library):
        image = Image(
            library_id=library.id,
            s3_key="d.jpg",
            original_filename="d.jpg",
            content_type="image/jpeg",
            size=10,
        )
        db.session.add(image)
        db.session.commit()
        res = client.delete(
            f"/api/v1/libraries/{library.id}/images/{image.id}",
            headers=auth_header(make_token(photographer)),
        )
        assert res.status_code == 204
        mock_invalidate.assert_called_once_with(library.id)


class TestExifStripping:
    """GPS and device-identifying EXIF tags must be removed from JPEG originals."""

    @patch("services.images.storage")
    def test_gps_and_serial_stripped_from_original(
        self, mock_storage, client, photographer, library
    ):
        mock_storage.get_presigned_url.side_effect = lambda key: f"http://example.com/{key}"
        token = make_token(photographer)
        jpeg_with_exif = make_jpeg_with_private_exif()

        res = upload(
            client, library.id, token,
            jpeg_with_exif, "geotagged.jpg", "image/jpeg",
        )
        assert res.status_code == 201

        # The first upload_fileobj call is the original
        calls = mock_storage.upload_fileobj.call_args_list
        original_buf: io.BytesIO = calls[0][0][0]
        stored_bytes = original_buf.read()

        exif_dict = piexif.load(stored_bytes)
        assert exif_dict.get("GPS") == {}, "GPS IFD must be empty"
        exif_ifd = exif_dict.get("Exif", {})
        assert piexif.ExifIFD.BodySerialNumber not in exif_ifd
        assert piexif.ExifIFD.LensSerialNumber not in exif_ifd
        assert piexif.ExifIFD.CameraOwnerName not in exif_ifd
        assert piexif.ExifIFD.MakerNote not in exif_ifd

    @patch("services.images.storage")
    def test_exif_and_xmp_stripped_from_webp_original(
        self, mock_storage, client, photographer, library
    ):
        mock_storage.get_presigned_url.side_effect = lambda key: f"http://example.com/{key}"
        token = make_token(photographer)
        webp = make_webp_with_private_metadata()
        assert b"EXIF" in webp and b"XMP " in webp and b"SN-12345678" in webp

        res = upload(client, library.id, token, webp, "geotagged.webp", "image/webp")
        assert res.status_code == 201

        stored = mock_storage.upload_fileobj.call_args_list[0][0][0].read()
        assert b"EXIF" not in stored and b"XMP " not in stored
        assert b"SN-12345678" not in stored and b"secret-owner" not in stored
        assert int.from_bytes(stored[4:8], "little") == len(stored) - 8
        with PilImage.open(io.BytesIO(stored)) as img:
            img.load()
            assert img.size == (2, 2)
            assert "exif" not in img.info and "xmp" not in img.info

    @patch("services.images.storage")
    def test_webp_keeps_orientation_and_drops_gps(
        self, mock_storage, client, photographer, library
    ):
        mock_storage.get_presigned_url.side_effect = lambda key: f"http://example.com/{key}"
        exif_bytes = piexif.dump(
            {
                "0th": {piexif.ImageIFD.Orientation: 6},
                "Exif": {piexif.ExifIFD.BodySerialNumber: b"SN-12345678"},
                "GPS": {
                    piexif.GPSIFD.GPSLatitude: ((48, 1), (12, 1), (0, 1)),
                    piexif.GPSIFD.GPSLatitudeRef: b"N",
                },
                "1st": {},
                "thumbnail": None,
            }
        )
        buf = io.BytesIO()
        PilImage.new("RGB", (8, 4), color="green").save(buf, format="WEBP", exif=exif_bytes)

        res = upload(client, library.id, make_token(photographer), buf.getvalue(), "p.webp", "image/webp")
        assert res.status_code == 201

        stored = mock_storage.upload_fileobj.call_args_list[0][0][0].read()
        assert b"SN-12345678" not in stored
        assert int.from_bytes(stored[4:8], "little") == len(stored) - 8
        with PilImage.open(io.BytesIO(stored)) as img:
            exif = piexif.load(img.info["exif"])
            assert exif["0th"][piexif.ImageIFD.Orientation] == 6
            assert exif["GPS"] == {}
            assert piexif.ExifIFD.BodySerialNumber not in exif["Exif"]
            # Same rotation as the watermark apply path (exif_transpose) sees
            assert ImageOps.exif_transpose(img).size == (4, 8)

    @patch("services.images.storage")
    def test_truncated_webp_rejected_fail_closed(
        self, mock_storage, client, photographer, library
    ):
        token = make_token(photographer)
        webp = make_webp_with_private_metadata()[:-6]

        res = upload(client, library.id, token, webp, "cut.webp", "image/webp")
        assert res.status_code == 415
        mock_storage.upload_fileobj.assert_not_called()

    @patch("services.images.storage")
    def test_text_exif_and_xmp_stripped_from_png_original(
        self, mock_storage, client, photographer, library
    ):
        mock_storage.get_presigned_url.side_effect = lambda key: f"http://example.com/{key}"
        png = make_png_with_private_metadata()
        assert {b"tEXt", b"zTXt", b"iTXt", b"eXIf"} <= set(png_chunk_types(png))

        res = upload(client, library.id, make_token(photographer), png, "geo.png", "image/png")
        assert res.status_code == 201

        stored = mock_storage.upload_fileobj.call_args_list[0][0][0].read()
        assert not {b"tEXt", b"zTXt", b"iTXt", b"eXIf"} & set(png_chunk_types(stored))
        for secret in (b"SN-12345678", b"secret-author", b"secret-owner", b"xmpmeta"):
            assert secret not in stored
        with PilImage.open(io.BytesIO(stored)) as img, PilImage.open(io.BytesIO(png)) as orig:
            img.load()
            orig.load()
            assert img.size == (2, 2)
            assert img.tobytes() == orig.tobytes()
            assert img.info.keys().isdisjoint({"exif", "Author", "Comment", "XML:com.adobe.xmp"})

    @patch("services.images.storage")
    def test_png_keeps_orientation_and_drops_gps(
        self, mock_storage, client, photographer, library
    ):
        mock_storage.get_presigned_url.side_effect = lambda key: f"http://example.com/{key}"
        png = make_png_with_private_metadata(size=(8, 4), orientation=6)

        res = upload(client, library.id, make_token(photographer), png, "p.png", "image/png")
        assert res.status_code == 201

        stored = mock_storage.upload_fileobj.call_args_list[0][0][0].read()
        assert b"SN-12345678" not in stored
        with PilImage.open(io.BytesIO(stored)) as img:
            exif = piexif.load(img.info["exif"])
            assert exif["0th"][piexif.ImageIFD.Orientation] == 6
            assert exif["GPS"] == {}
            assert piexif.ExifIFD.BodySerialNumber not in exif["Exif"]
            assert ImageOps.exif_transpose(img).size == (4, 8)

    @patch("services.images.storage")
    def test_png_alpha_and_palette_survive_stripping(
        self, mock_storage, client, photographer, library
    ):
        mock_storage.get_presigned_url.side_effect = lambda key: f"http://example.com/{key}"
        token = make_token(photographer)

        rgba = make_png_with_private_metadata(mode="RGBA")
        assert upload(client, library.id, token, rgba, "a.png", "image/png").status_code == 201
        stored = mock_storage.upload_fileobj.call_args_list[0][0][0].read()
        with PilImage.open(io.BytesIO(stored)) as img:
            assert img.mode == "RGBA"
            assert img.size == (2, 2)

        pal_src = PilImage.new("RGBA", (4, 4), color=(255, 0, 0, 0)).convert("P")
        pal_src.info["transparency"] = 0
        info = PngImagePlugin.PngInfo()
        info.add_text("Author", "secret-author")
        buf = io.BytesIO()
        pal_src.save(buf, format="PNG", pnginfo=info, transparency=0)
        palette_png = buf.getvalue()
        assert {b"PLTE", b"tRNS", b"tEXt"} <= set(png_chunk_types(palette_png))

        mock_storage.upload_fileobj.reset_mock()
        assert upload(client, library.id, token, palette_png, "p.png", "image/png").status_code == 201
        stored = mock_storage.upload_fileobj.call_args_list[0][0][0].read()
        types = png_chunk_types(stored)
        assert b"PLTE" in types and b"tRNS" in types and b"tEXt" not in types
        with PilImage.open(io.BytesIO(stored)) as img:
            assert img.mode == "P"
            assert img.info["transparency"] == 0

    @patch("services.images.storage")
    def test_png_drops_unknown_and_time_chunks_keeps_render_chunks(
        self, mock_storage, client, photographer, library
    ):
        mock_storage.get_presigned_url.side_effect = lambda key: f"http://example.com/{key}"
        png = make_png_bytes()
        ihdr_end = 8 + 12 + 13
        extra = (
            _raw_png_chunk(b"pHYs", (2835).to_bytes(4, "big") * 2 + b"\x01")
            + _raw_png_chunk(b"tIME", b"\x07\xe8\x01\x01\x00\x00\x00")
            + _raw_png_chunk(b"prVT", b"vendor-secret")
        )
        png = png[:ihdr_end] + extra + png[ihdr_end:]

        res = upload(client, library.id, make_token(photographer), png, "x.png", "image/png")
        assert res.status_code == 201
        stored = mock_storage.upload_fileobj.call_args_list[0][0][0].read()
        types = png_chunk_types(stored)
        assert b"pHYs" in types
        assert b"tIME" not in types and b"prVT" not in types
        assert b"vendor-secret" not in stored

    @patch("services.images.storage")
    def test_animated_png_stored_as_static_default_frame(
        self, mock_storage, client, photographer, library
    ):
        mock_storage.get_presigned_url.side_effect = lambda key: f"http://example.com/{key}"
        frames = [PilImage.new("RGB", (4, 4), c) for c in ("red", "blue")]
        buf = io.BytesIO()
        frames[0].save(buf, format="PNG", save_all=True, append_images=frames[1:])
        png = buf.getvalue()
        assert {b"acTL", b"fcTL", b"fdAT"} <= set(png_chunk_types(png))

        res = upload(client, library.id, make_token(photographer), png, "a.png", "image/png")
        assert res.status_code == 201
        stored = mock_storage.upload_fileobj.call_args_list[0][0][0].read()
        assert not {b"acTL", b"fcTL", b"fdAT"} & set(png_chunk_types(stored))

    @pytest.mark.parametrize("keyword", ["comment", "Comment"])
    @patch("services.images.storage")
    def test_png_text_comment_not_copied_to_derivatives(
        self, mock_storage, keyword, client, photographer, library
    ):
        mock_storage.get_presigned_url.side_effect = lambda key: f"http://example.com/{key}"
        info = PngImagePlugin.PngInfo()
        info.add_text(keyword, "secret-comment-text")
        buf = io.BytesIO()
        PilImage.new("RGB", (8, 8), "red").save(buf, format="PNG", pnginfo=info)

        res = upload(client, library.id, make_token(photographer), buf.getvalue(), "c.png", "image/png")
        assert res.status_code == 201
        original = mock_storage.upload_fileobj.call_args_list[0][0][0].getvalue()
        derivatives = run_photo_job(mock_storage, res.get_json()["id"])
        assert len(derivatives) == 2
        for data in [original, *derivatives]:
            assert b"secret-comment-text" not in data

    @pytest.mark.parametrize(
        "corrupt",
        [
            lambda d: d[:-6],  # truncated body
            lambda d: d[:8] + (0x7FFFFFFF).to_bytes(4, "big") + d[12:],  # length past EOF
            lambda d: d[:29] + bytes([d[29] ^ 0xFF]) + d[30:],  # bad IHDR CRC
            lambda d: d + b"trailing",  # data after IEND
            lambda d: d[:8] + _raw_png_chunk(b"tEXt", b"a\x00b") + d[8:],  # IHDR not first
        ],
        ids=["truncated", "length", "crc", "trailing", "no-ihdr-first"],
    )
    @patch("services.images.storage")
    def test_corrupt_png_rejected_fail_closed(
        self, mock_storage, corrupt, client, photographer, library
    ):
        png = corrupt(make_png_with_private_metadata())

        res = upload(client, library.id, make_token(photographer), png, "bad.png", "image/png")
        assert res.status_code == 415
        mock_storage.upload_fileobj.assert_not_called()
        assert db.session.scalar(select(Image).where(Image.library_id == library.id)) is None

    @patch("services.images.storage")
    def test_png_with_unparseable_exif_rejected(
        self, mock_storage, client, photographer, library
    ):
        png = make_png_with_private_metadata()
        iend = png.rindex(b"\x00\x00\x00\x00IEND")
        bad = png[:8 + 25] + _raw_png_chunk(b"eXIf", b"not-a-tiff-header") + png[8 + 25:]
        assert b"eXIf" in bad and iend > 0

        res = upload(client, library.id, make_token(photographer), bad, "bad.png", "image/png")
        assert res.status_code == 415
        mock_storage.upload_fileobj.assert_not_called()
        assert db.session.scalar(select(Image).where(Image.library_id == library.id)) is None


class TestJpegMetadataStripping:
    @staticmethod
    def _stored(mock_storage, index=0) -> bytes:
        return mock_storage.upload_fileobj.call_args_list[index][0][0].read()

    @patch("services.images.storage")
    def test_all_private_metadata_stripped_from_jpeg_original(
        self, mock_storage, client, photographer, library
    ):
        jpeg = make_jpeg_with_private_metadata()
        for needle in PRIVATE_JPEG_STRINGS[:10]:
            assert needle in jpeg

        res = upload(client, library.id, make_token(photographer), jpeg, "p.jpg", "image/jpeg")
        assert res.status_code == 201

        stored = self._stored(mock_storage)
        for needle in PRIVATE_JPEG_STRINGS:
            assert needle not in stored
        assert 0xE1 not in jpeg_markers(stored)
        assert 0xED not in jpeg_markers(stored)
        assert 0xFE not in jpeg_markers(stored)
        exif = piexif.load(stored)
        assert exif["0th"] == {}
        assert exif["Exif"] == {}
        assert exif["GPS"] == {}
        assert exif["1st"] == {}
        assert exif["thumbnail"] is None
        with PilImage.open(io.BytesIO(jpeg)) as before, PilImage.open(io.BytesIO(stored)) as after:
            assert before.tobytes() == after.tobytes()

    @pytest.mark.parametrize("orientation,expected_size", [(6, (4, 8)), (8, (4, 8))])
    @patch("services.images.storage")
    def test_jpeg_keeps_orientation_and_drops_gps(
        self, mock_storage, orientation, expected_size, client, photographer, library
    ):
        jpeg = make_jpeg_with_private_metadata(orientation=orientation)
        res = upload(client, library.id, make_token(photographer), jpeg, "p.jpg", "image/jpeg")
        assert res.status_code == 201

        stored = self._stored(mock_storage)
        exif = piexif.load(stored)
        assert exif["0th"] == {piexif.ImageIFD.Orientation: orientation}
        assert exif["GPS"] == {}
        assert exif["Exif"] == {}
        assert b"SecretCam" not in stored
        with PilImage.open(io.BytesIO(stored)) as img:
            assert ImageOps.exif_transpose(img).size == expected_size

    @patch("services.images.storage")
    def test_jpeg_without_exif_keeps_icc_and_adobe_without_empty_app1(
        self, mock_storage, client, photographer, library
    ):
        icc = b"ICC_PROFILE\x00\x01\x01" + b"profile-data"
        adobe = b"Adobe\x00\x64\x00\x00\x00\x00\x00"
        buf = io.BytesIO()
        PilImage.new("RGB", (4, 4), color="red").save(buf, format="JPEG")
        jpeg = _insert_after_soi(buf.getvalue(), _jpeg_segment(0xE2, icc), _jpeg_segment(0xEE, adobe))
        assert 0xE1 not in jpeg_markers(jpeg)

        res = upload(client, library.id, make_token(photographer), jpeg, "p.jpg", "image/jpeg")
        assert res.status_code == 201

        stored = self._stored(mock_storage)
        markers = jpeg_markers(stored)
        assert 0xE1 not in markers
        assert 0xE2 in markers and 0xEE in markers
        assert icc in stored and adobe in stored

    @patch("services.images.storage")
    def test_non_icc_app2_dropped(self, mock_storage, client, photographer, library):
        jpeg = _insert_after_soi(make_jpeg_bytes(), _jpeg_segment(0xE2, b"MPF\x00other-secret"))
        res = upload(client, library.id, make_token(photographer), jpeg, "p.jpg", "image/jpeg")
        assert res.status_code == 201
        assert b"other-secret" not in self._stored(mock_storage)

    @patch("services.images.storage")
    def test_comment_not_copied_to_derivatives(
        self, mock_storage, client, photographer, library
    ):
        jpeg = make_jpeg_with_private_metadata()
        res = upload(client, library.id, make_token(photographer), jpeg, "p.jpg", "image/jpeg")
        assert res.status_code == 201
        derivatives = run_photo_job(mock_storage, res.get_json()["id"])
        assert len(derivatives) == 2
        for derivative in derivatives:
            assert b"comment-secret" not in derivative
            assert 0xFE not in jpeg_markers(derivative)
            assert piexif.load(derivative)["0th"] == {}

    @pytest.mark.parametrize("variant", [
        "corrupt_exif", "truncated_segment_length", "corrupt_marker",
        "truncated_body", "no_eoi", "missing_sos",
    ])
    @patch("services.images.storage")
    def test_corrupt_jpeg_fail_closed(
        self, mock_storage, variant, client, photographer, library
    ):
        good = make_jpeg_with_private_metadata(orientation=6)
        if variant == "corrupt_exif":
            # Point the first IFD offset of the TIFF header far outside the segment
            pos = good.index(b"Exif\x00\x00") + 6 + 4
            data = good[:pos] + b"\xff\xff\xff\x7f" + good[pos + 4:]
        elif variant == "truncated_segment_length":
            data = b"\xff\xd8\xff\xe1\x00" + good[-2:]
        elif variant == "corrupt_marker":
            data = good[:2] + b"\x12\x34" + good[2:]
        elif variant == "truncated_body":
            data = good[:-40]
        elif variant == "no_eoi":
            data = good[:-2]
        else:
            sos = good.index(b"\xff\xda")
            data = good[:sos] + b"\xff\xd9"
        res = upload(client, library.id, make_token(photographer), data, "bad.jpg", "image/jpeg")
        assert res.status_code == 415
        mock_storage.upload_fileobj.assert_not_called()
        assert db.session.execute(select(Image)).scalars().all() == []

    @pytest.mark.parametrize("trailer", ["second_image", "padding", "mp4_trailer"])
    @patch("services.images.storage")
    def test_data_after_eoi_truncated_not_rejected(
        self, mock_storage, trailer, client, photographer, library
    ):
        mock_storage.get_presigned_url.side_effect = lambda key: f"http://example.com/{key}"
        good = make_jpeg_with_private_metadata(orientation=6)
        extra = {
            "second_image": make_jpeg_with_private_metadata(orientation=3),
            "padding": b"\x00\x00",
            "mp4_trailer": b"\x00\x00\x00\x18ftypmp42secret-trailer",
        }[trailer]

        res = upload(client, library.id, make_token(photographer), good + extra, "mpo.jpg", "image/jpeg")
        assert res.status_code == 201
        stored = mock_storage.upload_fileobj.call_args_list[0][0][0].read()
        assert stored.endswith(b"\xff\xd9")
        assert stored.count(b"\xff\xd8") == 1
        assert b"secret-trailer" not in stored
        assert piexif.load(stored)["0th"] == {piexif.ImageIFD.Orientation: 6}


class TestWebpAlpha:
    @patch("services.images.storage")
    def test_rgba_webp_upload_accepted(
        self, mock_storage, client, photographer, library
    ):
        mock_storage.get_presigned_url.side_effect = lambda key: f"http://example.com/{key}"
        token = make_token(photographer)
        buf = io.BytesIO()
        PilImage.new("RGBA", (4, 4), color=(255, 0, 0, 100)).save(buf, format="WEBP")

        res = upload(client, library.id, token, buf.getvalue(), "alpha.webp", "image/webp")
        assert res.status_code == 201


# ---------------------------------------------------------------------------
# GET /api/v1/libraries/<id>/images — pagination
# ---------------------------------------------------------------------------


from models import Image, CustomerState


def make_images(library, count):
    for i in range(count):
        db.session.add(
            Image(
                library_id=library.id,
                s3_key=f"img-{i}.jpg",
                original_filename=f"img-{i}.jpg",
                content_type="image/jpeg",
                size=1024,
                width=100,
                height=100,
                customer_state=CustomerState.none,
            )
        )
    db.session.commit()


class TestListImagesPagination:
    @patch("services.images.storage")
    def test_response_includes_pagination_fields(
        self, mock_storage, client, photographer, library
    ):
        mock_storage.get_presigned_url.return_value = "http://example.com/img"
        make_images(library, 3)
        token = make_token(photographer)
        data = client.get(
            f"/api/v1/libraries/{library.id}/images",
            headers=auth_header(token),
        ).get_json()
        assert "total" in data
        assert "page" in data
        assert "page_size" in data
        assert "has_more" in data

    @patch("services.images.storage")
    def test_total_reflects_all_images(self, mock_storage, client, photographer, library):
        mock_storage.get_presigned_url.return_value = "http://example.com/img"
        make_images(library, 5)
        token = make_token(photographer)
        data = client.get(
            f"/api/v1/libraries/{library.id}/images",
            headers=auth_header(token),
        ).get_json()
        assert data["total"] == 5

    @patch("services.images.storage")
    def test_has_more_true_when_more_pages_exist(
        self, mock_storage, client, photographer, library
    ):
        mock_storage.get_presigned_url.return_value = "http://example.com/img"
        make_images(library, 5)
        token = make_token(photographer)
        data = client.get(
            f"/api/v1/libraries/{library.id}/images?page_size=3",
            headers=auth_header(token),
        ).get_json()
        assert data["has_more"] is True
        assert len(data["images"]) == 3

    @patch("services.images.storage")
    def test_has_more_false_when_all_fit(self, mock_storage, client, photographer, library):
        mock_storage.get_presigned_url.return_value = "http://example.com/img"
        make_images(library, 3)
        token = make_token(photographer)
        data = client.get(
            f"/api/v1/libraries/{library.id}/images?page_size=10",
            headers=auth_header(token),
        ).get_json()
        assert data["has_more"] is False

    @patch("services.images.storage")
    def test_page_2_returns_remaining_items(
        self, mock_storage, client, photographer, library
    ):
        mock_storage.get_presigned_url.return_value = "http://example.com/img"
        make_images(library, 5)
        token = make_token(photographer)
        data = client.get(
            f"/api/v1/libraries/{library.id}/images?page=2&page_size=3",
            headers=auth_header(token),
        ).get_json()
        assert len(data["images"]) == 2
        assert data["has_more"] is False


# ---------------------------------------------------------------------------
# POST /api/v1/libraries/<id>/images — quota boundaries
# ---------------------------------------------------------------------------


from unittest.mock import PropertyMock


def _limits(storage=None, media=5000):
    return {
        "max_libraries": 10,
        "max_images_per_library": media,
        "max_storage_bytes": storage if storage is not None else 10**9,
    }


def _patch_limits(**kwargs):
    return patch.object(
        User, "effective_limits", new_callable=PropertyMock, return_value=_limits(**kwargs)
    )


class TestListMedia:
    """GET /images returns photos and videos merged, newest first."""

    @staticmethod
    def _add_video(library, uuid, created_at, status):
        db.session.add(
            Video(
                uuid=uuid,
                library_id=library.id,
                s3_key=f"{uuid}.mp4",
                original_filename=f"{uuid}.mp4",
                content_type="video/mp4",
                size=2048,
                processing_status=status,
                created_at=created_at,
            )
        )

    @staticmethod
    def _add_image(library, name, created_at, status=ImageProcessingStatus.ready):
        db.session.add(
            Image(
                library_id=library.id,
                uuid=name,
                s3_key=f"{name}.jpg",
                original_filename=f"{name}.jpg",
                content_type="image/jpeg",
                size=1024,
                created_at=created_at,
                processing_status=status,
            )
        )

    @pytest.fixture
    def mixed(self, library):
        t = lambda day: datetime(2026, 1, day, tzinfo=timezone.utc)
        self._add_image(library, "photo-old", t(1))
        self._add_video(library, "video-ready", t(2), VideoProcessingStatus.ready)
        self._add_image(library, "photo-new", t(3))
        self._add_video(library, "video-busy", t(4), VideoProcessingStatus.processing)
        db.session.commit()
        return library

    def _list(self, client, photographer, library, query=""):
        with patch("blueprints.api.images.storage") as st:
            st.presign_many.side_effect = lambda reqs, **kw: {
                r: f"http://s3/{r[0]}" for r in reqs
            }
            res = client.get(
                f"/api/v1/libraries/{library.id}/images{query}",
                headers=auth_header(make_token(photographer)),
            )
        return res

    def test_photos_and_videos_are_merged_newest_first(
        self, client, photographer, mixed
    ):
        res = self._list(client, photographer, mixed)

        assert res.status_code == 200
        body = res.get_json()
        assert body["total"] == 4
        assert [(i["media_type"], i["uuid"]) for i in body["images"]] == [
            ("video", "video-busy"),
            ("photo", "photo-new"),
            ("video", "video-ready"),
            ("photo", "photo-old"),
        ]

    def test_ready_video_has_presigned_urls(self, client, photographer, mixed):
        items = {i["uuid"]: i for i in self._list(client, photographer, mixed).get_json()["images"]}
        ready = db.session.execute(
            select(Video).where(Video.uuid == "video-ready")
        ).scalar_one()

        item = items["video-ready"]
        assert item["processing_status"] == "ready"
        assert item["original_url"] == f"http://s3/{ready.storage_path('originals')}"
        assert item["thumb_url"] == f"http://s3/{ready.storage_path('thumbs')}"

    def test_unfinished_video_has_no_urls(self, client, photographer, mixed):
        items = {i["uuid"]: i for i in self._list(client, photographer, mixed).get_json()["images"]}

        item = items["video-busy"]
        assert item["processing_status"] == "processing"
        assert item["original_url"] is None
        assert item["thumb_url"] is None

    def test_photo_keeps_all_three_urls(self, client, photographer, mixed):
        items = {i["uuid"]: i for i in self._list(client, photographer, mixed).get_json()["images"]}

        photo = items["photo-new"]
        assert photo["processing_status"] == "ready"
        assert photo["original_url"] and photo["preview_url"] and photo["thumb_url"]

    @pytest.mark.parametrize(
        "status", [ImageProcessingStatus.processing, ImageProcessingStatus.failed]
    )
    def test_unfinished_photo_has_only_the_original_url(
        self, client, photographer, library, status
    ):
        self._add_image(library, "photo-busy", datetime(2026, 1, 5, tzinfo=timezone.utc), status)
        db.session.commit()

        (photo,) = self._list(client, photographer, library).get_json()["images"]

        assert photo["processing_status"] == status.value
        assert photo["original_url"]
        assert photo["preview_url"] is None
        assert photo["thumb_url"] is None

    def test_photo_lists_its_scan_status(self, client, photographer, mixed):
        items = {i["uuid"]: i for i in self._list(client, photographer, mixed).get_json()["images"]}

        assert items["photo-new"]["scan_status"] == "clean"
        assert items["photo-new"]["scan_reason"] is None
        assert items["video-ready"]["scan_status"] == "clean"

    def test_rejected_photo_is_listed_with_its_reason_and_no_urls(
        self, client, photographer, library
    ):
        from models import ScanStatus

        self._add_image(
            library, "photo-bad", datetime(2026, 1, 5, tzinfo=timezone.utc),
            ImageProcessingStatus.failed,
        )
        img = db.session.execute(select(Image).where(Image.uuid == "photo-bad")).scalar_one()
        img.scan_status = ScanStatus.rejected
        img.scan_reason = "type_mismatch"
        db.session.commit()

        (photo,) = self._list(client, photographer, library).get_json()["images"]

        assert photo["scan_status"] == "rejected"
        assert photo["scan_reason"] == "type_mismatch"
        assert photo["original_url"] is None
        assert photo["preview_url"] is None
        assert photo["thumb_url"] is None

    def test_pagination_spans_both_media_types(self, client, photographer, mixed):
        page1 = self._list(client, photographer, mixed, "?page_size=3").get_json()
        page2 = self._list(client, photographer, mixed, "?page_size=3&page=2").get_json()

        assert page1["has_more"] is True
        assert [i["uuid"] for i in page1["images"]] == [
            "video-busy",
            "photo-new",
            "video-ready",
        ]
        assert page2["has_more"] is False
        assert [i["uuid"] for i in page2["images"]] == ["photo-old"]

    def test_deleted_video_is_not_listed(self, client, photographer, mixed):
        video = db.session.execute(
            select(Video).where(Video.uuid == "video-ready")
        ).scalar_one()
        video.deleted_at = datetime.now(timezone.utc)
        db.session.commit()

        body = self._list(client, photographer, mixed).get_json()

        assert body["total"] == 3
        assert "video-ready" not in [i["uuid"] for i in body["images"]]


class TestGetImage:
    def _get(self, client, photographer, library_id, image_id):
        with patch("blueprints.api.images.storage") as st:
            st.get_presigned_url.side_effect = lambda key: f"http://s3/{key}"
            return client.get(
                f"/api/v1/libraries/{library_id}/images/{image_id}",
                headers=auth_header(make_token(photographer)),
            )

    def _image(self, library, status, **kw):
        img = Image(
            library_id=library.id, s3_key="g.jpg", original_filename="g.jpg",
            content_type="image/jpeg", size=1, processing_status=status, **kw,
        )
        db.session.add(img)
        db.session.commit()
        return img

    def test_processing_photo_has_no_preview_urls(self, client, photographer, library):
        img = self._image(library, ImageProcessingStatus.processing)
        res = self._get(client, photographer, library.id, img.id)
        assert res.status_code == 200
        body = res.get_json()
        assert body["id"] == img.id
        assert body["processing_status"] == "processing"
        assert body["preview_url"] is None and body["thumb_url"] is None

    def test_ready_photo_has_urls(self, client, photographer, library):
        img = self._image(library, ImageProcessingStatus.ready)
        body = self._get(client, photographer, library.id, img.id).get_json()
        assert body["processing_status"] == "ready"
        assert body["thumb_url"].endswith("/thumbs/g.jpg")
        assert body["preview_url"].endswith("/previews/g.jpg")

    def test_deleted_or_unknown_photo_is_404(self, client, photographer, library):
        img = self._image(library, ImageProcessingStatus.ready, deleted_at=datetime(2026, 1, 1))
        assert self._get(client, photographer, library.id, img.id).status_code == 404
        assert self._get(client, photographer, library.id, 999_999).status_code == 404

    def test_other_photographers_library_is_404(self, client, photographer, library):
        other = User(email="other-get@test.com", active=True)
        db.session.add(other)
        db.session.commit()
        lib = Library(user_id=other.id, name="Other")
        db.session.add(lib)
        db.session.commit()
        img = self._image(lib, ImageProcessingStatus.ready)
        assert self._get(client, photographer, lib.id, img.id).status_code == 404

    def test_requires_auth(self, client, library):
        res = client.get(f"/api/v1/libraries/{library.id}/images/1")
        assert res.status_code == 401

    def test_requires_photographer_role(self, client, library):
        user = User(email="no-role-get@test.com", active=True)
        db.session.add(user)
        db.session.commit()
        img = self._image(library, ImageProcessingStatus.ready)
        res = self._get(client, user, library.id, img.id)
        assert res.status_code == 403


class TestUploadPixelLimitAndSize:
    @pytest.mark.parametrize("orientation", ["no-exif", None, 6])
    @patch("services.images.storage")
    def test_png_upload_does_not_decode_the_pixels(
        self, mock_storage, orientation, client, photographer, library
    ):
        # getexif() on a PNG without an eXIf chunk in the header loads the whole
        # image; the request reads the size and orientation from the header only.
        if orientation == "no-exif":
            buf = io.BytesIO()
            PilImage.new("RGBA", (30, 20), "green").save(buf, format="PNG")
            data = buf.getvalue()
        else:
            data = make_png_with_private_metadata(size=(30, 20), orientation=orientation)
        with patch.object(
            PngImagePlugin.PngImageFile, "load", side_effect=AssertionError("pixel decode")
        ) as load:
            res = upload(
                client, library.id, make_token(photographer), data, "p.png", "image/png"
            )
        load.assert_not_called()
        assert res.status_code == 201, res.get_json()
        body = res.get_json()
        assert (body["width"], body["height"]) == ((20, 30) if orientation == 6 else (30, 20))

    @pytest.mark.parametrize("keep", [0.5, 0.9])
    @patch("services.images.storage")
    def test_cut_off_jpeg_is_rejected_without_a_decode(
        self, mock_storage, keep, client, photographer, library
    ):
        # The request no longer decodes the pixels; the metadata stripper still
        # needs the EOI after the scan, so a cut-off upload is never stored.
        noise = PilImage.effect_noise((64, 48), 50).convert("RGB")
        buf = io.BytesIO()
        noise.save(buf, format="JPEG")
        data = buf.getvalue()
        res = upload(
            client, library.id, make_token(photographer),
            data[: int(len(data) * keep)], "cut.jpg", "image/jpeg",
        )
        assert res.status_code == 415
        mock_storage.upload_fileobj.assert_not_called()
        assert _photo_jobs() == []

    @patch("services.images.storage")
    def test_image_over_the_pixel_limit_is_rejected(
        self, mock_storage, client, photographer, library
    ):
        with patch("services.images.MAX_IMAGE_PIXELS", 3):
            res = upload(
                client, library.id, make_token(photographer),
                make_jpeg_bytes(), "big.jpg", "image/jpeg",
            )
        assert res.status_code == 413
        assert res.get_json()["error"].startswith("Image dimensions too large (max ")
        mock_storage.upload_fileobj.assert_not_called()
        assert _photo_jobs() == []

    @patch("services.images.storage")
    def test_decompression_bomb_is_rejected_as_too_large(
        self, mock_storage, client, photographer, library
    ):
        with patch("PIL.Image.MAX_IMAGE_PIXELS", 1):
            res = upload(
                client, library.id, make_token(photographer),
                make_jpeg_with_private_metadata(size=(8, 4)), "bomb.jpg", "image/jpeg",
            )
        assert res.status_code == 413
        mock_storage.upload_fileobj.assert_not_called()

    @patch("services.images.storage")
    def test_size_is_read_from_the_header_and_follows_orientation(
        self, mock_storage, client, photographer, library
    ):
        jpeg = make_jpeg_with_private_metadata(orientation=6, size=(8, 4))
        with patch("services.images.ImageOps.exif_transpose") as transpose:
            res = upload(client, library.id, make_token(photographer), jpeg, "r.jpg", "image/jpeg")
        assert res.status_code == 201
        data = res.get_json()
        assert (data["width"], data["height"]) == (4, 8)
        transpose.assert_not_called()  # no pixel decode in the request

    @patch("services.images.storage")
    def test_upright_photo_keeps_its_size(self, mock_storage, client, photographer, library):
        jpeg = make_jpeg_with_private_metadata(orientation=1, size=(8, 4))
        res = upload(client, library.id, make_token(photographer), jpeg, "r.jpg", "image/jpeg")
        data = res.get_json()
        assert (data["width"], data["height"]) == (8, 4)


class TestUploadImageQuotas:
    def _upload(self, client, photographer, library):
        return upload(
            client, library.id, make_token(photographer), make_jpeg_bytes(), "a.jpg", "image/jpeg"
        )

    @patch("services.images.storage")
    def test_media_count_below_limit_allowed(self, _s, client, photographer, library):
        make_images(library, 2)
        with _patch_limits(media=3):
            res = self._upload(client, photographer, library)
        assert res.status_code == 201

    @patch("services.images.storage")
    def test_media_count_at_limit_rejected(self, _s, client, photographer, library):
        make_images(library, 3)
        with _patch_limits(media=3):
            res = self._upload(client, photographer, library)
        assert res.status_code == 422

    @patch("services.images.storage")
    def test_storage_exactly_at_limit_allowed(self, _s, client, photographer, library):
        size = len(make_jpeg_bytes())
        make_images(library, 1)  # 1024 bytes
        with _patch_limits(storage=1024 + size):
            res = self._upload(client, photographer, library)
        assert res.status_code == 201

    @patch("services.images.storage")
    def test_storage_one_byte_over_rejected(self, _s, client, photographer, library):
        size = len(make_jpeg_bytes())
        make_images(library, 1)
        with _patch_limits(storage=1024 + size - 1):
            res = self._upload(client, photographer, library)
        assert res.status_code == 422

    @patch("services.images.storage")
    def test_storage_overshoot_rejected(self, _s, client, photographer, library):
        make_images(library, 1)
        with _patch_limits(storage=1024 + 10):
            res = self._upload(client, photographer, library)
        assert res.status_code == 422
        assert res.get_json()["error"].endswith("for your subscription.")


def _forbid_library_access(monkeypatch):
    """Fail if a request lazy-loads Image.library / Video.library."""

    def boom(self):
        raise AssertionError("library relationship was lazy-loaded")

    monkeypatch.setattr(Image, "library", property(boom))
    monkeypatch.setattr(Video, "library", property(boom))


class TestListImagesLazyLoading:
    def test_list_images_does_not_lazy_load_library_per_image(
        self, client, photographer, library, monkeypatch
    ):
        make_images(library, 5)
        token = make_token(photographer)
        _forbid_library_access(monkeypatch)

        with patch("services.storage.get_presigned_url", return_value="http://x/y"):
            res = client.get(
                f"/api/v1/libraries/{library.id}/images",
                headers=auth_header(token),
            )

        assert res.status_code == 200
        assert len(res.get_json()["images"]) == 5


class TestUploadFilenameSanitising:
    # The multipart parser unescapes backslashes in the quoted filename: the
    # escaped form below arrives as ..\a.jpg (one backslash) in request.files.
    @pytest.mark.parametrize("filename", ["../../a.jpg", "..\\\\a.jpg", "a\x00.jpg"])
    @patch("services.images.storage")
    def test_path_and_control_chars_are_stripped(
        self, _s, client, photographer, library, filename
    ):
        res = upload(
            client, library.id, make_token(photographer), make_jpeg_bytes(), filename, "image/jpeg"
        )
        assert res.status_code == 201
        image = db.session.execute(select(Image)).scalar_one()
        assert image.original_filename == "a.jpg"

    @patch("services.images.storage")
    def test_empty_after_sanitising_uses_fallback(self, _s, client, photographer, library):
        res = upload(
            client, library.id, make_token(photographer), make_jpeg_bytes(), "../", "image/jpeg"
        )
        assert res.status_code == 201
        image = db.session.execute(select(Image)).scalar_one()
        assert image.original_filename == "upload.jpg"

    @patch("services.images.storage")
    def test_long_name_is_capped(self, _s, client, photographer, library):
        res = upload(
            client,
            library.id,
            make_token(photographer),
            make_jpeg_bytes(),
            "x" * 400 + ".jpg",
            "image/jpeg",
        )
        assert res.status_code == 201
        image = db.session.execute(select(Image)).scalar_one()
        assert len(image.original_filename) == 255
        assert image.original_filename.endswith(".jpg")


class TestListMediaPresignBatching:
    """A page of URLs costs one MGET and at most one pipelined write (#666)."""

    @staticmethod
    def _redis(store):
        from unittest.mock import MagicMock

        r = MagicMock()
        r.get.side_effect = lambda k: store.get(k)
        r.mget.side_effect = lambda keys: [store.get(k) for k in keys]
        pipe = r.pipeline.return_value
        pipe.setex.side_effect = lambda k, ttl, v: store.__setitem__(k, v)
        return r

    @staticmethod
    def _presigned_calls(mock_method):
        return [c for c in mock_method.call_args_list if str(c.args[0]).startswith("presigned")]

    def _get(self, client, photographer, library, redis):
        from unittest.mock import MagicMock

        public = MagicMock()
        public.generate_presigned_url.side_effect = (
            lambda op, Params, ExpiresIn: f"https://signed/{Params['Key']}"
        )
        with patch("services.redis_client.get_redis", return_value=redis), \
                patch("services.storage._public_client", public):
            res = client.get(
                f"/api/v1/libraries/{library.id}/images",
                headers=auth_header(make_token(photographer)),
            )
        assert res.status_code == 200
        return res.get_json(), public

    @pytest.fixture
    def page(self, library):
        make_images(library, 3)
        TestListMedia._add_video(
            library, "video-ready", datetime(2020, 1, 1, tzinfo=timezone.utc),
            VideoProcessingStatus.ready,
        )
        db.session.commit()
        return library

    def test_cold_page_one_mget_one_pipeline(self, client, photographer, page):
        store = {}
        redis = self._redis(store)

        body, public = self._get(client, photographer, page, redis)

        redis.mget.assert_called_once()
        (keys,), _ = redis.mget.call_args
        assert len(keys) == 3 * 3 + 2
        assert all(k.startswith("presigned:") for k in keys)
        assert self._presigned_calls(redis.get) == []
        assert self._presigned_calls(redis.setex) == []
        pipe = redis.pipeline.return_value
        pipe.execute.assert_called_once()
        assert pipe.setex.call_count == 11
        assert {c.args[1] for c in pipe.setex.call_args_list} == {1800}
        assert public.generate_presigned_url.call_count == 11
        video = next(i for i in body["images"] if i["media_type"] == "video")
        v = db.session.execute(select(Video).where(Video.uuid == "video-ready")).scalar_one()
        assert video["original_url"] == f"https://signed/{v.storage_path('originals')}"
        assert video["thumb_url"] == f"https://signed/{v.storage_path('thumbs')}"

    def test_warm_page_no_write_no_signing(self, client, photographer, page):
        store = {}
        cold, _ = self._get(client, photographer, page, self._redis(store))
        redis = self._redis(store)

        warm, public = self._get(client, photographer, page, redis)

        assert warm["images"] == cold["images"]
        redis.mget.assert_called_once()
        redis.pipeline.return_value.execute.assert_not_called()
        public.generate_presigned_url.assert_not_called()

    def test_mixed_page_signs_only_misses(self, client, photographer, page):
        store = {}
        self._get(client, photographer, page, self._redis(store))
        evicted = sorted(store)[:2]
        for k in evicted:
            del store[k]
        redis = self._redis(store)

        _, public = self._get(client, photographer, page, redis)

        redis.mget.assert_called_once()
        assert public.generate_presigned_url.call_count == 2
        pipe = redis.pipeline.return_value
        pipe.execute.assert_called_once()
        assert sorted(c.args[0] for c in pipe.setex.call_args_list) == evicted
