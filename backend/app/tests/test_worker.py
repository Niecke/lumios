"""Tests for the background worker: enqueue, run, retry, dead letter, isolation, health."""

import asyncio
import io
import threading
from datetime import datetime, timedelta, timezone
from unittest.mock import MagicMock, patch

import pytest
from PIL import Image as PilImage
from sqlalchemy import select, text

import worker
from models import db, Image, Library, User, Video, VideoProcessingStatus
from services.schema import SchemaStatus
from services.videos import finalize_video_upload, process_video
from services.worker_probe import ProbeState


VIDEO_UUID = "11111111-1111-1111-1111-111111111111"


@pytest.fixture(autouse=True)
def worker_uses_test_app(app, monkeypatch):
    """Jobs run in the test app instead of building a second one."""
    monkeypatch.setattr(worker, "_flask_app", app)


@pytest.fixture
def video():
    user = User(email="photo@test.com", active=True)
    db.session.add(user)
    db.session.commit()
    lib = Library(user_id=user.id, name="Lib")
    db.session.add(lib)
    db.session.commit()
    vid = Video(
        uuid=VIDEO_UUID,
        library_id=lib.id,
        s3_key=f"{VIDEO_UUID}.mp4",
        original_filename="clip.mp4",
        content_type="video/mp4",
        size=1000,
        processing_status=VideoProcessingStatus.uploading,
    )
    db.session.add(vid)
    db.session.commit()
    return vid


@pytest.fixture
def storage():
    with patch("services.videos.storage") as st:
        st.get_object_size.return_value = 1000
        st.iter_object_chunks.return_value = iter([b"fake video bytes"])
        yield st


@pytest.fixture
def probe():
    info = {
        "frame": PilImage.new("RGB", (1280, 720), "blue"),
        "width": 1280,
        "height": 720,
        "duration_ms": 4000,
        "video_codec": "h264",
        "audio_codec": "aac",
        "bitrate": 1_000_000,
        "hevc_warning": False,
    }
    with patch("services.videos._extract_video_info", return_value=info) as p:
        yield p


def _jobs():
    rows = db.session.execute(
        text(
            "SELECT id, queue_name, task_name, status::text AS status, attempts, "
            "lock, queueing_lock, args, scheduled_at FROM procrastinate_jobs ORDER BY id"
        )
    ).mappings()
    return [dict(r) for r in rows]


def _run_worker(*queues):
    worker.worker_app.run_worker(queues=list(queues), wait=False, install_signal_handlers=False)
    db.session.remove()


def _make_due():
    db.session.execute(text("UPDATE procrastinate_jobs SET scheduled_at = now() WHERE status = 'todo'"))
    db.session.commit()


def _reload(video):
    """Fresh row: the worker run closes the test's session."""
    return db.session.execute(select(Video).where(Video.uuid == VIDEO_UUID)).scalar_one()


def _status(video):
    return _reload(video).processing_status


class TestEnqueue:
    def test_finalize_defers_job_on_video_queue(self, video, storage):
        finalize_video_upload(video)

        (job,) = _jobs()
        assert job["queue_name"] == "video"
        assert job["task_name"] == "process_video"
        assert job["status"] == "todo"
        assert job["args"] == {"video_uuid": video.uuid}
        assert job["lock"] == f"video-{video.uuid}"
        assert job["queueing_lock"] == f"video-{video.uuid}"
        assert _status(video) == VideoProcessingStatus.processing

    def test_finalize_twice_queues_one_job(self, video, storage):
        finalize_video_upload(video)
        finalize_video_upload(video)

        assert len(_jobs()) == 1

    def test_finalize_defer_failure_allows_retry(self, video, storage):
        from unittest.mock import patch

        import worker

        with patch.object(
            worker.process_video_task, "configure", side_effect=RuntimeError("db down")
        ):
            with pytest.raises(RuntimeError):
                finalize_video_upload(video)

        assert _status(video) == VideoProcessingStatus.uploading
        assert _jobs() == []

        finalize_video_upload(video)

        assert _status(video) == VideoProcessingStatus.processing
        assert len(_jobs()) == 1

    def test_finalize_missing_object_enqueues_nothing(self, video, storage):
        storage.get_object_size.return_value = None
        with pytest.raises(ValueError):
            finalize_video_upload(video)

        assert _jobs() == []


class TestExecution:
    def test_job_processes_video_to_ready(self, video, storage, probe):
        finalize_video_upload(video)

        _run_worker("video")

        assert _jobs()[0]["status"] == "succeeded"
        video = _reload(video)
        assert video.processing_status == VideoProcessingStatus.ready
        assert (video.width, video.height, video.duration_ms) == (1280, 720, 4000)
        assert video.video_codec == "h264"
        thumb_args = storage.upload_fileobj.call_args.args
        assert thumb_args[1] == video.storage_path("thumbs")
        assert thumb_args[2] == "image/jpeg"
        thumb = PilImage.open(io.BytesIO(thumb_args[0].getvalue()))
        assert max(thumb.size) == 600

    def test_rerun_of_ready_video_does_nothing(self, video, storage, probe):
        finalize_video_upload(video)
        _run_worker("video")
        storage.reset_mock()
        probe.reset_mock()

        process_video(video.uuid)

        storage.iter_object_chunks.assert_not_called()
        storage.upload_fileobj.assert_not_called()
        probe.assert_not_called()
        assert _status(video) == VideoProcessingStatus.ready

    def test_deleted_video_is_skipped(self, video, storage, probe):
        finalize_video_upload(video)
        reloaded = _reload(video)
        reloaded.deleted_at = datetime.now(timezone.utc)
        db.session.commit()
        storage.reset_mock()

        _run_worker("video")

        assert _jobs()[0]["status"] == "succeeded"
        assert _status(video) == VideoProcessingStatus.processing
        storage.iter_object_chunks.assert_not_called()
        storage.upload_fileobj.assert_not_called()
        probe.assert_not_called()

    def test_job_survives_without_worker(self, video, storage, probe):
        """Nothing runs the job until a worker starts; it stays in the database."""
        finalize_video_upload(video)

        assert _jobs()[0]["status"] == "todo"
        assert _status(video) == VideoProcessingStatus.processing


class TestRetry:
    def test_transient_failure_is_retried_with_backoff(self, video, storage, probe):
        storage.iter_object_chunks.side_effect = OSError("storage hiccup")
        finalize_video_upload(video)

        _run_worker("video")

        (job,) = _jobs()
        assert job["status"] == "todo"
        assert job["attempts"] == 1
        assert (job["scheduled_at"] - datetime.now(timezone.utc)).total_seconds() > 3
        assert _status(video) == VideoProcessingStatus.processing

    def test_retry_succeeds_after_transient_failure(self, video, storage, probe):
        storage.iter_object_chunks.side_effect = [OSError("storage hiccup"), iter([b"x"])]
        finalize_video_upload(video)

        _run_worker("video")
        _make_due()
        _run_worker("video")

        # Procrastinate counts every finished run, the retry and the success
        assert _jobs()[0]["status"] == "succeeded"
        assert _jobs()[0]["attempts"] == 2
        assert _status(video) == VideoProcessingStatus.ready

    def test_exhausted_retries_end_in_failed_state(self, video, storage, probe):
        storage.iter_object_chunks.side_effect = OSError("storage down")
        finalize_video_upload(video)

        for run in range(worker.VIDEO_MAX_RUNS):
            assert _status(video) == VideoProcessingStatus.processing
            _run_worker("video")
            _make_due()

        (job,) = _jobs()
        assert job["status"] == "failed"
        assert job["attempts"] == worker.VIDEO_MAX_RUNS
        assert storage.iter_object_chunks.call_count == worker.VIDEO_MAX_RUNS
        assert _status(video) == VideoProcessingStatus.failed

    def test_failed_job_is_not_run_again(self, video, storage, probe):
        storage.iter_object_chunks.side_effect = OSError("storage down")
        finalize_video_upload(video)
        for _ in range(worker.VIDEO_MAX_RUNS):
            _run_worker("video")
            _make_due()
        calls = storage.iter_object_chunks.call_count

        _run_worker("video")

        assert storage.iter_object_chunks.call_count == calls


class TestPipelineIsolation:
    def test_default_worker_ignores_video_jobs(self, video, storage, probe):
        finalize_video_upload(video)

        _run_worker("default")
        assert _jobs()[0]["status"] == "todo"
        assert _status(video) == VideoProcessingStatus.processing

        _run_worker("video")
        assert _jobs()[0]["status"] == "succeeded"

    def test_known_queues(self):
        assert worker.QUEUES == ("default", "video", "photo", "export")


class TestWaitForSchema:
    def test_returns_at_once_when_the_schema_is_there(self):
        state = ProbeState()

        with patch.object(worker.time, "sleep") as sleep:
            worker.wait_for_schema(state)

        sleep.assert_not_called()
        assert state.is_ready()

    def test_waits_and_logs_the_missing_revision_until_ready(self, caplog, monkeypatch):
        # Alembic's fileConfig (schema fixture) disables loggers that existed before it.
        monkeypatch.setattr(worker.logger, "disabled", False)
        state = ProbeState()
        behind = SchemaStatus(False, (), ("headrev",), ("headrev",))
        ready = SchemaStatus(True, ("headrev",), ("headrev",), ())
        statuses = iter([behind, behind, ready])

        with (
            patch.object(worker, "schema_status", side_effect=lambda conn: next(statuses)),
            patch.object(worker.time, "sleep") as sleep,
            caplog.at_level("INFO"),
        ):
            worker.wait_for_schema(state)

        assert sleep.call_count == 2
        assert state.is_ready()
        # first time logged, the second poll is inside the 60 s window
        waiting = [r for r in caplog.records if "Waiting for the database schema" in r.message]
        assert len(waiting) == 1
        assert "headrev" in waiting[0].message

    def test_not_ready_while_the_schema_is_behind(self):
        state = ProbeState()
        behind = SchemaStatus(False, (), ("headrev",), ("headrev",))

        with patch.object(worker, "schema_status", return_value=behind):
            assert worker.check_schema_once(state) is behind

        assert not state.is_ready()

    def test_database_error_is_retried_not_raised(self):
        state = ProbeState()
        ready = SchemaStatus(True, ("headrev",), ("headrev",), ())
        results = iter([RuntimeError("down"), ready])

        def fake(conn):
            result = next(results)
            if isinstance(result, Exception):
                raise result
            return result

        with (
            patch.object(worker, "schema_status", side_effect=fake),
            patch.object(worker.time, "sleep") as sleep,
        ):
            worker.wait_for_schema(state)

        assert sleep.call_count == 1
        assert state.is_ready()

    def test_unreachable_database_does_not_refresh_liveness(self):
        state = ProbeState(live_max_age=0)

        with patch.object(worker, "schema_status", side_effect=RuntimeError("down")):
            assert worker.check_schema_once(state) is None

        assert not state.is_live()


class TestSchemaMonitor:
    def test_flips_to_not_ready_when_the_schema_disappears(self):
        state = ProbeState()
        state.set_ready(True)
        behind = SchemaStatus(False, (), ("headrev",), ("headrev",))

        with patch.object(worker, "schema_status", return_value=behind):
            stop, thread = worker.start_schema_monitor(state, interval_seconds=0.01)
            for _ in range(200):
                if not state.is_ready():
                    break
                threading.Event().wait(0.01)
            stop.set()
            thread.join(timeout=2)

        assert not state.is_ready()


def _recover():
    async def run():
        async with worker.worker_app.open_async():
            return await worker.recover_stalled_jobs_now()

    handled = asyncio.run(run())
    db.session.remove()
    return handled


def _kill_worker_mid_job():
    """The state a SIGKILLed worker leaves behind: job in doing, no worker row."""
    db.session.execute(text("UPDATE procrastinate_jobs SET status = 'doing'"))
    db.session.commit()


class TestStalledJobs:
    def test_job_of_dead_worker_is_retried(self, video, storage, probe):
        finalize_video_upload(video)
        _kill_worker_mid_job()

        assert _recover() == 1

        (job,) = _jobs()
        assert job["status"] == "todo"
        assert job["attempts"] == 1
        _make_due()
        _run_worker("video")
        assert _status(video) == VideoProcessingStatus.ready

    def test_job_that_keeps_killing_workers_ends_failed(self, video, storage, probe):
        finalize_video_upload(video)
        for _ in range(worker.VIDEO_MAX_RUNS - 1):
            _kill_worker_mid_job()
            _recover()
            _make_due()
        _kill_worker_mid_job()

        assert _recover() == 1

        assert _jobs()[0]["status"] == "failed"
        assert _status(video) == VideoProcessingStatus.failed

    def test_nothing_stalled_nothing_done(self, video, storage):
        finalize_video_upload(video)

        assert _recover() == 0
        assert _jobs()[0]["status"] == "todo"


def _finished_job(status="succeeded", days_ago=40, with_event=True, error=False):
    """Insert a job in `status`; its terminal event is backdated by `days_ago` days."""
    job_id = db.session.execute(
        text(
            "INSERT INTO procrastinate_jobs (queue_name, task_name, args) "
            "VALUES ('default', 't', CAST('{}' AS jsonb)) RETURNING id"
        )
    ).scalar_one()
    if status in ("todo", "doing"):
        if status == "doing":
            db.session.execute(
                text("UPDATE procrastinate_jobs SET status = 'doing' WHERE id = :i"), {"i": job_id}
            )
    else:
        if status != "cancelled":  # a job is cancelled straight from todo
            db.session.execute(
                text("UPDATE procrastinate_jobs SET status = 'doing' WHERE id = :i"), {"i": job_id}
            )
        db.session.execute(
            text(
                "UPDATE procrastinate_jobs SET status = CAST(:s AS procrastinate_job_status) "
                "WHERE id = :i"
            ),
            {"s": status, "i": job_id},
        )
    if not with_event:
        db.session.execute(
            text("DELETE FROM procrastinate_events WHERE job_id = :i AND type::text <> 'deferred'"),
            {"i": job_id},
        )
    db.session.execute(
        text("UPDATE procrastinate_events SET at = now() - make_interval(days => :d) WHERE job_id = :i"),
        {"d": days_ago, "i": job_id},
    )
    if error:
        from models import WorkerJobError

        db.session.add(
            WorkerJobError(job_id=job_id, queue_name="default", task_name="t", error_message="x")
        )
    db.session.commit()
    return job_id


def _job_ids():
    return set(db.session.execute(text("SELECT id FROM procrastinate_jobs")).scalars())


def _clean(**kw):
    return asyncio.run(worker.clean_old_jobs_now(**kw))


class TestCleanOldJobs:
    def test_old_finished_job_is_deleted(self, app):
        for status in ("succeeded", "failed", "cancelled", "aborted"):
            _finished_job(status)

        assert _clean() == 4
        assert _job_ids() == set()

    def test_events_and_errors_are_cleaned_up(self, app):
        from models import WorkerJobError

        job_id = _finished_job("failed", error=True)

        assert _clean() == 1
        events = db.session.execute(
            text("SELECT count(*) FROM procrastinate_events WHERE job_id = :i"), {"i": job_id}
        ).scalar_one()
        assert events == 0
        assert db.session.execute(select(WorkerJobError)).scalars().all() == []

    def test_recent_finished_job_is_kept(self, app):
        a = _finished_job("succeeded", days_ago=5)
        b = _finished_job("failed", days_ago=5)

        assert _clean() == 0
        assert _job_ids() == {a, b}

    def test_unfinished_job_is_kept(self, app):
        a = _finished_job("todo", days_ago=90)
        b = _finished_job("doing", days_ago=90)

        assert _clean() == 0
        assert _job_ids() == {a, b}

    def test_job_without_finish_time_is_kept(self, app):
        a = _finished_job("succeeded", days_ago=90, with_event=False)

        assert _clean() == 0
        assert _job_ids() == {a}

    def test_custom_retention_days(self, app):
        old = _finished_job("succeeded", days_ago=15)
        recent = _finished_job("succeeded", days_ago=5)

        assert _clean(retention_days=10) == 1
        assert _job_ids() == {recent}
        assert old not in _job_ids()

    def test_batching_deletes_across_iterations(self, app):
        for _ in range(5):
            _finished_job("succeeded")

        assert _clean(batch_size=2) == 5
        assert _job_ids() == set()

    def test_orphaned_error_rows_are_removed_and_live_ones_kept(self, app):
        from models import WorkerJobError

        live = _finished_job("failed", days_ago=5, error=True)
        db.session.add(
            WorkerJobError(job_id=999999, queue_name="default", task_name="t", error_message="x")
        )
        db.session.commit()

        assert _clean() == 0
        db.session.expire_all()
        assert [e.job_id for e in db.session.execute(select(WorkerJobError)).scalars()] == [live]

    def test_task_is_registered_on_default_queue_with_queueing_lock(self):
        task = worker.worker_app.tasks["clean_old_jobs"]
        assert task.queue == worker.QUEUE_DEFAULT
        assert task.queueing_lock == "clean_old_jobs"

    def test_retention_defaults_to_30_days(self):
        import config

        assert config.WORKER_JOB_RETENTION_DAYS == 30

    def test_clean_is_idempotent(self, app):
        assert _clean() == 0
        _finished_job("succeeded")
        assert _clean() == 1
        assert _clean() == 0


class TestWorkerDashboardSupport:
    def test_summarize_error_is_one_short_line_without_urls_or_paths(self):
        exc = ValueError(
            "first line\nfailed GET https://s3.example.com/bucket/photos/1/2/originals/x.mp4?sig=abc "
            "for photos/1/2/originals/x.mp4: " + "boom " * 100
        )

        text_ = worker.summarize_error(exc)

        assert "\n" not in text_
        assert text_.startswith("ValueError: failed GET <url> for <path>")
        assert "s3.example.com" not in text_ and "photos/" not in text_
        assert len(text_) <= worker.ERROR_MAX_LENGTH

    def test_failed_run_records_error_and_success_clears_it(self, video, storage, probe):
        from models import WorkerJobError

        job = type("J", (), {"id": 7, "attempts": 0})()
        context = type("C", (), {"job": job})()
        storage.iter_object_chunks.side_effect = OSError("down at https://s3.local/x")

        with pytest.raises(OSError):
            worker.process_video_task.func(context, VIDEO_UUID)

        row = db.session.get(WorkerJobError, 7)
        assert row.queue_name == "video" and row.task_name == "process_video"
        assert row.error_message == "OSError: down at <url>"

        storage.iter_object_chunks.side_effect = None
        storage.iter_object_chunks.return_value = iter([b"fake video bytes"])
        worker.process_video_task.func(context, VIDEO_UUID)
        db.session.expire_all()
        assert db.session.get(WorkerJobError, 7) is None

    def test_failed_run_counts_a_job_failure(self, video, storage, probe):
        from prometheus_client import REGISTRY

        labels = {"queue": "video", "task": "process_video"}
        before = REGISTRY.get_sample_value("lumios_job_failures_total", labels) or 0
        job = type("J", (), {"id": 8, "attempts": 0})()
        context = type("C", (), {"job": job})()
        storage.iter_object_chunks.side_effect = OSError("down")

        with pytest.raises(OSError):
            worker.process_video_task.func(context, VIDEO_UUID)

        assert REGISTRY.get_sample_value("lumios_job_failures_total", labels) == before + 1

    def test_process_video_reports_steps_and_clears_them(self, video, storage, probe):
        from services import videos as video_service

        seen = []
        real = video_service.set_video_step
        with patch.object(
            video_service, "set_video_step", side_effect=lambda u, s: (seen.append(s), real(u, s))
        ):
            process_video(VIDEO_UUID)

        assert seen == [
            "Downloading",
            "Probing & thumbnail",
            "Uploading thumbnail",
            "Saving metadata",
        ]
        assert video_service.get_video_step(VIDEO_UUID) is None

    def test_step_is_cleared_when_processing_fails(self, video, storage, probe):
        from services import videos as video_service

        storage.upload_fileobj.side_effect = RuntimeError("nope")
        with pytest.raises(RuntimeError):
            process_video(VIDEO_UUID)
        assert video_service.get_video_step(VIDEO_UUID) is None

    def test_heartbeat_upserts_and_is_removed(self, app):
        from models import WorkerHeartbeat

        started = datetime.now(timezone.utc)
        worker.beat_heartbeat("video", "pod-a", started)
        worker.beat_heartbeat("video", "pod-a", started)
        assert len(db.session.execute(select(WorkerHeartbeat)).scalars().all()) == 1

        worker.remove_heartbeat("pod-a")
        db.session.expire_all()
        assert db.session.execute(select(WorkerHeartbeat)).scalars().all() == []

    def test_heartbeat_prunes_pods_gone_for_good(self, app):
        from datetime import timedelta

        from models import WorkerHeartbeat

        old = datetime.now(timezone.utc) - timedelta(seconds=worker.HEARTBEAT_PRUNE_SECONDS + 60)
        db.session.add(WorkerHeartbeat(hostname="old-pod", queue_name="video", last_heartbeat=old))
        db.session.commit()

        worker.beat_heartbeat("video", "new-pod", datetime.now(timezone.utc))

        db.session.expire_all()
        hosts = {h.hostname for h in db.session.execute(select(WorkerHeartbeat)).scalars()}
        assert hosts == {"new-pod"}


_PERIODIC_TASKS = (
    "recover_stalled_jobs",
    "clean_old_jobs",
    "apply_agb_acceptance",
    "expire_unfinalized_videos",
)


def _mail_jobs():
    return [j for j in _jobs() if j["task_name"] not in _PERIODIC_TASKS]


@pytest.fixture
def mail_user():
    user = User(
        email="pending@test.com",
        active=False,
        activation_pending=True,
        activation_token="raw-secret-token",
    )
    db.session.add(user)
    db.session.commit()
    return user


class TestMailEnqueue:
    def test_every_notify_helper_queues_on_default(self, app):
        from services import mail

        mail.notify_registration("a@test.com")
        mail.notify_activation_email(5)
        mail.notify_resend_activation("a@test.com", "1.2.3.4")
        mail.notify_admin_new_account("a@test.com", "Google")
        mail.notify_account_cancellation("a@test.com")
        mail.notify_agb_change("a@test.com", "2.0", "text")
        mail.notify_gallery_finished("a@test.com", "Lib", "uuid", 3)
        mail.notify_new_support_ticket(1, "Help", "a@test.com")

        jobs = {j["task_name"]: j for j in _mail_jobs()}
        assert set(jobs) == {
            "send_registration_email",
            "send_activation_email",
            "resend_activation",
            "send_admin_new_account_email",
            "send_account_cancellation_email",
            "send_agb_change_email",
            "send_gallery_finished_email",
            "send_new_support_ticket_email",
        }
        assert all(j["queue_name"] == "default" for j in jobs.values())
        assert jobs["send_gallery_finished_email"]["args"] == {
            "photographer_email": "a@test.com",
            "library_name": "Lib",
            "library_uuid": "uuid",
            "liked_count": 3,
            "lang": "de",
        }
        assert jobs["resend_activation"]["args"] == {"email": "a@test.com", "ip": "1.2.3.4"}
        assert jobs["send_registration_email"]["args"] == {
            "user_email": "a@test.com",
            "lang": "de",
        }
        assert jobs["send_agb_change_email"]["args"] == {
            "user_email": "a@test.com",
            "agb_version": "2.0",
            "summary": "text",
            "lang": "de",
        }

    def test_language_is_stored_as_plain_value_and_unknown_becomes_de(self, app):
        from services import mail

        mail.notify_gallery_finished("a@test.com", "Lib", "uuid", 3, lang="en")
        mail.notify_gallery_finished("b@test.com", "Lib", "uuid", 3, lang="fr")
        mail.notify_agb_change("c@test.com", "2.0", "t", "2026-12-01", "en")

        jobs = _mail_jobs()
        langs = {j["args"].get("photographer_email") or j["args"]["user_email"]: j["args"]["lang"] for j in jobs}
        assert langs == {"a@test.com": "en", "b@test.com": "de", "c@test.com": "en"}
        (agb,) = [j for j in jobs if j["task_name"] == "send_agb_change_email"]
        assert agb["args"]["effective_date"] == "2026-12-01"

    def test_resend_job_carries_a_supported_language_only(self, app):
        from services import mail

        mail.notify_resend_activation("a@test.com", "1.2.3.4", "en")
        mail.notify_resend_activation("b@test.com", "1.2.3.4", "fr")

        args = {j["args"]["email"]: j["args"] for j in _mail_jobs()}
        assert args["a@test.com"]["lang"] == "en"
        assert "lang" not in args["b@test.com"]

    def test_activation_job_holds_only_the_user_id(self, app, mail_user):
        from services import mail

        mail.notify_activation_email(mail_user.id)

        (job,) = _mail_jobs()
        assert job["args"] == {"user_id": mail_user.id}
        assert "raw-secret-token" not in str(job)

    def test_activation_job_with_language_holds_only_id_and_language(
        self, app, mail_user
    ):
        from services import mail

        mail.notify_activation_email(mail_user.id, "en")

        (job,) = _mail_jobs()
        assert job["args"] == {"user_id": mail_user.id, "lang": "en"}

    def test_duplicate_activation_and_resend_jobs_collapse(self, app):
        from services import mail

        for _ in range(3):
            assert mail.notify_activation_email(5) is True
            assert mail.notify_resend_activation("a@test.com", "1.2.3.4") is True
        mail.notify_resend_activation("b@test.com", "1.2.3.4")

        names = sorted(j["task_name"] for j in _mail_jobs())
        assert names == ["resend_activation"] * 2 + ["send_activation_email"]


class TestMailExecution:
    def test_job_sends_the_mail_and_succeeds(self, app, mail_user):
        from services import mail

        mail.notify_activation_email(mail_user.id)
        with patch("services.mail._send") as send:
            _run_worker("default")

        send.assert_called_once()
        assert "raw-secret-token" in send.call_args.args[2]
        assert _mail_jobs()[0]["status"] == "succeeded"

    def test_job_queued_before_the_language_existed_sends_german(self, app, mail_user):
        """Old jobs have no ``lang`` / ``effective_date`` argument."""

        worker.open_for_defer()
        worker.send_registration_email_task.configure().defer(user_email="a@test.com")
        worker.send_agb_change_email_task.configure().defer(
            user_email="a@test.com", agb_version="2.0", summary="s"
        )
        worker.send_activation_email_task.configure().defer(user_id=mail_user.id)
        with patch("services.mail._send") as send:
            _run_worker("default")

        assert {j["status"] for j in _mail_jobs()} == {"succeeded"}
        subjects = sorted(call.args[1] for call in send.call_args_list)
        assert subjects == [
            "Lumios AGB-Änderung: 2.0",
            "Lumios – Konto aktivieren",
            "Willkommen bei Lumios – Ihr Konto ist bereit",
        ]

    def test_failure_is_retried_records_error_and_ends_failed(self, app, mail_user):
        from models import WorkerJobError
        from services import mail

        mail.notify_activation_email(mail_user.id)
        with patch("services.mail._send", side_effect=mail.MailDeliveryError("Brevo answered with status 503")) as send:
            _run_worker("default")
            (job,) = _mail_jobs()
            assert job["status"] == "todo" and job["attempts"] == 1
            assert (job["scheduled_at"] - datetime.now(timezone.utc)).total_seconds() > 3
            row = db.session.get(WorkerJobError, job["id"])
            assert row.task_name == "send_activation_email"
            assert row.error_message == "MailDeliveryError: Brevo answered with status 503"

            for _ in range(worker.MAIL_MAX_RUNS - 1):
                _make_due()
                _run_worker("default")

        (job,) = _mail_jobs()
        assert job["status"] == "failed"
        assert job["attempts"] == worker.MAIL_MAX_RUNS
        assert send.call_count == worker.MAIL_MAX_RUNS

    def test_permanent_error_is_not_retried(self, app, mail_user):
        from services import mail

        mail.notify_activation_email(mail_user.id)
        with patch("services.mail._send", side_effect=mail.PermanentMailError("status 400")) as send:
            _run_worker("default")

        (job,) = _mail_jobs()
        assert job["status"] == "failed"
        assert send.call_count == 1

    def test_stalled_mail_job_is_retried(self, app, mail_user):
        from services import mail

        mail.notify_activation_email(mail_user.id)
        _kill_worker_mid_job()
        _recover()

        (job,) = _mail_jobs()
        assert job["status"] == "todo" and job["attempts"] == 1

    def test_admin_retry_requeues_failed_mail_job(self, app, mail_user):
        from models import WorkerJobError
        from services import mail, workers

        mail.notify_activation_email(mail_user.id)
        with patch("services.mail._send", side_effect=mail.PermanentMailError("status 400")):
            _run_worker("default")
        (job,) = _mail_jobs()
        assert job["status"] == "failed"

        with app.test_request_context():
            assert workers.retry_failed_job(job["id"], mail_user.id) is True

        (job,) = _mail_jobs()
        assert job["status"] == "todo"
        assert db.session.get(WorkerJobError, job["id"]) is None

    def test_failed_mail_job_target_shows_user(self, app):
        from services.workers import _target

        assert _target({"user_id": 4}) == "4"
        assert _target({"ticket_id": 9, "subject": "x"}) == "9"
        assert _target({"email": "a@test.com", "ip": "1.2.3.4"}) == "a@test.com"
        assert _target({"summary": "x"}) is None


@pytest.fixture
def cover_library():
    user = User(email="cover@test.com", active=True)
    db.session.add(user)
    db.session.commit()
    lib = Library(user_id=user.id, name="Cover Lib")
    db.session.add(lib)
    db.session.commit()
    db.session.add(
        Image(
            library_id=lib.id,
            s3_key="a.jpg",
            original_filename="a.jpg",
            content_type="image/jpeg",
            size=10,
        )
    )
    db.session.commit()
    return lib


def _cover_jobs():
    return [j for j in _jobs() if j["task_name"] == "generate_library_cover"]


def _preview_jpeg() -> bytes:
    buf = io.BytesIO()
    PilImage.new("RGB", (200, 100), "green").save(buf, format="JPEG")
    return buf.getvalue()


class TestCoverJob:
    def test_enqueue_is_debounced_on_photo_queue(self, app, cover_library):
        from services.covers import enqueue_library_cover

        assert enqueue_library_cover(cover_library.id) is True
        assert enqueue_library_cover(cover_library.id) is True

        (job,) = _cover_jobs()
        assert job["queue_name"] == "photo"
        assert job["status"] == "todo"
        assert job["args"] == {"library_id": cover_library.id}
        assert job["lock"] == f"library-cover-{cover_library.id}"
        assert job["queueing_lock"] == f"library-cover-{cover_library.id}"
        wait = (job["scheduled_at"] - datetime.now(timezone.utc)).total_seconds()
        assert 20 < wait <= 30

    def test_enqueue_failure_returns_false(self, app, cover_library):
        from services.covers import enqueue_library_cover

        with patch("worker.open_for_defer", side_effect=RuntimeError("down")):
            assert enqueue_library_cover(cover_library.id) is False

    def test_task_is_registered_on_photo_with_retry_policy(self):
        task = worker.worker_app.tasks["generate_library_cover"]
        assert task.queue == "photo"
        assert task.retry_strategy.max_attempts == worker.COVER_MAX_RUNS - 1

    def test_photo_worker_runs_job_and_sets_cover(self, app, cover_library):
        lib_id = cover_library.id
        from services.covers import enqueue_library_cover

        enqueue_library_cover(lib_id)
        _make_due()
        with patch("services.covers.storage") as st:
            st.get_object_bytes.return_value = _preview_jpeg()
            _run_worker("photo")

        assert _cover_jobs()[0]["status"] == "succeeded"
        lib = db.session.get(Library, lib_id)
        assert lib.cover_key.startswith(f"photos/{lib.user_id}/{lib.id}/covers/cover-")
        st.upload_fileobj.assert_called_once()

    def test_default_worker_does_not_pick_up_cover_job(self, app, cover_library):
        lib_id = cover_library.id
        from services.covers import enqueue_library_cover

        enqueue_library_cover(lib_id)
        _make_due()
        _run_worker("default")

        assert _cover_jobs()[0]["status"] == "todo"

    def test_failure_is_retried_records_error_ends_failed_and_success_clears_it(
        self, app, cover_library
    ):
        lib_id = cover_library.id
        from models import WorkerJobError
        from services.covers import enqueue_library_cover

        enqueue_library_cover(lib_id)
        _make_due()
        with patch("services.covers.storage") as st:
            st.get_object_bytes.return_value = _preview_jpeg()
            st.upload_fileobj.side_effect = OSError("storage down")
            _run_worker("photo")

            (job,) = _cover_jobs()
            assert job["status"] == "todo" and job["attempts"] == 1
            assert (job["scheduled_at"] - datetime.now(timezone.utc)).total_seconds() > 3
            row = db.session.get(WorkerJobError, job["id"])
            assert row.task_name == "generate_library_cover"
            assert row.queue_name == "photo"
            assert row.error_message == "OSError: storage down"

            for _ in range(worker.COVER_MAX_RUNS - 1):
                _make_due()
                _run_worker("photo")

        (job,) = _cover_jobs()
        assert job["status"] == "failed"
        assert job["attempts"] == worker.COVER_MAX_RUNS
        assert db.session.get(Library, lib_id).cover_key is None
        assert db.session.get(WorkerJobError, job["id"]) is not None

        # a later success (admin retry) clears the error row
        db.session.execute(
            text(
                "UPDATE procrastinate_jobs SET status = 'todo', attempts = 0, "
                "scheduled_at = now() WHERE id = :id"
            ),
            {"id": job["id"]},
        )
        db.session.commit()
        with patch("services.covers.storage") as st:
            st.get_object_bytes.return_value = _preview_jpeg()
            _run_worker("photo")
        assert _cover_jobs()[0]["status"] == "succeeded"
        assert db.session.get(WorkerJobError, job["id"]) is None
        assert db.session.get(Library, lib_id).cover_key is not None


class TestCloseWorkerApp:
    @pytest.fixture(autouse=True)
    def _clean(self):
        worker.close_worker_app()
        yield
        worker.close_worker_app()

    def test_close_worker_app_closes_sync_pool(self):
        worker.open_for_defer()
        sync_connector = worker.worker_app.connector._sync_connector
        pool = sync_connector._pool
        assert pool is not None and not pool.closed

        worker.close_worker_app()

        assert pool.closed
        assert worker.worker_app.connector._sync_connector is None

    def test_close_worker_app_idempotent_when_not_opened(self):
        assert worker.worker_app.connector._sync_connector is None

        worker.close_worker_app()
        worker.close_worker_app()

        assert worker.worker_app.connector._sync_connector is None

    def test_close_worker_app_allows_reopen(self):
        worker.open_for_defer()
        first = worker.worker_app.connector._sync_connector._pool
        worker.close_worker_app()

        worker.open_for_defer()
        second = worker.worker_app.connector._sync_connector._pool

        assert second is not first
        assert not second.closed


# ---------------------------------------------------------------------------
# GDPR export job
# ---------------------------------------------------------------------------


def _gdpr_jobs():
    return [j for j in _jobs() if j["task_name"] == "gdpr_export"]


@pytest.fixture
def export_user(app):
    user = User(email="export@test.com", active=True)
    db.session.add(user)
    db.session.commit()
    return user


class TestGdprExportJob:
    def test_enqueue_defers_one_job_on_export_queue(self, export_user):
        from services.gdpr_export import enqueue_gdpr_export

        status, key = enqueue_gdpr_export(export_user.id, 42)
        assert status == "queued"
        assert enqueue_gdpr_export(export_user.id, 42) == ("already_queued", None)

        (job,) = _gdpr_jobs()
        assert job["queue_name"] == "export"
        assert job["status"] == "todo"
        assert job["lock"] == job["queueing_lock"] == f"gdpr-export-{export_user.id}"
        assert job["args"] == {"user_id": export_user.id, "admin_id": 42, "key_prefix": key}

    def test_photo_worker_leaves_the_export_alone(self, export_user):
        from services.gdpr_export import enqueue_gdpr_export

        enqueue_gdpr_export(export_user.id, 42)
        with patch("services.gdpr_export.run_gdpr_export") as run:
            _run_worker("photo")

        run.assert_not_called()
        (job,) = _gdpr_jobs()
        assert job["status"] == "todo"

    def test_job_runs_and_succeeds_without_error_row(self, export_user):
        from models import WorkerJobError
        from services.gdpr_export import enqueue_gdpr_export

        _, key = enqueue_gdpr_export(export_user.id, 42)
        with patch("services.gdpr_export.run_gdpr_export") as run:
            _run_worker("export")

        run.assert_called_once_with(export_user.id, 42, key)
        (job,) = _gdpr_jobs()
        assert job["status"] == "succeeded"
        assert db.session.execute(select(WorkerJobError)).first() is None

    def test_failure_records_error_and_is_retried_then_failed(self, export_user):
        from models import WorkerJobError
        from services.gdpr_export import enqueue_gdpr_export

        enqueue_gdpr_export(export_user.id, 42)
        with patch(
            "services.gdpr_export.run_gdpr_export", side_effect=OSError("upload broke")
        ) as run:
            _run_worker("export")
            (job,) = _gdpr_jobs()
            assert job["status"] == "todo"
            assert job["attempts"] == 1
            row = db.session.get(WorkerJobError, job["id"])
            assert row.queue_name == "export" and row.task_name == "gdpr_export"
            assert row.error_message == "OSError: upload broke"

            for _ in range(worker.GDPR_EXPORT_MAX_RUNS - 1):
                _make_due()
                _run_worker("export")

        (job,) = _gdpr_jobs()
        assert job["status"] == "failed"
        assert job["attempts"] == worker.GDPR_EXPORT_MAX_RUNS
        assert run.call_count == worker.GDPR_EXPORT_MAX_RUNS
        db.session.expire_all()
        assert db.session.get(WorkerJobError, job["id"]) is not None

    def test_missing_user_fails_at_once_with_error_row(self, export_user):
        from models import WorkerJobError
        from services.gdpr_export import enqueue_gdpr_export

        enqueue_gdpr_export(export_user.id, 42)
        db.session.delete(export_user)
        db.session.commit()
        with patch("services.gdpr_export.storage") as st:
            _run_worker("export")

        st.upload_stream.assert_not_called()
        (job,) = _gdpr_jobs()
        assert job["status"] == "failed"
        assert job["attempts"] == 1
        row = db.session.get(WorkerJobError, job["id"])
        assert row.error_message.startswith("GdprExportUserMissing")

    def test_failed_job_shows_user_id_as_target(self):
        from services.workers import _target

        assert _target({"user_id": 5, "admin_id": 1, "key_prefix": "gdpr-exports/5/x"}) == "5"

    def test_stalled_runs_have_a_higher_limit_than_errors(self):
        strategy = worker.GDPR_EXPORT_RETRY
        last_error_try = MagicMock(attempts=worker.GDPR_EXPORT_MAX_RUNS - 1)
        last_stall_try = MagicMock(attempts=worker.GDPR_EXPORT_MAX_STALLED_RUNS - 1)
        stalled = worker.WorkerStalled("worker died")

        assert strategy.get_retry_decision(exception=OSError("x"), job=last_error_try) is None
        assert strategy.get_retry_decision(exception=stalled, job=last_error_try) is not None
        assert strategy.get_retry_decision(exception=stalled, job=last_stall_try) is None


# ---------------------------------------------------------------------------
# apply_agb_acceptance: daily periodic task on the default queue
# ---------------------------------------------------------------------------


class TestApplyAgbAcceptanceTask:
    def _user(self, email="agbtask@test.com"):
        user = User(email=email, active=True, account_type="google", auth_string="sub")
        db.session.add(user)
        db.session.commit()
        return user

    def _agb(self, days):
        from models import AgbUpdate

        row = AgbUpdate(
            version="9.9",
            summary="s",
            effective_at=datetime.now(timezone.utc) + timedelta(days=days),
        )
        db.session.add(row)
        db.session.commit()
        return row

    def _run(self):
        asyncio.run(worker.apply_agb_acceptance_task(0))
        db.session.expire_all()

    def test_registered_daily_on_default_queue(self):
        task = worker.worker_app.tasks["apply_agb_acceptance"]
        assert task.queue == worker.QUEUE_DEFAULT
        assert task.queueing_lock == "apply_agb_acceptance"
        periodic = [p for p in worker.worker_app.periodic_registry.periodic_tasks.values()]
        crons = [p.cron for p in periodic if p.task.name == "apply_agb_acceptance"]
        assert crons == ["0 3 * * *"]

    def test_does_nothing_before_effective_date(self, app):
        user = self._user()
        row = self._agb(days=5)
        self._run()
        assert user.agb_version != "9.9"
        assert row.applied_at is None

    def test_applies_after_effective_date_and_second_run_changes_nothing(self, app):
        user = self._user()
        row = self._agb(days=-1)
        self._run()
        assert user.agb_version == "9.9"
        applied_at = row.applied_at
        assert applied_at is not None

        user.agb_version = "manual"
        db.session.commit()
        self._run()
        assert user.agb_version == "manual"
        assert row.applied_at == applied_at


# ── Photo pipeline: process_photo and apply_library_watermark ────────────────


@pytest.fixture
def photo_library():
    user = User(email="photos@test.com", active=True)
    db.session.add(user)
    db.session.commit()
    lib = Library(user_id=user.id, name="Photo Lib")
    db.session.add(lib)
    db.session.commit()
    return lib


def _add_photo(library, name="a", status=None):
    from models import ImageProcessingStatus

    img = Image(
        library_id=library.id,
        s3_key=f"{name}.jpg",
        original_filename=f"{name}.jpg",
        content_type="image/jpeg",
        size=10,
        processing_status=status or ImageProcessingStatus.processing,
    )
    db.session.add(img)
    db.session.commit()
    return img.id


def _photo_jobs():
    return [j for j in _jobs() if j["task_name"] == "process_photo"]


def _image_status(image_id):
    return db.session.get(Image, image_id).processing_status


@pytest.fixture
def photo_storage():
    """Storage for the photo jobs: every original is a small JPEG."""
    with patch("services.images.storage") as st, patch("services.covers.storage"):
        st.get_object_bytes.side_effect = lambda key: _preview_jpeg()
        yield st


class TestPhotoJob:
    def test_task_is_registered_on_photo_with_retry_policy(self):
        for name in ("process_photo", "apply_library_watermark"):
            task = worker.worker_app.tasks[name]
            assert task.queue == "photo"
            assert task.retry_strategy.max_attempts == worker.PHOTO_MAX_RUNS - 1

    def test_upload_job_runs_to_ready_and_queues_the_cover(self, photo_library, photo_storage):
        from models import ImageProcessingStatus
        from services.images import enqueue_process_photo

        image_id = _add_photo(photo_library)
        assert enqueue_process_photo(image_id) is True
        assert enqueue_process_photo(image_id) is True  # waiting job: no second one
        (job,) = _photo_jobs()
        assert job["queue_name"] == "photo"
        assert job["lock"] == job["queueing_lock"] == f"photo-{image_id}"

        _run_worker("photo")

        assert _photo_jobs()[0]["status"] == "succeeded"
        assert _image_status(image_id) == ImageProcessingStatus.ready
        assert photo_storage.upload_fileobj.call_count == 2
        (cover,) = _cover_jobs()
        assert cover["status"] == "todo"  # debounced, runs after the previews

    def test_default_worker_ignores_photo_jobs(self, photo_library, photo_storage):
        from services.images import enqueue_process_photo

        enqueue_process_photo(_add_photo(photo_library))
        _run_worker("default")
        assert _photo_jobs()[0]["status"] == "todo"

    def test_failure_retries_then_fails_job_and_image(self, photo_library, photo_storage):
        from models import ImageProcessingStatus, WorkerJobError
        from services.images import enqueue_process_photo

        image_id = _add_photo(photo_library)
        enqueue_process_photo(image_id)
        photo_storage.get_object_bytes.side_effect = OSError("storage down")

        _run_worker("photo")
        (job,) = _photo_jobs()
        assert job["status"] == "todo" and job["attempts"] == 1
        assert (job["scheduled_at"] - datetime.now(timezone.utc)).total_seconds() > 3
        assert _image_status(image_id) == ImageProcessingStatus.processing

        for _ in range(worker.PHOTO_MAX_RUNS - 1):
            _make_due()
            _run_worker("photo")

        (job,) = _photo_jobs()
        assert job["status"] == "failed"
        assert job["attempts"] == worker.PHOTO_MAX_RUNS
        assert _image_status(image_id) == ImageProcessingStatus.failed
        row = db.session.get(WorkerJobError, job["id"])
        assert row.task_name == "process_photo" and row.queue_name == "photo"
        assert row.error_message == "OSError: storage down"

    def test_failed_run_counts_a_job_failure(self, photo_library, photo_storage):
        from prometheus_client import REGISTRY

        labels = {"queue": "photo", "task": "process_photo"}
        before = REGISTRY.get_sample_value("lumios_job_failures_total", labels) or 0
        image_id = _add_photo(photo_library)
        job = type("J", (), {"id": 9, "attempts": 0})()
        context = type("C", (), {"job": job})()
        photo_storage.get_object_bytes.side_effect = OSError("down")

        with pytest.raises(OSError):
            worker.process_photo_task.func(context, image_id)

        assert REGISTRY.get_sample_value("lumios_job_failures_total", labels) == before + 1

    def test_admin_retry_puts_the_image_back_to_processing(self, photo_library, photo_storage):
        from models import ImageProcessingStatus, WorkerJobError
        from services import workers
        from services.images import enqueue_process_photo

        image_id = _add_photo(photo_library)
        enqueue_process_photo(image_id)
        photo_storage.get_object_bytes.side_effect = OSError("storage down")
        _run_worker("photo")
        for _ in range(worker.PHOTO_MAX_RUNS - 1):
            _make_due()
            _run_worker("photo")
        (job,) = _photo_jobs()
        assert workers._target(job["args"]) == str(image_id)

        admin = User(email="admin-photo@test.com", active=True)
        db.session.add(admin)
        db.session.commit()
        assert workers.retry_failed_job(job["id"], admin.id) is True

        assert _image_status(image_id) == ImageProcessingStatus.processing
        assert db.session.get(WorkerJobError, job["id"]) is None
        photo_storage.get_object_bytes.side_effect = lambda key: _preview_jpeg()
        _make_due()
        _run_worker("photo")
        assert _image_status(image_id) == ImageProcessingStatus.ready

    def test_admin_retry_never_overwrites_a_photo_the_worker_finished(
        self, photo_library, photo_storage
    ):
        """The worker may finish the retried job before the admin request ends."""
        from models import ImageProcessingStatus
        from services import workers
        from services.images import enqueue_process_photo

        image_id = _add_photo(photo_library)
        enqueue_process_photo(image_id)
        photo_storage.get_object_bytes.side_effect = OSError("storage down")
        _run_worker("photo")
        for _ in range(worker.PHOTO_MAX_RUNS - 1):
            _make_due()
            _run_worker("photo")
        (job,) = _photo_jobs()
        admin = User(email="admin-photo-race@test.com", active=True)
        db.session.add(admin)
        db.session.commit()

        seen = {}

        def worker_finishes_at_once(job_id, retry_at):
            # Another connection, like the worker: processing must already be
            # committed, and the worker's ready must survive the request.
            with db.engine.begin() as conn:
                seen["status"] = conn.execute(
                    text("SELECT processing_status FROM image WHERE id = :id"),
                    {"id": image_id},
                ).scalar_one()
                conn.execute(
                    text("UPDATE image SET processing_status = 'ready' WHERE id = :id"),
                    {"id": image_id},
                )

        with patch.object(
            worker.worker_app.job_manager, "retry_job_by_id", side_effect=worker_finishes_at_once
        ):
            assert workers.retry_failed_job(job["id"], admin.id) is True

        assert seen["status"] == "processing"
        db.session.expire_all()
        assert _image_status(image_id) == ImageProcessingStatus.ready

    def test_admin_retry_restores_failed_when_queueing_fails(self, photo_library, photo_storage):
        from models import ImageProcessingStatus
        from services import workers
        from services.images import enqueue_process_photo

        image_id = _add_photo(photo_library)
        enqueue_process_photo(image_id)
        photo_storage.get_object_bytes.side_effect = OSError("storage down")
        _run_worker("photo")
        for _ in range(worker.PHOTO_MAX_RUNS - 1):
            _make_due()
            _run_worker("photo")
        (job,) = _photo_jobs()
        admin = User(email="admin-photo-fail@test.com", active=True)
        db.session.add(admin)
        db.session.commit()

        with patch.object(
            worker.worker_app.job_manager, "retry_job_by_id", side_effect=RuntimeError("boom")
        ):
            with pytest.raises(RuntimeError):
                workers.retry_failed_job(job["id"], admin.id)

        db.session.expire_all()
        assert _image_status(image_id) == ImageProcessingStatus.failed

    def test_final_failure_in_a_run_keeps_image_ready_and_counts_failed(
        self, photo_library, photo_storage
    ):
        from models import ImageProcessingStatus
        from services.images import enqueue_process_photo, start_library_watermark_run

        image_id = _add_photo(photo_library, status=ImageProcessingStatus.ready)
        start_library_watermark_run(photo_library)
        run_id = db.session.get(Library, photo_library.id).watermark_run_id
        enqueue_process_photo(image_id, run_id=run_id)
        photo_storage.get_object_bytes.side_effect = OSError("storage down")

        _run_worker("photo")
        for _ in range(worker.PHOTO_MAX_RUNS - 1):
            _make_due()
            _run_worker("photo")

        assert _photo_jobs()[0]["status"] == "failed"
        assert _image_status(image_id) == ImageProcessingStatus.ready
        state = db.session.get(Library, photo_library.id).watermark_run_state()
        assert state == {"total": 1, "done": 0, "failed": 1, "active": False}

    def _failed_run_job(self, photo_library, photo_storage, email):
        from models import ImageProcessingStatus
        from services.images import enqueue_process_photo, start_library_watermark_run

        image_id = _add_photo(photo_library, status=ImageProcessingStatus.ready)
        start_library_watermark_run(photo_library)
        run_id = db.session.get(Library, photo_library.id).watermark_run_id
        enqueue_process_photo(image_id, run_id=run_id, library_id=photo_library.id)
        photo_storage.get_object_bytes.side_effect = OSError("storage down")
        _run_worker("photo")
        for _ in range(worker.PHOTO_MAX_RUNS - 1):
            _make_due()
            _run_worker("photo")
        (job,) = _photo_jobs()
        assert job["status"] == "failed"
        admin = User(email=email, active=True)
        db.session.add(admin)
        db.session.commit()
        return image_id, job, admin

    def test_admin_retry_of_a_run_job_moves_the_photo_from_failed_to_done(
        self, photo_library, photo_storage
    ):
        from models import ImageProcessingStatus
        from services import workers

        image_id, job, admin = self._failed_run_job(
            photo_library, photo_storage, "admin-run-retry@test.com"
        )
        assert workers.retry_failed_job(job["id"], admin.id) is True

        db.session.expire_all()
        state = db.session.get(Library, photo_library.id).watermark_run_state()
        assert state == {"total": 1, "done": 0, "failed": 0, "active": True}
        # A run job never touches the image status
        assert _image_status(image_id) == ImageProcessingStatus.ready

        photo_storage.get_object_bytes.side_effect = lambda key: _preview_jpeg()
        _make_due()
        _run_worker("photo")
        db.session.expire_all()
        state = db.session.get(Library, photo_library.id).watermark_run_state()
        assert state == {"total": 1, "done": 1, "failed": 0, "active": False}

    def test_admin_retry_of_a_run_job_that_fails_again_counts_one_failure(
        self, photo_library, photo_storage
    ):
        from services import workers

        _image_id, job, admin = self._failed_run_job(
            photo_library, photo_storage, "admin-run-refail@test.com"
        )
        assert workers.retry_failed_job(job["id"], admin.id) is True
        _make_due()
        _run_worker("photo")
        db.session.expire_all()
        state = db.session.get(Library, photo_library.id).watermark_run_state()
        assert state == {"total": 1, "done": 0, "failed": 1, "active": False}

    def test_admin_retry_of_a_run_job_restores_the_count_when_queueing_fails(
        self, photo_library, photo_storage
    ):
        from services import workers

        _image_id, job, admin = self._failed_run_job(
            photo_library, photo_storage, "admin-run-boom@test.com"
        )
        with patch.object(
            worker.worker_app.job_manager, "retry_job_by_id", side_effect=RuntimeError("boom")
        ):
            with pytest.raises(RuntimeError):
                workers.retry_failed_job(job["id"], admin.id)

        db.session.expire_all()
        state = db.session.get(Library, photo_library.id).watermark_run_state()
        assert state == {"total": 1, "done": 0, "failed": 1, "active": False}

    def test_fan_out_defers_one_photo_job_per_image_and_finishes_the_run(
        self, photo_library, photo_storage
    ):
        from models import ImageProcessingStatus
        from services.images import enqueue_apply_library_watermark, start_library_watermark_run

        ids = [
            _add_photo(photo_library, name, ImageProcessingStatus.ready) for name in "abc"
        ]
        start_library_watermark_run(photo_library)
        run_id = db.session.get(Library, photo_library.id).watermark_run_id
        assert enqueue_apply_library_watermark(photo_library.id, run_id) is True

        _run_worker("photo")

        fan_out = [j for j in _jobs() if j["task_name"] == "apply_library_watermark"]
        assert fan_out[0]["status"] == "succeeded"
        jobs = _photo_jobs()
        assert sorted(j["args"]["image_id"] for j in jobs) == sorted(ids)
        assert all(j["args"]["run_id"] == run_id for j in jobs)
        assert all(j["status"] == "succeeded" for j in jobs)
        # a run only rewrites previews
        assert photo_storage.upload_fileobj.call_count == 3
        assert all(
            "/previews/" in call.args[1] for call in photo_storage.upload_fileobj.call_args_list
        )
        state = db.session.get(Library, photo_library.id).watermark_run_state()
        assert state == {"total": 3, "done": 3, "failed": 0, "active": False}

    def test_duplicate_fan_out_defer_hits_the_queueing_lock(self, photo_library):
        from procrastinate.exceptions import AlreadyEnqueued

        lock = f"library-watermark-{photo_library.id}"
        worker.open_for_defer()
        worker.apply_library_watermark_task.configure(queueing_lock=lock).defer(
            library_id=photo_library.id, run_id="r1"
        )
        with pytest.raises(AlreadyEnqueued):
            worker.apply_library_watermark_task.configure(queueing_lock=lock).defer(
                library_id=photo_library.id, run_id="r2"
            )

    def test_stalled_photo_job_given_up_marks_image_failed(self, photo_library, photo_storage):
        from models import ImageProcessingStatus
        from services.images import enqueue_process_photo

        image_id = _add_photo(photo_library)
        enqueue_process_photo(image_id)
        for _ in range(worker.PHOTO_MAX_RUNS - 1):
            _kill_worker_mid_job()
            _recover()
            _make_due()
        _kill_worker_mid_job()

        assert _recover() == 1

        assert _photo_jobs()[0]["status"] == "failed"
        assert _image_status(image_id) == ImageProcessingStatus.failed

    def test_stalled_fan_out_given_up_ends_the_run(self, photo_library):
        from models import ImageProcessingStatus
        from services.images import enqueue_apply_library_watermark, start_library_watermark_run

        _add_photo(photo_library, status=ImageProcessingStatus.ready)
        start_library_watermark_run(photo_library)
        run_id = db.session.get(Library, photo_library.id).watermark_run_id
        enqueue_apply_library_watermark(photo_library.id, run_id)
        for _ in range(worker.PHOTO_MAX_RUNS - 1):
            _kill_worker_mid_job()
            _recover()
            _make_due()
        _kill_worker_mid_job()

        assert _recover() == 1

        db.session.remove()
        lib = db.session.execute(select(Library)).scalar_one()
        state = lib.watermark_run_state()
        assert state["active"] is False and state["failed"] == 1


# ---------------------------------------------------------------------------
# expire_unfinalized_videos: periodic cleanup of never-finalized video uploads
# ---------------------------------------------------------------------------


class TestExpireUnfinalizedVideosTask:
    def test_registered_every_15_minutes_on_default_queue(self):
        task = worker.worker_app.tasks["expire_unfinalized_videos"]
        assert task.queue == worker.QUEUE_DEFAULT
        assert task.queueing_lock == "expire_unfinalized_videos"
        periodic = [p for p in worker.worker_app.periodic_registry.periodic_tasks.values()]
        crons = [p.cron for p in periodic if p.task.name == "expire_unfinalized_videos"]
        assert crons == ["*/15 * * * *"]

    def test_run_deletes_stale_uploading_row(self, app):
        user = User(email="expire@test.com", active=True)
        db.session.add(user)
        db.session.commit()
        lib = Library(user_id=user.id, name="Expire")
        db.session.add(lib)
        db.session.commit()
        old = datetime.now(timezone.utc) - timedelta(hours=2)
        stale = Video(
            uuid="22222222-2222-2222-2222-222222222222",
            library_id=lib.id,
            s3_key="22222222-2222-2222-2222-222222222222.mp4",
            original_filename="a.mp4",
            content_type="video/mp4",
            size=10,
            processing_status=VideoProcessingStatus.uploading,
            created_at=old,
        )
        kept = Video(
            uuid="33333333-3333-3333-3333-333333333333",
            library_id=lib.id,
            s3_key="33333333-3333-3333-3333-333333333333.mp4",
            original_filename="b.mp4",
            content_type="video/mp4",
            size=10,
            processing_status=VideoProcessingStatus.ready,
            created_at=old,
        )
        db.session.add_all([stale, kept])
        db.session.commit()

        with patch("services.videos.storage") as st:
            asyncio.run(worker.expire_unfinalized_videos_task(0))

        assert [c.args[0] for c in st.delete_object.call_args_list] == [
            f"photos/{user.id}/{lib.id}/{variant}/22222222-2222-2222-2222-222222222222.mp4"
            for variant in ("uploads", "originals")
        ]
        db.session.expire_all()
        uuids = {v.uuid for v in db.session.execute(select(Video)).scalars()}
        assert uuids == {"33333333-3333-3333-3333-333333333333"}


def test_get_flask_app_is_built_once_across_threads(monkeypatch):
    """The metrics server thread and the main thread must not both build the app."""
    monkeypatch.setattr(worker, "_flask_app", None)
    calls = []
    started = threading.Barrier(2)

    def slow_create_app():
        calls.append(1)
        threading.Event().wait(0.1)
        return object()

    import main

    monkeypatch.setattr(main, "create_app", slow_create_app)
    results = []

    def run():
        started.wait()
        results.append(worker.get_flask_app())

    threads = [threading.Thread(target=run) for _ in range(2)]
    for t in threads:
        t.start()
    for t in threads:
        t.join()

    assert len(calls) == 1
    assert results[0] is results[1]


class TestUploadCheckInTheQueue:
    """#523: a verdict ends the job successfully, a checker error is retried and
    leaves the file pending (download blocked), never rejected."""

    def test_rejected_video_job_succeeds_without_retry(self, video, storage):
        from models import ScanStatus

        video.scan_status = ScanStatus.pending
        db.session.commit()
        storage.iter_object_chunks.return_value = iter([b"\x89PNG\r\n\x1a\n not a video"])
        finalize_video_upload(video)

        with patch("services.scan.storage"):
            _run_worker("video")

        (job,) = [j for j in _jobs() if j["task_name"] == "process_video"]
        assert job["status"] == "succeeded"
        assert job["attempts"] == 1
        done = _reload(video)
        assert done.scan_status == ScanStatus.rejected
        assert done.scan_reason == "type_mismatch"
        assert done.processing_status == VideoProcessingStatus.failed

    def test_exhausted_video_retries_keep_the_video_pending(self, video, storage, probe):
        from models import ScanStatus

        video.scan_status = ScanStatus.pending
        db.session.commit()
        storage.iter_object_chunks.side_effect = OSError("storage down")
        finalize_video_upload(video)

        for _ in range(worker.VIDEO_MAX_RUNS):
            _run_worker("video")
            _make_due()

        done = _reload(video)
        assert done.processing_status == VideoProcessingStatus.failed
        assert done.scan_status == ScanStatus.pending

    def test_exhausted_photo_retries_keep_the_photo_pending(self, video):
        from models import ImageProcessingStatus, ScanStatus
        from services.images import enqueue_process_photo

        img = Image(
            library_id=video.library_id,
            s3_key="p.jpg",
            original_filename="p.jpg",
            content_type="image/jpeg",
            size=10,
            processing_status=ImageProcessingStatus.processing,
            scan_status=ScanStatus.pending,
        )
        db.session.add(img)
        db.session.commit()
        image_id = img.id
        assert enqueue_process_photo(image_id)

        with patch("services.images.storage") as st:
            st.get_object_bytes.side_effect = OSError("storage down")
            for _ in range(worker.PHOTO_MAX_RUNS):
                _run_worker("photo")
                _make_due()

        (job,) = [j for j in _jobs() if j["task_name"] == "process_photo"]
        assert job["status"] == "failed"
        done = db.session.get(Image, image_id)
        assert done.processing_status == ImageProcessingStatus.failed
        assert done.scan_status == ScanStatus.pending
