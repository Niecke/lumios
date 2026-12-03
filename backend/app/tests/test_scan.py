"""services/scan.py: the structural upload check of photos and videos (#523).

The scan functions are pure; the quarantine helpers, process_photo and
process_video run against the real database with the object storage mocked.
No real ffmpeg runs: the probe outputs below were captured from the bundled
imageio-ffmpeg binary (ffmpeg 9.0.2) on tiny sample files.
"""

import io
import struct
import zlib
from unittest.mock import MagicMock, call, patch

import pytest
from PIL import Image as PilImage
from sqlalchemy import select

from models import (
    AuditLog,
    AuditLogType,
    Image,
    ImageProcessingStatus,
    Library,
    Notification,
    NotificationType,
    ScanStatus,
    User,
    Video,
    VideoProcessingStatus,
    db,
)
from services import scan
from services.images import mark_photo_failed, process_photo
from services.scan import (
    REASON_DECOMPRESSION_BOMB,
    REASON_FORMAT_NOT_ALLOWED,
    REASON_NO_VIDEO_STREAM,
    REASON_TOO_MANY_PIXELS,
    REASON_TYPE_MISMATCH,
    REASON_UNDECODABLE,
    quarantine_image,
    quarantine_video,
    scan_image_bytes,
    scan_video_header,
    scan_video_probe,
)
from services.videos import process_video


def _encode(fmt: str, size=(64, 48), mode="RGB") -> bytes:
    buf = io.BytesIO()
    PilImage.new(mode, size, "teal").save(buf, format=fmt)
    return buf.getvalue()


def _png_chunk(kind: bytes, data: bytes) -> bytes:
    return struct.pack(">I", len(data)) + kind + data + struct.pack(">I", zlib.crc32(kind + data))


def _png_header_only(width: int, height: int) -> bytes:
    """A PNG whose valid IHDR claims width x height; never decoded by the check."""
    ihdr = struct.pack(">IIBBBBB", width, height, 8, 2, 0, 0, 0)
    return (
        b"\x89PNG\r\n\x1a\n"
        + _png_chunk(b"IHDR", ihdr)
        + _png_chunk(b"IDAT", zlib.compress(b"\x00"))
        + _png_chunk(b"IEND", b"")
    )


# --- photos -----------------------------------------------------------------


class TestScanImageBytes:
    @pytest.mark.parametrize(
        "fmt, content_type",
        [("JPEG", "image/jpeg"), ("PNG", "image/png"), ("WEBP", "image/webp")],
    )
    def test_clean_images_pass(self, fmt, content_type):
        result = scan_image_bytes(_encode(fmt), content_type)
        assert result.ok and result.reason is None

    @pytest.mark.parametrize(
        "fmt, declared",
        [("PNG", "image/jpeg"), ("JPEG", "image/png"), ("PNG", "image/webp")],
    )
    def test_other_format_than_declared_is_type_mismatch(self, fmt, declared):
        assert scan_image_bytes(_encode(fmt), declared).reason == REASON_TYPE_MISMATCH

    def test_riff_that_is_not_webp_is_type_mismatch(self):
        data = b"RIFF\x10\x00\x00\x00AVI LIST" + b"\x00" * 32
        assert scan_image_bytes(data, "image/webp").reason == REASON_TYPE_MISMATCH

    def test_unknown_content_type_is_type_mismatch(self):
        assert scan_image_bytes(_encode("PNG"), "image/gif").reason == REASON_TYPE_MISMATCH

    def test_header_over_the_pixel_limit_is_rejected_without_decoding(self):
        data = _png_header_only(10_000, 10_000)  # 100 MP: between 1x and 2x the limit
        with patch.object(PilImage.Image, "load") as load:
            result = scan_image_bytes(data, "image/png")
        assert result.reason == REASON_TOO_MANY_PIXELS
        load.assert_not_called()

    def test_header_over_twice_the_limit_is_too_many_pixels(self):
        data = _png_header_only(20_000, 20_000)
        assert scan_image_bytes(data, "image/png").reason == REASON_TOO_MANY_PIXELS

    def test_pillow_guard_firing_during_the_decode_is_a_decompression_bomb(self):
        data = _encode("PNG")
        with patch(
            "PIL.ImageFile.ImageFile.load",
            side_effect=PilImage.DecompressionBombError("bomb"),
        ):
            assert scan_image_bytes(data, "image/png").reason == REASON_DECOMPRESSION_BOMB

    def test_pillow_warning_during_the_decode_is_an_error(self):
        import warnings

        def warn(*args, **kwargs):
            warnings.warn("bomb", PilImage.DecompressionBombWarning)

        with patch("PIL.ImageFile.ImageFile.load", side_effect=warn):
            result = scan_image_bytes(_encode("JPEG"), "image/jpeg")
        assert result.reason == REASON_DECOMPRESSION_BOMB

    def test_truncated_jpeg_is_undecodable(self):
        data = _encode("JPEG", size=(256, 256))
        assert scan_image_bytes(data[: len(data) // 2], "image/jpeg").reason == REASON_UNDECODABLE

    def test_garbage_after_the_magic_is_undecodable(self):
        data = b"\xff\xd8\xff" + b"\x00" * 64
        assert scan_image_bytes(data, "image/jpeg").reason == REASON_UNDECODABLE

    def test_memory_error_is_not_a_verdict(self):
        with patch("PIL.ImageFile.ImageFile.load", side_effect=MemoryError()):
            with pytest.raises(MemoryError):
                scan_image_bytes(_encode("PNG"), "image/png")


# --- videos -----------------------------------------------------------------

# First bytes of files written by ffmpeg 9.0.2
MP4_HEAD = bytes.fromhex("00000020667479706973 6f6d00000200".replace(" ", ""))
MOV_HEAD = bytes.fromhex("0000001466747970717420200000 0200".replace(" ", ""))
M4V_HEAD = bytes.fromhex("00000020667479704d3456200000 0200".replace(" ", ""))
WEBM_HEAD = bytes.fromhex("1a45dfa39f4286810142f7810142f281")

# ffmpeg -protocol_whitelist file -format_whitelist ... -i <file> -hide_banner
PROBE_MP4 = """\
Input #0, mov,mp4,m4a,3gp,3g2,mj2, from 's.mp4':
  Metadata:
    major_brand     : isom
  Duration: 00:00:01.00, start: 0.000000, bitrate: 21 kb/s
  Stream #0:0[0x1](und): Video: h264 (High) (avc1 / 0x31637661), yuv420p(progressive), 64x48 [SAR 1:1 DAR 4:3], 13 kb/s, 5 fps, 5 tbr, 10240 tbn (default)
At least one output file must be specified
"""
PROBE_WEBM = """\
Input #0, matroska,webm, from 's.webm':
  Duration: 00:00:01.00, start: 0.000000, bitrate: 15 kb/s
  Stream #0:0: Video: vp9 (Profile 0), yuv420p(tv, progressive), 64x48, SAR 1:1 DAR 4:3, 5 fps, 5 tbr, 1k tbn
At least one output file must be specified
"""
PROBE_AUDIO_ONLY = """\
Input #0, mov,mp4,m4a,3gp,3g2,mj2, from 'a.m4a':
  Metadata:
    title           : Video: not really
  Duration: 00:00:01.00, start: 0.000000, bitrate: 79 kb/s
  Stream #0:0[0x1](und): Audio: aac (LC) (mp4a / 0x6134706D), 44100 Hz, mono, fltp, 70 kb/s (default)
At least one output file must be specified
"""
# An .m4a with cover art: ffmpeg prints the artwork as a video stream
PROBE_AUDIO_WITH_COVER = """\
Input #0, mov,mp4,m4a,3gp,3g2,mj2, from 'a.m4a':
  Duration: 00:00:01.00, start: 0.000000, bitrate: 95 kb/s
  Stream #0:0[0x1](und): Audio: aac (LC) (mp4a / 0x6134706D), 44100 Hz, mono, fltp, 70 kb/s (default)
  Stream #0:1: Video: mjpeg (Baseline), yuvj420p(pc, bt470bg/unknown/unknown), 64x64 [SAR 1:1 DAR 1:1], 90k tbr, 90k tbn (attached pic)
At least one output file must be specified
"""
# A PNG renamed to .mp4, refused by -format_whitelist
PROBE_REFUSED = """\
[in#0 @ 0x5932503bbc40] Error opening input: Invalid argument
Error opening input file p.mp4.
Error opening input files: Invalid argument
"""


class TestScanVideoHeader:
    @pytest.mark.parametrize(
        "head, content_type",
        [
            (MP4_HEAD, "video/mp4"),
            (MOV_HEAD, "video/quicktime"),
            (M4V_HEAD, "video/x-m4v"),
            (WEBM_HEAD, "video/webm"),
            (b"\x00\x00\x00\x08wide\x00\x00\x00\x00mdat", "video/quicktime"),
            (b"\x00\x00\x10\x00moov\x00\x00\x00\x6cmvhd", "video/quicktime"),
        ],
    )
    def test_matching_headers_pass(self, head, content_type):
        assert scan_video_header(head, content_type).ok

    @pytest.mark.parametrize(
        "head, content_type",
        [
            (b"\x89PNG\r\n\x1a\n\x00\x00\x00\rIHDR", "video/mp4"),
            (WEBM_HEAD, "video/mp4"),
            (MP4_HEAD, "video/webm"),
            (b"#EXTM3U\n#EXTINF:1,\n", "video/quicktime"),
            (b"\x00\x00", "video/mp4"),
            (MP4_HEAD, "video/avi"),
        ],
    )
    def test_other_content_is_type_mismatch(self, head, content_type):
        assert scan_video_header(head, content_type).reason == REASON_TYPE_MISMATCH


class TestScanVideoProbe:
    @pytest.mark.parametrize("stderr", [PROBE_MP4, PROBE_WEBM])
    def test_allowed_containers_with_video_pass(self, stderr):
        assert scan_video_probe(stderr).ok

    @pytest.mark.parametrize("demuxer", ["image2", "hls", "concat", "png_pipe", "matroska"])
    def test_other_demuxers_are_not_allowed(self, demuxer):
        stderr = PROBE_MP4.replace("mov,mp4,m4a,3gp,3g2,mj2", demuxer)
        assert scan_video_probe(stderr).reason == REASON_FORMAT_NOT_ALLOWED

    @pytest.mark.parametrize("stderr", [PROBE_REFUSED, "", None])
    def test_a_file_ffmpeg_refuses_to_open_is_not_allowed(self, stderr):
        assert scan_video_probe(stderr).reason == REASON_FORMAT_NOT_ALLOWED

    def test_audio_only_is_rejected_even_with_video_in_the_metadata(self):
        assert scan_video_probe(PROBE_AUDIO_ONLY).reason == REASON_NO_VIDEO_STREAM

    def test_cover_art_of_an_audio_file_is_not_a_video_stream(self):
        assert scan_video_probe(PROBE_AUDIO_WITH_COVER).reason == REASON_NO_VIDEO_STREAM

    def test_a_video_with_cover_art_passes(self):
        stderr = PROBE_MP4.replace(
            "At least one",
            "  Stream #0:1: Video: png, rgba, 64x64, 90k tbn (attached pic)\nAt least one",
        )
        assert scan_video_probe(stderr).ok


# --- quarantine and the workers ---------------------------------------------


@pytest.fixture
def owner():
    user = User(email="scan@test.com", active=True)
    db.session.add(user)
    db.session.commit()
    return user


@pytest.fixture
def library(owner):
    lib = Library(user_id=owner.id, name="Lib")
    db.session.add(lib)
    db.session.commit()
    return lib


@pytest.fixture
def scan_storage():
    """Storage seen by services.scan, with the cover queue and cache patched."""
    with patch("services.scan.storage") as st, patch(
        "services.scan.enqueue_library_cover"
    ) as cover, patch("services.scan.invalidate_public_library_cache") as public_cache:
        st.cover = cover
        st.public_cache = public_cache
        yield st


def _image(library, status=ImageProcessingStatus.processing, scan_status=ScanStatus.pending, ct="image/jpeg"):
    ext = {"image/jpeg": "jpg", "image/png": "png", "image/webp": "webp"}[ct]
    img = Image(
        library_id=library.id,
        s3_key=f"photo.{ext}",
        original_filename=f"photo.{ext}",
        content_type=ct,
        size=10,
        processing_status=status,
        scan_status=scan_status,
    )
    db.session.add(img)
    db.session.commit()
    return img


def _reload_image(image_id):
    db.session.expire_all()
    return db.session.get(Image, image_id)


def _audit(kind):
    return db.session.execute(
        select(AuditLog).where(
            AuditLog.audit_type == AuditLogType.upload_rejected,
            AuditLog.related_object_type == kind,
        )
    ).scalars().all()


def _notifications():
    return db.session.execute(select(Notification)).scalars().all()


class TestQuarantineImage:
    def test_copies_before_it_deletes_and_records_everything(self, scan_storage, library, owner):
        img = _image(library)
        prefix = f"photos/{owner.id}/{library.id}"

        quarantine_image(img, library, REASON_UNDECODABLE)

        assert scan_storage.mock_calls[:4] == [
            call.copy_object(f"{prefix}/originals/photo.jpg", f"{prefix}/quarantine/photo.jpg"),
            call.delete_object(f"{prefix}/originals/photo.jpg"),
            call.delete_object(f"{prefix}/previews/photo.jpg"),
            call.delete_object(f"{prefix}/thumbs/photo.jpg"),
        ]
        done = _reload_image(img.id)
        assert done.scan_status == ScanStatus.rejected
        assert done.scan_reason == REASON_UNDECODABLE
        assert done.processing_status == ImageProcessingStatus.failed
        (log,) = _audit("image")
        assert (log.related_object_type, log.related_object_id) == ("image", img.uuid)
        assert log.creator_id is None
        (note,) = _notifications()
        assert note.type == NotificationType.upload_rejected
        assert (note.user_id, note.related_object) == (owner.id, library.uuid)
        scan_storage.cover.assert_called_once_with(library.id)
        scan_storage.public_cache.assert_called_once_with(library.uuid)

    def test_failed_copy_changes_nothing_and_raises(self, scan_storage, library):
        img = _image(library)
        scan_storage.copy_object.side_effect = RuntimeError("s3 down")

        with pytest.raises(RuntimeError):
            quarantine_image(img, library, REASON_UNDECODABLE)

        db.session.rollback()
        assert _reload_image(img.id).scan_status == ScanStatus.pending
        scan_storage.delete_object.assert_not_called()
        assert _notifications() == []

    def test_failed_delete_keeps_the_verdict(self, scan_storage, library):
        img = _image(library)
        scan_storage.delete_object.side_effect = RuntimeError("s3 down")

        quarantine_image(img, library, REASON_UNDECODABLE)

        assert _reload_image(img.id).scan_status == ScanStatus.rejected
        assert scan_storage.delete_object.call_count == 3


class TestQuarantineVideo:
    def test_copies_deletes_and_records(self, scan_storage, library, owner, tmp_path):
        video = Video(
            library_id=library.id,
            s3_key="clip.mp4",
            original_filename="clip.mp4",
            content_type="video/mp4",
            size=10,
            processing_status=VideoProcessingStatus.processing,
            scan_status=ScanStatus.pending,
        )
        db.session.add(video)
        db.session.commit()
        prefix = f"photos/{owner.id}/{library.id}"

        checked = tmp_path / "clip.mp4"
        checked.write_bytes(b"checked bytes")
        stored = {}
        scan_storage.upload_fileobj.side_effect = lambda fh, key, ct: stored.update({key: fh.read()})

        quarantine_video(video, REASON_FORMAT_NOT_ALLOWED, str(checked))

        # The checked local file goes to quarantine/, not the staging object
        assert stored == {f"{prefix}/quarantine/clip.mp4": b"checked bytes"}
        scan_storage.copy_object.assert_not_called()
        assert scan_storage.delete_object.mock_calls == [
            call(f"{prefix}/uploads/clip.mp4"),
            call(f"{prefix}/originals/clip.mp4"),
            call(f"{prefix}/thumbs/clip.jpg"),
        ]
        db.session.expire_all()
        done = db.session.get(Video, video.id)
        assert done.scan_status == ScanStatus.rejected
        assert done.scan_reason == REASON_FORMAT_NOT_ALLOWED
        assert done.processing_status == VideoProcessingStatus.failed
        (log,) = _audit("video")
        assert (log.related_object_type, log.related_object_id) == ("video", video.uuid)
        (note,) = _notifications()
        assert note.type == NotificationType.upload_rejected
        scan_storage.cover.assert_not_called()


@pytest.fixture
def photo_storage():
    """Storage seen by services.images; get_object_bytes is set per test."""
    with patch("services.images.storage") as st, patch("services.images.enqueue_library_cover"):
        yield st


class TestProcessPhotoCheck:
    def test_clean_photo_becomes_clean_and_ready(self, photo_storage, scan_storage, library):
        img = _image(library)
        photo_storage.get_object_bytes.return_value = _encode("JPEG", size=(800, 600))

        process_photo(img.id)

        done = _reload_image(img.id)
        assert done.scan_status == ScanStatus.clean
        assert done.scan_reason is None
        assert done.processing_status == ImageProcessingStatus.ready
        assert photo_storage.upload_fileobj.call_count == 2  # thumb + preview
        scan_storage.copy_object.assert_not_called()

    @pytest.mark.parametrize(
        "data, reason",
        [
            (_encode("PNG"), REASON_TYPE_MISMATCH),
            (_encode("JPEG", size=(256, 256))[:300], REASON_UNDECODABLE),
        ],
    )
    def test_rejected_photo_is_quarantined_without_derivatives(
        self, photo_storage, scan_storage, library, data, reason
    ):
        img = _image(library)
        photo_storage.get_object_bytes.return_value = data

        process_photo(img.id)  # the verdict is final: no exception, no retry

        done = _reload_image(img.id)
        assert done.scan_status == ScanStatus.rejected
        assert done.scan_reason == reason
        assert done.processing_status == ImageProcessingStatus.failed
        photo_storage.upload_fileobj.assert_not_called()
        scan_storage.copy_object.assert_called_once()

    def test_oversized_png_is_rejected(self, photo_storage, scan_storage, library):
        img = _image(library, ct="image/png")
        photo_storage.get_object_bytes.return_value = _png_header_only(10_000, 10_000)

        process_photo(img.id)

        assert _reload_image(img.id).scan_reason == REASON_TOO_MANY_PIXELS

    def test_rejected_photo_is_left_alone_on_a_rerun(self, photo_storage, scan_storage, library):
        img = _image(library, status=ImageProcessingStatus.failed, scan_status=ScanStatus.rejected)

        process_photo(img.id)
        process_photo(img.id, run_id="run-1")

        photo_storage.get_object_bytes.assert_not_called()

    def test_storage_error_propagates_and_stays_pending(self, photo_storage, scan_storage, library):
        img = _image(library)
        photo_storage.get_object_bytes.side_effect = RuntimeError("s3 down")

        with pytest.raises(RuntimeError):
            process_photo(img.id)
        db.session.rollback()
        # What the worker does after the last run: failed, but never rejected
        mark_photo_failed(img.id)

        done = _reload_image(img.id)
        assert done.processing_status == ImageProcessingStatus.failed
        assert done.scan_status == ScanStatus.pending
        scan_storage.copy_object.assert_not_called()

    def test_quarantine_error_propagates_and_stays_pending(self, photo_storage, scan_storage, library):
        img = _image(library)
        photo_storage.get_object_bytes.return_value = _encode("PNG")
        scan_storage.copy_object.side_effect = RuntimeError("s3 down")

        with pytest.raises(RuntimeError):
            process_photo(img.id)
        db.session.rollback()

        assert _reload_image(img.id).scan_status == ScanStatus.pending

    def test_watermark_run_on_a_clean_photo_does_not_check_again(
        self, photo_storage, scan_storage, library
    ):
        img = _image(library, status=ImageProcessingStatus.ready, scan_status=ScanStatus.clean)
        photo_storage.get_object_bytes.return_value = _encode("JPEG")

        with patch("services.scan.scan_image_bytes") as check:
            process_photo(img.id, run_id="run-1")

        check.assert_not_called()
        assert _reload_image(img.id).scan_status == ScanStatus.clean

    def test_watermark_run_on_a_pending_photo_checks_it(self, photo_storage, scan_storage, library):
        img = _image(library)
        photo_storage.get_object_bytes.return_value = _encode("PNG")  # declared JPEG

        process_photo(img.id, run_id="run-1")

        assert _reload_image(img.id).scan_status == ScanStatus.rejected

    def test_watermark_run_leaves_rejected_photos_out(self, library):
        from services.images import apply_library_watermark, start_library_watermark_run

        _image(library, status=ImageProcessingStatus.failed, scan_status=ScanStatus.rejected)
        ok = _image(library, status=ImageProcessingStatus.ready, scan_status=ScanStatus.clean)
        state = start_library_watermark_run(library)
        assert state["total"] == 1
        run_id = library.watermark_run_id

        with patch("services.images.enqueue_process_photo", return_value=True) as enqueue:
            assert apply_library_watermark(library.id, run_id) == 1
        enqueue.assert_called_once_with(ok.id, run_id=run_id, library_id=library.id)


VIDEO_UUID = "44444444-4444-4444-4444-444444444444"


def _video(library, content_type="video/mp4", scan_status=ScanStatus.pending):
    video = Video(
        uuid=VIDEO_UUID,
        library_id=library.id,
        s3_key=f"{VIDEO_UUID}.mp4",
        original_filename="clip.mp4",
        content_type=content_type,
        size=1000,
        processing_status=VideoProcessingStatus.processing,
        scan_status=scan_status,
    )
    db.session.add(video)
    db.session.commit()
    return video


def _reload_video():
    db.session.expire_all()
    return db.session.execute(select(Video).where(Video.uuid == VIDEO_UUID)).scalar_one()


def _jpeg_frame() -> bytes:
    return _encode("JPEG", size=(64, 48))


@pytest.fixture
def video_storage():
    with patch("services.videos.storage") as st:
        st.iter_object_chunks.side_effect = lambda key: iter([MP4_HEAD, b"rest of the file"])
        yield st


def _fake_ffmpeg(stderr):
    """subprocess.run stand-in: probe without -ss, frame extraction with it."""
    calls = []

    def run(cmd, **kwargs):
        calls.append(cmd)
        if "-ss" in cmd:
            return MagicMock(stdout=_jpeg_frame(), stderr="", returncode=0)
        # ffmpeg -i without an output exits with 1
        return MagicMock(stdout=b"", stderr=stderr, returncode=1)

    run.calls = calls
    return run


@pytest.fixture
def ffmpeg_exe():
    with patch("imageio_ffmpeg.get_ffmpeg_exe", return_value="/usr/bin/ffmpeg"):
        yield


@pytest.mark.usefixtures("ffmpeg_exe")
class TestProcessVideoCheck:
    def test_clean_video_becomes_clean_and_ready(self, video_storage, scan_storage, library):
        _video(library)
        run = _fake_ffmpeg(PROBE_MP4)
        with patch("services.videos.subprocess.run", side_effect=run):
            process_video(VIDEO_UUID)

        done = _reload_video()
        assert done.scan_status == ScanStatus.clean
        assert done.processing_status == VideoProcessingStatus.ready
        assert done.video_codec == "h264"
        prefix = f"photos/{library.user_id}/{library.id}"
        video_storage.iter_object_chunks.assert_called_once_with(
            f"{prefix}/uploads/{VIDEO_UUID}.mp4"
        )
        keys = [c.args[1] for c in video_storage.upload_fileobj.call_args_list]
        assert keys == [f"{prefix}/originals/{VIDEO_UUID}.mp4", f"{prefix}/thumbs/{VIDEO_UUID}.jpg"]
        video_storage.delete_object.assert_called_once_with(f"{prefix}/uploads/{VIDEO_UUID}.mp4")
        scan_storage.copy_object.assert_not_called()

    def test_served_key_holds_the_checked_bytes_after_a_second_put(
        self, video_storage, scan_storage, library
    ):
        """A PUT to the still valid presigned URL after the check never reaches originals/."""
        _video(library)
        objects = {}
        prefix = f"photos/{library.user_id}/{library.id}"
        staging = f"{prefix}/uploads/{VIDEO_UUID}.mp4"
        served = f"{prefix}/originals/{VIDEO_UUID}.mp4"
        objects[staging] = MP4_HEAD + b"checked"
        video_storage.iter_object_chunks.side_effect = lambda key: iter([objects[key]])
        video_storage.upload_fileobj.side_effect = lambda fh, key, ct: objects.update({key: fh.read()})
        video_storage.delete_object.side_effect = lambda key: objects.pop(key, None)

        with patch("services.videos.subprocess.run", side_effect=_fake_ffmpeg(PROBE_MP4)):
            process_video(VIDEO_UUID)
        assert _reload_video().scan_status == ScanStatus.clean

        # The presigned URL signs the staging key only: a second PUT lands there
        objects[staging] = b"unchecked payload"
        assert objects[served] == MP4_HEAD + b"checked"

    def test_ffmpeg_killed_by_a_signal_is_retried_not_rejected(
        self, video_storage, scan_storage, library
    ):
        _video(library)
        killed = MagicMock(stdout=b"", stderr="", returncode=-9)
        with patch("services.videos.subprocess.run", return_value=killed):
            with pytest.raises(RuntimeError, match="signal 9"):
                process_video(VIDEO_UUID)
        db.session.rollback()

        done = _reload_video()
        assert done.scan_status == ScanStatus.pending
        scan_storage.upload_fileobj.assert_not_called()

    def test_every_ffmpeg_call_reads_local_allowed_files_only(self, video_storage, scan_storage, library):
        _video(library)
        run = _fake_ffmpeg(PROBE_MP4)
        with patch("services.videos.subprocess.run", side_effect=run):
            process_video(VIDEO_UUID)

        assert len(run.calls) == 2  # probe + one frame
        for cmd in run.calls:
            i = cmd.index("-i")
            options = cmd[:i]
            assert options[options.index("-protocol_whitelist") + 1] == "file"
            assert (
                options[options.index("-format_whitelist") + 1]
                == "mov,mp4,m4a,3gp,3g2,mj2,matroska,webm"
            )

    def test_header_mismatch_is_rejected_before_ffmpeg_runs(self, video_storage, scan_storage, library):
        _video(library, content_type="video/webm")
        with patch("services.videos.subprocess.run") as run:
            process_video(VIDEO_UUID)

        run.assert_not_called()
        done = _reload_video()
        assert (done.scan_status, done.scan_reason) == (ScanStatus.rejected, REASON_TYPE_MISMATCH)
        assert done.processing_status == VideoProcessingStatus.failed
        video_storage.upload_fileobj.assert_not_called()
        (quarantined,) = scan_storage.upload_fileobj.call_args_list
        assert "/quarantine/" in quarantined.args[1]

    @pytest.mark.parametrize(
        "stderr, reason",
        [
            (PROBE_REFUSED, REASON_FORMAT_NOT_ALLOWED),
            (PROBE_MP4.replace("mov,mp4,m4a,3gp,3g2,mj2", "hls"), REASON_FORMAT_NOT_ALLOWED),
            (PROBE_AUDIO_ONLY, REASON_NO_VIDEO_STREAM),
            (PROBE_AUDIO_WITH_COVER, REASON_NO_VIDEO_STREAM),
        ],
    )
    def test_probe_verdict_rejects_without_a_thumbnail(
        self, video_storage, scan_storage, library, stderr, reason
    ):
        _video(library)
        run = _fake_ffmpeg(stderr)
        with patch("services.videos.subprocess.run", side_effect=run):
            process_video(VIDEO_UUID)

        assert len(run.calls) == 1  # no frame extraction
        done = _reload_video()
        assert (done.scan_status, done.scan_reason) == (ScanStatus.rejected, reason)
        video_storage.upload_fileobj.assert_not_called()

    def test_rejected_video_is_left_alone_on_a_rerun(self, video_storage, scan_storage, library):
        video = _video(library, scan_status=ScanStatus.rejected)
        video.processing_status = VideoProcessingStatus.failed
        db.session.commit()

        process_video(VIDEO_UUID)

        video_storage.iter_object_chunks.assert_not_called()

    def test_timeout_propagates_and_stays_pending(self, video_storage, scan_storage, library):
        import subprocess

        _video(library)
        with patch(
            "services.videos.subprocess.run",
            side_effect=subprocess.TimeoutExpired("ffmpeg", 1),
        ):
            with pytest.raises(subprocess.TimeoutExpired):
                process_video(VIDEO_UUID)
        db.session.rollback()

        done = _reload_video()
        assert done.scan_status == ScanStatus.pending
        scan_storage.copy_object.assert_not_called()

    def test_legacy_clean_video_is_not_checked_again(self, video_storage, scan_storage, library):
        _video(library, content_type="video/webm", scan_status=ScanStatus.clean)
        run = _fake_ffmpeg(PROBE_MP4)
        with patch("services.videos.subprocess.run", side_effect=run):
            process_video(VIDEO_UUID)

        assert _reload_video().processing_status == VideoProcessingStatus.ready
        scan_storage.copy_object.assert_not_called()
        # A row from before the check was uploaded to originals/ directly
        prefix = f"photos/{library.user_id}/{library.id}"
        video_storage.iter_object_chunks.assert_called_once_with(
            f"{prefix}/originals/{VIDEO_UUID}.mp4"
        )
        video_storage.upload_fileobj.assert_called_once()  # the thumbnail only
        video_storage.delete_object.assert_not_called()


def test_scan_module_exposes_the_whitelist_of_the_allowed_demuxers():
    assert scan.VIDEO_FORMAT_WHITELIST.split(",") == [
        "mov", "mp4", "m4a", "3gp", "3g2", "mj2", "matroska", "webm"
    ]
