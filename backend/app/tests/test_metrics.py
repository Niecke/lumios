"""Tests for services/metrics.py, its call sites and gunicorn_conf.py.

Counters are process-wide, so every test reads them before and after (deltas).
"""

import io
from datetime import datetime, timedelta, timezone
from unittest.mock import patch

import pytest
from PIL import Image as PilImage
from prometheus_client import REGISTRY, CollectorRegistry
from sqlalchemy import select, text

from config import FAILED_LOGIN_MAX_ATTEMPTS
from models import (
    Library,
    Role,
    User,
    Video,
    VideoProcessingStatus,
    WorkerHeartbeat,
    db,
)
from services import metrics
from services.auth import AuthError, login_google
from services.login_protection import record_login_failure
from services.token import create_token
from services.videos import finalize_video_upload

LOGIN_URL = "/api/v1/auth/login"
IP = "203.0.113.9"


def _value(name, **labels):
    return REGISTRY.get_sample_value(name, labels) or 0


def _jpeg() -> bytes:
    buf = io.BytesIO()
    PilImage.new("RGB", (2, 2), color="red").save(buf, format="JPEG")
    return buf.getvalue()


@pytest.fixture
def photographer():
    role = db.session.execute(select(Role).where(Role.name == "photographer")).scalar_one_or_none()
    if role is None:
        role = Role(name="photographer", description="Photographer")
        db.session.add(role)
    user = User(email="photo@test.com", active=True)
    user.set_password("PhotoPass123!")
    user.roles.append(role)
    db.session.add(user)
    db.session.commit()
    return user


@pytest.fixture
def library(photographer):
    lib = Library(
        user_id=photographer.id, name="Gallery", is_private=False, public_upload_enabled=True
    )
    db.session.add(lib)
    db.session.commit()
    return lib


# ---------------------------------------------------------------------------
# Logins
# ---------------------------------------------------------------------------


class TestSeriesStartAtZero:
    """Labelled series exist from the start, so increase() sees the first event."""

    def test_login_and_upload_series_exist_before_any_event(self):
        assert REGISTRY.get_sample_value("lumios_logins_total", {"result": "locked"}) is not None
        for kind in metrics.UPLOAD_KINDS:
            for source in metrics.UPLOAD_SOURCES:
                labels = {"kind": kind, "source": source}
                assert REGISTRY.get_sample_value("lumios_uploads_total", labels) is not None
                assert REGISTRY.get_sample_value("lumios_upload_bytes_total", labels) is not None

    def test_fresh_registry_exposes_locked_logins_at_zero(self):
        from prometheus_client import Counter, generate_latest

        registry = CollectorRegistry()
        fresh = {
            "LOGINS": Counter("lumios_logins", "h", ["result"], registry=registry),
            "UPLOADS": Counter("lumios_uploads", "h", ["kind", "source"], registry=registry),
            "UPLOAD_BYTES": Counter("lumios_upload_bytes", "h", ["kind", "source"], registry=registry),
        }
        with patch.multiple(metrics, **fresh):
            metrics.init_series()
        text = generate_latest(registry).decode()
        assert 'lumios_logins_total{result="locked"} 0.0' in text
        assert 'lumios_uploads_total{kind="video",source="customer"} 0.0' in text
        assert 'lumios_upload_bytes_total{kind="image",source="photographer"} 0.0' in text

    def test_worker_creates_its_queue_failure_series(self):
        import worker

        worker.init_failure_metrics("photo")
        labels = {"queue": "photo", "task": "generate_library_cover"}
        assert REGISTRY.get_sample_value("lumios_job_failures_total", labels) is not None

    def test_default_queue_failure_series_cover_the_mail_tasks(self):
        import worker

        assert "send_registration_email" in worker.FAILURE_COUNTED_TASKS["default"]
        worker.init_failure_metrics("default")
        labels = {"queue": "default", "task": "send_registration_email"}
        assert REGISTRY.get_sample_value("lumios_job_failures_total", labels) is not None


class TestLogins:
    def test_api_login_success(self, client, regular_user):
        before = _value("lumios_logins_total", result="success")
        res = client.post(LOGIN_URL, json={"email": "user@test.com", "password": "UserPass123!"})
        assert res.status_code == 200
        assert _value("lumios_logins_total", result="success") == before + 1

    def test_api_login_failure(self, client, regular_user):
        before = _value("lumios_logins_total", result="failure")
        res = client.post(LOGIN_URL, json={"email": "user@test.com", "password": "wrong"})
        assert res.status_code == 401
        assert _value("lumios_logins_total", result="failure") == before + 1

    def test_template_login_counts_too(self, client, regular_user):
        before = _value("lumios_logins_total", result="failure")
        client.post("/login", data={"email": "user@test.com", "password": "wrong"})
        assert _value("lumios_logins_total", result="failure") == before + 1

    def test_inactive_account_is_a_failure(self, client, inactive_user):
        before = _value("lumios_logins_total", result="failure")
        res = client.post(
            LOGIN_URL, json={"email": "inactive@test.com", "password": "InactivePass123!"}
        )
        assert res.status_code == 403
        assert _value("lumios_logins_total", result="failure") == before + 1

    def test_blocked_ip_counts_locked_and_one_lockout(self, client, regular_user):
        locked = _value("lumios_logins_total", result="locked")
        failures = _value("lumios_logins_total", result="failure")
        lockouts = _value("lumios_login_lockouts_total")

        for _ in range(FAILED_LOGIN_MAX_ATTEMPTS):
            client.post(LOGIN_URL, json={"email": "user@test.com", "password": "wrong"})
        res = client.post(LOGIN_URL, json={"email": "user@test.com", "password": "UserPass123!"})

        assert res.status_code == 429
        assert _value("lumios_logins_total", result="failure") == failures + FAILED_LOGIN_MAX_ATTEMPTS
        assert _value("lumios_logins_total", result="locked") == locked + 1
        assert _value("lumios_login_lockouts_total") == lockouts + 1

    def test_lockout_counted_once_at_threshold_in_memory(self):
        before = _value("lumios_login_lockouts_total")
        with patch("services.login_protection.get_redis", return_value=None):
            for _ in range(FAILED_LOGIN_MAX_ATTEMPTS + 2):
                record_login_failure(IP)
        assert _value("lumios_login_lockouts_total") == before + 1

    def test_lockout_counted_once_at_threshold_with_redis(self):
        class FakeRedis:
            n = 0

            def incr(self, key):
                self.n += 1
                return self.n

            def expire(self, *a, **kw):
                pass

        before = _value("lumios_login_lockouts_total")
        with patch("services.login_protection.get_redis", return_value=FakeRedis()):
            for _ in range(FAILED_LOGIN_MAX_ATTEMPTS + 2):
                record_login_failure(IP)
        assert _value("lumios_login_lockouts_total") == before + 1

    def test_google_login_success_and_failure(self):
        user = User(email="g@test.com", active=True, account_type="google", auth_string="sub-1")
        db.session.add(user)
        db.session.commit()
        success = _value("lumios_logins_total", result="success")
        failure = _value("lumios_logins_total", result="failure")

        login_google({"email": "g@test.com", "sub": "sub-1"})
        with pytest.raises(AuthError):
            login_google({"email": "g@test.com", "sub": "other"})

        assert _value("lumios_logins_total", result="success") == success + 1
        assert _value("lumios_logins_total", result="failure") == failure + 1

    def test_record_login_never_raises(self):
        with patch.object(metrics.LOGINS, "labels", side_effect=RuntimeError("boom")):
            metrics.record_login("success")


# ---------------------------------------------------------------------------
# Uploads and share link views
# ---------------------------------------------------------------------------


class TestUploads:
    @patch("services.images.storage")
    def test_photographer_image_upload(self, _storage, client, photographer, library):
        labels = {"kind": "image", "source": "photographer"}
        uploads = _value("lumios_uploads_total", **labels)
        size = _value("lumios_upload_bytes_total", **labels)
        token = create_token(photographer.id, photographer.email, ["photographer"])

        res = client.post(
            f"/api/v1/libraries/{library.id}/images",
            data={"file": (io.BytesIO(_jpeg()), "a.jpg", "image/jpeg")},
            headers={"Authorization": f"Bearer {token}"},
            content_type="multipart/form-data",
        )

        assert res.status_code == 201
        assert _value("lumios_uploads_total", **labels) == uploads + 1
        assert _value("lumios_upload_bytes_total", **labels) == size + res.get_json()["size"]

    @patch("services.images.storage")
    def test_customer_image_upload(self, _storage, client, library):
        labels = {"kind": "image", "source": "customer"}
        before = _value("lumios_uploads_total", **labels)

        res = client.post(
            f"/api/v1/public/libraries/{library.uuid}/images",
            data={"file": (io.BytesIO(_jpeg()), "a.jpg", "image/jpeg")},
            content_type="multipart/form-data",
        )

        assert res.status_code == 201
        assert _value("lumios_uploads_total", **labels) == before + 1

    @patch("services.images.storage")
    def test_rejected_upload_is_not_counted(self, _storage, client, library):
        before = _value("lumios_uploads_total", kind="image", source="customer")
        res = client.post(
            f"/api/v1/public/libraries/{library.uuid}/images",
            data={"file": (io.BytesIO(b"not an image"), "a.jpg", "image/jpeg")},
            content_type="multipart/form-data",
        )
        assert res.status_code == 415
        assert _value("lumios_uploads_total", kind="image", source="customer") == before

    @pytest.mark.parametrize("is_external,source", [(False, "photographer"), (True, "customer")])
    def test_video_finalize(self, library, is_external, source):
        video = Video(
            uuid="22222222-2222-2222-2222-22222222222" + ("1" if is_external else "2"),
            library_id=library.id,
            s3_key="v.mp4",
            original_filename="v.mp4",
            content_type="video/mp4",
            size=4096,
            is_external=is_external,
            processing_status=VideoProcessingStatus.uploading,
        )
        db.session.add(video)
        db.session.commit()
        labels = {"kind": "video", "source": source}
        uploads = _value("lumios_uploads_total", **labels)
        size = _value("lumios_upload_bytes_total", **labels)

        with patch("services.videos.storage") as st:
            st.get_object_size.return_value = 4096
            finalize_video_upload(video)

        assert _value("lumios_uploads_total", **labels) == uploads + 1
        assert _value("lumios_upload_bytes_total", **labels) == size + 4096

    def test_video_missing_in_storage_is_not_counted(self, library):
        video = Video(
            uuid="33333333-3333-3333-3333-333333333333",
            library_id=library.id,
            s3_key="v.mp4",
            original_filename="v.mp4",
            content_type="video/mp4",
            size=4096,
            processing_status=VideoProcessingStatus.uploading,
        )
        db.session.add(video)
        db.session.commit()
        before = _value("lumios_uploads_total", kind="video", source="photographer")

        with patch("services.videos.storage") as st:
            st.get_object_size.return_value = None
            with pytest.raises(ValueError):
                finalize_video_upload(video)

        assert _value("lumios_uploads_total", kind="video", source="photographer") == before


    def test_concurrent_second_finalize_is_not_counted(self, library):
        from procrastinate.exceptions import AlreadyEnqueued

        video = Video(
            uuid="44444444-4444-4444-4444-444444444444",
            library_id=library.id,
            s3_key="v.mp4",
            original_filename="v.mp4",
            content_type="video/mp4",
            size=4096,
            processing_status=VideoProcessingStatus.uploading,
        )
        db.session.add(video)
        db.session.commit()
        labels = {"kind": "video", "source": "photographer"}
        uploads = _value("lumios_uploads_total", **labels)
        size = _value("lumios_upload_bytes_total", **labels)

        with (
            patch("services.videos.storage") as st,
            patch("worker.process_video_task.configure") as configure,
        ):
            st.get_object_size.return_value = 4096
            configure.return_value.defer.side_effect = AlreadyEnqueued("queued")
            finalize_video_upload(video)

        assert _value("lumios_uploads_total", **labels) == uploads
        assert _value("lumios_upload_bytes_total", **labels) == size


class TestShareLinkViews:
    def test_view_is_counted(self, client, library):
        before = _value("lumios_share_link_views_total")
        assert client.get(f"/api/v1/public/libraries/{library.uuid}").status_code == 200
        assert _value("lumios_share_link_views_total") == before + 1

    def test_cached_view_is_counted(self, client, library):
        cached = {"library": {"uuid": library.uuid}, "media": []}
        before = _value("lumios_share_link_views_total")
        with patch("blueprints.api.public.cache_get", return_value=cached):
            assert client.get(f"/api/v1/public/libraries/{library.uuid}").status_code == 200
        assert _value("lumios_share_link_views_total") == before + 1

    def test_upload_poll_is_not_counted(self, client, library):
        before = _value("lumios_share_link_views_total")
        assert client.get(f"/api/v1/public/libraries/{library.uuid}?poll=1").status_code == 200
        cached = {"library": {"uuid": library.uuid}, "media": []}
        with patch("blueprints.api.public.cache_get", return_value=cached):
            assert client.get(f"/api/v1/public/libraries/{library.uuid}?poll=1").status_code == 200
        assert _value("lumios_share_link_views_total") == before

    def test_failed_commit_is_not_counted(self, client, library):
        before = _value("lumios_share_link_views_total")
        with patch("blueprints.api.public.db.session.commit", side_effect=RuntimeError("db down")):
            with pytest.raises(RuntimeError):
                client.get(f"/api/v1/public/libraries/{library.uuid}")
        assert _value("lumios_share_link_views_total") == before

    def test_second_page_is_not_counted(self, client, library):
        before = _value("lumios_share_link_views_total")
        assert client.get(f"/api/v1/public/libraries/{library.uuid}?page=2").status_code == 200
        assert _value("lumios_share_link_views_total") == before

    def test_unknown_library_is_not_counted(self, client):
        before = _value("lumios_share_link_views_total")
        res = client.get("/api/v1/public/libraries/00000000-0000-0000-0000-000000000000")
        assert res.status_code == 404
        assert _value("lumios_share_link_views_total") == before


def test_flask_app_serves_no_metrics(client):
    assert client.get("/metrics").status_code == 404


# ---------------------------------------------------------------------------
# Queue collector
# ---------------------------------------------------------------------------


def _insert_job(queue, status, task="send_registration_email", deferred_ago=None):
    job_id = db.session.execute(
        text(
            "INSERT INTO procrastinate_jobs (queue_name, task_name, status, args) "
            "VALUES (:q, :t, CAST(:s AS procrastinate_job_status), '{}'::jsonb) RETURNING id"
        ),
        {"q": queue, "t": task, "s": status},
    ).scalar_one()
    if deferred_ago is not None:
        # The insert trigger writes a 'deferred' event; move it into the past
        db.session.execute(
            text("UPDATE procrastinate_events SET at = :at WHERE job_id = :id AND type = 'deferred'"),
            {"at": datetime.now(timezone.utc) - timedelta(seconds=deferred_ago), "id": job_id},
        )
    db.session.commit()
    return job_id


def _collect(collector):
    registry = CollectorRegistry()
    registry.register(collector)
    return registry


class TestQueueCollector:
    def test_jobs_age_and_pods(self, app):
        _insert_job("default", "todo", deferred_ago=120)
        _insert_job("default", "todo", deferred_ago=10)
        _insert_job("video", "failed", task="process_video")
        db.session.add(
            WorkerHeartbeat(
                hostname="worker-default-0",
                queue_name="default",
                started_at=datetime.now(timezone.utc),
                last_heartbeat=datetime.now(timezone.utc),
            )
        )
        db.session.commit()

        registry = _collect(metrics.QueueCollector(app_factory=lambda: app))

        def get(name, **labels):
            return registry.get_sample_value(name, labels)

        assert get("lumios_jobs", queue="default", state="todo") == 2
        assert get("lumios_jobs", queue="video", state="failed") == 1
        assert get("lumios_jobs", queue="photo", state="succeeded") == 0
        assert get("lumios_job_oldest_queued_age_seconds", queue="default") >= 120
        assert get("lumios_job_oldest_queued_age_seconds", queue="video") == 0
        assert get("lumios_worker_pods_alive", queue="default") == 1
        assert get("lumios_worker_pods_alive", queue="video") == 0

    def test_result_is_cached(self, app):
        collector = metrics.QueueCollector(app_factory=lambda: app)
        registry = _collect(collector)
        assert registry.get_sample_value("lumios_jobs", {"queue": "default", "state": "todo"}) == 0

        _insert_job("default", "todo")

        # Within the cache window the database is not read again
        assert registry.get_sample_value("lumios_jobs", {"queue": "default", "state": "todo"}) == 0
        collector._cached_at -= metrics.QUEUE_METRICS_CACHE_SECONDS
        assert registry.get_sample_value("lumios_jobs", {"queue": "default", "state": "todo"}) == 1

    def test_database_error_yields_nothing(self, app):
        collector = metrics.QueueCollector(app_factory=lambda: app)
        with patch("services.workers.queue_metrics", side_effect=RuntimeError("db down")):
            assert list(collector.collect()) == []

    def test_failure_is_cached_and_traceback_logged_once(self, app):
        collector = metrics.QueueCollector(app_factory=lambda: app)
        with (
            patch("services.workers.queue_metrics", side_effect=RuntimeError("db down")) as qm,
            patch.object(metrics, "logger") as log,
        ):
            assert list(collector.collect()) == []
            # Within the cache window the failure is not retried
            assert list(collector.collect()) == []
            assert qm.call_count == 1
            collector._cached_at -= metrics.QUEUE_METRICS_CACHE_SECONDS
            assert list(collector.collect()) == []
            assert qm.call_count == 2
        assert log.warning.call_count == 2
        assert log.warning.call_args_list[0].kwargs.get("exc_info") is True
        assert "exc_info" not in log.warning.call_args_list[1].kwargs

        # Recovers on the next read after the window
        collector._cached_at -= metrics.QUEUE_METRICS_CACHE_SECONDS
        registry = _collect(collector)
        assert registry.get_sample_value("lumios_jobs", {"queue": "default", "state": "todo"}) == 0
        assert collector._failing is False

    def test_labels_carry_no_personal_data(self, app):
        _insert_job("default", "todo")
        registry = _collect(metrics.QueueCollector(app_factory=lambda: app))
        labels = {
            name
            for family in registry.collect()
            for sample in family.samples
            for name in sample.labels
        }
        assert labels == {"queue", "state"}


# ---------------------------------------------------------------------------
# Gunicorn hooks
# ---------------------------------------------------------------------------


class _Log:
    def __init__(self):
        self.messages = []

    def info(self, msg, *args):
        self.messages.append(("info", msg % args))

    def warning(self, msg, *args):
        self.messages.append(("warning", msg % args))


class TestGunicornConf:
    def test_child_exit_marks_process_dead(self, monkeypatch, tmp_path):
        import gunicorn_conf

        monkeypatch.setenv("PROMETHEUS_MULTIPROC_DIR", str(tmp_path))
        worker = type("W", (), {"pid": 4242})()
        with patch.object(gunicorn_conf.multiprocess, "mark_process_dead") as dead:
            gunicorn_conf.child_exit(None, worker)
        dead.assert_called_once_with(4242)

    def test_when_ready_starts_server_with_multiprocess_registry(self, monkeypatch, tmp_path):
        import gunicorn_conf

        monkeypatch.setenv("PROMETHEUS_MULTIPROC_DIR", str(tmp_path))
        monkeypatch.setenv("METRICS_PORT", "19191")
        server = type("S", (), {"log": _Log()})()
        with patch.object(gunicorn_conf, "start_http_server") as start:
            gunicorn_conf.when_ready(server)
        assert start.call_args.args == (19191,)
        assert isinstance(start.call_args.kwargs["registry"], CollectorRegistry)

    def test_when_ready_port_in_use_is_logged_not_raised(self, monkeypatch, tmp_path):
        import gunicorn_conf

        monkeypatch.setenv("PROMETHEUS_MULTIPROC_DIR", str(tmp_path))
        server = type("S", (), {"log": _Log()})()
        with patch.object(gunicorn_conf, "start_http_server", side_effect=OSError("in use")):
            gunicorn_conf.when_ready(server)
        assert server.log.messages[0][0] == "warning"
