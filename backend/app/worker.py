"""Background worker: Procrastinate app, queues and task definitions.

Jobs live in PostgreSQL, so they survive a restart of the backend or a worker.
Each pipeline is its own queue with its own worker Deployment (entrypoint.py
worker --queue <name>), so heavy work cannot starve light work:

    default  short jobs (mail, ...)
    video    ffmpeg probing and thumbnail extraction, one job at a time
    photo    image jobs: thumbnail + watermarked preview of each uploaded photo
             (process_photo), watermark runs over a library
             (apply_library_watermark) and library covers
    export   GDPR exports: hours of streaming, small memory, so a long export
             never holds back the photo jobs
"""

import asyncio
import atexit
import logging
import re
import socket
import threading
import time

from datetime import datetime, timedelta, timezone

from services.metrics import init_job_failure_series, record_job_failure
from services.schema import schema_status
from services.worker_probe import ProbeState, start_probe_server  # noqa: F401  (entrypoint.py uses worker.start_probe_server)
from procrastinate import App, PsycopgConnector, RetryStrategy
from procrastinate.jobs import Status
from sqlalchemy import delete

from config import (
    POSTGRES_DB,
    POSTGRES_HOST,
    POSTGRES_PASSWORD,
    POSTGRES_PORT,
    POSTGRES_USER,
    WORKER_JOB_RETENTION_DAYS,
)

logger = logging.getLogger(__name__)

QUEUE_DEFAULT = "default"
QUEUE_VIDEO = "video"
QUEUE_PHOTO = "photo"
QUEUE_EXPORT = "export"
QUEUES = (QUEUE_DEFAULT, QUEUE_VIDEO, QUEUE_PHOTO, QUEUE_EXPORT)

# Total runs of a video job, the first one included
VIDEO_MAX_RUNS = 3
# Procrastinate counts retries in job.attempts (0 on the first run)
VIDEO_RETRY = RetryStrategy(max_attempts=VIDEO_MAX_RUNS - 1, wait=5, exponential_wait=2)

# Total runs of a photo preview job (and of a watermark fan-out), the first one included
PHOTO_MAX_RUNS = 3
PHOTO_RETRY = RetryStrategy(max_attempts=PHOTO_MAX_RUNS - 1, wait=5, exponential_wait=2)

# Total runs of a library cover job, the first one included
COVER_MAX_RUNS = 3
COVER_RETRY = RetryStrategy(max_attempts=COVER_MAX_RUNS - 1, wait=5, exponential_wait=2)

class WorkerStalled(RuntimeError):
    """A job's worker died mid-run (passed to the retry policy by recover_stalled_jobs)."""


# Total runs of a GDPR export job, the first one included
GDPR_EXPORT_MAX_RUNS = 3
# Total runs while the earlier ones were only cut off by a dead worker: a large
# export outlasts the pod's grace period, so every worker rollout kills it, and
# that must not use up the runs meant for real errors. Still bounded, so an
# export that OOMs the pod every time ends failed.
GDPR_EXPORT_MAX_STALLED_RUNS = 8


class GdprExportRetryStrategy(RetryStrategy):
    """Backoff for GDPR exports, except when the user is gone for good."""

    def get_retry_decision(self, *, exception, job):
        from services.gdpr_export import GdprExportUserMissing

        if isinstance(exception, GdprExportUserMissing):
            return None
        if isinstance(exception, WorkerStalled):
            return _GDPR_EXPORT_STALLED_RETRY.get_retry_decision(exception=exception, job=job)
        return super().get_retry_decision(exception=exception, job=job)


_GDPR_EXPORT_STALLED_RETRY = RetryStrategy(
    max_attempts=GDPR_EXPORT_MAX_STALLED_RUNS - 1, wait=5, exponential_wait=2
)


GDPR_EXPORT_RETRY = GdprExportRetryStrategy(
    max_attempts=GDPR_EXPORT_MAX_RUNS - 1, wait=5, exponential_wait=2
)

# Total runs of a mail job, the first one included
MAIL_MAX_RUNS = 3


class MailRetryStrategy(RetryStrategy):
    """Backoff for mail jobs, except when Brevo refuses the mail for good."""

    def get_retry_decision(self, *, exception, job):
        from services.mail import PermanentMailError

        if isinstance(exception, PermanentMailError):
            return None
        return super().get_retry_decision(exception=exception, job=job)


MAIL_RETRY = MailRetryStrategy(max_attempts=MAIL_MAX_RUNS - 1, wait=5, exponential_wait=2)

worker_app = App(
    connector=PsycopgConnector(
        kwargs={
            "host": POSTGRES_HOST,
            "port": POSTGRES_PORT,
            "user": POSTGRES_USER,
            "password": POSTGRES_PASSWORD,
            "dbname": POSTGRES_DB,
        },
        min_size=1,
        max_size=10,
    ),
    import_paths=["worker"],
)

# Error text shown on the admin Workers page: one short line, no URLs, paths or keys
ERROR_MAX_LENGTH = 200

# Port of the probe server (/live, /ready); only the kubelet reaches it
WORKER_PROBE_PORT = 8081
HEARTBEAT_INTERVAL_SECONDS = 10
# Rows of pods that are gone for good (new pod names on every rollout) are dropped after this
HEARTBEAT_PRUNE_SECONDS = 24 * 3600

_flask_app = None
# The metrics server thread (QueueCollector) and the main thread may both ask for the app
_flask_app_lock = threading.Lock()


def get_flask_app():
    """The Flask app jobs run in (database session, config); built once per process."""
    global _flask_app
    if _flask_app is None:
        with _flask_app_lock:
            if _flask_app is None:
                from main import create_app

                _flask_app = create_app()
    return _flask_app


def open_for_defer() -> None:
    """Open the sync connection pool of this process; a no-op once open.

    Inside a worker (a job that queues another job, e.g. process_photo queuing
    the cover) the app is already open asynchronously and defers go through
    that pool; opening it synchronously there would raise NotImplementedError.
    """
    if getattr(worker_app.connector, "_async_pool", None) is not None:
        return
    worker_app.open()


def close_worker_app() -> None:
    """Close the sync connection pool opened by open_for_defer(); safe to call repeatedly.

    An open psycopg_pool.ConnectionPool that is garbage collected during interpreter
    shutdown fails with PythonFinalizationError, so it is closed explicitly. The sync
    connector is closed directly: PsycopgConnector.close() raises NotImplementedError
    once the async pool was used. open_for_defer() creates a fresh pool afterwards.
    """
    connector = worker_app.connector
    sync_connector = getattr(connector, "_sync_connector", None)
    if sync_connector is None:
        return
    try:
        sync_connector.close()
    finally:
        connector._sync_connector = None


atexit.register(close_worker_app)


def summarize_error(exc: BaseException) -> str:
    """One truncated line of an exception, safe to show to admins."""
    lines = [line for line in str(exc).splitlines() if line.strip()]
    text = f"{type(exc).__name__}: {lines[-1].strip() if lines else ''}"
    text = re.sub(r"\w+://\S+", "<url>", text)
    text = " ".join("<path>" if "/" in word else word for word in text.split())
    return text[:ERROR_MAX_LENGTH]


def record_job_error(job_id: int, queue_name: str, task_name: str, message: str) -> None:
    """Remember the last error of a job for the admin Workers page (runs in an app context)."""
    from models import WorkerJobError, db

    try:
        row = db.session.get(WorkerJobError, job_id)
        if row is None:
            row = WorkerJobError(job_id=job_id)
            db.session.add(row)
        row.queue_name = queue_name
        row.task_name = task_name
        row.error_message = message[:ERROR_MAX_LENGTH]
        row.created_at = datetime.now(timezone.utc)
        db.session.commit()
    except Exception:
        db.session.rollback()
        logger.exception("Could not record the error of job %s", job_id)


def clear_job_error(job_id: int) -> None:
    from models import WorkerJobError, db

    try:
        db.session.execute(delete(WorkerJobError).where(WorkerJobError.job_id == job_id))
        db.session.commit()
    except Exception:
        db.session.rollback()
        logger.exception("Could not clear the error of job %s", job_id)


def beat_heartbeat(queue_name: str, hostname: str, started_at: datetime) -> None:
    """Upsert this pod's row in worker_heartbeats (runs in an app context)."""
    from models import WorkerHeartbeat, db

    try:
        row = db.session.get(WorkerHeartbeat, hostname)
        if row is None:
            row = WorkerHeartbeat(hostname=hostname, started_at=started_at)
            db.session.add(row)
        row.queue_name = queue_name
        now = datetime.now(timezone.utc)
        row.last_heartbeat = now
        db.session.execute(
            delete(WorkerHeartbeat).where(
                WorkerHeartbeat.last_heartbeat
                < now - timedelta(seconds=HEARTBEAT_PRUNE_SECONDS)
            )
        )
        db.session.commit()
    except Exception:
        db.session.rollback()
        logger.exception("Could not write the heartbeat of %s", hostname)
    finally:
        db.session.remove()


def remove_heartbeat(hostname: str) -> None:
    from models import WorkerHeartbeat, db

    try:
        db.session.execute(
            delete(WorkerHeartbeat).where(WorkerHeartbeat.hostname == hostname)
        )
        db.session.commit()
    except Exception:
        db.session.rollback()
        logger.exception("Could not remove the heartbeat of %s", hostname)
    finally:
        db.session.remove()


def start_heartbeat(queue_name: str) -> tuple[threading.Event, threading.Thread]:
    """Write a heartbeat for this pod every few seconds until the returned event is set."""
    hostname = socket.gethostname()
    started_at = datetime.now(timezone.utc)
    stop = threading.Event()
    flask_app = get_flask_app()

    def loop() -> None:
        with flask_app.app_context():
            while True:
                beat_heartbeat(queue_name, hostname, started_at)
                if stop.wait(HEARTBEAT_INTERVAL_SECONDS):
                    break
            remove_heartbeat(hostname)

    thread = threading.Thread(target=loop, name="worker-heartbeat", daemon=True)
    thread.start()
    return stop, thread


@worker_app.task(
    queue=QUEUE_VIDEO,
    name="process_video",
    retry=VIDEO_RETRY,
    pass_context=True,
)
def process_video_task(context, video_uuid: str) -> None:
    """Probe a finalized video and extract its thumbnail.

    Errors propagate so Procrastinate retries with backoff; after the last run
    the job stays in status ``failed`` (the dead letter) and the video is marked
    failed, so the photographer sees it instead of an eternal "processing".
    """
    from models import Video, VideoProcessingStatus, db
    from services.videos import process_video
    from sqlalchemy import select

    with get_flask_app().app_context():
        try:
            process_video(video_uuid)
            clear_job_error(context.job.id)
        except Exception as exc:
            db.session.rollback()
            record_job_error(
                context.job.id, QUEUE_VIDEO, "process_video", summarize_error(exc)
            )
            record_job_failure(QUEUE_VIDEO, "process_video")
            if context.job.attempts >= VIDEO_MAX_RUNS - 1:
                video = db.session.execute(
                    select(Video).where(Video.uuid == video_uuid)
                ).scalar_one_or_none()
                if video is not None:
                    video.processing_status = VideoProcessingStatus.failed
                    db.session.commit()
                logger.error("Video job %s exhausted its retries", video_uuid)
            raise
        finally:
            db.session.remove()


@worker_app.task(
    queue=QUEUE_PHOTO,
    name="process_photo",
    retry=PHOTO_RETRY,
    pass_context=True,
)
def process_photo_task(
    context, image_id: int, run_id: str | None = None, library_id: int | None = None
) -> None:
    """Build the thumbnail and the watermarked preview of an uploaded photo.

    ``run_id`` is set when the job belongs to a watermark run; the run counts
    the job once, at its final outcome. ``library_id`` comes with the run jobs,
    so the count does not depend on the image row (None in jobs queued before
    it existed: then the library is looked up from the image). Errors propagate so Procrastinate
    retries with backoff; after the last run the job stays ``failed`` and the
    image is marked failed (outside a run, see services.images.mark_photo_failed).
    """
    from models import db
    from services.images import mark_photo_failed, process_photo, record_watermark_run_result

    with get_flask_app().app_context():
        try:
            process_photo(image_id, run_id=run_id)
            clear_job_error(context.job.id)
            if run_id is not None:
                run_library_id = library_id
                if run_library_id is None:
                    from models import Image

                    image = db.session.get(Image, image_id)
                    run_library_id = image.library_id if image is not None else None
                if run_library_id is not None:
                    record_watermark_run_result(run_library_id, run_id, ok=True)
        except Exception as exc:
            db.session.rollback()
            record_job_error(
                context.job.id, QUEUE_PHOTO, "process_photo", summarize_error(exc)
            )
            record_job_failure(QUEUE_PHOTO, "process_photo")
            if context.job.attempts >= PHOTO_MAX_RUNS - 1:
                try:
                    mark_photo_failed(image_id, run_id, library_id)
                except Exception:
                    db.session.rollback()
                    logger.exception("Could not mark image %s as failed", image_id)
                logger.error("Photo job for image %s exhausted its retries", image_id)
            raise
        finally:
            db.session.remove()


@worker_app.task(
    queue=QUEUE_PHOTO,
    name="apply_library_watermark",
    retry=PHOTO_RETRY,
    pass_context=True,
)
def apply_library_watermark_task(context, library_id: int, run_id: str) -> None:
    """Queue one process_photo job per photo of a library for a watermark run."""
    from models import db
    from services.images import abort_watermark_run, apply_library_watermark

    with get_flask_app().app_context():
        try:
            apply_library_watermark(library_id, run_id)
            clear_job_error(context.job.id)
        except Exception as exc:
            db.session.rollback()
            record_job_error(
                context.job.id, QUEUE_PHOTO, "apply_library_watermark", summarize_error(exc)
            )
            record_job_failure(QUEUE_PHOTO, "apply_library_watermark")
            if context.job.attempts >= PHOTO_MAX_RUNS - 1:
                try:
                    abort_watermark_run(library_id, run_id)
                except Exception:
                    db.session.rollback()
                    logger.exception("Could not end the watermark run of library %s", library_id)
            raise
        finally:
            db.session.remove()


@worker_app.task(
    queue=QUEUE_PHOTO,
    name="generate_library_cover",
    retry=COVER_RETRY,
    pass_context=True,
)
def generate_library_cover_task(context, library_id: int) -> None:
    """Build the cover image of a library from its watermarked previews.

    Errors propagate so Procrastinate retries with backoff; after the last run
    the library keeps its old cover (or the placeholder).
    """
    from models import db
    from services.covers import generate_library_cover

    with get_flask_app().app_context():
        try:
            generate_library_cover(library_id)
            clear_job_error(context.job.id)
        except Exception as exc:
            db.session.rollback()
            record_job_error(
                context.job.id, QUEUE_PHOTO, "generate_library_cover", summarize_error(exc)
            )
            record_job_failure(QUEUE_PHOTO, "generate_library_cover")
            logger.error(
                "Cover job for library %s failed in run %d: %s",
                library_id,
                context.job.attempts + 1,
                type(exc).__name__,
            )
            raise
        finally:
            db.session.remove()


@worker_app.task(
    queue=QUEUE_EXPORT,
    name="gdpr_export",
    retry=GDPR_EXPORT_RETRY,
    pass_context=True,
)
def gdpr_export_task(context, user_id: int, admin_id: int, key_prefix: str) -> None:
    """Stream the GDPR export ZIPs of a user to ``<key_prefix>-partNN.zip``.

    Errors propagate so Procrastinate retries with backoff; a retry overwrites
    the same keys, and the audit row is only written after a successful upload.
    """
    from models import db
    from services.gdpr_export import run_gdpr_export

    with get_flask_app().app_context():
        try:
            run_gdpr_export(user_id, admin_id, key_prefix)
            clear_job_error(context.job.id)
        except Exception as exc:
            db.session.rollback()
            record_job_error(
                context.job.id, QUEUE_EXPORT, "gdpr_export", summarize_error(exc)
            )
            logger.error(
                "GDPR export job for user %s failed in run %d: %s",
                user_id,
                context.job.attempts + 1,
                type(exc).__name__,
            )
            raise
        finally:
            db.session.remove()


def _run_mail_job(context, task_name: str, fn, **kwargs) -> None:
    """Run one mail job in an app context; errors propagate so the job is retried."""
    from models import db

    with get_flask_app().app_context():
        try:
            fn(**kwargs)
            clear_job_error(context.job.id)
        except Exception as exc:
            db.session.rollback()
            record_job_error(
                context.job.id, QUEUE_DEFAULT, task_name, summarize_error(exc)
            )
            record_job_failure(QUEUE_DEFAULT, task_name)
            logger.error(
                "Mail job %s (%s) failed in run %d: %s",
                context.job.id,
                task_name,
                context.job.attempts + 1,
                type(exc).__name__,
            )
            raise
        finally:
            db.session.remove()


# Tasks whose raised runs count in lumios_job_failures_total, per queue; the mail
# tasks are added by _mail_task. init_failure_metrics() creates their series at 0.
FAILURE_COUNTED_TASKS: dict[str, list[str]] = {
    QUEUE_DEFAULT: [],
    QUEUE_VIDEO: ["process_video"],
    QUEUE_PHOTO: ["process_photo", "apply_library_watermark", "generate_library_cover"],
    QUEUE_EXPORT: [],
}


def init_failure_metrics(queue: str) -> None:
    """Create this pod's lumios_job_failures_total series at 0 (called by entrypoint.py)."""
    init_job_failure_series(queue, FAILURE_COUNTED_TASKS.get(queue, ()))


def _mail_task(name: str):
    FAILURE_COUNTED_TASKS[QUEUE_DEFAULT].append(name)
    return worker_app.task(
        queue=QUEUE_DEFAULT, name=name, retry=MAIL_RETRY, pass_context=True
    )


@_mail_task("send_registration_email")
def send_registration_email_task(context, user_email: str, lang: str = "de") -> None:
    from services.mail import send_registration_email

    _run_mail_job(
        context,
        "send_registration_email",
        send_registration_email,
        user_email=user_email,
        lang=lang,
    )


@_mail_task("send_activation_email")
def send_activation_email_task(context, user_id: int, lang: str | None = None) -> None:
    from services.mail import send_activation_email

    _run_mail_job(
        context, "send_activation_email", send_activation_email, user_id=user_id, lang=lang
    )


@_mail_task("resend_activation")
def resend_activation_task(
    context, email: str, ip: str, lang: str | None = None
) -> None:
    from services.mail import process_resend_activation

    _run_mail_job(
        context,
        "resend_activation",
        process_resend_activation,
        email=email,
        ip=ip,
        lang=lang,
    )


@_mail_task("send_admin_new_account_email")
def send_admin_new_account_email_task(context, user_email: str, account_type: str) -> None:
    from services.mail import send_admin_new_account_email

    _run_mail_job(
        context,
        "send_admin_new_account_email",
        send_admin_new_account_email,
        user_email=user_email,
        account_type=account_type,
    )


@_mail_task("send_account_cancellation_email")
def send_account_cancellation_email_task(
    context, user_email: str, lang: str = "de"
) -> None:
    from services.mail import send_account_cancellation_email

    _run_mail_job(
        context,
        "send_account_cancellation_email",
        send_account_cancellation_email,
        user_email=user_email,
        lang=lang,
    )


@_mail_task("send_agb_change_email")
def send_agb_change_email_task(
    context,
    user_email: str,
    agb_version: str,
    summary: str,
    effective_date: str | None = None,
    lang: str = "de",
) -> None:
    from services.mail import send_agb_change_email

    _run_mail_job(
        context,
        "send_agb_change_email",
        send_agb_change_email,
        user_email=user_email,
        agb_version=agb_version,
        summary=summary,
        effective_date=effective_date,
        lang=lang,
    )


@_mail_task("send_gallery_finished_email")
def send_gallery_finished_email_task(
    context,
    photographer_email: str,
    library_name: str,
    library_uuid: str,
    liked_count: int,
    lang: str = "de",
) -> None:
    from services.mail import send_gallery_finished_email

    _run_mail_job(
        context,
        "send_gallery_finished_email",
        send_gallery_finished_email,
        photographer_email=photographer_email,
        library_name=library_name,
        library_uuid=library_uuid,
        liked_count=liked_count,
        lang=lang,
    )


@_mail_task("send_new_support_ticket_email")
def send_new_support_ticket_email_task(
    context, ticket_id: int, subject: str, user_email: str
) -> None:
    from services.mail import send_new_support_ticket_email

    _run_mail_job(
        context,
        "send_new_support_ticket_email",
        send_new_support_ticket_email,
        ticket_id=ticket_id,
        subject=subject,
        user_email=user_email,
    )


def _mark_video_failed(video_uuid: str) -> None:
    from models import Video, VideoProcessingStatus, db
    from sqlalchemy import select

    with get_flask_app().app_context():
        video = db.session.execute(
            select(Video).where(Video.uuid == video_uuid)
        ).scalar_one_or_none()
        if video is not None:
            video.processing_status = VideoProcessingStatus.failed
            db.session.commit()
        db.session.remove()


def _mark_photo_failed(image_id: int, run_id: str | None, library_id: int | None) -> None:
    from models import db
    from services.images import mark_photo_failed

    with get_flask_app().app_context():
        try:
            mark_photo_failed(image_id, run_id, library_id)
        finally:
            db.session.remove()


def _abort_watermark_run(library_id: int, run_id: str) -> None:
    from models import db
    from services.images import abort_watermark_run

    with get_flask_app().app_context():
        try:
            abort_watermark_run(library_id, run_id)
        finally:
            db.session.remove()


def _record_stalled_error(job) -> None:
    with get_flask_app().app_context():
        record_job_error(
            job.id, job.queue, job.task_name, "Worker died while running the job"
        )
        from models import db

        db.session.remove()


async def recover_stalled_jobs_now() -> int:
    """Retry or fail jobs whose worker died mid-run (killed pod, OOM, node loss).

    A job of a dead worker stays in ``doing`` until someone looks at it. It gets
    the retry policy of its task; once that is used up it ends in ``failed``
    like any other job that kept failing. Returns the number of jobs handled.
    """
    manager = worker_app.job_manager
    handled = 0
    for job in await manager.get_stalled_jobs():
        strategy = worker_app.tasks[job.task_name].retry_strategy
        decision = (
            strategy.get_retry_decision(exception=WorkerStalled("worker died"), job=job)
            if strategy
            else None
        )
        if decision:
            await manager.retry_job(job, retry_at=decision.retry_at)
        else:
            await manager.finish_job(job, status=Status.FAILED, delete_job=False)
            await asyncio.to_thread(_record_stalled_error, job)
            if job.task_name == "process_video":
                await asyncio.to_thread(_mark_video_failed, job.task_kwargs["video_uuid"])
            elif job.task_name == "process_photo":
                await asyncio.to_thread(
                    _mark_photo_failed,
                    job.task_kwargs["image_id"],
                    job.task_kwargs.get("run_id"),
                    job.task_kwargs.get("library_id"),
                )
            elif job.task_name == "apply_library_watermark":
                await asyncio.to_thread(
                    _abort_watermark_run,
                    job.task_kwargs["library_id"],
                    job.task_kwargs["run_id"],
                )
        logger.warning("Recovered stalled job %s (%s)", job.id, job.task_name)
        handled += 1
    return handled


@worker_app.periodic(cron="*/5 * * * *")
@worker_app.task(
    queue=QUEUE_DEFAULT,
    name="recover_stalled_jobs",
    queueing_lock="recover_stalled_jobs",
)
async def recover_stalled_jobs(timestamp: int) -> None:
    await recover_stalled_jobs_now()


_TERMINAL = "('succeeded', 'failed', 'cancelled', 'aborted')"
_DELETE_OLD_JOBS = f"""
WITH to_delete AS (
    SELECT j.id FROM procrastinate_jobs j
    WHERE j.status::text IN {_TERMINAL}
      AND (
          SELECT max(e.at) FROM procrastinate_events e
          WHERE e.job_id = j.id AND e.type::text IN {_TERMINAL}
      ) < :cutoff
    LIMIT :batch_size
)
DELETE FROM procrastinate_jobs WHERE id IN (SELECT id FROM to_delete) RETURNING id
"""


def _clean_old_jobs_sync(retention_days: int | None = None, batch_size: int = 1000) -> int:
    from models import WorkerJobError, db
    from sqlalchemy import text

    if retention_days is None:
        retention_days = WORKER_JOB_RETENTION_DAYS
    cutoff = datetime.now(timezone.utc) - timedelta(days=retention_days)
    total = 0
    with get_flask_app().app_context():
        while True:
            deleted_ids = (
                db.session.execute(
                    text(_DELETE_OLD_JOBS), {"cutoff": cutoff, "batch_size": batch_size}
                )
                .scalars()
                .all()
            )
            if deleted_ids:
                db.session.execute(
                    delete(WorkerJobError).where(WorkerJobError.job_id.in_(deleted_ids))
                )
            db.session.commit()
            total += len(deleted_ids)
            if len(deleted_ids) < batch_size:
                break
        # error rows whose job vanished some other way (e.g. a manual shell delete)
        db.session.execute(
            text(
                "DELETE FROM worker_job_errors e "
                "WHERE NOT EXISTS (SELECT 1 FROM procrastinate_jobs j WHERE j.id = e.job_id)"
            )
        )
        db.session.commit()
        db.session.remove()
    logger.info(
        "Cleaned %d finished jobs older than %s (retention: %d days)",
        total,
        cutoff.isoformat(),
        retention_days,
    )
    return total


async def clean_old_jobs_now(retention_days: int | None = None, batch_size: int = 1000) -> int:
    """Delete finished jobs (events cascade) older than the retention, in committed batches."""
    return await asyncio.to_thread(_clean_old_jobs_sync, retention_days, batch_size)


@worker_app.periodic(cron="0 0 * * *")
@worker_app.task(
    queue=QUEUE_DEFAULT,
    name="clean_old_jobs",
    queueing_lock="clean_old_jobs",
)
async def clean_old_jobs(timestamp: int) -> None:
    await clean_old_jobs_now()


def _apply_agb_acceptance_sync() -> int:
    from models import db
    from services.agb import apply_agb_acceptance_now

    with get_flask_app().app_context():
        try:
            return apply_agb_acceptance_now()
        finally:
            db.session.remove()


@worker_app.periodic(cron="0 3 * * *")
@worker_app.task(
    queue=QUEUE_DEFAULT,
    name="apply_agb_acceptance",
    queueing_lock="apply_agb_acceptance",
)
async def apply_agb_acceptance_task(timestamp: int) -> None:
    await asyncio.to_thread(_apply_agb_acceptance_sync)


def _expire_unfinalized_videos_sync() -> int:
    from models import db
    from services.videos import expire_unfinalized_uploads

    with get_flask_app().app_context():
        try:
            return expire_unfinalized_uploads()
        finally:
            db.session.remove()


@worker_app.periodic(cron="*/15 * * * *")
@worker_app.task(
    queue=QUEUE_DEFAULT,
    name="expire_unfinalized_videos",
    queueing_lock="expire_unfinalized_videos",
)
async def expire_unfinalized_videos_task(timestamp: int) -> None:
    await asyncio.to_thread(_expire_unfinalized_videos_sync)


def check_schema_once(state: ProbeState):
    """One schema check against the database; updates the probe state.

    Returns the SchemaStatus, or None when the database does not answer (the
    state then keeps its last value and /live ages towards 503).
    """
    from models import db

    try:
        with get_flask_app().app_context(), db.engine.connect() as connection:
            status = schema_status(connection)
    except Exception:
        logger.exception("Schema check failed")
        return None
    state.mark_db_ok()
    state.set_ready(status.ready)
    return status


def wait_for_schema(
    state: ProbeState, poll_seconds: float = 5, log_every_seconds: float = 60
) -> None:
    """Block until the database has every revision this code knows.

    The migration Job creates the schema while the pod is already running, so
    the worker waits (not ready, not restarted) instead of exiting. The missing
    revisions are logged the first time, then at most every ``log_every_seconds``.
    """
    last_logged = None
    while True:
        status = check_schema_once(state)
        if status is not None and status.ready:
            logger.info("Database schema ready: %s", status.describe())
            return
        now = time.monotonic()
        if status is not None and (
            last_logged is None or now - last_logged >= log_every_seconds
        ):
            logger.warning("Waiting for the database schema: %s", status.describe())
            last_logged = now
        time.sleep(poll_seconds)


def start_schema_monitor(
    state: ProbeState, interval_seconds: float = 30
) -> tuple[threading.Event, threading.Thread]:
    """Re-check the schema in the background until the returned event is set."""
    stop = threading.Event()

    def loop() -> None:
        was_ready = True
        while not stop.wait(interval_seconds):
            status = check_schema_once(state)
            if status is None or status.ready == was_ready:
                continue
            was_ready = status.ready
            if status.ready:
                logger.info("Database schema ready: %s", status.describe())
            else:
                logger.error("Database schema not ready: %s", status.describe())

    thread = threading.Thread(target=loop, name="worker-schema-monitor", daemon=True)
    thread.start()
    return stop, thread
