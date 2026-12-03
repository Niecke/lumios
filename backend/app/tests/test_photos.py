"""services/images.py photo pipeline: process_photo, watermark runs (storage mocked)."""

import io
from datetime import datetime, timedelta, timezone
from unittest.mock import patch

import pytest
from botocore.exceptions import ClientError
from PIL import Image as PilImage
from sqlalchemy import select, text

from models import Image, ImageProcessingStatus, Library, User, db
from services.images import (
    THUMB_SIZE,
    apply_library_watermark,
    mark_photo_failed,
    process_photo,
    record_watermark_run_result,
    start_library_watermark_run,
)


def _jpeg(size=(1200, 800), colour="navy") -> bytes:
    buf = io.BytesIO()
    PilImage.new("RGB", size, colour).save(buf, format="JPEG", quality=90)
    return buf.getvalue()


def _png_logo() -> bytes:
    buf = io.BytesIO()
    PilImage.new("RGBA", (40, 40), (255, 0, 0, 255)).save(buf, format="PNG")
    return buf.getvalue()


def _missing():
    return ClientError(
        {"Error": {"Code": "NoSuchKey"}, "ResponseMetadata": {"HTTPStatusCode": 404}},
        "GetObject",
    )


@pytest.fixture
def owner():
    user = User(email="photos@test.com", active=True)
    db.session.add(user)
    db.session.commit()
    return user


@pytest.fixture
def library(owner):
    lib = Library(user_id=owner.id, name="Lib")
    db.session.add(lib)
    db.session.commit()
    return lib


def _add_image(library, name="a", status=ImageProcessingStatus.processing, **kw):
    img = Image(
        library_id=library.id,
        s3_key=f"{name}.jpg",
        original_filename=f"{name}.jpg",
        content_type="image/jpeg",
        size=10,
        processing_status=status,
        **kw,
    )
    db.session.add(img)
    db.session.commit()
    return img


@pytest.fixture
def st():
    """Patched storage: originals are JPEGs, the logo a red PNG; uploads are recorded."""
    with patch("services.images.storage") as storage, patch(
        "services.images.enqueue_library_cover"
    ) as cover:

        def get_bytes(key):
            if key.startswith("watermarks/"):
                return _png_logo()
            return _jpeg()

        storage.get_object_bytes.side_effect = get_bytes
        storage.cover = cover
        yield storage


def _uploads(st):
    return {call.args[1].split("/")[-2]: call.args[0].getvalue() for call in st.upload_fileobj.call_args_list}


def _status(image_id):
    db.session.expire_all()
    return db.session.get(Image, image_id).processing_status


class TestProcessPhoto:
    def test_writes_thumb_and_preview_sets_ready_and_queues_cover(self, st, library, owner):
        img = _add_image(library)

        process_photo(img.id)

        keys = [call.args[1] for call in st.upload_fileobj.call_args_list]
        assert keys == [
            f"photos/{owner.id}/{library.id}/thumbs/a.jpg",
            f"photos/{owner.id}/{library.id}/previews/a.jpg",
        ]
        st.get_object_bytes.assert_called_once_with(
            f"photos/{owner.id}/{library.id}/originals/a.jpg"
        )
        uploads = _uploads(st)
        thumb = PilImage.open(io.BytesIO(uploads["thumbs"]))
        assert max(thumb.size) == THUMB_SIZE
        preview = PilImage.open(io.BytesIO(uploads["previews"]))
        assert preview.format == "JPEG" and preview.size == (1200, 800)
        assert _status(img.id) == ImageProcessingStatus.ready
        st.cover.assert_called_once_with(library.id)

    def test_rerun_of_ready_image_without_run_does_nothing(self, st, library):
        img = _add_image(library, status=ImageProcessingStatus.ready)

        process_photo(img.id)

        st.get_object_bytes.assert_not_called()
        st.upload_fileobj.assert_not_called()
        st.cover.assert_not_called()

    def test_rerun_in_a_run_rewrites_only_the_preview(self, st, library, owner):
        img = _add_image(library, status=ImageProcessingStatus.ready)

        process_photo(img.id, run_id="run-1")
        process_photo(img.id, run_id="run-1")

        keys = [call.args[1] for call in st.upload_fileobj.call_args_list]
        assert keys == [f"photos/{owner.id}/{library.id}/previews/a.jpg"] * 2
        assert db.session.execute(select(Image)).scalars().all() == [db.session.get(Image, img.id)]
        assert _status(img.id) == ImageProcessingStatus.ready

    def test_run_on_a_photo_still_processing_writes_the_thumb_too(self, st, library):
        img = _add_image(library)

        process_photo(img.id, run_id="run-1")

        assert set(_uploads(st)) == {"thumbs", "previews"}
        assert _status(img.id) == ImageProcessingStatus.ready

    def test_failed_image_is_processed_again(self, st, library):
        img = _add_image(library, status=ImageProcessingStatus.failed)

        process_photo(img.id)

        assert _status(img.id) == ImageProcessingStatus.ready

    def test_deleted_or_missing_image_returns_quietly(self, st, library):
        img = _add_image(library, deleted_at=datetime(2026, 1, 1))

        process_photo(img.id)
        process_photo(999_999)

        st.get_object_bytes.assert_not_called()
        st.upload_fileobj.assert_not_called()

    def test_image_of_deleted_library_returns_quietly(self, st, library):
        img = _add_image(library)
        library.deleted_at = datetime(2026, 1, 1)
        db.session.commit()

        process_photo(img.id)

        st.upload_fileobj.assert_not_called()

    def test_logo_watermark_is_used_when_set(self, st, library):
        library.watermark_gcs_key = "watermarks/1/1/logo.png"
        library.watermark_scale = 0.5
        library.watermark_position = "center"
        db.session.commit()
        img = _add_image(library)

        process_photo(img.id)

        st.get_object_bytes.assert_any_call("watermarks/1/1/logo.png")
        preview = PilImage.open(io.BytesIO(_uploads(st)["previews"])).convert("RGB")
        r, g, b = preview.getpixel((600, 400))  # the red logo in the centre
        assert r > 200 and g < 60 and b < 60

    def test_text_watermark_without_logo(self, st, library):
        img = _add_image(library)

        process_photo(img.id)

        preview = PilImage.open(io.BytesIO(_uploads(st)["previews"])).convert("RGB")
        plain = (0, 0, 128)
        assert any(
            preview.getpixel((x, y)) != plain
            for x in range(0, 1200, 20)
            for y in range(0, 800, 20)
        )

    def test_orientation_is_applied_to_derivatives(self, st, library):
        import piexif

        buf = io.BytesIO()
        PilImage.new("RGB", (1200, 800), "navy").save(
            buf, format="JPEG", exif=piexif.dump({"0th": {piexif.ImageIFD.Orientation: 6}})
        )
        st.get_object_bytes.side_effect = None
        st.get_object_bytes.return_value = buf.getvalue()
        img = _add_image(library)

        process_photo(img.id)

        uploads = _uploads(st)
        assert PilImage.open(io.BytesIO(uploads["previews"])).size == (800, 1200)
        assert PilImage.open(io.BytesIO(uploads["thumbs"])).size == (400, 600)

    def test_preview_scaled_to_preview_max_px(self, st, library):
        st.get_object_bytes.side_effect = None
        st.get_object_bytes.return_value = _jpeg(size=(3000, 2000))
        img = _add_image(library)

        process_photo(img.id)

        uploads = _uploads(st)
        assert PilImage.open(io.BytesIO(uploads["previews"])).size == (2048, 1365)
        assert max(PilImage.open(io.BytesIO(uploads["thumbs"])).size) == THUMB_SIZE

    @pytest.mark.parametrize("large_file", [False, True])
    def test_16_bit_grayscale_png_is_scaled_not_clipped(self, st, library, large_file):
        # Pillow opens it as I;16, which JPEG cannot store and a plain
        # convert("RGB") clips to white; it must end ready with a mid grey.
        buf = io.BytesIO()
        PilImage.new("I;16", (1200, 800), 30000).save(buf, format="PNG")
        st.get_object_bytes.side_effect = None
        st.get_object_bytes.return_value = buf.getvalue()
        img = _add_image(library)

        if large_file:  # the downscale path of the preview
            with patch("services.images.PREVIEW_MAX_BYTES", 1):
                process_photo(img.id)
        else:
            process_photo(img.id)

        assert _status(img.id) == ImageProcessingStatus.ready
        uploads = _uploads(st)
        thumb = PilImage.open(io.BytesIO(uploads["thumbs"]))
        assert max(thumb.size) == THUMB_SIZE
        assert 100 <= thumb.convert("L").getpixel((5, 5)) <= 135
        PilImage.open(io.BytesIO(uploads["previews"])).load()

    def test_storage_errors_propagate_and_keep_processing(self, st, library):
        st.get_object_bytes.side_effect = _missing()
        img = _add_image(library)

        with pytest.raises(ClientError):
            process_photo(img.id)

        assert _status(img.id) == ImageProcessingStatus.processing
        st.cover.assert_not_called()


class TestMarkPhotoFailed:
    def test_outside_a_run_the_image_fails(self, library):
        img = _add_image(library)
        mark_photo_failed(img.id)
        assert _status(img.id) == ImageProcessingStatus.failed

    def test_outside_a_run_a_ready_image_stays_ready(self, library):
        # The job committed ready, then its worker died before the job was done
        img = _add_image(library, status=ImageProcessingStatus.ready)
        mark_photo_failed(img.id)
        assert _status(img.id) == ImageProcessingStatus.ready

    def test_in_a_run_the_image_stays_ready_and_the_run_counts_it(self, library):
        img = _add_image(library, status=ImageProcessingStatus.ready)
        state = start_library_watermark_run(library)
        assert state["total"] == 1

        mark_photo_failed(img.id, run_id=library.watermark_run_id)

        assert _status(img.id) == ImageProcessingStatus.ready
        lib = db.session.get(Library, library.id)
        assert lib.watermark_run_state() == {
            "total": 1, "done": 0, "failed": 1, "active": False,
        }

    def test_missing_image_is_ignored(self, library):
        mark_photo_failed(999_999)

    def test_in_a_run_a_hard_deleted_image_still_counts(self, library):
        img = _add_image(library, status=ImageProcessingStatus.ready)
        start_library_watermark_run(library)
        run_id = db.session.get(Library, library.id).watermark_run_id
        db.session.delete(img)
        db.session.commit()

        mark_photo_failed(img.id, run_id=run_id, library_id=library.id)

        lib = db.session.get(Library, library.id)
        assert lib.watermark_run_state() == {
            "total": 1, "done": 0, "failed": 1, "active": False,
        }


class TestWatermarkRun:
    def test_start_counts_non_deleted_images(self, library):
        _add_image(library, "a", ImageProcessingStatus.ready)
        _add_image(library, "b", ImageProcessingStatus.ready)
        _add_image(library, "c", ImageProcessingStatus.ready, deleted_at=datetime(2026, 1, 1))

        state = start_library_watermark_run(library)

        assert state == {"total": 2, "done": 0, "failed": 0, "active": True}
        lib = db.session.get(Library, library.id)
        assert len(lib.watermark_run_id) == 36
        assert lib.watermark_run_started_at is not None

    def test_active_run_blocks_a_second_start(self, library):
        _add_image(library, status=ImageProcessingStatus.ready)
        start_library_watermark_run(library)
        run_id = db.session.get(Library, library.id).watermark_run_id

        assert start_library_watermark_run(library) is None
        assert db.session.get(Library, library.id).watermark_run_id == run_id

    def test_stale_run_is_replaced(self, library):
        _add_image(library, status=ImageProcessingStatus.ready)
        start_library_watermark_run(library)
        lib = db.session.get(Library, library.id)
        lib.watermark_run_started_at = datetime.now(timezone.utc) - timedelta(hours=7)
        db.session.commit()

        assert start_library_watermark_run(library) is not None

    def test_result_of_an_old_run_is_ignored(self, library):
        _add_image(library, status=ImageProcessingStatus.ready)
        start_library_watermark_run(library)

        record_watermark_run_result(library.id, "some-old-run", ok=True)
        record_watermark_run_result(library.id, "some-old-run", ok=False)

        lib = db.session.get(Library, library.id)
        assert lib.watermark_run_state() == {
            "total": 1, "done": 0, "failed": 0, "active": True,
        }

    def test_counters_are_clamped_to_total(self, library):
        _add_image(library, status=ImageProcessingStatus.ready)
        start_library_watermark_run(library)
        run_id = db.session.get(Library, library.id).watermark_run_id
        for ok in (True, True, False):
            record_watermark_run_result(library.id, run_id, ok=ok)

        state = db.session.get(Library, library.id).watermark_run_state()
        assert state == {"total": 1, "done": 1, "failed": 0, "active": False}

    def test_no_run_yet_is_none(self, library):
        assert library.watermark_run_state() is None
        assert library.to_dict()["watermark_run"] is None


def _photo_jobs():
    return db.session.execute(
        text(
            "SELECT lock, queueing_lock, args FROM procrastinate_jobs "
            "WHERE task_name = 'process_photo' ORDER BY id"
        )
    ).mappings().all()


class TestFanOut:
    def test_partial_failures_finish_the_run(self, st, library, owner):
        images = [
            _add_image(library, name, ImageProcessingStatus.ready) for name in ("a", "b", "c")
        ]
        start_library_watermark_run(library)
        run_id = db.session.get(Library, library.id).watermark_run_id

        assert apply_library_watermark(library.id, run_id) == 3
        jobs = _photo_jobs()
        assert [j["args"] for j in jobs] == [
            {"image_id": img.id, "run_id": run_id, "library_id": library.id} for img in images
        ]
        assert all(j["lock"] == f"photo-{j['args']['image_id']}" for j in jobs)

        def get_bytes(key):
            if key.endswith("/b.jpg"):
                raise _missing()
            return _jpeg()

        st.get_object_bytes.side_effect = get_bytes
        for img in images:  # what the worker does per job, last run included
            try:
                process_photo(img.id, run_id=run_id)
                record_watermark_run_result(library.id, run_id, ok=True)
            except ClientError:
                db.session.rollback()
                mark_photo_failed(img.id, run_id)

        lib = db.session.get(Library, library.id)
        assert lib.watermark_run_state() == {
            "total": 3, "done": 2, "failed": 1, "active": False,
        }
        assert all(_status(img.id) == ImageProcessingStatus.ready for img in images)

    def test_superseded_run_does_nothing(self, library):
        _add_image(library, status=ImageProcessingStatus.ready)
        start_library_watermark_run(library)

        assert apply_library_watermark(library.id, "old-run") == 0
        assert _photo_jobs() == []

    def test_total_is_resynced_to_the_photos_fanned_out(self, library):
        _add_image(library, "a", ImageProcessingStatus.ready)
        start_library_watermark_run(library)
        run_id = db.session.get(Library, library.id).watermark_run_id
        _add_image(library, "b", ImageProcessingStatus.ready)

        assert apply_library_watermark(library.id, run_id) == 2
        assert db.session.get(Library, library.id).watermark_run_total == 2

    def test_waiting_upload_job_does_not_swallow_the_run_job(self, library):
        from services.images import enqueue_process_photo

        img = _add_image(library)
        assert enqueue_process_photo(img.id) is True
        start_library_watermark_run(library)
        run_id = db.session.get(Library, library.id).watermark_run_id

        apply_library_watermark(library.id, run_id)

        assert [j["args"]["run_id"] for j in _photo_jobs()] == [None, run_id]

    def test_run_jobs_have_a_lower_priority_than_uploads(self, library):
        from services.images import WATERMARK_RUN_JOB_PRIORITY, enqueue_process_photo

        upload_img = _add_image(library, "u")
        run_img = _add_image(library, "r", ImageProcessingStatus.ready)
        start_library_watermark_run(library)
        run_id = db.session.get(Library, library.id).watermark_run_id
        apply_library_watermark(library.id, run_id)
        enqueue_process_photo(upload_img.id)  # queued after the run's jobs

        rows = db.session.execute(
            text(
                "SELECT args, priority FROM procrastinate_jobs "
                "WHERE task_name = 'process_photo' ORDER BY id"
            )
        ).mappings().all()
        priorities = {r["args"]["image_id"]: r["priority"] for r in rows if r["args"]["run_id"]}
        assert priorities == {
            upload_img.id: WATERMARK_RUN_JOB_PRIORITY, run_img.id: WATERMARK_RUN_JOB_PRIORITY
        }
        upload = [r for r in rows if r["args"]["run_id"] is None]
        assert [r["priority"] for r in upload] == [0]
        assert WATERMARK_RUN_JOB_PRIORITY < 0

    def test_retried_fan_out_counts_every_photo_once(self, library):
        _add_image(library, "a", ImageProcessingStatus.ready)
        _add_image(library, "b", ImageProcessingStatus.ready)
        start_library_watermark_run(library)
        run_id = db.session.get(Library, library.id).watermark_run_id
        # An earlier attempt already counted one photo before it failed
        record_watermark_run_result(library.id, run_id, ok=True)
        record_watermark_run_result(library.id, run_id, ok=False)

        apply_library_watermark(library.id, run_id)

        state = db.session.get(Library, library.id).watermark_run_state()
        assert state == {"total": 2, "done": 0, "failed": 0, "active": True}

    def test_enqueue_failure_counts_as_failed(self, library):
        _add_image(library, status=ImageProcessingStatus.ready)
        start_library_watermark_run(library)
        run_id = db.session.get(Library, library.id).watermark_run_id

        with patch("worker.open_for_defer", side_effect=RuntimeError("down")):
            apply_library_watermark(library.id, run_id)

        state = db.session.get(Library, library.id).watermark_run_state()
        assert state == {"total": 1, "done": 0, "failed": 1, "active": False}
