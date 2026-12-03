"""
Tests for the public API endpoints: /api/v1/public/libraries/*

Coverage targets:
  GET   /api/v1/public/libraries/<uuid>                          view library
  PATCH /api/v1/public/libraries/<uuid>/images/<uuid>/state      update customer state
  POST  /api/v1/public/libraries/<uuid>/finish                   finish selection
  GET   /api/v1/public/libraries/<uuid>/images/<uuid>/download   download image
  POST  /api/v1/public/libraries/<uuid>/videos/init              customer video upload
  POST  /api/v1/public/libraries/<uuid>/videos/<uuid>/finalize   customer video finalize
  GET   /api/v1/public/libraries/<uuid>/videos/<uuid>            video status
  PATCH /api/v1/public/libraries/<uuid>/videos/<uuid>/state      update customer state
  GET   /api/v1/public/libraries/<uuid>/videos/<uuid>/download   download video
  GET   /api/v1/public/libraries/<uuid>                          videos in the media list
  GET   /api/v1/public/libraries/<uuid>/download                 ZIP including videos

Private library enforcement: all four routes must return 404 when
library.is_private is True.
"""

from datetime import datetime as _datetime, timedelta, timezone

import pytest
from unittest.mock import patch
from sqlalchemy import func, select, text

from models import (
    db,
    User,
    Role,
    Library,
    Image,
    ImageProcessingStatus,
    Video,
    VideoProcessingStatus,
    AuditLog,
    AuditLogType,
    CustomerState,
    SubscriptionType,
)

BASE = "/api/v1/public"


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
def public_library(photographer):
    lib = Library(user_id=photographer.id, name="Public Gallery", is_private=False)
    db.session.add(lib)
    db.session.commit()
    return lib


@pytest.fixture
def private_library(photographer):
    lib = Library(user_id=photographer.id, name="Private Gallery", is_private=True)
    db.session.add(lib)
    db.session.commit()
    return lib


@pytest.fixture
def image_in_library(public_library):
    img = Image(
        library_id=public_library.id,
        s3_key="test-uuid.jpg",
        original_filename="test.jpg",
        content_type="image/jpeg",
        size=1024,
        width=100,
        height=100,
        customer_state=CustomerState.none,
    )
    db.session.add(img)
    db.session.commit()
    return img


# ---------------------------------------------------------------------------
# GET /api/v1/public/libraries/<uuid>
# ---------------------------------------------------------------------------


class TestGetPublicLibrary:
    def test_public_library_returns_200(self, client, public_library):
        with patch("services.storage.get_presigned_url", return_value="http://example.com/img"):
            res = client.get(f"{BASE}/libraries/{public_library.uuid}")
        assert res.status_code == 200

    def test_response_contains_library_data(self, client, public_library):
        with patch("services.storage.get_presigned_url", return_value="http://example.com/img"):
            res = client.get(f"{BASE}/libraries/{public_library.uuid}")
        data = res.get_json()
        assert data["library"]["uuid"] == public_library.uuid
        assert data["library"]["name"] == "Public Gallery"

    def test_private_library_returns_404(self, client, private_library):
        res = client.get(f"{BASE}/libraries/{private_library.uuid}")
        assert res.status_code == 404

    def test_cover_url_is_null_without_cover(self, client, public_library):
        res = client.get(f"{BASE}/libraries/{public_library.uuid}")
        assert res.get_json()["library"]["cover_url"] is None

    def test_cover_url_is_presigned_when_cover_exists(self, client, public_library):
        public_library.cover_key = "photos/1/1/covers/cover-abcd1234.jpg"
        db.session.commit()
        with patch("services.covers.storage") as st:
            st.get_presigned_url.return_value = "http://signed/cover"
            res = client.get(f"{BASE}/libraries/{public_library.uuid}")
        assert res.get_json()["library"]["cover_url"] == "http://signed/cover"

    def test_private_library_cover_is_not_reachable(self, client, private_library):
        private_library.cover_key = "photos/1/1/covers/cover-abcd1234.jpg"
        db.session.commit()
        with patch("services.covers.storage") as st:
            res = client.get(f"{BASE}/libraries/{private_library.uuid}")
        assert res.status_code == 404
        assert "cover" not in res.get_data(as_text=True)
        st.get_presigned_url.assert_not_called()

    def test_nonexistent_library_returns_404(self, client):
        res = client.get(f"{BASE}/libraries/00000000-0000-0000-0000-000000000000")
        assert res.status_code == 404


# ---------------------------------------------------------------------------
# PATCH /api/v1/public/libraries/<uuid>/images/<uuid>/state
# ---------------------------------------------------------------------------


class TestUpdateCustomerState:
    def test_valid_state_returns_200(self, client, public_library, image_in_library):
        res = client.patch(
            f"{BASE}/libraries/{public_library.uuid}/images/{image_in_library.uuid}/state",
            json={"customer_state": "liked"},
        )
        assert res.status_code == 200
        assert res.get_json()["customer_state"] == "liked"

    def test_private_library_returns_404(self, client, private_library):
        res = client.patch(
            f"{BASE}/libraries/{private_library.uuid}/images/some-uuid/state",
            json={"customer_state": "liked"},
        )
        assert res.status_code == 404


class _FakeRedis:
    """Dict-backed stand-in for the few Redis commands the page cache uses."""

    def __init__(self):
        self.data = {}
        self.reads = []

    def get(self, key):
        self.reads.append(key)
        return self.data.get(key)

    def setex(self, key, ttl, value):
        self.data[key] = value.encode() if isinstance(value, str) else value

    def incr(self, key):
        self.data[key] = str(int(self.data.get(key, b"0")) + 1).encode()
        return int(self.data[key])

    def expire(self, key, ttl):
        return True

    def scan(self, *args, **kwargs):
        raise AssertionError("SCAN must not be used for cache invalidation")

    def eval(self, script, numkeys, key, *args):
        # Only the version bump script runs here (see cache_bump_version).
        assert "INCR" in script
        if key in self.data:
            self.incr(key)
        else:
            self.data[key] = str(args[1]).encode()

    def pipeline(self):
        fake = self

        class _Pipe:
            def __init__(self):
                self.ops = []

            def __getattr__(self, name):
                return lambda *a, **kw: self.ops.append((name, a, kw))

            def execute(self):
                return [getattr(fake, n)(*a, **kw) for n, a, kw in self.ops]

        return _Pipe()


class TestPublicLibraryCacheInvalidation:
    def test_like_moves_next_read_to_a_new_cache_key(
        self, client, public_library, image_in_library
    ):
        fake = _FakeRedis()
        uuid = public_library.uuid
        url = f"{BASE}/libraries/{uuid}"
        with patch("services.redis_client.get_redis", return_value=fake), patch(
            "services.storage.get_presigned_url", return_value="http://example.com/img"
        ):
            first = client.get(url).get_json()
            assert f"public:library:{uuid}:v0:p1:s20" in fake.data

            # Second read is served from the cached page, even if the DB changes.
            image_in_library.customer_state = CustomerState.liked
            db.session.commit()
            assert client.get(url).get_json() == first
            image_in_library.customer_state = CustomerState.none
            db.session.commit()

            res = client.patch(
                f"{url}/images/{image_in_library.uuid}/state",
                json={"customer_state": "liked"},
            )
            assert res.status_code == 200
            version = int(fake.data[f"public:library:{uuid}:ver"])
            assert version > 0

            fake.reads.clear()
            fresh = client.get(url).get_json()

        assert f"public:library:{uuid}:v{version}:p1:s20" in fake.reads
        assert f"public:library:{uuid}:v{version}:p1:s20" in fake.data
        assert first["images"][0]["customer_state"] == "none"
        assert fresh["images"][0]["customer_state"] == "liked"

    def test_expired_version_is_never_reused(
        self, client, public_library, image_in_library
    ):
        fake = _FakeRedis()
        uuid = public_library.uuid
        url = f"{BASE}/libraries/{uuid}"
        ver_key = f"public:library:{uuid}:ver"
        with patch("services.redis_client.get_redis", return_value=fake), patch(
            "services.storage.get_presigned_url", return_value="http://example.com/img"
        ), patch("services.redis_client.time") as fake_time:
            fake_time.time.side_effect = [1000.0, 2000.0]
            client.patch(
                f"{url}/images/{image_in_library.uuid}/state",
                json={"customer_state": "liked"},
            )
            old_version = fake.data[ver_key]
            client.get(url)  # cache a page under the first version
            del fake.data[ver_key]  # the counter expires, the page survives

            client.patch(
                f"{url}/images/{image_in_library.uuid}/state",
                json={"customer_state": "none"},
            )
            assert fake.data[ver_key] != old_version
            fresh = client.get(url).get_json()

        assert fresh["images"][0]["customer_state"] == "none"

    def test_failed_version_read_bypasses_cache(
        self, client, public_library, image_in_library
    ):
        fake = _FakeRedis()
        uuid = public_library.uuid
        url = f"{BASE}/libraries/{uuid}"
        # A stale page of version 0 is still cached.
        fake.data[f"public:library:{uuid}:v0:p1:s20"] = b'{"stale": true}'
        real_get = fake.get

        def failing_get(key):
            if key.endswith(":ver"):
                raise ConnectionError("Redis blip")
            return real_get(key)

        fake.get = failing_get
        with patch("services.redis_client.get_redis", return_value=fake), patch(
            "services.storage.get_presigned_url", return_value="http://example.com/img"
        ):
            body = client.get(url).get_json()

        assert "stale" not in body
        assert body["images"][0]["uuid"] == image_in_library.uuid
        assert fake.reads == []
        assert list(fake.data) == [f"public:library:{uuid}:v0:p1:s20"]


# ---------------------------------------------------------------------------
# POST /api/v1/public/libraries/<uuid>/finish
# ---------------------------------------------------------------------------


class TestFinishLibrary:
    def test_private_library_returns_404(self, client, private_library):
        res = client.post(f"{BASE}/libraries/{private_library.uuid}/finish")
        assert res.status_code == 404

    def test_finish_with_liked_image_returns_200(self, client, public_library, image_in_library):
        image_in_library.customer_state = CustomerState.liked
        db.session.commit()
        with patch("services.mail.notify_gallery_finished"):
            res = client.post(f"{BASE}/libraries/{public_library.uuid}/finish")
        assert res.status_code == 200

    def test_finish_mails_in_the_photographers_language(
        self, client, public_library, image_in_library, photographer
    ):
        photographer.language = "en"
        image_in_library.customer_state = CustomerState.liked
        db.session.commit()
        with patch("blueprints.api.public.notify_gallery_finished") as notify:
            res = client.post(f"{BASE}/libraries/{public_library.uuid}/finish")
        assert res.status_code == 200
        assert notify.call_args.kwargs["lang"] == "en"

    def test_finish_without_liked_image_returns_422(self, client, public_library):
        res = client.post(f"{BASE}/libraries/{public_library.uuid}/finish")
        assert res.status_code == 422


# ---------------------------------------------------------------------------
# GET /api/v1/public/libraries/<uuid>/images/<uuid>/download
# ---------------------------------------------------------------------------


class TestDownloadImage:
    def test_private_library_returns_404(self, client, private_library):
        res = client.get(
            f"{BASE}/libraries/{private_library.uuid}/images/some-uuid/download"
        )
        assert res.status_code == 404

    def test_download_disabled_returns_403(self, client, public_library, image_in_library):
        res = client.get(
            f"{BASE}/libraries/{public_library.uuid}/images/{image_in_library.uuid}/download"
        )
        assert res.status_code == 403

    def test_download_enabled_returns_200(self, client, public_library, image_in_library):
        public_library.download_enabled = True
        db.session.commit()
        with patch(
            "services.storage.get_presigned_download_url",
            return_value="http://example.com/dl",
        ):
            res = client.get(
                f"{BASE}/libraries/{public_library.uuid}/images/{image_in_library.uuid}/download"
            )
        assert res.status_code == 200
        assert res.get_json()["download_url"] == "http://example.com/dl"


# ---------------------------------------------------------------------------
# GET /api/v1/public/libraries/<uuid> — pagination
# ---------------------------------------------------------------------------


def make_images_in_library(library, count):
    for i in range(count):
        db.session.add(
            Image(
                library_id=library.id,
                s3_key=f"pub-img-{i}.jpg",
                original_filename=f"img-{i}.jpg",
                content_type="image/jpeg",
                size=1024,
                width=100,
                height=100,
                customer_state=CustomerState.none,
            )
        )
    db.session.commit()


class TestGetPublicLibraryPagination:
    def test_response_includes_pagination_fields(self, client, public_library):
        with patch("services.storage.get_presigned_url", return_value="http://example.com/img"):
            data = client.get(
                f"{BASE}/libraries/{public_library.uuid}"
            ).get_json()
        assert "total" in data
        assert "page" in data
        assert "page_size" in data
        assert "has_more" in data

    def test_library_metadata_present_on_every_page(self, client, public_library):
        make_images_in_library(public_library, 5)
        with patch("services.storage.get_presigned_url", return_value="http://example.com/img"):
            page1 = client.get(
                f"{BASE}/libraries/{public_library.uuid}?page=1&page_size=3"
            ).get_json()
            page2 = client.get(
                f"{BASE}/libraries/{public_library.uuid}?page=2&page_size=3"
            ).get_json()
        assert page1["library"]["uuid"] == public_library.uuid
        assert page2["library"]["uuid"] == public_library.uuid

    def test_has_more_true_when_more_pages_exist(self, client, public_library):
        make_images_in_library(public_library, 5)
        with patch("services.storage.get_presigned_url", return_value="http://example.com/img"):
            data = client.get(
                f"{BASE}/libraries/{public_library.uuid}?page_size=3"
            ).get_json()
        assert data["has_more"] is True
        assert len(data["images"]) == 3

    def test_has_more_false_on_last_page(self, client, public_library):
        make_images_in_library(public_library, 3)
        with patch("services.storage.get_presigned_url", return_value="http://example.com/img"):
            data = client.get(
                f"{BASE}/libraries/{public_library.uuid}?page_size=10"
            ).get_json()
        assert data["has_more"] is False

    def test_view_only_recorded_on_page_1(self, client, public_library):
        make_images_in_library(public_library, 5)
        with patch("services.storage.get_presigned_url", return_value="http://example.com/img"), \
             patch("blueprints.api.public._record_library_view") as mock_record:
            client.get(f"{BASE}/libraries/{public_library.uuid}?page=1&page_size=3")
            client.get(f"{BASE}/libraries/{public_library.uuid}?page=2&page_size=3")
        assert mock_record.call_count == 1

    def test_upload_poll_records_no_view(self, client, public_library):
        with patch("blueprints.api.public._record_library_view") as mock_record:
            assert client.get(f"{BASE}/libraries/{public_library.uuid}?poll=1").status_code == 200
        mock_record.assert_not_called()


# ---------------------------------------------------------------------------
# POST /api/v1/public/libraries/<uuid>/images  — public upload
# ---------------------------------------------------------------------------


import io as _io
from PIL import Image as _PilImage
from unittest.mock import patch as _patch


def _make_jpeg_bytes() -> bytes:
    buf = _io.BytesIO()
    img = _PilImage.new("RGB", (2, 2), color="blue")
    img.save(buf, format="JPEG")
    return buf.getvalue()


class TestPublicUpload:
    @pytest.fixture
    def upload_library(self, photographer):
        lib = Library(
            user_id=photographer.id,
            name="Upload Gallery",
            is_private=False,
            public_upload_enabled=True,
        )
        db.session.add(lib)
        db.session.commit()
        return lib

    @pytest.fixture
    def disabled_library(self, photographer):
        lib = Library(
            user_id=photographer.id,
            name="Disabled Gallery",
            is_private=False,
            public_upload_enabled=False,
        )
        db.session.add(lib)
        db.session.commit()
        return lib

    def _post_jpeg(self, client, library_uuid, data=None):
        jpeg = data or _make_jpeg_bytes()
        return client.post(
            f"{BASE}/libraries/{library_uuid}/images",
            data={"file": (_io.BytesIO(jpeg), "photo.jpg", "image/jpeg")},
            content_type="multipart/form-data",
        )

    def test_upload_disabled_returns_403(self, client, disabled_library):
        with _patch("services.images.storage"):
            res = self._post_jpeg(client, disabled_library.uuid)
        assert res.status_code == 403

    def test_upload_filename_is_sanitised(self, client, upload_library):
        with _patch("services.images.storage"):
            res = client.post(
                f"{BASE}/libraries/{upload_library.uuid}/images",
                data={"file": (_io.BytesIO(_make_jpeg_bytes()), "../../a.jpg", "image/jpeg")},
                content_type="multipart/form-data",
            )
        assert res.status_code == 201
        image = db.session.execute(select(Image)).scalar_one()
        assert image.original_filename == "a.jpg"

    def test_upload_enabled_accepts_jpeg(self, client, upload_library):
        with _patch("services.images.storage"):
            res = self._post_jpeg(client, upload_library.uuid)
        assert res.status_code == 201
        assert "uuid" in res.get_json()

    def test_public_upload_strips_jpeg_metadata(self, client, upload_library):
        from test_api_images import make_jpeg_with_private_metadata, PRIVATE_JPEG_STRINGS

        jpeg = make_jpeg_with_private_metadata(orientation=6)
        with _patch("services.images.storage") as mock_storage:
            res = self._post_jpeg(client, upload_library.uuid, jpeg)
            assert res.status_code == 201
            stored = mock_storage.upload_fileobj.call_args_list[0][0][0].read()
        for needle in PRIVATE_JPEG_STRINGS:
            assert needle not in stored
        import piexif
        assert piexif.load(stored)["0th"] == {piexif.ImageIFD.Orientation: 6}

    def test_public_upload_corrupt_jpeg_rejected(self, client, upload_library):
        jpeg = _make_jpeg_bytes()[:-2]  # no EOI
        with _patch("services.images.storage") as mock_storage:
            res = self._post_jpeg(client, upload_library.uuid, jpeg)
        assert res.status_code == 415
        mock_storage.upload_fileobj.assert_not_called()

    def test_upload_invalidates_watermark_previews(self, client, upload_library):
        with _patch("services.images.storage"), _patch(
            "services.images.invalidate_watermark_previews"
        ) as mock_invalidate:
            res = self._post_jpeg(client, upload_library.uuid)
        assert res.status_code == 201
        mock_invalidate.assert_called_once_with(upload_library.id)
    
    def test_upload_queues_preview_job_not_cover(self, client, upload_library):
        with _patch("services.images.storage") as st:
            res = self._post_jpeg(client, upload_library.uuid)
        assert res.status_code == 201
        body = res.get_json()
        assert body["processing_status"] == "processing"
        assert body["preview_url"] is None and body["thumb_url"] is None
        assert st.upload_fileobj.call_count == 1  # the original only
        image = db.session.execute(
            select(Image).where(Image.uuid == body["uuid"])
        ).scalar_one()
        assert image.processing_status == ImageProcessingStatus.processing
        assert image.is_external is True
        (job,) = db.session.execute(
            text(
                "SELECT queue_name, args FROM procrastinate_jobs "
                "WHERE task_name = 'process_photo'"
            )
        ).mappings().all()
        assert job["queue_name"] == "photo"
        assert job["args"] == {"image_id": image.id, "run_id": None}
        assert _cover_jobs() == []

    def test_image_over_the_pixel_limit_is_rejected(self, client, upload_library):
        with _patch("services.images.storage") as st, _patch(
            "services.images.MAX_IMAGE_PIXELS", 3
        ):
            res = self._post_jpeg(client, upload_library.uuid)
        assert res.status_code == 413
        assert res.get_json()["error"].startswith("Image dimensions too large (max ")
        st.upload_fileobj.assert_not_called()

    def test_upload_enabled_accepts_webp(self, client, upload_library):
        from PIL import Image as _PilImage

        buf = _io.BytesIO()
        _PilImage.new("RGB", (2, 2), color="green").save(buf, format="WEBP")
        with _patch("services.images.storage"):
            res = client.post(
                f"{BASE}/libraries/{upload_library.uuid}/images",
                data={"file": (_io.BytesIO(buf.getvalue()), "photo.webp", "image/webp")},
                content_type="multipart/form-data",
            )
        assert res.status_code == 201
        from models import Image as _Image

        image = _Image.query.filter_by(uuid=res.get_json()["uuid"]).one()
        assert image.content_type == "image/webp"
        assert image.s3_key.endswith(".webp")

    def test_public_upload_strips_png_metadata(self, client, upload_library):
        from test_api_images import make_png_with_private_metadata, png_chunk_types

        png = make_png_with_private_metadata()
        with _patch("services.images.storage") as mock_storage:
            res = client.post(
                f"{BASE}/libraries/{upload_library.uuid}/images",
                data={"file": (_io.BytesIO(png), "photo.png", "image/png")},
                content_type="multipart/form-data",
            )
        assert res.status_code == 201
        stored = mock_storage.upload_fileobj.call_args_list[0][0][0].read()
        assert not {b"tEXt", b"zTXt", b"iTXt", b"eXIf"} & set(png_chunk_types(stored))
        assert b"SN-12345678" not in stored and b"secret-owner" not in stored
        with _PilImage.open(_io.BytesIO(stored)) as img:
            img.load()
            assert img.size == (2, 2)

    def test_public_upload_corrupt_png_rejected(self, client, upload_library):
        from test_api_images import make_png_with_private_metadata

        png = make_png_with_private_metadata()[:-6]
        with _patch("services.images.storage") as mock_storage:
            res = client.post(
                f"{BASE}/libraries/{upload_library.uuid}/images",
                data={"file": (_io.BytesIO(png), "photo.png", "image/png")},
                content_type="multipart/form-data",
            )
        assert res.status_code == 415
        mock_storage.upload_fileobj.assert_not_called()

    def test_public_upload_over_pixel_limit_rejected_413(self, client, upload_library):
        buf = _io.BytesIO()
        _PilImage.new("RGB", (200, 200), color="blue").save(buf, format="JPEG")
        with _patch("services.images.MAX_IMAGE_PIXELS", 10_000), \
                _patch("services.images.storage") as mock_storage:
            res = self._post_jpeg(client, upload_library.uuid, buf.getvalue())
        assert res.status_code == 413
        assert "dimensions too large" in res.get_json()["error"]
        mock_storage.upload_fileobj.assert_not_called()
        assert db.session.execute(select(Image)).scalars().all() == []

    def test_upload_marks_image_as_external(self, client, upload_library):
        from models import Image as _Image
        from sqlalchemy import select as _select
        with _patch("services.images.storage"):
            self._post_jpeg(client, upload_library.uuid)
        img = db.session.execute(
            _select(_Image).where(_Image.library_id == upload_library.id)
        ).scalar_one_or_none()
        assert img is not None
        assert img.is_external is True

    def test_private_library_returns_404(self, client, private_library):
        private_library.public_upload_enabled = True
        db.session.commit()
        with _patch("services.images.storage"):
            res = self._post_jpeg(client, private_library.uuid)
        assert res.status_code == 404

    def test_upload_rejects_wrong_content_type(self, client, upload_library):
        res = client.post(
            f"{BASE}/libraries/{upload_library.uuid}/images",
            data={"file": (_io.BytesIO(b"hello"), "text.txt", "text/plain")},
            content_type="multipart/form-data",
        )
        assert res.status_code == 415

    def test_public_upload_enforces_quota(self, client, upload_library, photographer):
        with _patch_quota(media=0), _patch("services.images.storage"):
            res = self._post_jpeg(client, upload_library.uuid)
        assert res.status_code == 422

    def test_response_contains_public_upload_enabled(self, client, upload_library):
        with _patch("services.storage.get_presigned_url", return_value="http://example.com/img"):
            res = client.get(f"{BASE}/libraries/{upload_library.uuid}")
        data = res.get_json()
        assert "public_upload_enabled" in data["library"]
        assert data["library"]["public_upload_enabled"] is True

    def test_response_public_upload_enabled_defaults_false(self, client, public_library):
        with _patch("services.storage.get_presigned_url", return_value="http://example.com/img"):
            res = client.get(f"{BASE}/libraries/{public_library.uuid}")
        data = res.get_json()
        assert data["library"]["public_upload_enabled"] is False


# ---------------------------------------------------------------------------
# GET /api/v1/public/libraries/<uuid>/download — bulk zip download
# ---------------------------------------------------------------------------


import zipfile as _zipfile


class TestUnfinishedPhotosAreHidden:
    """Customers only see photos whose watermarked preview exists."""

    @pytest.fixture
    def busy_image(self, public_library, image_in_library):
        public_library.download_enabled = True
        img = Image(
            library_id=public_library.id,
            s3_key="busy.jpg",
            original_filename="busy.jpg",
            content_type="image/jpeg",
            size=1024,
            processing_status=ImageProcessingStatus.processing,
            customer_state=CustomerState.liked,
        )
        failed = Image(
            library_id=public_library.id,
            s3_key="failed.jpg",
            original_filename="failed.jpg",
            content_type="image/jpeg",
            size=1024,
            processing_status=ImageProcessingStatus.failed,
        )
        db.session.add_all([img, failed])
        db.session.commit()
        return img

    def test_list_shows_only_ready_photos(self, client, public_library, image_in_library, busy_image):
        res = client.get(f"{BASE}/libraries/{public_library.uuid}")
        body = res.get_json()
        assert body["total"] == 1
        assert [i["uuid"] for i in body["images"]] == [image_in_library.uuid]

    def test_state_change_of_unfinished_photo_is_404(self, client, public_library, busy_image):
        res = client.patch(
            f"{BASE}/libraries/{public_library.uuid}/images/{busy_image.uuid}/state",
            json={"customer_state": "liked"},
        )
        assert res.status_code == 404

    def test_download_of_unfinished_photo_is_404(self, client, public_library, busy_image):
        res = client.get(
            f"{BASE}/libraries/{public_library.uuid}/images/{busy_image.uuid}/download"
        )
        assert res.status_code == 404

    def test_finish_does_not_count_unfinished_likes(self, client, public_library, busy_image):
        res = client.post(f"{BASE}/libraries/{public_library.uuid}/finish")
        assert res.status_code == 422

    def test_zip_contains_only_ready_photos(self, client, public_library, image_in_library, busy_image):
        keys = []

        def fake_chunks(key):
            keys.append(key)
            yield b"x"

        with _patch("services.storage.iter_object_chunks", side_effect=fake_chunks):
            res = client.get(f"{BASE}/libraries/{public_library.uuid}/download")
            b"".join(res.response)

        assert res.status_code == 200
        assert len(keys) == 1
        assert keys[0].endswith("/test-uuid.jpg")


class TestDownloadLibraryZip:
    def test_private_library_returns_404(self, client, private_library):
        res = client.get(f"{BASE}/libraries/{private_library.uuid}/download")
        assert res.status_code == 404

    def test_nonexistent_library_returns_404(self, client):
        res = client.get(f"{BASE}/libraries/00000000-0000-0000-0000-000000000000/download")
        assert res.status_code == 404

    def test_download_disabled_returns_403(self, client, public_library, image_in_library):
        res = client.get(f"{BASE}/libraries/{public_library.uuid}/download")
        assert res.status_code == 403

    def test_empty_library_returns_404(self, client, public_library):
        public_library.download_enabled = True
        db.session.commit()
        res = client.get(f"{BASE}/libraries/{public_library.uuid}/download")
        assert res.status_code == 404

    def test_streams_zip_with_all_images(self, client, public_library):
        public_library.download_enabled = True
        make_images_in_library(public_library, 3)
        stored = _datetime(2022, 3, 4, 5, 6, 8)
        for img in db.session.execute(select(Image)).scalars():
            img.created_at = stored
        db.session.commit()

        def fake_chunks(key):
            yield f"DATA-{key}".encode()

        with _patch("services.storage.iter_object_chunks", side_effect=fake_chunks):
            res = client.get(f"{BASE}/libraries/{public_library.uuid}/download")
            body = b"".join(res.response)

        assert res.status_code == 200
        assert res.mimetype == "application/zip"
        assert "attachment" in res.headers["Content-Disposition"]

        zf = _zipfile.ZipFile(_io.BytesIO(body))
        names = sorted(zf.namelist())
        assert names == ["img-0.jpg", "img-1.jpg", "img-2.jpg"]
        contents = zf.read("img-0.jpg")
        assert contents.startswith(b"DATA-photos/")
        for info in zf.infolist():
            assert info.date_time == (2022, 3, 4, 5, 6, 8)

    def test_duplicate_filenames_are_disambiguated(self, client, public_library):
        public_library.download_enabled = True
        for i in range(3):
            db.session.add(
                Image(
                    library_id=public_library.id,
                    s3_key=f"dup-{i}.jpg",
                    original_filename="same.jpg",
                    content_type="image/jpeg",
                    size=10,
                    width=1,
                    height=1,
                )
            )
        db.session.commit()

        with _patch("services.storage.iter_object_chunks", side_effect=lambda k: [b"x"]):
            res = client.get(f"{BASE}/libraries/{public_library.uuid}/download")
            body = b"".join(res.response)

        zf = _zipfile.ZipFile(_io.BytesIO(body))
        assert sorted(zf.namelist()) == ["same (1).jpg", "same (2).jpg", "same.jpg"]

    def test_member_names_of_stored_paths_are_sanitised(self, client, public_library):
        """Rows stored before filenames were sanitised must not put paths into the ZIP."""
        public_library.download_enabled = True
        for i, name in enumerate(
            ["../../evil.jpg", "..\\..\\evil.jpg", "..", "ok\x01.jpg", "a/x.jpg", "b/x.jpg"]
        ):
            db.session.add(
                Image(
                    library_id=public_library.id,
                    s3_key=f"old-{i}.jpg",
                    original_filename=name,
                    content_type="image/jpeg",
                    size=10,
                    width=1,
                    height=1,
                )
            )
        db.session.commit()

        with _patch("services.storage.iter_object_chunks", side_effect=lambda k: [b"x"]):
            res = client.get(f"{BASE}/libraries/{public_library.uuid}/download")
            body = b"".join(res.response)

        names = _zipfile.ZipFile(_io.BytesIO(body)).namelist()
        assert sorted(names) == [
            "evil (1).jpg", "evil.jpg", "file", "ok.jpg", "x (1).jpg", "x.jpg"
        ]
        for name in names:
            assert "/" not in name and "\\" not in name and ".." not in name

    def test_long_duplicate_member_names_stay_within_255(self, client, public_library):
        public_library.download_enabled = True
        for i in range(2):
            db.session.add(
                Image(
                    library_id=public_library.id,
                    s3_key=f"long-{i}.jpg",
                    original_filename="x" * 251 + ".jpg",
                    content_type="image/jpeg",
                    size=10,
                    width=1,
                    height=1,
                )
            )
        db.session.commit()

        with _patch("services.storage.iter_object_chunks", side_effect=lambda k: [b"x"]):
            res = client.get(f"{BASE}/libraries/{public_library.uuid}/download")
            body = b"".join(res.response)

        names = _zipfile.ZipFile(_io.BytesIO(body)).namelist()
        assert len(names) == 2
        assert all(len(n) <= 255 and n.endswith(".jpg") for n in names)

    def test_uses_originals_variant_when_configured(self, client, public_library, image_in_library):
        public_library.download_enabled = True
        public_library.use_original_as_preview = True
        db.session.commit()

        seen_keys = []

        def capture(key):
            seen_keys.append(key)
            yield b"x"

        with _patch("services.storage.iter_object_chunks", side_effect=capture):
            client.get(f"{BASE}/libraries/{public_library.uuid}/download").response

        assert any("/originals/" in k for k in seen_keys)

    def test_uses_previews_variant_by_default(self, client, public_library, image_in_library):
        public_library.download_enabled = True
        db.session.commit()

        seen_keys = []

        def capture(key):
            seen_keys.append(key)
            yield b"x"

        with _patch("services.storage.iter_object_chunks", side_effect=capture):
            client.get(f"{BASE}/libraries/{public_library.uuid}/download").response

        assert any("/previews/" in k for k in seen_keys)

    def test_writes_one_library_audit_log(self, client, public_library):
        public_library.download_enabled = True
        make_images_in_library(public_library, 2)
        _add_video(public_library, status=VideoProcessingStatus.ready)

        with _patch("services.storage.iter_object_chunks", side_effect=lambda k: [b"x"]):
            res = client.get(f"{BASE}/libraries/{public_library.uuid}/download")
            b"".join(res.response)

        assert res.status_code == 200
        (log,) = _audit_logs(AuditLogType.library_downloaded)
        assert log.related_object_type == "library"
        assert log.related_object_id == public_library.uuid
        assert _audit_logs(AuditLogType.picture_downloaded) == []
        assert _audit_logs(AuditLogType.video_downloaded) == []

    def test_stream_holds_no_database_transaction(self, client, public_library, image_in_library):
        """The streamed body must not keep a connection idle in a transaction."""
        public_library.download_enabled = True
        db.session.commit()

        in_transaction = []

        def chunks(key):
            in_transaction.append(db.session().in_transaction())
            yield b"x"

        with _patch("services.storage.iter_object_chunks", side_effect=chunks):
            res = client.get(f"{BASE}/libraries/{public_library.uuid}/download")
            b"".join(res.response)

        assert res.status_code == 200
        assert in_transaction == [False]

    def test_download_disabled_writes_no_audit_log(self, client, public_library, image_in_library):
        res = client.get(f"{BASE}/libraries/{public_library.uuid}/download")

        assert res.status_code == 403
        assert db.session.execute(select(AuditLog)).scalars().all() == []

    def test_empty_library_writes_no_audit_log(self, client, public_library):
        public_library.download_enabled = True
        db.session.commit()

        res = client.get(f"{BASE}/libraries/{public_library.uuid}/download")

        assert res.status_code == 404
        assert db.session.execute(select(AuditLog)).scalars().all() == []


# ---------------------------------------------------------------------------
# Public upload / video init — quota boundaries
# ---------------------------------------------------------------------------

from unittest.mock import PropertyMock as _PropertyMock


def _quota_limits(storage=None, media=5000):
    return {
        "max_libraries": 10,
        "max_images_per_library": media,
        "max_storage_bytes": storage if storage is not None else 10**9,
    }


def _patch_quota(**kwargs):
    return _patch.object(
        User,
        "effective_limits",
        new_callable=_PropertyMock,
        return_value=_quota_limits(**kwargs),
    )


@pytest.fixture
def quota_library(photographer):
    lib = Library(
        user_id=photographer.id,
        name="Quota Gallery",
        is_private=False,
        public_upload_enabled=True,
    )
    db.session.add(lib)
    db.session.commit()
    return lib


def _add_media(library, count, size=1000):
    for i in range(count):
        db.session.add(
            Image(
                library_id=library.id,
                s3_key=f"q-{i}.jpg",
                original_filename=f"q-{i}.jpg",
                content_type="image/jpeg",
                size=size,
            )
        )
    db.session.commit()


class TestPublicUploadImageQuotas:
    def _post(self, client, library):
        return client.post(
            f"{BASE}/libraries/{library.uuid}/images",
            data={"file": (_io.BytesIO(_make_jpeg_bytes()), "p.jpg", "image/jpeg")},
            content_type="multipart/form-data",
        )

    def test_media_count_below_limit_allowed(self, client, quota_library):
        _add_media(quota_library, 2)
        with _patch_quota(media=3), _patch("services.images.storage"):
            assert self._post(client, quota_library).status_code == 201

    def test_media_count_at_limit_rejected(self, client, quota_library):
        _add_media(quota_library, 3)
        with _patch_quota(media=3), _patch("services.images.storage"):
            assert self._post(client, quota_library).status_code == 422

    def test_storage_exactly_at_limit_allowed(self, client, quota_library):
        size = len(_make_jpeg_bytes())
        _add_media(quota_library, 1)
        with _patch_quota(storage=1000 + size), _patch("services.images.storage"):
            assert self._post(client, quota_library).status_code == 201

    def test_storage_one_byte_over_rejected(self, client, quota_library):
        size = len(_make_jpeg_bytes())
        _add_media(quota_library, 1)
        with _patch_quota(storage=1000 + size - 1), _patch("services.images.storage"):
            assert self._post(client, quota_library).status_code == 422

    def test_storage_overshoot_rejected(self, client, quota_library):
        _add_media(quota_library, 1)
        with _patch_quota(storage=1010), _patch("services.images.storage"):
            res = self._post(client, quota_library)
        assert res.status_code == 422
        assert res.get_json()["error"].endswith("for this library.")


class TestPublicVideoInitQuotas:
    SIZE = 5000

    def _post(self, client, library):
        return client.post(
            f"{BASE}/libraries/{library.uuid}/videos/init",
            json={"filename": "v.mp4", "content_type": "video/mp4", "size": self.SIZE},
        )

    @pytest.fixture(autouse=True)
    def video_enabled(self):
        with _patch("blueprints.api.public.VIDEO_UPLOADS_ENABLED", True), _patch(
            "services.videos.storage"
        ) as st:
            st.create_presigned_put_url.return_value = "http://example.com/put"
            yield

    def test_media_count_below_limit_allowed(self, client, quota_library):
        _add_media(quota_library, 2)
        with _patch_quota(media=3):
            assert self._post(client, quota_library).status_code == 201

    def test_media_count_at_limit_rejected(self, client, quota_library):
        _add_media(quota_library, 3)
        with _patch_quota(media=3):
            assert self._post(client, quota_library).status_code == 422

    def test_storage_exactly_at_limit_allowed(self, client, quota_library):
        _add_media(quota_library, 1)
        with _patch_quota(storage=1000 + self.SIZE):
            assert self._post(client, quota_library).status_code == 201

    def test_storage_one_byte_over_rejected(self, client, quota_library):
        _add_media(quota_library, 1)
        with _patch_quota(storage=1000 + self.SIZE - 1):
            assert self._post(client, quota_library).status_code == 422

    def test_storage_overshoot_rejected(self, client, quota_library):
        _add_media(quota_library, 1)
        with _patch_quota(storage=1000 + self.SIZE // 2):
            res = self._post(client, quota_library)
        assert res.status_code == 422
        assert res.get_json()["error"].endswith("for this library.")


# ---------------------------------------------------------------------------
# Public video routes
# ---------------------------------------------------------------------------

PUBLIC_VIDEO_UUID = "22222222-2222-2222-2222-222222222222"
MISSING_UUID = "00000000-0000-0000-0000-000000000000"


@pytest.fixture
def video_enabled():
    with _patch("blueprints.api.public.VIDEO_UPLOADS_ENABLED", True):
        yield


@pytest.fixture
def upload_library(photographer):
    lib = Library(
        user_id=photographer.id,
        name="Upload Gallery",
        is_private=False,
        public_upload_enabled=True,
    )
    db.session.add(lib)
    db.session.commit()
    return lib


def _add_video(
    library,
    status=VideoProcessingStatus.uploading,
    is_external=True,
    uuid=PUBLIC_VIDEO_UUID,
    filename="clip.mp4",
):
    video = Video(
        uuid=uuid,
        library_id=library.id,
        s3_key=f"{uuid}.mp4",
        original_filename=filename,
        content_type="video/mp4",
        size=1000,
        width=1280,
        height=720,
        duration_ms=4000,
        processing_status=status,
        is_external=is_external,
    )
    db.session.add(video)
    db.session.commit()
    return video


def _audit_logs(audit_type):
    return (
        db.session.execute(select(AuditLog).where(AuditLog.audit_type == audit_type))
        .scalars()
        .all()
    )


class TestPublicVideoFeatureGate:
    """Without VIDEO_UPLOADS_ENABLED the upload and status routes answer 501."""

    def test_init_returns_501(self, client, upload_library):
        res = client.post(
            f"{BASE}/libraries/{upload_library.uuid}/videos/init",
            json={"filename": "v.mp4", "content_type": "video/mp4", "size": 10},
        )
        assert res.status_code == 501

    def test_finalize_returns_501(self, client, upload_library):
        res = client.post(
            f"{BASE}/libraries/{upload_library.uuid}/videos/{PUBLIC_VIDEO_UUID}/finalize"
        )
        assert res.status_code == 501

    def test_status_returns_501(self, client, upload_library):
        res = client.get(
            f"{BASE}/libraries/{upload_library.uuid}/videos/{PUBLIC_VIDEO_UUID}"
        )
        assert res.status_code == 501


class TestPublicVideoUngatedRoutes:
    """The state and download routes carry no VIDEO_UPLOADS_ENABLED check (only
    init, finalize and status do), so they keep working with the gate closed."""

    def test_state_route_is_not_gated(self, client, public_library):
        _add_video(public_library)
        res = client.patch(
            f"{BASE}/libraries/{public_library.uuid}/videos/{PUBLIC_VIDEO_UUID}/state",
            json={"customer_state": "liked"},
        )
        assert res.status_code == 200

    def test_download_route_is_not_gated(self, client, public_library):
        public_library.download_enabled = True
        _add_video(public_library, status=VideoProcessingStatus.ready)
        db.session.commit()
        with _patch("blueprints.api.public.storage") as st:
            st.get_presigned_download_url.return_value = "http://example.com/dl"
            res = client.get(
                f"{BASE}/libraries/{public_library.uuid}/videos/{PUBLIC_VIDEO_UUID}/download"
            )
        assert res.status_code == 200

    @pytest.mark.parametrize(
        "status",
        [
            VideoProcessingStatus.uploading,
            VideoProcessingStatus.processing,
            VideoProcessingStatus.failed,
        ],
    )
    def test_download_of_non_ready_video_returns_404(
        self, client, public_library, status
    ):
        public_library.download_enabled = True
        _add_video(public_library, status=status)
        db.session.commit()
        with _patch("blueprints.api.public.storage") as st:
            res = client.get(
                f"{BASE}/libraries/{public_library.uuid}/videos/{PUBLIC_VIDEO_UUID}/download"
            )
        assert res.status_code == 404
        st.get_presigned_download_url.assert_not_called()


@pytest.mark.usefixtures("video_enabled")
class TestPublicVideoInit:
    PAYLOAD = {"filename": "v.mp4", "content_type": "video/mp4", "size": 5000}

    def _post(self, client, library_uuid, **overrides):
        body = {**self.PAYLOAD, **overrides}
        body = {k: v for k, v in body.items() if v is not None}
        return client.post(f"{BASE}/libraries/{library_uuid}/videos/init", json=body)

    def test_nonexistent_library_returns_404(self, client):
        assert self._post(client, MISSING_UUID).status_code == 404

    def test_soft_deleted_library_returns_404(self, client, upload_library):
        upload_library.deleted_at = _datetime(2024, 1, 1)
        db.session.commit()
        assert self._post(client, upload_library.uuid).status_code == 404

    def test_private_library_returns_404(self, client, upload_library):
        upload_library.is_private = True
        db.session.commit()
        assert self._post(client, upload_library.uuid).status_code == 404

    def test_public_upload_disabled_returns_403(self, client, public_library):
        assert self._post(client, public_library.uuid).status_code == 403

    @pytest.mark.parametrize("size", [None, 0, -1, "5"])
    def test_invalid_size_returns_400(self, client, upload_library, size):
        assert self._post(client, upload_library.uuid, size=size).status_code == 400

    def test_invalid_content_type_returns_422(self, client, upload_library):
        res = self._post(client, upload_library.uuid, content_type="image/jpeg")
        assert res.status_code == 422

    def test_missing_filename_returns_422(self, client, upload_library):
        assert self._post(client, upload_library.uuid, filename=" ").status_code == 422

    def test_storage_failure_returns_502(self, client, upload_library):
        with _patch("services.videos.storage") as st:
            st.create_presigned_put_url.side_effect = RuntimeError("s3 down")
            res = self._post(client, upload_library.uuid)
        assert res.status_code == 502
        assert db.session.execute(select(Video)).scalars().all() == []

    def test_filename_is_sanitised(self, client, upload_library):
        with _patch("services.videos.storage") as st:
            st.create_presigned_put_url.return_value = "http://example.com/put"
            res = self._post(client, upload_library.uuid, filename="../../v.mp4")
        assert res.status_code == 201
        video = db.session.execute(select(Video)).scalar_one()
        assert video.original_filename == "v.mp4"

    def test_success_creates_external_video_without_creator(
        self, client, upload_library
    ):
        with _patch("services.videos.storage") as st:
            st.create_presigned_put_url.return_value = "http://example.com/put"
            res = self._post(client, upload_library.uuid)

        assert res.status_code == 201
        body = res.get_json()
        assert body["upload_url"] == "http://example.com/put"
        video = db.session.execute(select(Video)).scalar_one()
        assert video.uuid == body["uuid"]
        assert video.is_external is True
        assert video.processing_status == VideoProcessingStatus.uploading
        assert video.scan_status.value == "pending"
        (log,) = _audit_logs(AuditLogType.video_uploaded)
        assert log.creator_id is None
        assert log.related_object_id == video.uuid


@pytest.mark.usefixtures("video_enabled")
class TestPublicVideoFinalize:
    @pytest.fixture(autouse=True)
    def storage(self):
        with _patch("services.videos.storage") as st:
            st.get_object_size.return_value = 1000
            self.storage = st
            yield

    def _post(self, client, library_uuid, video_uuid=PUBLIC_VIDEO_UUID):
        return client.post(
            f"{BASE}/libraries/{library_uuid}/videos/{video_uuid}/finalize"
        )

    def test_nonexistent_library_returns_404(self, client):
        assert self._post(client, MISSING_UUID).status_code == 404

    def test_private_library_returns_404(self, client, upload_library):
        _add_video(upload_library)
        upload_library.is_private = True
        db.session.commit()
        assert self._post(client, upload_library.uuid).status_code == 404

    def test_public_upload_disabled_returns_403(self, client, upload_library):
        _add_video(upload_library)
        upload_library.public_upload_enabled = False
        db.session.commit()
        assert self._post(client, upload_library.uuid).status_code == 403

    def test_nonexistent_video_returns_404(self, client, upload_library):
        assert self._post(client, upload_library.uuid).status_code == 404

    def test_photographer_video_cannot_be_finalized_publicly(
        self, client, upload_library
    ):
        _add_video(upload_library, is_external=False)

        res = self._post(client, upload_library.uuid)

        assert res.status_code == 404
        video = db.session.execute(select(Video)).scalar_one()
        assert video.processing_status == VideoProcessingStatus.uploading

    def test_video_of_other_library_returns_404(
        self, client, upload_library, public_library
    ):
        _add_video(public_library)
        assert self._post(client, upload_library.uuid).status_code == 404

    def test_soft_deleted_video_returns_404(self, client, upload_library):
        video = _add_video(upload_library)
        video.deleted_at = _datetime(2024, 1, 1)
        db.session.commit()
        assert self._post(client, upload_library.uuid).status_code == 404

    @pytest.mark.parametrize(
        "status", [VideoProcessingStatus.processing, VideoProcessingStatus.ready]
    )
    def test_not_uploading_returns_409(self, client, upload_library, status):
        _add_video(upload_library, status=status)
        assert self._post(client, upload_library.uuid).status_code == 409

    def test_missing_object_returns_422(self, client, upload_library):
        _add_video(upload_library)
        self.storage.get_object_size.return_value = None
        assert self._post(client, upload_library.uuid).status_code == 422

    def test_object_larger_than_declared_returns_422_and_drops_video(
        self, client, upload_library
    ):
        _add_video(upload_library)
        self.storage.get_object_size.return_value = 5000

        res = self._post(client, upload_library.uuid)

        assert res.status_code == 422
        assert res.get_json() == {"error": "Uploaded file does not match the declared size"}
        video = db.session.execute(select(Video)).scalar_one()
        self.storage.delete_object.assert_called_once_with(
            video.storage_path("originals")
        )
        assert video.deleted_at is not None
        # The row is gone for the customer, so the PUT URL cannot be finalized again.
        assert self._post(client, upload_library.uuid).status_code == 404

    def test_unexpected_error_returns_502(self, client, upload_library):
        _add_video(upload_library)
        self.storage.get_object_size.side_effect = RuntimeError("s3 down")
        assert self._post(client, upload_library.uuid).status_code == 502

    def test_success_enqueues_processing(self, client, upload_library):
        from sqlalchemy import text

        _add_video(upload_library)

        res = self._post(client, upload_library.uuid)

        assert res.status_code == 200
        assert res.get_json() == {
            "uuid": PUBLIC_VIDEO_UUID,
            "processing_status": "processing",
        }
        video = db.session.execute(select(Video)).scalar_one()
        assert video.processing_status == VideoProcessingStatus.processing
        jobs = db.session.execute(
            text("SELECT queue_name, args FROM procrastinate_jobs")
        ).mappings().all()
        assert len(jobs) == 1
        assert jobs[0]["queue_name"] == "video"
        assert jobs[0]["args"] == {"video_uuid": PUBLIC_VIDEO_UUID}


@pytest.mark.usefixtures("video_enabled")
class TestPublicVideoFinalizeAfterUrlExpiry:
    @pytest.fixture(autouse=True)
    def storage(self):
        with _patch("services.videos.storage") as st:
            st.get_object_size.return_value = 1000
            yield st

    def _aged_video(self, library, minutes):
        from datetime import timedelta, timezone

        video = _add_video(library)
        video.created_at = _datetime.now(timezone.utc) - timedelta(minutes=minutes)
        db.session.commit()

    def _post(self, client, library):
        return client.post(
            f"{BASE}/libraries/{library.uuid}/videos/{PUBLIC_VIDEO_UUID}/finalize"
        )

    def test_stale_upload_that_fits_is_accepted(self, client, upload_library):
        self._aged_video(upload_library, 65)
        with _patch_quota(storage=10_000):
            assert self._post(client, upload_library).status_code == 200

    def test_stale_upload_over_quota_is_rejected(self, client, upload_library, storage):
        self._aged_video(upload_library, 65)
        _add_media(upload_library, 1, size=9_500)
        with _patch_quota(storage=10_000):
            res = self._post(client, upload_library)

        assert res.status_code == 422
        assert "Storage limit reached" in res.get_json()["error"]
        video = db.session.execute(select(Video)).scalar_one()
        assert video.processing_status == VideoProcessingStatus.uploading
        storage.get_object_size.assert_not_called()

    def test_after_ttl_and_grace_returns_404(self, client, upload_library, storage):
        self._aged_video(upload_library, 76)
        assert self._post(client, upload_library).status_code == 404
        storage.get_object_size.assert_not_called()


@pytest.mark.usefixtures("video_enabled")
class TestPublicVideoStatus:
    def _get(self, client, library_uuid, video_uuid=PUBLIC_VIDEO_UUID):
        return client.get(f"{BASE}/libraries/{library_uuid}/videos/{video_uuid}")

    def test_nonexistent_library_returns_404(self, client):
        assert self._get(client, MISSING_UUID).status_code == 404

    def test_soft_deleted_library_returns_404(self, client, public_library):
        _add_video(public_library)
        public_library.deleted_at = _datetime(2024, 1, 1)
        db.session.commit()
        assert self._get(client, public_library.uuid).status_code == 404

    def test_private_library_returns_404(self, client, private_library):
        _add_video(private_library)
        assert self._get(client, private_library.uuid).status_code == 404

    def test_nonexistent_video_returns_404(self, client, public_library):
        assert self._get(client, public_library.uuid).status_code == 404

    def test_soft_deleted_video_returns_404(self, client, public_library):
        video = _add_video(public_library)
        video.deleted_at = _datetime(2024, 1, 1)
        db.session.commit()
        assert self._get(client, public_library.uuid).status_code == 404

    def test_returns_status(self, client, public_library):
        _add_video(public_library, status=VideoProcessingStatus.processing)
        res = self._get(client, public_library.uuid)
        assert res.status_code == 200
        assert res.get_json() == {
            "uuid": PUBLIC_VIDEO_UUID,
            "processing_status": "processing",
            "hevc_warning": False,
        }

    def test_reports_hevc_warning(self, client, public_library):
        video = _add_video(public_library, status=VideoProcessingStatus.ready)
        video.hevc_warning = True
        db.session.commit()
        body = self._get(client, public_library.uuid).get_json()
        assert body["processing_status"] == "ready"
        assert body["hevc_warning"] is True


class TestPublicVideoCustomerState:
    def _patch(self, client, library_uuid, state="liked", video_uuid=PUBLIC_VIDEO_UUID):
        return client.patch(
            f"{BASE}/libraries/{library_uuid}/videos/{video_uuid}/state",
            json={"customer_state": state},
        )

    def test_invalid_state_returns_400(self, client, public_library):
        _add_video(public_library)
        assert self._patch(client, public_library.uuid, "bogus").status_code == 400

    def test_missing_state_returns_400(self, client, public_library):
        _add_video(public_library)
        res = client.patch(
            f"{BASE}/libraries/{public_library.uuid}/videos/{PUBLIC_VIDEO_UUID}/state",
            json={},
        )
        assert res.status_code == 400

    def test_nonexistent_library_returns_404(self, client):
        assert self._patch(client, MISSING_UUID).status_code == 404

    def test_soft_deleted_library_returns_404(self, client, public_library):
        _add_video(public_library)
        public_library.deleted_at = _datetime(2024, 1, 1)
        db.session.commit()
        assert self._patch(client, public_library.uuid).status_code == 404

    def test_private_library_returns_404(self, client, private_library):
        _add_video(private_library)
        res = self._patch(client, private_library.uuid)
        assert res.status_code == 404
        video = db.session.execute(select(Video)).scalar_one()
        assert video.customer_state == CustomerState.none

    def test_nonexistent_video_returns_404(self, client, public_library):
        assert self._patch(client, public_library.uuid).status_code == 404

    def test_video_of_other_library_returns_404(
        self, client, public_library, upload_library
    ):
        _add_video(upload_library)
        assert self._patch(client, public_library.uuid).status_code == 404

    def test_like_and_unlike(self, client, public_library):
        _add_video(public_library)

        res = self._patch(client, public_library.uuid, "liked")
        assert res.status_code == 200
        assert res.get_json() == {"uuid": PUBLIC_VIDEO_UUID, "customer_state": "liked"}
        assert (
            db.session.execute(select(Video)).scalar_one().customer_state
            == CustomerState.liked
        )

        res = self._patch(client, public_library.uuid, "none")
        assert res.get_json()["customer_state"] == "none"
        db.session.expire_all()
        assert (
            db.session.execute(select(Video)).scalar_one().customer_state
            == CustomerState.none
        )

    def test_invalidates_public_cache(self, client, public_library):
        _add_video(public_library)
        with _patch("blueprints.api.public.invalidate_public_library_cache") as inv:
            self._patch(client, public_library.uuid)
        inv.assert_called_once_with(public_library.uuid)


class TestPublicVideoDownload:
    def _get(self, client, library_uuid, video_uuid=PUBLIC_VIDEO_UUID):
        return client.get(
            f"{BASE}/libraries/{library_uuid}/videos/{video_uuid}/download"
        )

    @pytest.fixture
    def download_library(self, public_library):
        public_library.download_enabled = True
        db.session.commit()
        return public_library

    def test_nonexistent_library_returns_404(self, client):
        assert self._get(client, MISSING_UUID).status_code == 404

    def test_private_library_returns_404(self, client, private_library):
        private_library.download_enabled = True
        _add_video(private_library, status=VideoProcessingStatus.ready)
        assert self._get(client, private_library.uuid).status_code == 404

    def test_download_disabled_returns_403(self, client, public_library):
        _add_video(public_library, status=VideoProcessingStatus.ready)
        assert self._get(client, public_library.uuid).status_code == 403
        assert _audit_logs(AuditLogType.video_downloaded) == []

    def test_nonexistent_video_returns_404(self, client, download_library):
        assert self._get(client, download_library.uuid).status_code == 404

    def test_soft_deleted_video_returns_404(self, client, download_library):
        video = _add_video(download_library, status=VideoProcessingStatus.ready)
        video.deleted_at = _datetime(2024, 1, 1)
        db.session.commit()
        assert self._get(client, download_library.uuid).status_code == 404

    @pytest.mark.parametrize(
        "status",
        [
            VideoProcessingStatus.uploading,
            VideoProcessingStatus.processing,
            VideoProcessingStatus.failed,
        ],
    )
    def test_non_ready_video_returns_404(self, client, download_library, status):
        _add_video(download_library, status=status)
        with _patch("blueprints.api.public.storage") as st:
            res = self._get(client, download_library.uuid)
        assert res.status_code == 404
        assert res.get_json() == {"error": "Video not found"}
        st.get_presigned_download_url.assert_not_called()
        assert _audit_logs(AuditLogType.video_downloaded) == []

    def test_success_returns_url_and_logs(self, client, download_library):
        video = _add_video(download_library, status=VideoProcessingStatus.ready)
        with _patch("blueprints.api.public.storage") as st:
            st.get_presigned_download_url.return_value = "http://example.com/dl"
            res = self._get(client, download_library.uuid)

        assert res.status_code == 200
        assert res.get_json() == {"download_url": "http://example.com/dl"}
        st.get_presigned_download_url.assert_called_once_with(
            video.storage_path("originals"), "clip.mp4"
        )
        (log,) = _audit_logs(AuditLogType.video_downloaded)
        assert log.related_object_id == video.uuid
        assert log.creator_id is None


class TestPublicLibraryVideos:
    @pytest.fixture(autouse=True)
    def presign(self):
        with _patch("blueprints.api.public.storage") as st:
            st.presign_many.side_effect = lambda reqs, **kw: {
                (key, name): f"http://s3/{key}" if name is None else f"http://s3/dl/{key}"
                for key, name in reqs
            }
            self.storage = st
            yield

    def _items(self, client, library):
        res = client.get(f"{BASE}/libraries/{library.uuid}")
        assert res.status_code == 200
        return res.get_json()

    def test_ready_video_is_listed_with_urls(self, client, public_library):
        video = _add_video(public_library, status=VideoProcessingStatus.ready)

        body = self._items(client, public_library)

        assert body["total"] == 1
        (item,) = body["images"]
        assert item["media_type"] == "video"
        assert item["uuid"] == video.uuid
        assert item["processing_status"] == "ready"
        assert item["duration_ms"] == 4000
        # Intended for videos: there is no preview transcode, so the original is
        # streamed as the preview (see "Video Uploads" in CLAUDE.md).
        assert item["preview_url"] == f"http://s3/{video.storage_path('originals')}"
        assert item["thumb_url"] == f"http://s3/{video.storage_path('thumbs')}"
        assert item["download_url"] is None

    def test_unfinished_video_has_no_urls(self, client, public_library):
        _add_video(public_library, status=VideoProcessingStatus.processing)
        (item,) = self._items(client, public_library)["images"]
        assert item["processing_status"] == "processing"
        assert item["preview_url"] is None
        assert item["thumb_url"] is None
        assert item["download_url"] is None

    def test_download_url_when_downloads_enabled(self, client, public_library):
        public_library.download_enabled = True
        video = _add_video(public_library, status=VideoProcessingStatus.ready)
        db.session.commit()
        (item,) = self._items(client, public_library)["images"]
        assert item["download_url"] == f"http://s3/dl/{video.storage_path('originals')}"

    def test_deleted_video_is_not_listed(self, client, public_library):
        video = _add_video(public_library, status=VideoProcessingStatus.ready)
        video.deleted_at = _datetime(2024, 1, 1)
        db.session.commit()
        assert self._items(client, public_library)["total"] == 0

    def test_images_and_videos_are_merged(self, client, public_library):
        make_images_in_library(public_library, 2)
        _add_video(public_library, status=VideoProcessingStatus.ready)

        body = self._items(client, public_library)

        assert body["total"] == 3
        assert sorted(i["media_type"] for i in body["images"]) == [
            "photo",
            "photo",
            "video",
        ]

    @pytest.mark.parametrize("enabled", [True, False])
    def test_reports_video_uploads_flag(self, client, public_library, enabled):
        with _patch("blueprints.api.public.VIDEO_UPLOADS_ENABLED", enabled):
            body = self._items(client, public_library)
        assert body["library"]["video_uploads_enabled"] is enabled


class TestDownloadLibraryZipWithVideos:
    @pytest.fixture
    def zip_library(self, public_library):
        public_library.download_enabled = True
        db.session.commit()
        return public_library

    def _zip(self, client, library):
        def fake_chunks(key):
            yield f"DATA-{key}".encode()

        with _patch("services.storage.iter_object_chunks", side_effect=fake_chunks):
            res = client.get(f"{BASE}/libraries/{library.uuid}/download")
            body = b"".join(res.response)
        return res, body

    def test_library_with_only_a_video_is_downloadable(self, client, zip_library):
        video = _add_video(zip_library, status=VideoProcessingStatus.ready)

        res, body = self._zip(client, zip_library)

        assert res.status_code == 200
        zf = _zipfile.ZipFile(_io.BytesIO(body))
        assert zf.namelist() == ["clip.mp4"]
        assert zf.read("clip.mp4") == f"DATA-{video.storage_path('originals')}".encode()

    def test_images_and_videos_share_one_archive(self, client, zip_library):
        make_images_in_library(zip_library, 1)
        _add_video(zip_library, status=VideoProcessingStatus.ready)

        _, body = self._zip(client, zip_library)

        zf = _zipfile.ZipFile(_io.BytesIO(body))
        assert sorted(zf.namelist()) == ["clip.mp4", "img-0.jpg"]

    @pytest.mark.parametrize(
        "status",
        [
            VideoProcessingStatus.uploading,
            VideoProcessingStatus.processing,
            VideoProcessingStatus.failed,
        ],
    )
    def test_unfinished_videos_are_skipped(self, client, zip_library, status):
        make_images_in_library(zip_library, 1)
        _add_video(zip_library, status=status)

        _, body = self._zip(client, zip_library)

        assert _zipfile.ZipFile(_io.BytesIO(body)).namelist() == ["img-0.jpg"]

    def test_only_unfinished_videos_counts_as_empty(self, client, zip_library):
        _add_video(zip_library, status=VideoProcessingStatus.processing)
        res = client.get(f"{BASE}/libraries/{zip_library.uuid}/download")
        assert res.status_code == 404

    def test_deleted_video_is_skipped(self, client, zip_library):
        make_images_in_library(zip_library, 1)
        video = _add_video(zip_library, status=VideoProcessingStatus.ready)
        video.deleted_at = _datetime(2024, 1, 1)
        db.session.commit()

        _, body = self._zip(client, zip_library)

        assert _zipfile.ZipFile(_io.BytesIO(body)).namelist() == ["img-0.jpg"]

    def test_writes_library_audit_log_not_video_rows(self, client, zip_library):
        _add_video(zip_library, status=VideoProcessingStatus.ready)

        self._zip(client, zip_library)

        assert _audit_logs(AuditLogType.video_downloaded) == []
        (log,) = _audit_logs(AuditLogType.library_downloaded)
        assert log.related_object_id == zip_library.uuid


class TestPublicLibraryLazyLoading:
    def test_public_library_does_not_lazy_load_library_per_media_item(
        self, client, public_library, monkeypatch
    ):
        make_images_in_library(public_library, 3)
        for i in range(2):
            _add_video(
                public_library,
                status=VideoProcessingStatus.ready,
                uuid=f"00000000-0000-0000-0000-00000000010{i}",
            )

        def boom(self):
            raise AssertionError("library relationship was lazy-loaded")

        monkeypatch.setattr(Image, "library", property(boom))
        monkeypatch.setattr(Video, "library", property(boom))

        with patch("services.storage.get_presigned_url", return_value="http://x/y"):
            res = client.get(f"{BASE}/libraries/{public_library.uuid}")

        assert res.status_code == 200
        assert len(res.get_json()["images"]) == 5


# ---------------------------------------------------------------------------
# GET /api/v1/public/registration_status
# ---------------------------------------------------------------------------


def _pending_user(email: str, created_hours_ago: float) -> User:
    user = User(
        email=email,
        active=False,
        activation_pending=True,
        activation_token=f"token-{email}",
        activation_token_created_at=_datetime.now(timezone.utc)
        - timedelta(hours=created_hours_ago),
    )
    db.session.add(user)
    db.session.commit()
    return user


class TestRegistrationStatus:
    URL = f"{BASE}/registration_status"

    @patch("blueprints.api.public.cache_get", return_value=None)
    @patch("blueprints.api.public.MAX_USERS", 1)
    def test_expired_pending_users_do_not_close_registration(self, _cache, client):
        _pending_user("expired1@test.com", created_hours_ago=73)
        _pending_user("expired2@test.com", created_hours_ago=200)
        res = client.get(self.URL)
        assert res.status_code == 200
        assert res.get_json() == {"can_register": True}

    @patch("blueprints.api.public.cache_get", return_value=None)
    @patch("blueprints.api.public.MAX_USERS", 1)
    def test_fresh_pending_user_closes_registration(self, _cache, client):
        _pending_user("fresh@test.com", created_hours_ago=1)
        res = client.get(self.URL)
        assert res.get_json() == {"can_register": False}


# ---------------------------------------------------------------------------
# Owner account state: share links of deleted or deactivated accounts (#653)
# ---------------------------------------------------------------------------

OWNER_STATES = {
    "deleted": {"active": False, "deleted_at": _datetime(2024, 1, 1)},
    # admin user_edit can tick "active" again without clearing deleted_at,
    # so the deletion check must block a share link on its own
    "deleted_active": {"active": True, "deleted_at": _datetime(2024, 1, 1)},
    "inactive": {"active": False, "deleted_at": None},
}


def _set_owner_state(user, state):
    for field, value in OWNER_STATES[state].items():
        setattr(user, field, value)
    db.session.commit()


@pytest.fixture
def owner_library(photographer):
    """A public library with downloads and customer uploads enabled, one image
    and one ready video, so every public route would succeed for an active
    owner."""
    lib = Library(
        user_id=photographer.id,
        name="Owner State Gallery",
        is_private=False,
        download_enabled=True,
        public_upload_enabled=True,
    )
    db.session.add(lib)
    db.session.commit()
    img = Image(
        library_id=lib.id,
        s3_key="owner-state.jpg",
        original_filename="owner-state.jpg",
        content_type="image/jpeg",
        size=1024,
        width=100,
        height=100,
        customer_state=CustomerState.liked,
    )
    db.session.add(img)
    db.session.commit()
    _add_video(lib, status=VideoProcessingStatus.ready)
    return lib


def _owner_state_requests(client, lib):
    """One request per public library route, as (name, callable)."""
    img = db.session.execute(select(Image).where(Image.library_id == lib.id)).scalar_one()
    lib_url = f"{BASE}/libraries/{lib.uuid}"
    return [
        ("view", lambda: client.get(lib_url)),
        (
            "image_state",
            lambda: client.patch(
                f"{lib_url}/images/{img.uuid}/state", json={"customer_state": "liked"}
            ),
        ),
        (
            "video_state",
            lambda: client.patch(
                f"{lib_url}/videos/{PUBLIC_VIDEO_UUID}/state", json={"customer_state": "liked"}
            ),
        ),
        ("finish", lambda: client.post(f"{lib_url}/finish")),
        ("image_download", lambda: client.get(f"{lib_url}/images/{img.uuid}/download")),
        (
            "video_download",
            lambda: client.get(f"{lib_url}/videos/{PUBLIC_VIDEO_UUID}/download"),
        ),
        ("zip_download", lambda: client.get(f"{lib_url}/download")),
        (
            "image_upload",
            lambda: client.post(
                f"{lib_url}/images",
                data={"file": (_io.BytesIO(_make_jpeg_bytes()), "p.jpg", "image/jpeg")},
                content_type="multipart/form-data",
            ),
        ),
        (
            "video_init",
            lambda: client.post(
                f"{lib_url}/videos/init",
                json={"filename": "v.mp4", "content_type": "video/mp4", "size": 5000},
            ),
        ),
        (
            "video_finalize",
            lambda: client.post(f"{lib_url}/videos/{PUBLIC_VIDEO_UUID}/finalize"),
        ),
        ("video_status", lambda: client.get(f"{lib_url}/videos/{PUBLIC_VIDEO_UUID}")),
    ]


@pytest.mark.usefixtures("video_enabled")
class TestOwnerAccountState:
    """Share links stop working once the owner's account is deleted or
    deactivated: every public library route answers the same 404 as for an
    unknown UUID."""

    @pytest.mark.parametrize("state", sorted(OWNER_STATES))
    def test_every_public_route_returns_404(self, client, owner_library, photographer, state):
        _set_owner_state(photographer, state)
        with _patch("blueprints.api.public.storage"), _patch(
            "services.images.storage"
        ), _patch("services.videos.storage"), _patch(
            "blueprints.api.public.notify_gallery_finished"
        ):
            for name, send in _owner_state_requests(client, owner_library):
                res = send()
                assert res.status_code == 404, name
                assert res.get_json() == {"error": "Library not found"}, name

    def test_view_with_active_owner_returns_200(self, client, owner_library):
        with _patch("services.storage.get_presigned_url", return_value="http://x/y"):
            res = client.get(f"{BASE}/libraries/{owner_library.uuid}")
        assert res.status_code == 200

    @pytest.mark.parametrize("state", sorted(OWNER_STATES))
    def test_view_returns_404(self, client, owner_library, photographer, state):
        _set_owner_state(photographer, state)
        res = client.get(f"{BASE}/libraries/{owner_library.uuid}")
        assert res.status_code == 404
        assert res.get_json() == {"error": "Library not found"}

    @pytest.mark.parametrize("state", sorted(OWNER_STATES))
    def test_cached_page_is_not_served_and_no_view_recorded(
        self, client, owner_library, photographer, state
    ):
        _set_owner_state(photographer, state)
        cached = {"library": {"uuid": owner_library.uuid}, "images": []}
        with _patch("blueprints.api.public.cache_get", return_value=cached), _patch(
            "blueprints.api.public._record_library_view"
        ) as record:
            res = client.get(f"{BASE}/libraries/{owner_library.uuid}")
        assert res.status_code == 404
        record.assert_not_called()

    @pytest.mark.parametrize("state", sorted(OWNER_STATES))
    def test_link_stops_working_after_owner_change(
        self, client, owner_library, photographer, state
    ):
        url = f"{BASE}/libraries/{owner_library.uuid}"
        with _patch("services.storage.get_presigned_url", return_value="http://x/y"):
            assert client.get(url).status_code == 200
            _set_owner_state(photographer, state)
            assert client.get(url).status_code == 404

    @pytest.mark.parametrize("state", sorted(OWNER_STATES))
    def test_image_download_returns_404(self, client, owner_library, photographer, state):
        _set_owner_state(photographer, state)
        img = db.session.execute(
            select(Image).where(Image.library_id == owner_library.id)
        ).scalar_one()
        with _patch("blueprints.api.public.storage") as st:
            res = client.get(f"{BASE}/libraries/{owner_library.uuid}/images/{img.uuid}/download")
        assert res.status_code == 404
        assert not st.method_calls

    @pytest.mark.parametrize("state", sorted(OWNER_STATES))
    def test_zip_download_returns_404(self, client, owner_library, photographer, state):
        _set_owner_state(photographer, state)
        with _patch("services.storage.iter_object_chunks") as chunks:
            res = client.get(f"{BASE}/libraries/{owner_library.uuid}/download")
        assert res.status_code == 404
        chunks.assert_not_called()

    @pytest.mark.parametrize("state", sorted(OWNER_STATES))
    def test_image_upload_returns_404_and_stores_nothing(
        self, client, owner_library, photographer, state
    ):
        _set_owner_state(photographer, state)
        with _patch("services.images.storage") as st:
            res = client.post(
                f"{BASE}/libraries/{owner_library.uuid}/images",
                data={"file": (_io.BytesIO(_make_jpeg_bytes()), "p.jpg", "image/jpeg")},
                content_type="multipart/form-data",
            )
        assert res.status_code == 404
        assert not st.method_calls
        count = db.session.scalar(
            select(func.count()).select_from(Image).where(Image.library_id == owner_library.id)
        )
        assert count == 1

    @pytest.mark.parametrize("state", sorted(OWNER_STATES))
    def test_video_init_returns_404_and_creates_no_row(
        self, client, owner_library, photographer, state
    ):
        _set_owner_state(photographer, state)
        with _patch("services.videos.storage") as st:
            res = client.post(
                f"{BASE}/libraries/{owner_library.uuid}/videos/init",
                json={"filename": "v.mp4", "content_type": "video/mp4", "size": 5000},
            )
        assert res.status_code == 404
        assert not st.method_calls
        count = db.session.scalar(
            select(func.count()).select_from(Video).where(Video.library_id == owner_library.id)
        )
        assert count == 1

    @pytest.mark.parametrize("state", sorted(OWNER_STATES))
    def test_state_and_finish_leave_library_untouched(
        self, client, owner_library, photographer, state
    ):
        _set_owner_state(photographer, state)
        img = db.session.execute(
            select(Image).where(Image.library_id == owner_library.id)
        ).scalar_one()
        res = client.patch(
            f"{BASE}/libraries/{owner_library.uuid}/images/{img.uuid}/state",
            json={"customer_state": "none"},
        )
        assert res.status_code == 404
        with _patch("blueprints.api.public.notify_gallery_finished") as notify:
            res = client.post(f"{BASE}/libraries/{owner_library.uuid}/finish")
        assert res.status_code == 404
        notify.assert_not_called()
        db.session.expire_all()
        assert img.customer_state == CustomerState.liked
        assert db.session.get(Library, owner_library.id).finished_at is None

    def test_reactivated_owner_restores_link(self, client, owner_library, photographer):
        _set_owner_state(photographer, "inactive")
        url = f"{BASE}/libraries/{owner_library.uuid}"
        assert client.get(url).status_code == 404
        photographer.active = True
        db.session.commit()
        with _patch("services.storage.get_presigned_url", return_value="http://x/y"):
            assert client.get(url).status_code == 200


class TestPublicLibraryPresignBatching:
    """The share-link page costs one MGET and at most one pipelined write (#666)."""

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

    def _get(self, client, library, redis):
        from unittest.mock import MagicMock

        public = MagicMock()
        public.generate_presigned_url.side_effect = (
            lambda op, Params, ExpiresIn: f"https://signed/{Params['Key']}"
            + ("?dl" if "ResponseContentDisposition" in Params else "")
        )
        with _patch("services.redis_client.get_redis", return_value=redis), \
                _patch("services.storage._public_client", public):
            res = client.get(f"{BASE}/libraries/{library.uuid}")
        assert res.status_code == 200
        return res.get_json(), public

    @pytest.fixture
    def page(self, public_library):
        public_library.download_enabled = True
        make_images_in_library(public_library, 3)
        _add_video(public_library, status=VideoProcessingStatus.ready)
        db.session.commit()
        return public_library

    def test_cold_page_plain_and_download_urls_share_one_mget(self, client, page):
        store = {}
        redis = self._redis(store)

        body, public = self._get(client, page, redis)

        redis.mget.assert_called_once()
        (keys,), _ = redis.mget.call_args
        # per item: preview + thumb + download
        assert len(keys) == 4 * 3
        assert sum(k.startswith("presigned_dl:") for k in keys) == 4
        assert self._presigned_calls(redis.get) == []
        assert self._presigned_calls(redis.setex) == []
        pipe = redis.pipeline.return_value
        pipe.execute.assert_called_once()
        assert pipe.setex.call_count == 12
        assert public.generate_presigned_url.call_count == 12
        for item in body["images"]:
            assert item["preview_url"].startswith("https://signed/")
            assert item["thumb_url"].startswith("https://signed/")
            assert item["download_url"].endswith("?dl")

    def test_warm_page_no_write_no_signing(self, client, page):
        store = {}
        cold, _ = self._get(client, page, self._redis(store))
        redis = self._redis(store)

        warm, public = self._get(client, page, redis)

        assert warm["images"] == cold["images"]
        redis.mget.assert_called_once()
        redis.pipeline.return_value.execute.assert_not_called()
        public.generate_presigned_url.assert_not_called()

    def test_mixed_page_signs_only_misses(self, client, page):
        store = {}
        self._get(client, page, self._redis(store))
        evicted = sorted(k for k in store if k.startswith("presigned"))[:3]
        for k in evicted:
            del store[k]
        redis = self._redis(store)

        _, public = self._get(client, page, redis)

        redis.mget.assert_called_once()
        assert public.generate_presigned_url.call_count == 3
        pipe = redis.pipeline.return_value
        pipe.execute.assert_called_once()
        assert sorted(c.args[0] for c in pipe.setex.call_args_list) == evicted


# ---------------------------------------------------------------------------
# Upload check (#523): pending files cannot be downloaded, rejected ones are gone
# ---------------------------------------------------------------------------

from models import ScanStatus as _ScanStatus  # noqa: E402


class TestUploadCheckForCustomers:
    @pytest.fixture
    def dl_library(self, public_library):
        public_library.download_enabled = True
        db.session.commit()
        return public_library

    def _image(self, library, name, scan_status, processing=ImageProcessingStatus.ready, **kw):
        img = Image(
            library_id=library.id,
            s3_key=f"{name}.jpg",
            original_filename=f"{name}.jpg",
            content_type="image/jpeg",
            size=1024,
            width=100,
            height=100,
            processing_status=processing,
            scan_status=scan_status,
            **kw,
        )
        db.session.add(img)
        db.session.commit()
        return img

    def _video(self, library, uuid, scan_status, status=VideoProcessingStatus.ready, **kw):
        video = _add_video(library, status=status, uuid=uuid, filename=f"{uuid[:4]}.mp4")
        video.scan_status = scan_status
        for key, value in kw.items():
            setattr(video, key, value)
        db.session.commit()
        return video

    def _rejected_image(self, library, **kw):
        return self._image(
            library,
            "rejected",
            _ScanStatus.rejected,
            processing=ImageProcessingStatus.failed,
            scan_reason="undecodable",
            **kw,
        )

    def _rejected_video(self, library, **kw):
        return self._video(
            library,
            "33333333-3333-3333-3333-333333333333",
            _ScanStatus.rejected,
            status=VideoProcessingStatus.failed,
            scan_reason="format_not_allowed",
            **kw,
        )

    def test_pending_image_download_is_409(self, client, dl_library):
        img = self._image(dl_library, "pending", _ScanStatus.pending)
        with patch("services.storage.get_presigned_download_url") as presign:
            res = client.get(f"{BASE}/libraries/{dl_library.uuid}/images/{img.uuid}/download")
        assert res.status_code == 409
        assert res.get_json() == {"error": "File is still being checked"}
        presign.assert_not_called()
        assert _audit_logs(AuditLogType.picture_downloaded) == []

    def test_rejected_image_download_is_404(self, client, dl_library):
        # Even if a rejected row were ready, it is never served
        img = self._image(dl_library, "odd", _ScanStatus.rejected)
        res = client.get(f"{BASE}/libraries/{dl_library.uuid}/images/{img.uuid}/download")
        assert res.status_code == 404

    def test_pending_video_download_is_409(self, client, dl_library):
        video = self._video(dl_library, PUBLIC_VIDEO_UUID, _ScanStatus.pending)
        with patch("services.storage.get_presigned_download_url") as presign:
            res = client.get(f"{BASE}/libraries/{dl_library.uuid}/videos/{video.uuid}/download")
        assert res.status_code == 409
        assert res.get_json() == {"error": "File is still being checked"}
        presign.assert_not_called()

    def test_rejected_video_download_is_404(self, client, dl_library):
        video = self._video(dl_library, PUBLIC_VIDEO_UUID, _ScanStatus.rejected)
        res = client.get(f"{BASE}/libraries/{dl_library.uuid}/videos/{video.uuid}/download")
        assert res.status_code == 404

    def test_rejected_files_are_not_listed(self, client, dl_library, image_in_library):
        self._rejected_image(dl_library)
        self._rejected_video(dl_library)
        # A ready but rejected photo (defensive) is not listed either
        self._image(dl_library, "odd", _ScanStatus.rejected)

        with _patch("blueprints.api.public.storage") as st:
            st.presign_many.side_effect = lambda reqs, **kw: {r: "http://s3/x" for r in reqs}
            body = client.get(f"{BASE}/libraries/{dl_library.uuid}").get_json()

        assert body["total"] == 1
        assert [i["uuid"] for i in body["images"]] == [image_in_library.uuid]

    def test_pending_files_are_listed_without_download_url(self, client, dl_library):
        img = self._image(dl_library, "pending", _ScanStatus.pending)
        video = self._video(dl_library, PUBLIC_VIDEO_UUID, _ScanStatus.pending)
        clean = self._image(dl_library, "clean", _ScanStatus.clean)

        with _patch("blueprints.api.public.storage") as st:
            st.presign_many.side_effect = lambda reqs, **kw: {
                (key, name): f"http://s3/{key}" if name is None else f"http://s3/dl/{key}"
                for key, name in reqs
            }
            body = client.get(f"{BASE}/libraries/{dl_library.uuid}").get_json()

        items = {i["uuid"]: i for i in body["images"]}
        assert set(items) == {img.uuid, video.uuid, clean.uuid}
        assert items[img.uuid]["preview_url"] is not None  # previews stay visible
        assert items[img.uuid]["download_url"] is None
        assert items[video.uuid]["preview_url"] is not None
        assert items[video.uuid]["download_url"] is None
        assert items[clean.uuid]["download_url"] is not None
        assert "scan_reason" not in items[img.uuid]
        assert "scan_status" not in items[img.uuid]

    def test_state_change_of_rejected_files_is_404(self, client, dl_library):
        img = self._rejected_image(dl_library)
        video = self._rejected_video(dl_library)
        res = client.patch(
            f"{BASE}/libraries/{dl_library.uuid}/images/{img.uuid}/state",
            json={"customer_state": "liked"},
        )
        assert res.status_code == 404
        res = client.patch(
            f"{BASE}/libraries/{dl_library.uuid}/videos/{video.uuid}/state",
            json={"customer_state": "liked"},
        )
        assert res.status_code == 404

    def test_finish_ignores_rejected_likes(self, client, dl_library):
        self._rejected_image(dl_library, customer_state=CustomerState.liked)
        self._rejected_video(dl_library, customer_state=CustomerState.liked)
        res = client.post(f"{BASE}/libraries/{dl_library.uuid}/finish")
        assert res.status_code == 422

    def test_zip_skips_pending_and_rejected_files(self, client, dl_library, image_in_library):
        self._image(dl_library, "pending", _ScanStatus.pending)
        self._rejected_image(dl_library)
        self._video(dl_library, PUBLIC_VIDEO_UUID, _ScanStatus.pending)
        keys = []

        def fake_chunks(key):
            keys.append(key)
            yield b"x"

        with _patch("services.storage.iter_object_chunks", side_effect=fake_chunks):
            res = client.get(f"{BASE}/libraries/{dl_library.uuid}/download")
            b"".join(res.response)

        assert res.status_code == 200
        assert len(keys) == 1
        assert keys[0].endswith("/test-uuid.jpg")

    def test_zip_with_only_pending_files_is_404(self, client, dl_library):
        self._image(dl_library, "pending", _ScanStatus.pending)
        self._video(dl_library, PUBLIC_VIDEO_UUID, _ScanStatus.pending)
        res = client.get(f"{BASE}/libraries/{dl_library.uuid}/download")
        assert res.status_code == 404
        assert res.get_json() == {"error": "Library has no media"}
