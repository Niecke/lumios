"""services/gdpr_export.py: archive content, missing objects, audit log, enqueue, bounded memory."""

import io
import json
import logging
import os
import re
import tracemalloc
import zipfile
from datetime import datetime, timezone
from unittest.mock import MagicMock, patch

import pytest
from botocore.exceptions import ClientError
from procrastinate.exceptions import AlreadyEnqueued
from sqlalchemy import select

import worker
from models import (
    AuditLog,
    AuditLogType,
    Image,
    Library,
    User,
    Video,
    VideoProcessingStatus,
    db,
)
from services import gdpr_export, storage
from services.gdpr_export import enqueue_gdpr_export, run_gdpr_export

PREFIX = "gdpr-exports/1/2026-01-01T00:00:00"
KEY = PREFIX + "-part01.zip"


def _missing():
    return ClientError({"Error": {"Code": "NoSuchKey"}}, "GetObject")


@pytest.fixture(autouse=True)
def logger_enabled(monkeypatch):
    # The Alembic fileConfig run by the schema fixture disables loggers that
    # existed before it, so re-enable this one for caplog.
    monkeypatch.setattr(gdpr_export.logger, "disabled", False)


@pytest.fixture
def owner(app):
    user = User(email="owner@test.com", active=True, language="en")
    db.session.add(user)
    db.session.commit()
    return user


@pytest.fixture
def library(owner):
    lib = Library(user_id=owner.id, name="Lib")
    db.session.add(lib)
    db.session.commit()
    return lib


def _add_image(library, n, filename="photo.jpg"):
    img = Image(
        uuid=f"00000000-0000-0000-0000-{n:012d}",
        library_id=library.id,
        s3_key=f"img{n}.jpg",
        original_filename=filename,
        content_type="image/jpeg",
        size=100,
    )
    db.session.add(img)
    db.session.commit()
    return img


def _add_video(library, n, status=VideoProcessingStatus.ready, filename="clip.mp4"):
    video = Video(
        uuid=f"11111111-0000-0000-0000-{n:012d}",
        library_id=library.id,
        s3_key=f"vid{n}.mp4",
        original_filename=filename,
        content_type="video/mp4",
        size=1000,
        duration_ms=4000,
        video_codec="h264",
        audio_codec="aac",
        processing_status=status,
    )
    db.session.add(video)
    db.session.commit()
    return video


class FakeStorage:
    """Objects by key; upload_stream collects each archive into ``uploads``."""

    def __init__(self, objects=None):
        self.objects = dict(objects or {})
        self.read_keys: list[str] = []
        self.uploads: dict[str, bytes] = {}
        self.upload_args = None
        self.aborted_keys: list[str] = []
        self.closed_keys: list[str] = []
        self.stored_keys: list[str] = []
        self.deleted_keys: list[str] = []

    @property
    def uploaded(self):
        """The first archive's bytes, None before any upload."""
        return next(iter(self.uploads.values()), None)

    def iter_object_chunks(self, key, chunk_size=65536):
        self.read_keys.append(key)
        if key not in self.objects:
            raise _missing()
        data = self.objects[key]
        try:
            for i in range(0, len(data), 4):
                yield data[i : i + 4]
        finally:
            self.closed_keys.append(key)

    def abort_multipart_uploads(self, prefix):
        self.aborted_keys.append(prefix)
        return 0

    def list_keys(self, prefix):
        return [k for k in [*self.stored_keys, *self.uploads] if k.startswith(prefix)]

    def delete_object(self, key):
        self.deleted_keys.append(key)

    def get_object_bytes(self, key):  # pragma: no cover - must never be used
        raise AssertionError("the export must stream, not read whole objects")

    def upload_stream(self, chunks, key, content_type):
        buf = io.BytesIO()
        for chunk in chunks:
            buf.write(chunk)
        self.uploads[key] = buf.getvalue()
        if self.upload_args is None:
            self.upload_args = (key, content_type)

    def archive(self, key=KEY) -> zipfile.ZipFile:
        return zipfile.ZipFile(io.BytesIO(self.uploads[key]))


@pytest.fixture
def st(monkeypatch):
    fake = FakeStorage()
    monkeypatch.setattr(gdpr_export, "storage", fake)
    return fake


def _gdpr_audit_rows():
    return (
        db.session.execute(
            select(AuditLog).where(AuditLog.audit_type == AuditLogType.gdpr_export)
        )
        .scalars()
        .all()
    )


class TestArchive:
    def test_contains_all_json_files_and_media(self, st, owner, library):
        img = _add_image(library, 1)
        ready = _add_video(library, 1, filename="clip.mov")
        pending = _add_video(library, 2, status=VideoProcessingStatus.processing, filename="raw.mp4")
        for variant in ("originals", "previews", "thumbs"):
            st.objects[img.storage_path(variant, user_id=owner.id)] = f"img-{variant}".encode()
        st.objects[ready.storage_path("originals", user_id=owner.id)] = b"video-original"
        st.objects[ready.storage_path("thumbs", user_id=owner.id)] = b"video-thumb"
        st.objects[pending.storage_path("originals", user_id=owner.id)] = b"raw-original"

        run_gdpr_export(owner.id, owner.id, PREFIX)

        assert st.upload_args == (KEY, "application/zip")
        zf = st.archive()
        assert zf.testzip() is None
        names = set(zf.namelist())
        for name in (
            "user.json",
            "libraries.json",
            "images.json",
            "videos.json",
            "audit_logs.json",
            "support_tickets.json",
            "notifications.json",
            "feedbacks.json",
        ):
            assert name in names
        lib = library.id
        for variant in ("originals", "previews", "thumbs"):
            assert zf.read(f"photos/{lib}/{variant}/photo.jpg") == f"img-{variant}".encode()
        assert zf.read(f"videos/{lib}/originals/clip.mov") == b"video-original"
        assert zf.read(f"videos/{lib}/thumbs/clip.jpg") == b"video-thumb"
        assert zf.read(f"videos/{lib}/originals/raw.mp4") == b"raw-original"
        # Only ready videos have a thumbnail
        assert f"videos/{lib}/thumbs/raw.jpg" not in names
        assert pending.storage_path("thumbs", user_id=owner.id) not in st.read_keys

    def test_rejected_and_pending_uploads_are_exported_from_where_they_are_stored(
        self, st, owner, library
    ):
        from models import ImageProcessingStatus, ScanStatus

        img = _add_image(library, 1, filename="bad.jpg")
        img.scan_status = ScanStatus.rejected
        img.processing_status = ImageProcessingStatus.failed
        rejected = _add_video(library, 1, status=VideoProcessingStatus.failed, filename="bad.mp4")
        rejected.scan_status = ScanStatus.rejected
        waiting = _add_video(library, 2, status=VideoProcessingStatus.processing, filename="new.mp4")
        waiting.scan_status = ScanStatus.pending
        db.session.commit()
        st.objects[img.storage_path("quarantine", user_id=owner.id)] = b"img-quarantined"
        st.objects[rejected.storage_path("quarantine", user_id=owner.id)] = b"vid-quarantined"
        st.objects[waiting.storage_path("uploads", user_id=owner.id)] = b"vid-staged"

        run_gdpr_export(owner.id, owner.id, PREFIX)

        zf = st.archive()
        lib = library.id
        assert zf.read(f"photos/{lib}/quarantine/bad.jpg") == b"img-quarantined"
        assert zf.read(f"videos/{lib}/quarantine/bad.mp4") == b"vid-quarantined"
        assert zf.read(f"videos/{lib}/originals/new.mp4") == b"vid-staged"
        # The deleted variants of a rejected photo are not looked for
        for variant in ("originals", "previews", "thumbs"):
            assert img.storage_path(variant, user_id=owner.id) not in st.read_keys

    def test_user_json_contains_email_and_language_without_secrets(self, st, owner):
        run_gdpr_export(owner.id, owner.id, PREFIX)

        user_json = json.loads(st.archive().read("user.json"))
        assert user_json["email"] == "owner@test.com"
        assert user_json["id"] == owner.id
        assert user_json["language"] == "en"
        assert "auth_string" not in user_json
        assert "max_libraries" not in user_json
        assert "max_images_per_library" not in user_json

    def test_videos_json_holds_the_video_fields(self, st, owner, library):
        video = _add_video(library, 1)

        run_gdpr_export(owner.id, owner.id, PREFIX)

        (entry,) = json.loads(st.archive().read("videos.json"))
        assert entry["id"] == video.id
        assert entry["uuid"] == video.uuid
        assert entry["library_id"] == library.id
        assert entry["original_filename"] == "clip.mp4"
        assert entry["duration_ms"] == 4000
        assert entry["video_codec"] == "h264"
        assert entry["audio_codec"] == "aac"
        assert entry["processing_status"] == "ready"
        assert entry["customer_state"] == "none"
        assert entry["is_external"] is False
        assert set(entry) == {
            "id", "uuid", "library_id", "original_filename", "content_type", "size",
            "width", "height", "duration_ms", "video_codec", "audio_codec",
            "processing_status", "customer_state", "is_external", "created_at",
            "deleted_at",
        }

    def test_duplicate_filenames_are_all_exported(self, st, owner, library):
        first = _add_image(library, 1, filename="same.jpg")
        second = _add_image(library, 2, filename="same.jpg")
        st.objects[first.storage_path("originals", user_id=owner.id)] = b"first"
        st.objects[second.storage_path("originals", user_id=owner.id)] = b"second"

        run_gdpr_export(owner.id, owner.id, PREFIX)

        zf = st.archive()
        originals = sorted(n for n in zf.namelist() if "/originals/" in n)
        assert len(originals) == 2
        assert sorted(zf.read(n) for n in originals) == [b"first", b"second"]

    def test_renamed_duplicate_does_not_collide_with_a_real_name(self, st, owner, library):
        images = [
            _add_image(library, i, filename=name)
            for i, name in enumerate(["same.jpg", "same.jpg", "same (1).jpg"], start=1)
        ]
        for img in images:
            st.objects[img.storage_path("originals", user_id=owner.id)] = img.uuid.encode()

        run_gdpr_export(owner.id, owner.id, PREFIX)

        zf = st.archive()
        originals = [n for n in zf.namelist() if "/originals/" in n]
        assert len(originals) == len(set(originals)) == 3
        assert sorted(zf.read(n) for n in originals) == sorted(i.uuid.encode() for i in images)

    def test_variants_of_one_photo_share_its_name(self, st, owner, library):
        # Both are "a.jpg"; the first one's original is missing. The counters
        # must not drift apart between the variant folders.
        first = _add_image(library, 1, filename="a.jpg")
        second = _add_image(library, 2, filename="a.jpg")
        for img in (first, second):
            for variant in gdpr_export.IMAGE_VARIANTS:
                if (img, variant) != (first, "originals"):
                    st.objects[img.storage_path(variant, user_id=owner.id)] = (
                        f"{img.uuid}-{variant}".encode()
                    )

        run_gdpr_export(owner.id, owner.id, PREFIX)

        zf = st.archive()
        folder = f"photos/{library.id}"
        for variant in gdpr_export.IMAGE_VARIANTS:
            assert zf.read(f"{folder}/{variant}/a (1).jpg") == f"{second.uuid}-{variant}".encode()
            if variant != "originals":
                assert zf.read(f"{folder}/{variant}/a.jpg") == f"{first.uuid}-{variant}".encode()
        assert f"{folder}/originals/a.jpg" not in zf.namelist()

    def test_missing_object_is_skipped_with_warning(self, st, owner, library, caplog):
        gone = _add_image(library, 1, filename="gone.jpg")
        fine = _add_image(library, 2, filename="fine.jpg")
        st.objects[fine.storage_path("originals", user_id=owner.id)] = b"fine-bytes"

        with caplog.at_level(logging.WARNING, logger="services.gdpr_export"):
            run_gdpr_export(owner.id, owner.id, PREFIX)

        zf = st.archive()
        assert zf.testzip() is None
        names = zf.namelist()
        assert zf.read(f"photos/{library.id}/originals/fine.jpg") == b"fine-bytes"
        # Missing objects are left out, not written as empty files
        assert f"photos/{library.id}/originals/gone.jpg" not in names
        assert f"photos/{library.id}/previews/fine.jpg" not in names
        assert f"photos/{library.id}/thumbs/fine.jpg" not in names
        messages = [r.getMessage() for r in caplog.records]
        assert f"GDPR export: S3 object missing for image {gone.id} variant originals, skipped" in messages
        # previews/thumbs are missing for both images: logged, never fatal
        assert any("variant thumbs" in m for m in messages)
        # The warnings name ids only, never the key or the email
        assert not any("photos/" in m or "owner@test.com" in m for m in messages)
        assert len(_gdpr_audit_rows()) == 1

    @pytest.mark.parametrize(
        "error",
        [
            ClientError({"Error": {"Code": "SlowDown"}}, "GetObject"),
            ClientError({"Error": {"Code": "InternalError"}}, "GetObject"),
            OSError("read timeout"),
        ],
    )
    def test_object_failing_before_first_byte_fails_the_job(
        self, st, owner, library, admin_user, monkeypatch, error
    ):
        img = _add_image(library, 1)
        key = img.storage_path("originals", user_id=owner.id)
        real_iter = st.iter_object_chunks

        def failing(k, chunk_size=65536):
            if k == key:
                raise error
            yield from real_iter(k, chunk_size)

        monkeypatch.setattr(st, "iter_object_chunks", failing)

        with pytest.raises(type(error)):
            run_gdpr_export(owner.id, admin_user.id, PREFIX)

        db.session.rollback()
        assert st.uploaded is None
        assert _gdpr_audit_rows() == []

    def test_existing_empty_object_gives_an_empty_entry(self, st, owner, library):
        img = _add_image(library, 1, filename="empty.jpg")
        st.objects[img.storage_path("originals", user_id=owner.id)] = b""

        run_gdpr_export(owner.id, owner.id, PREFIX)

        assert st.archive().read(f"photos/{library.id}/originals/empty.jpg") == b""
        # The body of the empty object is closed right away, not left to the GC
        assert img.storage_path("originals", user_id=owner.id) in st.closed_keys

    def test_object_failing_mid_stream_fails_the_job(
        self, st, owner, library, admin_user, monkeypatch
    ):
        img = _add_image(library, 1)
        key = img.storage_path("originals", user_id=owner.id)
        real_iter = st.iter_object_chunks

        def flaky(k, chunk_size=65536):
            if k == key:
                yield b"part"
                raise OSError("connection reset")
            yield from real_iter(k, chunk_size)

        monkeypatch.setattr(st, "iter_object_chunks", flaky)

        with pytest.raises(OSError, match="connection reset"):
            run_gdpr_export(owner.id, admin_user.id, PREFIX)

        db.session.rollback()
        assert st.uploaded is None
        assert _gdpr_audit_rows() == []

    @pytest.mark.parametrize(
        "filename, member",
        [
            ("../../../../.bashrc", ".bashrc"),
            ("..\\..\\evil.mp4", "evil.mp4"),
            ("dir/sub/clip.mp4", "clip.mp4"),
            ("..", None),
            ("", None),
        ],
    )
    def test_member_names_are_sanitised_basenames(
        self, st, owner, library, filename, member
    ):
        video = _add_video(library, 1, filename=filename)
        img = _add_image(library, 1, filename=filename)
        st.objects[video.storage_path("originals", user_id=owner.id)] = b"v"
        st.objects[video.storage_path("thumbs", user_id=owner.id)] = b"t"
        st.objects[img.storage_path("originals", user_id=owner.id)] = b"i"

        run_gdpr_export(owner.id, owner.id, PREFIX)

        names = st.archive().namelist()
        media = [n for n in names if n.startswith(("photos/", "videos/"))]
        assert all(".." not in n.split("/") and "\\" not in n for n in media)
        lib = library.id
        # A name that sanitises to nothing falls back to <uuid>.<ext>
        video_name = member or f"{video.uuid}.mp4"
        image_name = member or f"{img.uuid}.jpg"
        assert f"videos/{lib}/originals/{video_name}" in names
        assert f"photos/{lib}/originals/{image_name}" in names
        assert f"videos/{lib}/thumbs/{os.path.splitext(video_name)[0]}.jpg" in names

    def test_no_transaction_is_open_during_the_upload(self, st, owner, library):
        img = _add_image(library, 1)
        st.objects[img.storage_path("originals", user_id=owner.id)] = b"bytes"
        real_upload = st.upload_stream
        seen = []

        def checking_upload(chunks, key, content_type):
            seen.append(db.session().in_transaction())
            # Reading the objects must not start a transaction either
            real_upload(chunks, key, content_type)
            seen.append(db.session().in_transaction())

        st.upload_stream = checking_upload

        run_gdpr_export(owner.id, owner.id, PREFIX)

        assert seen == [False, False]
        assert st.archive().read(f"photos/{library.id}/originals/photo.jpg") == b"bytes"
        assert len(_gdpr_audit_rows()) == 1

    def test_soft_deleted_user_is_exported(self, st, owner):
        owner.deleted_at = datetime.now(timezone.utc)
        db.session.commit()

        run_gdpr_export(owner.id, owner.id, PREFIX)

        user_json = json.loads(st.archive().read("user.json"))
        assert user_json["deleted_at"] is not None


class TestUnfinishedUploads:
    def test_leftover_uploads_of_the_export_are_aborted_before_the_upload(self, st, owner):
        order = []
        real_upload = st.upload_stream
        st.abort_multipart_uploads = lambda prefix: order.append(("abort", prefix))

        def upload(chunks, key, content_type):
            order.append(("upload", key))
            real_upload(chunks, key, content_type)

        st.upload_stream = upload

        run_gdpr_export(owner.id, owner.id, PREFIX)

        # The prefix covers every part of this export and nothing else
        assert order == [("abort", PREFIX + "-part"), ("upload", KEY)]

    def test_cleanup_failure_does_not_stop_the_export(self, st, owner, caplog):
        def broken(key):
            raise OSError("listing failed")

        st.abort_multipart_uploads = broken

        with caplog.at_level(logging.WARNING, logger="services.gdpr_export"):
            run_gdpr_export(owner.id, owner.id, PREFIX)

        assert st.uploaded is not None
        assert any("could not clean up" in r.getMessage() for r in caplog.records)


class TestAuditLog:
    def test_written_once_after_upload(self, st, owner, admin_user):
        run_gdpr_export(owner.id, admin_user.id, PREFIX)

        (row,) = _gdpr_audit_rows()
        assert row.creator_id == admin_user.id
        assert row.related_object_type == "user"
        assert row.related_object_id == str(owner.id)

    def test_not_written_when_upload_fails(self, st, owner, admin_user, monkeypatch):
        def broken_upload(chunks, key, content_type):
            raise RuntimeError("upload failed")

        monkeypatch.setattr(st, "upload_stream", broken_upload)

        with pytest.raises(RuntimeError, match="upload failed"):
            run_gdpr_export(owner.id, admin_user.id, PREFIX)

        db.session.rollback()
        assert _gdpr_audit_rows() == []

    def test_unknown_user_raises_and_uploads_nothing(self, st, admin_user):
        with pytest.raises(gdpr_export.GdprExportUserMissing):
            run_gdpr_export(999999, admin_user.id, PREFIX)

        assert st.uploaded is None
        assert _gdpr_audit_rows() == []


class TestSplit:
    """Large exports are split into several ZIPs; see GDPR_EXPORT_ARCHIVE_MAX_BYTES."""

    def _images(self, st, owner, library, names):
        images = [_add_image(library, i, filename=n) for i, n in enumerate(names, start=1)]
        for img in images:
            st.objects[img.storage_path("originals", user_id=owner.id)] = img.uuid.encode() * 20
        return images

    def test_small_export_is_one_part(self, st, owner, library):
        self._images(st, owner, library, ["a.jpg", "b.jpg"])

        keys = run_gdpr_export(owner.id, owner.id, PREFIX)

        assert keys == [KEY] == list(st.uploads)

    def test_export_above_the_limit_is_split_into_valid_parts(
        self, st, owner, library, monkeypatch, caplog
    ):
        # Every member is larger than the limit, so each archive takes one
        # entry once the limit is reached: JSON files first, then one photo each.
        monkeypatch.setattr(gdpr_export, "GDPR_EXPORT_ARCHIVE_MAX_BYTES", 1)
        images = self._images(st, owner, library, ["a.jpg", "b.jpg", "c.jpg"])

        with caplog.at_level(logging.INFO, logger="services.gdpr_export"):
            keys = run_gdpr_export(owner.id, owner.id, PREFIX)

        assert len(keys) > 1
        assert keys == list(st.uploads)
        assert keys == [gdpr_export.part_key(PREFIX, n) for n in range(1, len(keys) + 1)]
        assert keys[0] == f"{PREFIX}-part01.zip"
        members = []
        for key in keys:
            zf = st.archive(key)
            assert zf.testzip() is None
            members += [(key, n) for n in zf.namelist()]
        # The JSON files sit in the first part, every photo is in exactly one part
        json_parts = {key for key, n in members if n.endswith(".json")}
        assert json_parts == {keys[0]}
        originals = [(key, n) for key, n in members if "/originals/" in n]
        assert sorted(n.rsplit("/", 1)[1] for _, n in originals) == ["a.jpg", "b.jpg", "c.jpg"]
        data = sorted(st.archive(key).read(n) for key, n in originals)
        assert data == sorted(i.uuid.encode() * 20 for i in images)
        # One audit row; the audit log line names every part
        assert len(_gdpr_audit_rows()) == 1
        (line,) = [r.getMessage() for r in caplog.records if "GDPR export created" in r.getMessage()]
        assert all(key in line for key in keys)

    def test_part_ends_once_the_limit_is_reached(self, st, owner, library, monkeypatch):
        self._images(st, owner, library, ["a.jpg", "b.jpg", "c.jpg", "d.jpg"])
        run_gdpr_export(owner.id, owner.id, PREFIX)
        size_one = len(st.uploaded)
        st.uploads.clear()
        db.session.query(AuditLog).delete()
        db.session.commit()

        # A limit of half the single-archive size gives (at least) two parts,
        # and no part goes past the limit by more than one member
        monkeypatch.setattr(gdpr_export, "GDPR_EXPORT_ARCHIVE_MAX_BYTES", size_one // 2)
        keys = run_gdpr_export(owner.id, owner.id, PREFIX)

        assert len(keys) == 2
        assert all(len(st.uploads[k]) < size_one for k in keys)

    def test_duplicate_names_are_unique_across_parts(self, st, owner, library, monkeypatch):
        monkeypatch.setattr(gdpr_export, "GDPR_EXPORT_ARCHIVE_MAX_BYTES", 1)
        self._images(st, owner, library, ["same.jpg", "same.jpg", "same (1).jpg"])

        keys = run_gdpr_export(owner.id, owner.id, PREFIX)

        names = [n for key in keys for n in st.archive(key).namelist()]
        assert len(names) == len(set(names))
        assert len([n for n in names if "/originals/" in n]) == 3

    def test_stale_parts_of_an_earlier_run_are_deleted(self, st, owner):
        stale = gdpr_export.part_key(PREFIX, 3)
        st.stored_keys = [stale, "gdpr-exports/1/other-part01.zip"]

        keys = run_gdpr_export(owner.id, owner.id, PREFIX)

        assert keys == [KEY]
        assert st.deleted_keys == [stale]

    def test_stale_part_cleanup_failure_is_only_logged(self, st, owner, caplog):
        def broken(prefix):
            raise OSError("listing failed")

        st.list_keys = broken

        with caplog.at_level(logging.WARNING, logger="services.gdpr_export"):
            keys = run_gdpr_export(owner.id, owner.id, PREFIX)

        assert keys == [KEY]
        assert len(_gdpr_audit_rows()) == 1
        assert any("stale parts" in r.getMessage() for r in caplog.records)

    def test_failing_second_part_writes_no_audit_row(
        self, st, owner, library, admin_user, monkeypatch
    ):
        monkeypatch.setattr(gdpr_export, "GDPR_EXPORT_ARCHIVE_MAX_BYTES", 1)
        self._images(st, owner, library, ["a.jpg"])
        real_upload = st.upload_stream

        def upload(chunks, key, content_type):
            if key != KEY:
                raise RuntimeError("part 2 failed")
            real_upload(chunks, key, content_type)

        st.upload_stream = upload

        with pytest.raises(RuntimeError, match="part 2 failed"):
            run_gdpr_export(owner.id, admin_user.id, PREFIX)

        db.session.rollback()
        assert list(st.uploads) == [KEY]
        assert _gdpr_audit_rows() == []
        # The finished part01 is removed, so no partial export is left behind
        assert st.deleted_keys == [KEY]

    def test_failed_cleanup_of_a_stored_part_keeps_the_original_error(
        self, st, owner, library, monkeypatch, caplog
    ):
        monkeypatch.setattr(gdpr_export, "GDPR_EXPORT_ARCHIVE_MAX_BYTES", 1)
        self._images(st, owner, library, ["a.jpg"])
        real_upload = st.upload_stream

        def upload(chunks, key, content_type):
            if key != KEY:
                raise RuntimeError("part 2 failed")
            real_upload(chunks, key, content_type)

        def delete(key):
            raise OSError("delete failed")

        st.upload_stream = upload
        st.delete_object = delete

        with caplog.at_level(logging.WARNING, logger="services.gdpr_export"):
            with pytest.raises(RuntimeError, match="part 2 failed"):
                run_gdpr_export(owner.id, owner.id, PREFIX)
        assert any("could not delete the stored part" in r.getMessage() for r in caplog.records)

    def test_next_object_is_opened_only_after_the_finished_part_is_uploaded(
        self, st, owner, library, monkeypatch
    ):
        monkeypatch.setattr(gdpr_export, "GDPR_EXPORT_ARCHIVE_MAX_BYTES", 1)
        images = self._images(st, owner, library, ["a.jpg", "b.jpg"])
        events = []
        real_read, real_upload = st.iter_object_chunks, st.upload_stream

        def read(key, chunk_size=65536):
            events.append(("read", key))
            return real_read(key, chunk_size)

        def upload(chunks, key, content_type):
            real_upload(chunks, key, content_type)
            events.append(("uploaded", key))

        st.iter_object_chunks = read
        st.upload_stream = upload

        keys = run_gdpr_export(owner.id, owner.id, PREFIX)

        # Each part holds one photo: its object is read after the previous
        # part's upload returned, never while that upload still runs
        originals = [img.storage_path("originals", user_id=owner.id) for img in images]
        assert len(keys) == 3
        assert events.index(("read", originals[0])) > events.index(("uploaded", keys[0]))
        assert events.index(("read", originals[1])) > events.index(("uploaded", keys[1]))

    def test_no_empty_part_when_the_remaining_objects_are_missing(
        self, st, owner, library, monkeypatch
    ):
        monkeypatch.setattr(gdpr_export, "GDPR_EXPORT_ARCHIVE_MAX_BYTES", 1)
        self._images(st, owner, library, ["a.jpg"])
        _add_image(library, 9, filename="gone.jpg")  # no object stored

        keys = run_gdpr_export(owner.id, owner.id, PREFIX)

        assert keys == list(st.uploads)
        assert all(st.archive(k).namelist() for k in keys)


class TestEnqueue:
    def test_queued_returns_key_prefix_in_expected_format(self, owner):
        task = MagicMock()
        with patch.object(worker, "gdpr_export_task", task), patch.object(
            worker, "open_for_defer"
        ):
            status, key = enqueue_gdpr_export(owner.id, 7)

        assert status == "queued"
        assert re.fullmatch(
            rf"gdpr-exports/{owner.id}/\d{{4}}-\d{{2}}-\d{{2}}T\d{{2}}:\d{{2}}:\d{{2}}", key
        )
        assert gdpr_export.part_key(key, 2) == f"{key}-part02.zip"
        task.configure.assert_called_once_with(
            lock=f"gdpr-export-{owner.id}", queueing_lock=f"gdpr-export-{owner.id}"
        )
        task.configure.return_value.defer.assert_called_once_with(
            user_id=owner.id, admin_id=7, key_prefix=key
        )

    def test_already_queued(self, owner):
        task = MagicMock()
        task.configure.return_value.defer.side_effect = AlreadyEnqueued("dup")
        with patch.object(worker, "gdpr_export_task", task), patch.object(
            worker, "open_for_defer"
        ):
            assert enqueue_gdpr_export(owner.id, 7) == ("already_queued", None)

    def test_error_is_logged_not_raised(self, owner, caplog):
        task = MagicMock()
        task.configure.return_value.defer.side_effect = RuntimeError("db down")
        with patch.object(worker, "gdpr_export_task", task), patch.object(
            worker, "open_for_defer"
        ), caplog.at_level(logging.ERROR, logger="services.gdpr_export"):
            assert enqueue_gdpr_export(owner.id, 7) == ("error", None)
        assert "Could not queue the GDPR export" in caplog.text


# ---------------------------------------------------------------------------
# Bounded memory: the real upload_stream with a fake S3 client
# ---------------------------------------------------------------------------

MiB = 1024 * 1024
BIG_CHUNK = 64 * 1024
BIG_CHUNKS = 512  # 32 MiB per object


class _SpoolingClient:
    """S3 client stand-in that writes each part to a file per key instead of keeping it."""

    def __init__(self, directory):
        self.directory = directory
        self.part_sizes: list[int] = []
        self.completed: list[str] = []

    def path(self, key):
        return self.directory / key.replace("/", "_")

    def create_multipart_upload(self, **kwargs):
        return {"UploadId": "up"}

    def upload_part(self, *, Key, Body, PartNumber, **kwargs):
        assert len(Body) <= storage.UPLOAD_STREAM_PART_SIZE
        self.part_sizes.append(len(Body))
        with open(self.path(Key), "ab") as fh:
            fh.write(Body)
        return {"ETag": f"e{PartNumber}"}

    def complete_multipart_upload(self, *, Key, **kwargs):
        self.completed.append(Key)

    def abort_multipart_upload(self, **kwargs):  # pragma: no cover - not expected
        raise AssertionError("upload was aborted")

    def put_object(self, **kwargs):  # pragma: no cover - not expected
        raise AssertionError("each part of this export must be a multipart upload")


def test_large_export_is_split_and_streamed_with_bounded_memory(
    owner, library, tmp_path, monkeypatch
):
    """Two 32 MiB photos with a 16 MiB split size: two valid ZIPs, 8 MiB parts."""
    big = [_add_image(library, n, filename=f"big{n}.jpg") for n in (1, 2)]
    big_keys = {img.storage_path("originals", user_id=owner.id) for img in big}
    chunk = b"\xab" * BIG_CHUNK

    def fake_iter(key, chunk_size=65536):
        if key not in big_keys:
            raise _missing()
        for _ in range(BIG_CHUNKS):
            yield chunk

    monkeypatch.setattr(storage, "iter_object_chunks", fake_iter)
    monkeypatch.setattr(storage, "abort_multipart_uploads", lambda prefix: 0)
    monkeypatch.setattr(storage, "list_keys", lambda prefix: [])
    monkeypatch.setattr(gdpr_export, "GDPR_EXPORT_ARCHIVE_MAX_BYTES", 16 * MiB)
    client = _SpoolingClient(tmp_path)
    monkeypatch.setattr(storage, "_client", client)

    tracemalloc.start()
    try:
        keys = run_gdpr_export(owner.id, owner.id, PREFIX)
        _, peak = tracemalloc.get_traced_memory()
    finally:
        tracemalloc.stop()

    assert keys == [KEY, gdpr_export.part_key(PREFIX, 2)]
    assert client.completed == keys
    assert max(client.part_sizes) <= 8 * MiB
    assert peak < 32 * MiB, f"peak {peak / MiB:.1f} MiB"

    for key, img in zip(keys, big):
        with zipfile.ZipFile(client.path(key)) as zf:
            assert zf.testzip() is None
            info = zf.getinfo(f"photos/{library.id}/originals/{img.original_filename}")
            assert info.file_size == BIG_CHUNK * BIG_CHUNKS
            assert ("user.json" in zf.namelist()) == (key == KEY)
