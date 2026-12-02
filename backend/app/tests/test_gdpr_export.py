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

KEY = "gdpr-exports/1/2026-01-01T00:00:00.zip"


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
    """Objects by key; upload_stream collects the archive into a BytesIO."""

    def __init__(self, objects=None):
        self.objects = dict(objects or {})
        self.read_keys: list[str] = []
        self.uploaded = None
        self.upload_args = None
        self.aborted_keys: list[str] = []
        self.closed_keys: list[str] = []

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

    def abort_multipart_uploads(self, key):
        self.aborted_keys.append(key)
        return 0

    def get_object_bytes(self, key):  # pragma: no cover - must never be used
        raise AssertionError("the export must stream, not read whole objects")

    def upload_stream(self, chunks, key, content_type):
        buf = io.BytesIO()
        for chunk in chunks:
            buf.write(chunk)
        self.uploaded = buf.getvalue()
        self.upload_args = (key, content_type)

    def archive(self) -> zipfile.ZipFile:
        return zipfile.ZipFile(io.BytesIO(self.uploaded))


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

        run_gdpr_export(owner.id, owner.id, KEY)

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

    def test_user_json_contains_email_and_language_without_secrets(self, st, owner):
        run_gdpr_export(owner.id, owner.id, KEY)

        user_json = json.loads(st.archive().read("user.json"))
        assert user_json["email"] == "owner@test.com"
        assert user_json["id"] == owner.id
        assert user_json["language"] == "en"
        assert "auth_string" not in user_json
        assert "max_libraries" not in user_json
        assert "max_images_per_library" not in user_json

    def test_videos_json_holds_the_video_fields(self, st, owner, library):
        video = _add_video(library, 1)

        run_gdpr_export(owner.id, owner.id, KEY)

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

        run_gdpr_export(owner.id, owner.id, KEY)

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

        run_gdpr_export(owner.id, owner.id, KEY)

        zf = st.archive()
        originals = [n for n in zf.namelist() if "/originals/" in n]
        assert len(originals) == len(set(originals)) == 3
        assert sorted(zf.read(n) for n in originals) == sorted(i.uuid.encode() for i in images)

    def test_missing_object_is_skipped_with_warning(self, st, owner, library, caplog):
        gone = _add_image(library, 1, filename="gone.jpg")
        fine = _add_image(library, 2, filename="fine.jpg")
        st.objects[fine.storage_path("originals", user_id=owner.id)] = b"fine-bytes"

        with caplog.at_level(logging.WARNING, logger="services.gdpr_export"):
            run_gdpr_export(owner.id, owner.id, KEY)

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
            run_gdpr_export(owner.id, admin_user.id, KEY)

        db.session.rollback()
        assert st.uploaded is None
        assert _gdpr_audit_rows() == []

    def test_existing_empty_object_gives_an_empty_entry(self, st, owner, library):
        img = _add_image(library, 1, filename="empty.jpg")
        st.objects[img.storage_path("originals", user_id=owner.id)] = b""

        run_gdpr_export(owner.id, owner.id, KEY)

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
            run_gdpr_export(owner.id, admin_user.id, KEY)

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

        run_gdpr_export(owner.id, owner.id, KEY)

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

        run_gdpr_export(owner.id, owner.id, KEY)

        assert seen == [False, False]
        assert st.archive().read(f"photos/{library.id}/originals/photo.jpg") == b"bytes"
        assert len(_gdpr_audit_rows()) == 1

    def test_soft_deleted_user_is_exported(self, st, owner):
        owner.deleted_at = datetime.now(timezone.utc)
        db.session.commit()

        run_gdpr_export(owner.id, owner.id, KEY)

        user_json = json.loads(st.archive().read("user.json"))
        assert user_json["deleted_at"] is not None


class TestUnfinishedUploads:
    def test_leftover_uploads_of_the_key_are_aborted_before_the_upload(self, st, owner):
        order = []
        real_upload = st.upload_stream
        st.abort_multipart_uploads = lambda key: order.append(("abort", key))

        def upload(chunks, key, content_type):
            order.append(("upload", key))
            real_upload(chunks, key, content_type)

        st.upload_stream = upload

        run_gdpr_export(owner.id, owner.id, KEY)

        assert order == [("abort", KEY), ("upload", KEY)]

    def test_cleanup_failure_does_not_stop_the_export(self, st, owner, caplog):
        def broken(key):
            raise OSError("listing failed")

        st.abort_multipart_uploads = broken

        with caplog.at_level(logging.WARNING, logger="services.gdpr_export"):
            run_gdpr_export(owner.id, owner.id, KEY)

        assert st.uploaded is not None
        assert any("could not clean up" in r.getMessage() for r in caplog.records)


class TestAuditLog:
    def test_written_once_after_upload(self, st, owner, admin_user):
        run_gdpr_export(owner.id, admin_user.id, KEY)

        (row,) = _gdpr_audit_rows()
        assert row.creator_id == admin_user.id
        assert row.related_object_type == "user"
        assert row.related_object_id == str(owner.id)

    def test_not_written_when_upload_fails(self, st, owner, admin_user, monkeypatch):
        def broken_upload(chunks, key, content_type):
            raise RuntimeError("upload failed")

        monkeypatch.setattr(st, "upload_stream", broken_upload)

        with pytest.raises(RuntimeError, match="upload failed"):
            run_gdpr_export(owner.id, admin_user.id, KEY)

        db.session.rollback()
        assert _gdpr_audit_rows() == []

    def test_unknown_user_raises_and_uploads_nothing(self, st, admin_user):
        with pytest.raises(gdpr_export.GdprExportUserMissing):
            run_gdpr_export(999999, admin_user.id, KEY)

        assert st.uploaded is None
        assert _gdpr_audit_rows() == []


class TestEnqueue:
    def test_queued_returns_key_in_expected_format(self, owner):
        task = MagicMock()
        with patch.object(worker, "gdpr_export_task", task), patch.object(
            worker, "open_for_defer"
        ):
            status, key = enqueue_gdpr_export(owner.id, 7)

        assert status == "queued"
        assert re.fullmatch(
            rf"gdpr-exports/{owner.id}/\d{{4}}-\d{{2}}-\d{{2}}T\d{{2}}:\d{{2}}:\d{{2}}\.zip", key
        )
        task.configure.assert_called_once_with(
            lock=f"gdpr-export-{owner.id}", queueing_lock=f"gdpr-export-{owner.id}"
        )
        task.configure.return_value.defer.assert_called_once_with(
            user_id=owner.id, admin_id=7, s3_key=key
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
BIG_CHUNKS = 1024  # 64 MiB in total


class _SpoolingClient:
    """S3 client stand-in that writes each part to a file instead of keeping it."""

    def __init__(self, path):
        self.path = path
        self.part_sizes: list[int] = []
        self.completed = False

    def create_multipart_upload(self, **kwargs):
        return {"UploadId": "up"}

    def upload_part(self, *, Body, PartNumber, **kwargs):
        with open(self.path, "ab") as fh:
            size = 0
            while block := Body.read(BIG_CHUNK):
                fh.write(block)
                size += len(block)
        self.part_sizes.append(size)
        return {"ETag": f"e{PartNumber}"}

    def complete_multipart_upload(self, **kwargs):
        self.completed = True

    def abort_multipart_upload(self, **kwargs):  # pragma: no cover - not expected
        raise AssertionError("upload was aborted")

    def put_object(self, **kwargs):  # pragma: no cover - not expected
        raise AssertionError("a 64 MiB export must be a multipart upload")


def test_large_object_is_streamed_with_bounded_memory(owner, library, tmp_path, monkeypatch):
    img = _add_image(library, 1, filename="big.jpg")
    big_key = img.storage_path("originals", user_id=owner.id)
    chunk = b"\xab" * BIG_CHUNK

    def fake_iter(key, chunk_size=65536):
        if key != big_key:
            raise _missing()
        for _ in range(BIG_CHUNKS):
            yield chunk

    monkeypatch.setattr(storage, "iter_object_chunks", fake_iter)
    client = _SpoolingClient(tmp_path / "export.zip")
    monkeypatch.setattr(storage, "_client", client)

    tracemalloc.start()
    try:
        run_gdpr_export(owner.id, owner.id, KEY)
        _, peak = tracemalloc.get_traced_memory()
    finally:
        tracemalloc.stop()

    assert client.completed
    assert max(client.part_sizes) <= 8 * MiB
    assert all(s == 8 * MiB for s in client.part_sizes[:-1])
    assert peak < 32 * MiB, f"peak {peak / MiB:.1f} MiB"

    with zipfile.ZipFile(tmp_path / "export.zip") as zf:
        info = zf.getinfo(f"photos/{library.id}/originals/big.jpg")
        assert info.file_size == BIG_CHUNK * BIG_CHUNKS
        assert zf.testzip() is None
