"""Prometheus metrics of the backend and the worker pods.

All metric objects live here, so call sites only import and count. The metrics
are served on their own port (``METRICS_PORT``, default 9090) that no Ingress
routes; the Flask app has no ``/metrics`` route.

- Backend (Gunicorn): ``PROMETHEUS_MULTIPROC_DIR`` is set by entrypoint.py, so every
  Gunicorn worker writes its counters to that directory and the HTTP server in the
  master (gunicorn_conf.py) sums them. Only Counters are used in the request path:
  Info and Enum do not work in multiprocess mode.
- Worker pods: single process, default registry, started by entrypoint.py. The
  ``worker-default`` pod also registers ``QueueCollector`` for the queue gauges.

No label ever carries personal data (IP, email, library uuid, user id).
"""

import logging
import os
import threading
import time

from datetime import datetime, timezone

from prometheus_client import (
    REGISTRY,
    Counter,
    start_http_server,
)
from prometheus_client.core import GaugeMetricFamily

logger = logging.getLogger(__name__)

METRICS_PORT = int(os.environ.get("METRICS_PORT", "9090"))

LOGIN_RESULTS = ("success", "failure", "locked")
UPLOAD_KINDS = ("image", "video")
UPLOAD_SOURCES = ("photographer", "customer")

LOGINS = Counter(
    "lumios_logins",
    "Login attempts (password and Google) by result; locked = refused while the client IP is blocked",
    ["result"],
)
LOGIN_LOCKOUTS = Counter(
    "lumios_login_lockouts",
    "Client IPs that reached FAILED_LOGIN_MAX_ATTEMPTS and were blocked",
)
UPLOADS = Counter(
    "lumios_uploads",
    "Stored image uploads and finalized video uploads",
    ["kind", "source"],
)
UPLOAD_BYTES = Counter(
    "lumios_upload_bytes",
    "Bytes of stored image uploads and finalized video uploads (videos: size declared at init)",
    ["kind", "source"],
)
SHARE_LINK_VIEWS = Counter(
    "lumios_share_link_views",
    "Views of a public library through its share link (first page only)",
)
JOB_FAILURES = Counter(
    "lumios_job_failures",
    "Background job runs that raised",
    ["queue", "task"],
)


def init_series() -> None:
    """Create every known login and upload series at 0 (run at import).

    Labelled series exist only after their first ``.labels()`` call, so without this
    the first event after a restart has no earlier sample and ``increase()`` /
    ``rate()`` alerts miss it. In multiprocess mode this writes zero samples.
    """
    for result in LOGIN_RESULTS:
        LOGINS.labels(result)
    for kind in UPLOAD_KINDS:
        for source in UPLOAD_SOURCES:
            UPLOADS.labels(kind, source)
            UPLOAD_BYTES.labels(kind, source)


init_series()


def record_login(result: str) -> None:
    """Count one login attempt; never raises."""
    try:
        LOGINS.labels(result).inc()
    except Exception:
        logger.warning("Could not count login %r", result, exc_info=True)


def record_login_lockout() -> None:
    try:
        LOGIN_LOCKOUTS.inc()
    except Exception:
        logger.warning("Could not count a login lockout", exc_info=True)


def record_upload(kind: str, source: str, size: int | None) -> None:
    """Count one stored upload and its bytes; never raises."""
    try:
        UPLOADS.labels(kind, source).inc()
        if size:
            UPLOAD_BYTES.labels(kind, source).inc(size)
    except Exception:
        logger.warning("Could not count a %s upload", kind, exc_info=True)


def record_share_link_view() -> None:
    try:
        SHARE_LINK_VIEWS.inc()
    except Exception:
        logger.warning("Could not count a share link view", exc_info=True)


def record_job_failure(queue: str, task: str) -> None:
    try:
        JOB_FAILURES.labels(queue, task).inc()
    except Exception:
        logger.warning("Could not count a failure of %s", task, exc_info=True)


def init_job_failure_series(queue: str, tasks) -> None:
    """Create the ``lumios_job_failures_total{queue,task}`` series of ``tasks`` at 0.

    Called once by a worker pod for its own queue, so the first failure after a
    restart is an increase from 0 that ``increase()`` / ``rate()`` can see.
    """
    for task in tasks:
        JOB_FAILURES.labels(queue, task)


def start_metrics_server(port: int = METRICS_PORT, registry=None):
    """Serve /metrics on ``port`` in a daemon thread; returns the server (call ``shutdown()``)."""
    server, _thread = start_http_server(port, registry=registry or REGISTRY)
    return server


# -- queue gauges (worker-default pod only) ----------------------------------

QUEUE_METRICS_CACHE_SECONDS = 15
JOB_STATES = ("todo", "doing", "failed", "succeeded", "cancelled", "aborted")


def _default_app():
    from worker import get_flask_app

    return get_flask_app()


class QueueCollector:
    """Job counts, oldest queued age and alive pods per queue, read from the database.

    The result is cached for ``QUEUE_METRICS_CACHE_SECONDS``, so frequent scrapes
    do not load the database. On a database error nothing is yielded, and the
    failure is cached for the same time.
    """

    def __init__(self, app_factory=_default_app, cache_seconds: float = QUEUE_METRICS_CACHE_SECONDS):
        self._app_factory = app_factory
        self._cache_seconds = cache_seconds
        self._lock = threading.Lock()
        self._cached: dict | None = None
        self._cached_at = 0.0
        self._failing = False

    def _read(self) -> dict:
        from models import db
        from services.workers import queue_metrics

        with self._app_factory().app_context():
            try:
                return queue_metrics(datetime.now(timezone.utc))
            finally:
                db.session.remove()

    def _data(self) -> dict | None:
        with self._lock:
            now = time.monotonic()
            if self._cached_at and now - self._cached_at < self._cache_seconds:
                return self._cached
            try:
                self._cached = self._read()
                self._failing = False
            except Exception:
                # A failure is cached as well, so a missing schema (first install) is not
                # queried and logged on every scrape; the traceback only once per outage.
                if self._failing:
                    logger.warning("Could not read the queue metrics (still failing)")
                else:
                    logger.warning("Could not read the queue metrics", exc_info=True)
                self._failing = True
                self._cached = None
            self._cached_at = now
            return self._cached

    def describe(self):
        # No describe: collect() would run a query when the collector is registered.
        return []

    def collect(self):
        data = self._data()
        if data is None:
            return
        jobs = GaugeMetricFamily(
            "lumios_jobs", "Background jobs by queue and state", labels=["queue", "state"]
        )
        oldest = GaugeMetricFamily(
            "lumios_job_oldest_queued_age_seconds",
            "Seconds the oldest waiting job of a queue has been waiting (0 when none waits)",
            labels=["queue"],
        )
        alive = GaugeMetricFamily(
            "lumios_worker_pods_alive",
            "Worker pods of a queue with a recent heartbeat",
            labels=["queue"],
        )
        for queue, entry in data.items():
            for state in JOB_STATES:
                jobs.add_metric([queue, state], entry["jobs"].get(state, 0))
            oldest.add_metric([queue], entry["oldest_queued_age"] or 0)
            alive.add_metric([queue], entry["alive"])
        yield jobs
        yield oldest
        yield alive
