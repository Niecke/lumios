"""
Tests for watermark endpoints:
  POST   /api/v1/libraries/<id>/watermark        upload PNG logo
  DELETE /api/v1/libraries/<id>/watermark        remove logo
  GET    /api/v1/libraries/<id>/watermark/preview live preview JPEG
  POST   /api/v1/libraries/<id>/watermark/apply  re-render all previews
  PATCH  /api/v1/libraries/<id>                  watermark_scale / watermark_position

Also covers:
  _create_watermarked_preview() with and without logo
  the pixel limit on logo upload and _load_library_logo()
"""

import io
import os
from datetime import datetime, timedelta, timezone
from unittest.mock import patch

import pytest
from PIL import Image as PilImage

from sqlalchemy import text

from models import db, User, Role, Library, Image, ImageProcessingStatus, SubscriptionType
from services.token import create_token


# ---------------------------------------------------------------------------
# Helpers
# ---------------------------------------------------------------------------


def auth_header(token: str) -> dict:
    return {"Authorization": f"Bearer {token}"}


def make_token(user: User) -> str:
    return create_token(user.id, user.email, [r.name for r in user.roles])


def make_png_bytes(width: int = 4, height: int = 4, mode: str = "RGBA") -> bytes:
    buf = io.BytesIO()
    img = PilImage.new(mode, (width, height), color=(255, 0, 0, 200))
    img.save(buf, format="PNG")
    return buf.getvalue()


def make_jpeg_bytes(width: int = 8, height: int = 6) -> bytes:
    buf = io.BytesIO()
    img = PilImage.new("RGB", (width, height), color=(100, 150, 200))
    img.save(buf, format="JPEG", quality=95)
    return buf.getvalue()


def upload_logo(client, library_id, token, data, content_type="image/png"):
    return client.post(
        f"/api/v1/libraries/{library_id}/watermark",
        data={"file": (io.BytesIO(data), "logo.png", content_type)},
        headers=auth_header(token),
        content_type="multipart/form-data",
    )


# ---------------------------------------------------------------------------
# Fixtures
# ---------------------------------------------------------------------------


def _cover_jobs():
    return db.session.execute(
        text(
            "SELECT queue_name, queueing_lock FROM procrastinate_jobs "
            "WHERE task_name = 'generate_library_cover'"
        )
    ).mappings().all()


@pytest.fixture
def photographer_role():
    role = Role(name="photographer", description="Photographer")
    db.session.add(role)
    db.session.commit()
    return role


@pytest.fixture
def photographer(photographer_role):
    user = User(
        email="photo@test.com",
        active=True,
        subscription=SubscriptionType.premium,
    )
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


@pytest.fixture
def library_with_image(library, photographer):
    """Library that already has one image (needed for the preview endpoint)."""
    img = Image(
        library_id=library.id,
        s3_key="test-uuid.jpg",
        original_filename="test.jpg",
        content_type="image/jpeg",
        size=1000,
        width=8,
        height=6,
    )
    db.session.add(img)
    db.session.commit()
    return library


# ---------------------------------------------------------------------------
# POST /watermark — upload logo
# ---------------------------------------------------------------------------


class TestUploadWatermark:

    @patch("blueprints.api.libraries.storage")
    def test_accepts_valid_png(self, mock_storage, client, photographer, library):
        mock_storage.get_presigned_url.return_value = "http://example.com/logo"
        token = make_token(photographer)
        res = upload_logo(client, library.id, token, make_png_bytes())
        assert res.status_code == 200
        data = res.get_json()
        import re

        assert re.fullmatch(
            rf"watermarks/{photographer.id}/{library.id}/watermark-[0-9a-f]{{8}}\.png",
            data["watermark_gcs_key"],
        )
        assert data["watermark_scale"] == 0.2
        assert data["watermark_position"] == "bottom_right"
        mock_storage.upload_fileobj.assert_called_once()

    @patch("blueprints.api.libraries.storage")
    def test_replacing_logo_changes_key_and_deletes_old_object(
        self, mock_storage, client, photographer, library
    ):
        token = make_token(photographer)
        first = upload_logo(client, library.id, token, make_png_bytes()).get_json()
        second = upload_logo(client, library.id, token, make_png_bytes()).get_json()
        assert first["watermark_gcs_key"] != second["watermark_gcs_key"]
        mock_storage.delete_object.assert_called_once_with(first["watermark_gcs_key"])

    @patch("blueprints.api.libraries.storage")
    def test_preserves_existing_scale_and_position(self, mock_storage, client, photographer, library):
        """If scale/position are already set, uploading a new logo keeps them."""
        library.watermark_scale = 0.35
        library.watermark_position = "top_left"
        db.session.commit()
        token = make_token(photographer)
        res = upload_logo(client, library.id, token, make_png_bytes())
        assert res.status_code == 200
        data = res.get_json()
        assert data["watermark_scale"] == 0.35
        assert data["watermark_position"] == "top_left"

    def test_rejects_jpeg_as_watermark(self, client, photographer, library):
        token = make_token(photographer)
        res = upload_logo(client, library.id, token, make_jpeg_bytes(), content_type="image/jpeg")
        assert res.status_code == 415
        assert "PNG" in res.get_json()["error"]

    def test_rejects_wrong_magic_bytes(self, client, photographer, library):
        token = make_token(photographer)
        # Claim PNG but send JPEG bytes
        res = upload_logo(client, library.id, token, make_jpeg_bytes(), content_type="image/png")
        assert res.status_code == 415
        assert "does not match" in res.get_json()["error"]

    def test_rejects_no_file(self, client, photographer, library):
        token = make_token(photographer)
        res = client.post(
            f"/api/v1/libraries/{library.id}/watermark",
            headers=auth_header(token),
            content_type="multipart/form-data",
        )
        assert res.status_code == 400

    def test_requires_auth(self, client, library):
        res = upload_logo(client, library.id, "badtoken", make_png_bytes())
        assert res.status_code == 401

    def test_returns_404_for_wrong_library(self, client, photographer):
        token = make_token(photographer)
        res = upload_logo(client, 9999, token, make_png_bytes())
        assert res.status_code == 404


# ---------------------------------------------------------------------------
# DELETE /watermark — remove logo
# ---------------------------------------------------------------------------


class TestWatermarkPixelLimit:

    @patch("services.images.MAX_IMAGE_PIXELS", 10)
    @patch("blueprints.api.libraries.storage")
    def test_rejects_logo_over_pixel_limit(self, mock_storage, client, photographer, library):
        library.watermark_gcs_key = "watermarks/old.png"
        db.session.commit()
        token = make_token(photographer)
        res = upload_logo(client, library.id, token, make_png_bytes(4, 4))
        assert res.status_code == 413
        assert res.get_json()["error"].startswith("Watermark dimensions too large")
        mock_storage.upload_fileobj.assert_not_called()
        db.session.refresh(library)
        assert library.watermark_gcs_key == "watermarks/old.png"

    @patch("services.images.MAX_IMAGE_PIXELS", 10)
    @patch("services.images.storage")
    def test_load_library_logo_over_limit_returns_none(self, mock_storage, app, library):
        from services.images import _load_library_logo

        library.watermark_gcs_key = "watermarks/big.png"
        mock_storage.get_object_bytes.return_value = make_png_bytes(4, 4)
        with app.app_context(), \
                patch.object(PilImage.Image, "load", autospec=True) as mock_load:
            assert _load_library_logo(library) is None
        mock_load.assert_not_called()

    @patch("services.images.storage")
    def test_load_library_logo_under_limit_returns_rgba(self, mock_storage, app, library):
        from services.images import _load_library_logo

        library.watermark_gcs_key = "watermarks/ok.png"
        mock_storage.get_object_bytes.return_value = make_png_bytes(4, 4)
        with app.app_context():
            logo = _load_library_logo(library)
        assert logo is not None and logo.mode == "RGBA" and logo.size == (4, 4)


class TestDeleteWatermark:

    @patch("blueprints.api.libraries.storage")
    def test_clears_watermark_key(self, mock_storage, client, photographer, library):
        library.watermark_gcs_key = f"watermarks/{photographer.id}/{library.id}/watermark.png"
        db.session.commit()
        token = make_token(photographer)
        res = client.delete(
            f"/api/v1/libraries/{library.id}/watermark",
            headers=auth_header(token),
        )
        assert res.status_code == 200
        data = res.get_json()
        assert data["watermark_gcs_key"] is None
        mock_storage.delete_object.assert_called_once()

    @patch("blueprints.api.libraries.storage")
    def test_idempotent_when_no_logo_set(self, mock_storage, client, photographer, library):
        token = make_token(photographer)
        res = client.delete(
            f"/api/v1/libraries/{library.id}/watermark",
            headers=auth_header(token),
        )
        assert res.status_code == 200
        mock_storage.delete_object.assert_not_called()

    def test_requires_auth(self, client, library):
        res = client.delete(
            f"/api/v1/libraries/{library.id}/watermark",
            headers=auth_header("badtoken"),
        )
        assert res.status_code == 401


# ---------------------------------------------------------------------------
# GET /watermark/preview — live preview JPEG
# ---------------------------------------------------------------------------


class TestWatermarkPreview:

    def test_returns_400_when_no_logo(self, client, photographer, library):
        token = make_token(photographer)
        res = client.get(
            f"/api/v1/libraries/{library.id}/watermark/preview",
            headers=auth_header(token),
        )
        assert res.status_code == 400
        assert "No watermark" in res.get_json()["error"]

    @patch("services.images.storage")
    def test_returns_jpeg_with_placeholder_when_no_photos(self, mock_img_storage, client, photographer, library):
        """No photos in library → placeholder image is used; preview is still returned."""
        library.watermark_gcs_key = "watermarks/1/1/watermark.png"
        db.session.commit()
        mock_img_storage.get_object_bytes.return_value = make_png_bytes()
        token = make_token(photographer)
        res = client.get(
            f"/api/v1/libraries/{library.id}/watermark/preview",
            headers=auth_header(token),
        )
        assert res.status_code == 200
        assert res.content_type == "image/jpeg"
        assert len(res.data) > 0

    @patch("services.images.storage")
    @patch("blueprints.api.libraries.storage")
    def test_returns_jpeg(self, mock_lib_storage, mock_img_storage, client, photographer, library_with_image):
        library_with_image.watermark_gcs_key = f"watermarks/{photographer.id}/{library_with_image.id}/watermark.png"
        db.session.commit()

        def get_bytes(key: str) -> bytes:
            return make_png_bytes() if "watermarks" in key else make_jpeg_bytes()

        mock_lib_storage.get_object_bytes.side_effect = get_bytes
        mock_img_storage.get_object_bytes.side_effect = get_bytes
        token = make_token(photographer)
        res = client.get(
            f"/api/v1/libraries/{library_with_image.id}/watermark/preview",
            query_string={"scale": "0.2", "position": "bottom_right"},
            headers=auth_header(token),
        )
        assert res.status_code == 200
        assert res.content_type == "image/jpeg"
        assert len(res.data) > 0

    @patch("services.images.storage")
    @patch("blueprints.api.libraries.storage")
    def test_sample_is_the_newest_ready_photo(
        self, mock_lib_storage, mock_img_storage, client, photographer, library_with_image
    ):
        library = library_with_image
        library.watermark_gcs_key = f"watermarks/{photographer.id}/{library.id}/watermark.png"
        db.session.add(
            Image(
                library_id=library.id,
                s3_key="busy.jpg",
                original_filename="busy.jpg",
                content_type="image/jpeg",
                size=1000,
                processing_status=ImageProcessingStatus.processing,
            )
        )
        db.session.commit()

        def get_bytes(key: str) -> bytes:
            return make_png_bytes() if "watermarks" in key else make_jpeg_bytes()

        mock_lib_storage.get_object_bytes.side_effect = get_bytes
        mock_img_storage.get_object_bytes.side_effect = get_bytes
        res = client.get(
            f"/api/v1/libraries/{library.id}/watermark/preview",
            headers=auth_header(make_token(photographer)),
        )
        assert res.status_code == 200
        (call,) = mock_lib_storage.get_object_bytes.call_args_list
        assert call.args[0].endswith("/originals/test-uuid.jpg")

    @patch("blueprints.api.libraries.storage")
    def test_rejects_invalid_position(self, mock_storage, client, photographer, library_with_image):
        library_with_image.watermark_gcs_key = "watermarks/x/y/watermark.png"
        db.session.commit()
        token = make_token(photographer)
        res = client.get(
            f"/api/v1/libraries/{library_with_image.id}/watermark/preview",
            query_string={"scale": "0.2", "position": "diagonal"},
            headers=auth_header(token),
        )
        assert res.status_code == 400

    def test_requires_auth(self, client, library):
        res = client.get(
            f"/api/v1/libraries/{library.id}/watermark/preview",
            headers=auth_header("badtoken"),
        )
        assert res.status_code == 401


class TestWatermarkPreviewRenderSlot:
    """Uncached renders are serialised per process (memory bound with gthread)."""

    @patch("services.images.storage")
    @patch("blueprints.api.libraries.storage")
    def test_render_holds_the_slot(self, mock_lib_storage, mock_img_storage, client, photographer, library_with_image):
        import blueprints.api.libraries as libraries_module

        library_with_image.watermark_gcs_key = f"watermarks/{photographer.id}/{library_with_image.id}/watermark.png"
        db.session.commit()

        def get_bytes(key: str) -> bytes:
            return make_png_bytes() if "watermarks" in key else make_jpeg_bytes()

        mock_lib_storage.get_object_bytes.side_effect = get_bytes
        mock_img_storage.get_object_bytes.side_effect = get_bytes
        slot_free_during_render = []
        real_render = libraries_module._create_watermarked_preview

        def render(*args, **kwargs):
            free = libraries_module._PREVIEW_RENDER_SLOT.acquire(blocking=False)
            if free:
                libraries_module._PREVIEW_RENDER_SLOT.release()
            slot_free_during_render.append(free)
            return real_render(*args, **kwargs)

        with patch.object(libraries_module, "_create_watermarked_preview", side_effect=render):
            res = client.get(
                f"/api/v1/libraries/{library_with_image.id}/watermark/preview",
                headers=auth_header(make_token(photographer)),
            )

        assert res.status_code == 200
        assert slot_free_during_render == [False]
        assert libraries_module._PREVIEW_RENDER_SLOT.acquire(blocking=False)
        libraries_module._PREVIEW_RENDER_SLOT.release()

    @patch("blueprints.api.libraries.storage")
    def test_failed_render_releases_the_slot(self, mock_lib_storage, client, photographer, library_with_image):
        import blueprints.api.libraries as libraries_module

        library_with_image.watermark_gcs_key = f"watermarks/{photographer.id}/{library_with_image.id}/watermark.png"
        db.session.commit()
        mock_lib_storage.get_object_bytes.side_effect = RuntimeError("storage down")

        res = client.get(
            f"/api/v1/libraries/{library_with_image.id}/watermark/preview",
            headers=auth_header(make_token(photographer)),
        )

        assert res.status_code == 502
        assert libraries_module._PREVIEW_RENDER_SLOT.acquire(blocking=False)
        libraries_module._PREVIEW_RENDER_SLOT.release()

    @patch("blueprints.api.libraries.cache_set_bytes_capped")
    @patch("blueprints.api.libraries.storage")
    def test_waiting_request_uses_preview_cached_meanwhile(
        self, mock_lib_storage, mock_set, client, photographer, library_with_image
    ):
        """A miss before the slot and a hit inside it: no download, no render."""
        import blueprints.api.libraries as libraries_module

        library_with_image.watermark_gcs_key = f"watermarks/{photographer.id}/{library_with_image.id}/watermark.png"
        db.session.commit()

        with patch.object(
            libraries_module, "cache_get_bytes", side_effect=[None, b"\xff\xd8cached"]
        ) as mock_get, patch.object(libraries_module, "_create_watermarked_preview") as mock_render:
            res = client.get(
                f"/api/v1/libraries/{library_with_image.id}/watermark/preview",
                headers=auth_header(make_token(photographer)),
            )

        assert res.status_code == 200
        assert res.data == b"\xff\xd8cached"
        assert mock_get.call_count == 2
        mock_render.assert_not_called()
        mock_lib_storage.get_object_bytes.assert_not_called()
        mock_set.assert_not_called()

    @patch("blueprints.api.libraries.cache_get_bytes", return_value=None)
    @patch("services.images.storage")
    @patch("blueprints.api.libraries.storage")
    def test_preview_is_cached_before_the_slot_is_released(
        self, mock_lib_storage, mock_img_storage, _get, client, photographer, library_with_image
    ):
        import blueprints.api.libraries as libraries_module

        library_with_image.watermark_gcs_key = f"watermarks/{photographer.id}/{library_with_image.id}/watermark.png"
        db.session.commit()

        def get_bytes(key: str) -> bytes:
            return make_png_bytes() if "watermarks" in key else make_jpeg_bytes()

        mock_lib_storage.get_object_bytes.side_effect = get_bytes
        mock_img_storage.get_object_bytes.side_effect = get_bytes
        slot_free_while_caching = []

        def cache_set(*args, **kwargs):
            free = libraries_module._PREVIEW_RENDER_SLOT.acquire(blocking=False)
            if free:
                libraries_module._PREVIEW_RENDER_SLOT.release()
            slot_free_while_caching.append(free)

        with patch.object(libraries_module, "cache_set_bytes_capped", side_effect=cache_set):
            res = client.get(
                f"/api/v1/libraries/{library_with_image.id}/watermark/preview",
                headers=auth_header(make_token(photographer)),
            )

        assert res.status_code == 200
        assert slot_free_while_caching == [False]


class TestWatermarkPreviewCaching:

    @pytest.fixture
    def prepared(self, photographer, library_with_image):
        library_with_image.watermark_gcs_key = (
            f"watermarks/{photographer.id}/{library_with_image.id}/watermark.png"
        )
        db.session.commit()
        return library_with_image

    @staticmethod
    def _get_bytes(key: str) -> bytes:
        return make_png_bytes() if "watermarks" in key else make_jpeg_bytes()

    def _request(self, client, photographer, library, **headers):
        return client.get(
            f"/api/v1/libraries/{library.id}/watermark/preview",
            query_string={"scale": "0.2", "position": "bottom_right"},
            headers={**auth_header(make_token(photographer)), **headers},
        )

    @patch("blueprints.api.libraries.cache_set_bytes_capped")
    @patch("blueprints.api.libraries.cache_get_bytes", return_value=None)
    @patch("services.images.storage")
    @patch("blueprints.api.libraries.storage")
    def test_sets_cache_control_and_etag(
        self, lib_storage, img_storage, _get, _set, client, photographer, prepared
    ):
        lib_storage.get_object_bytes.side_effect = self._get_bytes
        img_storage.get_object_bytes.side_effect = self._get_bytes
        res = self._request(client, photographer, prepared)
        assert res.status_code == 200
        assert res.headers["Cache-Control"] == "private, max-age=60"
        assert res.headers["ETag"].startswith('"')

    @patch("blueprints.api.libraries.cache_set_bytes_capped")
    @patch("blueprints.api.libraries.cache_get_bytes", return_value=None)
    @patch("services.images.storage")
    @patch("blueprints.api.libraries.storage")
    def test_matching_if_none_match_returns_304(
        self, lib_storage, img_storage, _get, _set, client, photographer, prepared
    ):
        lib_storage.get_object_bytes.side_effect = self._get_bytes
        img_storage.get_object_bytes.side_effect = self._get_bytes
        first = self._request(client, photographer, prepared)
        etag = first.headers["ETag"]
        # same bytes via the cache path
        _get.return_value = first.data
        res = self._request(client, photographer, prepared, **{"If-None-Match": etag})
        assert res.status_code == 304
        assert res.data == b""
        assert res.headers["ETag"] == etag
        assert res.headers["Cache-Control"] == "private, max-age=60"

    @patch("blueprints.api.libraries.cache_get_bytes", return_value=b"\xff\xd8cached")
    @patch("services.images.storage")
    @patch("blueprints.api.libraries.storage")
    def test_cache_hit_skips_storage(
        self, lib_storage, img_storage, _get, client, photographer, prepared
    ):
        res = self._request(client, photographer, prepared)
        assert res.status_code == 200
        assert res.data == b"\xff\xd8cached"
        assert res.content_type == "image/jpeg"
        lib_storage.get_object_bytes.assert_not_called()
        img_storage.get_object_bytes.assert_not_called()

    @patch("blueprints.api.libraries.cache_set_bytes_capped")
    @patch("blueprints.api.libraries.cache_get_bytes", return_value=None)
    @patch("services.images.storage")
    @patch("blueprints.api.libraries.storage")
    def test_cache_miss_populates_cache(
        self, lib_storage, img_storage, _get, mock_set, client, photographer, prepared
    ):
        lib_storage.get_object_bytes.side_effect = self._get_bytes
        img_storage.get_object_bytes.side_effect = self._get_bytes
        res = self._request(client, photographer, prepared)
        mock_set.assert_called_once()
        args, kwargs = mock_set.call_args
        assert args[0].startswith(f"watermark_preview:{prepared.id}:")
        assert args[0].endswith(":0.20:bottom_right")
        assert len(args[0].split(":")) == 6  # prefix, library, sample, logo, scale, position
        assert args[1] == res.data
        assert kwargs["index_key"] == f"watermark_preview:{prepared.id}:index"
        assert kwargs["max_entries"] == 20

    @patch("blueprints.api.libraries.cache_set_bytes_capped")
    @patch("blueprints.api.libraries.cache_get_bytes", return_value=None)
    @patch("services.images.storage")
    @patch("blueprints.api.libraries.storage")
    def test_scale_is_quantised_for_key_and_render(
        self, lib_storage, img_storage, _get, mock_set, client, photographer, prepared
    ):
        lib_storage.get_object_bytes.side_effect = self._get_bytes
        img_storage.get_object_bytes.side_effect = self._get_bytes
        res = client.get(
            f"/api/v1/libraries/{prepared.id}/watermark/preview",
            query_string={"scale": "0.123", "position": "bottom_right"},
            headers=auth_header(make_token(photographer)),
        )
        assert res.status_code == 200
        assert mock_set.call_args[0][0].endswith(":0.12:bottom_right")

    @patch("blueprints.api.libraries.WATERMARK_PREVIEW_CACHE_MAX_BYTES", 1)
    @patch("blueprints.api.libraries.cache_set_bytes_capped")
    @patch("blueprints.api.libraries.cache_get_bytes", return_value=None)
    @patch("services.images.storage")
    @patch("blueprints.api.libraries.storage")
    def test_oversized_preview_is_served_but_not_cached(
        self, lib_storage, img_storage, _get, mock_set, client, photographer, prepared
    ):
        lib_storage.get_object_bytes.side_effect = self._get_bytes
        img_storage.get_object_bytes.side_effect = self._get_bytes
        res = self._request(client, photographer, prepared)
        assert res.status_code == 200
        mock_set.assert_not_called()

    @patch("blueprints.api.libraries.cache_set_bytes_capped")
    @patch("blueprints.api.libraries.cache_get_bytes", return_value=None)
    @patch("services.images.storage")
    @patch("blueprints.api.libraries.storage")
    def test_weak_if_none_match_returns_304(
        self, lib_storage, img_storage, _get, _set, client, photographer, prepared
    ):
        lib_storage.get_object_bytes.side_effect = self._get_bytes
        img_storage.get_object_bytes.side_effect = self._get_bytes
        first = self._request(client, photographer, prepared)
        _get.return_value = first.data
        res = self._request(
            client, photographer, prepared, **{"If-None-Match": "W/" + first.headers["ETag"]}
        )
        assert res.status_code == 304

    @patch("blueprints.api.libraries.invalidate_watermark_previews")
    @patch("blueprints.api.libraries.storage")
    def test_upload_watermark_invalidates_cache(
        self, mock_storage, mock_inv, client, photographer, library
    ):
        res = upload_logo(client, library.id, make_token(photographer), make_png_bytes())
        assert res.status_code == 200
        mock_inv.assert_called_once_with(library.id)

    @patch("blueprints.api.libraries.invalidate_watermark_previews")
    @patch("blueprints.api.libraries.storage")
    def test_delete_watermark_invalidates_cache(
        self, mock_storage, mock_inv, client, photographer, prepared
    ):
        res = client.delete(
            f"/api/v1/libraries/{prepared.id}/watermark",
            headers=auth_header(make_token(photographer)),
        )
        assert res.status_code == 200
        mock_inv.assert_called_once_with(prepared.id)

    @patch("services.images.cache_delete_indexed")
    def test_invalidate_deletes_library_index(self, mock_del):
        from services.images import invalidate_watermark_previews

        invalidate_watermark_previews(7)
        mock_del.assert_called_once_with("watermark_preview:7:index")


# ---------------------------------------------------------------------------
# PATCH /libraries/<id> — watermark_scale and watermark_position
# ---------------------------------------------------------------------------


class TestPatchWatermarkConfig:

    def test_sets_watermark_scale(self, client, photographer, library):
        token = make_token(photographer)
        res = client.patch(
            f"/api/v1/libraries/{library.id}",
            json={"watermark_scale": 0.3},
            headers=auth_header(token),
        )
        assert res.status_code == 200
        assert res.get_json()["watermark_scale"] == pytest.approx(0.3)

    def test_sets_watermark_position(self, client, photographer, library):
        token = make_token(photographer)
        res = client.patch(
            f"/api/v1/libraries/{library.id}",
            json={"watermark_position": "top_left"},
            headers=auth_header(token),
        )
        assert res.status_code == 200
        assert res.get_json()["watermark_position"] == "top_left"

    def test_rejects_scale_out_of_range(self, client, photographer, library):
        token = make_token(photographer)
        res = client.patch(
            f"/api/v1/libraries/{library.id}",
            json={"watermark_scale": 0.99},
            headers=auth_header(token),
        )
        assert res.status_code == 400
        assert "watermark_scale" in res.get_json()["error"]

    def test_rejects_scale_too_small(self, client, photographer, library):
        token = make_token(photographer)
        res = client.patch(
            f"/api/v1/libraries/{library.id}",
            json={"watermark_scale": 0.01},
            headers=auth_header(token),
        )
        assert res.status_code == 400

    def test_rejects_invalid_position(self, client, photographer, library):
        token = make_token(photographer)
        res = client.patch(
            f"/api/v1/libraries/{library.id}",
            json={"watermark_position": "somewhere_random"},
            headers=auth_header(token),
        )
        assert res.status_code == 400
        assert "watermark_position" in res.get_json()["error"]

    def test_accepts_all_valid_positions(self, client, photographer, library):
        token = make_token(photographer)
        for pos in ("bottom_right", "bottom_left", "top_right", "top_left", "center"):
            res = client.patch(
                f"/api/v1/libraries/{library.id}",
                json={"watermark_position": pos},
                headers=auth_header(token),
            )
            assert res.status_code == 200, f"Position {pos!r} should be accepted"


# ---------------------------------------------------------------------------
# _create_watermarked_preview() — image processing unit tests
# ---------------------------------------------------------------------------


class TestCreateWatermarkedPreview:

    def test_fallback_text_watermark_produces_valid_jpeg(self):
        from services.images import _create_watermarked_preview

        pil_img = PilImage.new("RGB", (100, 80), color=(50, 100, 150))
        buf = _create_watermarked_preview(pil_img)
        assert buf.read(3) == b"\xff\xd8\xff"  # JPEG magic bytes

    def test_logo_watermark_produces_valid_jpeg(self):
        from services.images import _create_watermarked_preview

        pil_img = PilImage.new("RGB", (200, 150), color=(50, 100, 150))
        logo = PilImage.new("RGBA", (20, 20), color=(255, 0, 0, 200))
        buf = _create_watermarked_preview(
            pil_img, logo=logo, logo_scale=0.2, logo_position="bottom_right"
        )
        assert buf.read(3) == b"\xff\xd8\xff"

    def test_large_file_stays_under_preview_max_bytes(self):
        from services.images import _create_watermarked_preview

        # Noise at 2048 px is ~2.5 MB at quality 85, ~1.9 MB at 70: the cap forces a fallback
        noise = PilImage.frombytes("RGB", (2500, 2000), os.urandom(2500 * 2000 * 3))
        with patch("services.images.PREVIEW_MAX_BYTES", 2 * 1024 * 1024):
            buf = _create_watermarked_preview(noise)
        assert buf.getbuffer().nbytes <= 2 * 1024 * 1024

    def test_falls_back_to_lower_quality_when_too_large(self):
        from services.images import _create_watermarked_preview

        pil_img = PilImage.new("RGB", (100, 80), color=(50, 100, 150))
        qualities = []
        real_save = PilImage.Image.save

        def recording_save(img, fp, *args, **kwargs):
            qualities.append(kwargs.get("quality"))
            return real_save(img, fp, *args, **kwargs)

        # Nothing fits into 1 byte: every quality is tried, the last result is kept
        with patch("services.images.PREVIEW_MAX_BYTES", 1), patch.object(
            PilImage.Image, "save", recording_save
        ):
            buf = _create_watermarked_preview(pil_img)
        assert qualities == [85, 80, 70, 60]
        assert buf.tell() == 0
        assert buf.read(3) == b"\xff\xd8\xff"

    def test_preview_quality_85(self):
        from services.images import _create_watermarked_preview, PREVIEW_QUALITY

        assert PREVIEW_QUALITY == 85
        pil_img = PilImage.new("RGB", (100, 80), color=(50, 100, 150))
        qualities = []
        real_save = PilImage.Image.save

        def recording_save(img, fp, *args, **kwargs):
            qualities.append(kwargs.get("quality"))
            return real_save(img, fp, *args, **kwargs)

        with patch.object(PilImage.Image, "save", recording_save):
            _create_watermarked_preview(pil_img)
        assert qualities == [85]

    @pytest.mark.parametrize("consume", [False, True])
    @pytest.mark.parametrize("mode", ["RGB", "RGBA", "L"])
    @pytest.mark.parametrize(
        "size, expected",
        [((4000, 3000), (2048, 1536)), ((3000, 4000), (1536, 2048))],
    )
    def test_large_image_scaled_to_preview_max_px(self, size, expected, mode, consume):
        from services.images import _create_watermarked_preview

        pil_img = PilImage.new(mode, size)
        buf = _create_watermarked_preview(pil_img, consume=consume)
        with PilImage.open(buf) as preview:
            assert preview.size == expected
            assert preview.mode == "RGB"
        if not consume:
            assert pil_img.size == size  # the caller's image is left as it was
            assert pil_img.getbbox() is None  # still all black, no watermark drawn

    def test_logo_applied_after_scaling(self):
        from services.images import _create_watermarked_preview

        pil_img = PilImage.new("RGB", (4000, 3000), color=(0, 0, 0))
        logo = PilImage.new("RGBA", (20, 20), color=(255, 0, 0, 255))
        buf = _create_watermarked_preview(pil_img, logo=logo, logo_scale=0.25, logo_position="top_left")
        with PilImage.open(buf) as preview:
            assert preview.size == (2048, 1536)
            # 25 % of the preview width (512 px), not of the original (1000 px)
            assert preview.getpixel((100, 100))[0] > 200
            assert preview.getpixel((560, 100))[0] < 60

    def test_small_image_not_upscaled(self):
        from services.images import _create_watermarked_preview

        pil_img = PilImage.new("RGB", (800, 600), color=(50, 100, 150))
        buf = _create_watermarked_preview(pil_img)
        with PilImage.open(buf) as preview:
            assert preview.size == (800, 600)

    def test_preview_clearly_smaller_than_original(self):
        from services.images import _create_watermarked_preview

        noise = PilImage.frombytes("RGB", (4000, 3000), os.urandom(4000 * 3000 * 3))
        original = io.BytesIO()
        noise.save(original, format="JPEG", quality=95)
        original_bytes = original.getbuffer().nbytes

        original.seek(0)
        with PilImage.open(original) as pil_img:
            buf = _create_watermarked_preview(pil_img)
        preview_bytes = buf.getbuffer().nbytes
        with PilImage.open(buf) as preview:
            assert max(preview.size) == 2048
        assert preview_bytes < original_bytes * 0.5

    def test_text_watermark_marks_the_photo_and_keeps_the_caller_image(self):
        from services.images import _create_watermarked_preview

        pil_img = PilImage.new("RGB", (600, 400), color=(0, 0, 0))
        buf = _create_watermarked_preview(pil_img)
        preview = PilImage.open(buf).convert("L")
        assert preview.getextrema()[1] > 40  # white text blended in
        assert pil_img.getextrema() == ((0, 0), (0, 0), (0, 0))  # not consumed

    def test_consume_watermarks_rgb_in_place_and_converts_other_modes(self):
        from services.images import _create_watermarked_preview

        rgb = PilImage.new("RGB", (300, 200), color=(0, 0, 0))
        _create_watermarked_preview(rgb, consume=True)
        rgba = PilImage.new("RGBA", (300, 200), color=(0, 0, 0, 255))
        buf = _create_watermarked_preview(rgba, consume=True)
        assert PilImage.open(buf).mode == "RGB"

    def test_logo_composited_at_all_positions(self):
        from services.images import _create_watermarked_preview

        pil_img = PilImage.new("RGB", (200, 150))
        logo = PilImage.new("RGBA", (10, 10), color=(0, 255, 0, 255))
        for position in ("bottom_right", "bottom_left", "top_right", "top_left", "center"):
            buf = _create_watermarked_preview(
                pil_img, logo=logo, logo_scale=0.1, logo_position=position
            )
            assert buf.read(3) == b"\xff\xd8\xff", f"Failed for position={position}"


# ---------------------------------------------------------------------------
# POST /watermark/apply — re-render all image previews
# ---------------------------------------------------------------------------


def _jobs(task_name):
    return db.session.execute(
        text(
            "SELECT queue_name, lock, queueing_lock, args FROM procrastinate_jobs "
            "WHERE task_name = :task ORDER BY id"
        ),
        {"task": task_name},
    ).mappings().all()


def _add_images(library, n, **kw):
    images = [
        Image(
            library_id=library.id,
            s3_key=f"img{i}.jpg",
            original_filename=f"photo{i}.jpg",
            content_type="image/jpeg",
            size=1000,
            width=8,
            height=6,
            **kw,
        )
        for i in range(n)
    ]
    db.session.add_all(images)
    db.session.commit()
    return images


class TestApplyWatermark:
    """POST /watermark/apply starts a background run and returns at once."""

    def _apply(self, client, photographer, library_id):
        return client.post(
            f"/api/v1/libraries/{library_id}/watermark/apply",
            headers=auth_header(make_token(photographer)),
        )

    @patch("services.images.storage")
    @patch("blueprints.api.libraries.storage")
    def test_apply_starts_a_run_and_queues_the_fan_out_once(
        self, mock_lib_storage, mock_img_storage, client, photographer, library
    ):
        _add_images(library, 2)
        res = self._apply(client, photographer, library.id)

        assert res.status_code == 202
        assert res.get_json() == {
            "watermark_run": {"total": 2, "done": 0, "failed": 0, "active": True}
        }
        (job,) = _jobs("apply_library_watermark")
        lib = db.session.get(Library, library.id)
        assert job["queue_name"] == "photo"
        assert job["queueing_lock"] == f"library-watermark-{library.id}"
        assert job["args"] == {"library_id": library.id, "run_id": lib.watermark_run_id}
        # nothing is decoded or written in the request
        mock_lib_storage.upload_fileobj.assert_not_called()
        mock_img_storage.upload_fileobj.assert_not_called()
        mock_img_storage.get_object_bytes.assert_not_called()
        assert _jobs("process_photo") == []

    def test_second_apply_while_active_is_409_and_queues_nothing(
        self, client, photographer, library
    ):
        _add_images(library, 3)
        assert self._apply(client, photographer, library.id).status_code == 202
        run_id = db.session.get(Library, library.id).watermark_run_id

        res = self._apply(client, photographer, library.id)

        assert res.status_code == 409
        body = res.get_json()
        assert body["error"] == "A watermark run is already in progress"
        assert body["watermark_run"] == {"total": 3, "done": 0, "failed": 0, "active": True}
        assert len(_jobs("apply_library_watermark")) == 1
        assert db.session.get(Library, library.id).watermark_run_id == run_id

    def test_finished_run_can_be_started_again(self, client, photographer, library):
        _add_images(library, 1)
        library.watermark_run_id = "old-run"
        library.watermark_run_total = 1
        library.watermark_run_done = 1
        library.watermark_run_started_at = datetime.now(timezone.utc)
        db.session.commit()

        res = self._apply(client, photographer, library.id)

        assert res.status_code == 202
        assert db.session.get(Library, library.id).watermark_run_id != "old-run"

    def test_stale_active_run_can_be_restarted(self, client, photographer, library):
        _add_images(library, 2)
        library.watermark_run_id = "lost-run"
        library.watermark_run_total = 2
        library.watermark_run_done = 1
        library.watermark_run_started_at = datetime.now(timezone.utc) - timedelta(hours=7)
        db.session.commit()

        res = self._apply(client, photographer, library.id)

        assert res.status_code == 202
        assert res.get_json()["watermark_run"] == {
            "total": 2, "done": 0, "failed": 0, "active": True,
        }

    def test_queue_failure_ends_the_run_and_returns_503(self, client, photographer, library):
        _add_images(library, 2)
        with patch("worker.open_for_defer", side_effect=RuntimeError("queue down")):
            res = self._apply(client, photographer, library.id)

        assert res.status_code == 503
        state = db.session.get(Library, library.id).watermark_run_state()
        assert state["active"] is False
        # the photographer can try again right away
        assert self._apply(client, photographer, library.id).status_code == 202

    def test_empty_library_run_is_not_active(self, client, photographer, library):
        res = self._apply(client, photographer, library.id)
        assert res.status_code == 202
        assert res.get_json()["watermark_run"] == {
            "total": 0, "done": 0, "failed": 0, "active": False,
        }

    def test_total_skips_deleted_images(self, client, photographer, library):
        _add_images(library, 1)
        _add_images(library, 1, deleted_at=datetime(2025, 1, 1))
        res = self._apply(client, photographer, library.id)
        assert res.get_json()["watermark_run"]["total"] == 1

    @patch("blueprints.api.libraries.invalidate_watermark_previews")
    def test_apply_invalidates_watermark_previews(
        self, mock_invalidate, client, photographer, library
    ):
        self._apply(client, photographer, library.id)
        mock_invalidate.assert_called_once_with(library.id)

    def test_watermark_run_in_library_detail_and_list(self, client, photographer, library):
        headers = auth_header(make_token(photographer))
        detail = client.get(f"/api/v1/libraries/uuid/{library.uuid}", headers=headers)
        assert detail.get_json()["watermark_run"] is None

        _add_images(library, 2)
        self._apply(client, photographer, library.id)

        detail = client.get(f"/api/v1/libraries/uuid/{library.uuid}", headers=headers)
        assert detail.get_json()["watermark_run"] == {
            "total": 2, "done": 0, "failed": 0, "active": True,
        }
        listed = client.get("/api/v1/libraries", headers=headers).get_json()["libraries"]
        assert listed[0]["watermark_run"]["total"] == 2

    def test_requires_auth(self, client, library):
        res = client.post(
            f"/api/v1/libraries/{library.id}/watermark/apply",
            headers=auth_header("badtoken"),
        )
        assert res.status_code == 401

    def test_returns_404_for_wrong_library(self, client, photographer):
        token = make_token(photographer)
        res = client.post(
            "/api/v1/libraries/9999/watermark/apply",
            headers=auth_header(token),
        )
        assert res.status_code == 404

    def test_returns_404_for_other_photographers_library(
        self, client, photographer, photographer_role
    ):
        other = User(email="other@test.com", active=True)
        other.roles.append(photographer_role)
        db.session.add(other)
        db.session.commit()
        lib = Library(user_id=other.id, name="Other")
        db.session.add(lib)
        db.session.commit()
        assert self._apply(client, photographer, lib.id).status_code == 404
        assert _jobs("apply_library_watermark") == []
