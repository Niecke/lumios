"""Aggregates queue and worker state for the admin Workers page, and its retry/discard actions."""

from datetime import datetime, timedelta, timezone

from sqlalchemy import delete, literal, select, text, union_all

from models import (
    AuditLogType,
    Image,
    ImageProcessingStatus,
    ScanStatus,
    Video,
    VideoProcessingStatus,
    WorkerHeartbeat,
    WorkerJobError,
    db,
)
from services.audit import write_audit_log
from services.videos import get_video_step

HEARTBEAT_ALIVE_SECONDS = 30
# Queued longer than this without being picked up is worth a warning
QUEUE_STALE_SECONDS = 600

# Pipelines whose workers must run even when nothing is queued
REQUIRED_QUEUES = ("default", "video", "photo", "export")

# Finished jobs carry recipient addresses in their arguments: the list and the pruning job
# must agree on the retention
FINISHED_JOBS_LIMIT = 100
FINISHED_JOBS_RETENTION_DAYS = 30
# Newest uploads rejected by the upload check shown on the page
REJECTED_UPLOADS_LIMIT = 100


def _queues() -> tuple[str, ...]:
    from worker import QUEUES

    return QUEUES


def _known_tasks() -> list[str]:
    from worker import worker_app

    return sorted(name for name in worker_app.tasks if not name.startswith("procrastinate."))


def _target(args: dict | None) -> str | None:
    """What a job works on (video, image, library, user, ticket or recipient), never the rest of its payload."""
    args = args or {}
    for key in ("video_uuid", "image_id", "library_id", "user_id", "ticket_id", "user_email", "photographer_email", "email"):
        if args.get(key):
            return str(args[key])
    return None


def _status_counts() -> dict[str, dict[str, int]]:
    """Jobs per queue by raw Procrastinate status (todo, doing, failed, succeeded, ...)."""
    counts: dict[str, dict[str, int]] = {}
    rows = db.session.execute(
        text(
            "SELECT queue_name, status::text AS status, count(*) AS n "
            "FROM procrastinate_jobs GROUP BY queue_name, status"
        )
    )
    for queue, status, n in rows:
        counts.setdefault(queue, {})[status] = n
    return counts


def _oldest_queued_ages(now: datetime) -> dict[str, int]:
    """Seconds the oldest waiting job of each queue has been waiting; queues without one are absent."""
    ages: dict[str, int] = {}
    # A job scheduled for later (retry backoff) is not waiting yet
    rows = db.session.execute(
        text(
            "SELECT queue_name, min(coalesce(scheduled_at, "
            "(SELECT min(e.at) FROM procrastinate_events e "
            " WHERE e.job_id = procrastinate_jobs.id AND e.type = 'deferred'))) AS since "
            "FROM procrastinate_jobs "
            "WHERE status = 'todo' AND (scheduled_at IS NULL OR scheduled_at <= :now) "
            "GROUP BY queue_name"
        ),
        {"now": now},
    )
    for queue, since in rows:
        if since is not None:
            ages[queue] = max(0, int((now - since).total_seconds()))
    return ages


def _pipeline_counts(now: datetime) -> dict[str, dict]:
    pipelines = {
        q: {"queued": 0, "running": 0, "failed": 0, "finished_24h": 0, "oldest_queued_age": None}
        for q in _queues()
    }
    for queue, statuses in _status_counts().items():
        if queue not in pipelines:
            continue
        for status, n in statuses.items():
            key = {"todo": "queued", "doing": "running", "failed": "failed"}.get(status)
            if key:
                pipelines[queue][key] = n

    rows = db.session.execute(
        text(
            "SELECT j.queue_name, count(*) AS n FROM procrastinate_events e "
            "JOIN procrastinate_jobs j ON j.id = e.job_id "
            "WHERE e.type = 'succeeded' AND e.at >= :since GROUP BY j.queue_name"
        ),
        {"since": now - timedelta(hours=24)},
    )
    for queue, n in rows:
        if queue in pipelines:
            pipelines[queue]["finished_24h"] = n

    for queue, age in _oldest_queued_ages(now).items():
        if queue in pipelines:
            pipelines[queue]["oldest_queued_age"] = age
    return pipelines


def queue_metrics(now: datetime) -> dict[str, dict]:
    """Per queue: jobs by raw status, age of the oldest waiting job (None if none) and alive pods.

    Read by the Prometheus queue collector (services/metrics.py); unknown queues are left out.
    """
    statuses = _status_counts()
    ages = _oldest_queued_ages(now)
    liveness = _liveness(now)
    return {
        q: {
            "jobs": dict(statuses.get(q, {})),
            "oldest_queued_age": ages.get(q),
            "alive": liveness[q]["alive"],
        }
        for q in _queues()
    }


def _liveness(now: datetime) -> dict[str, dict]:
    liveness = {q: {"alive": 0, "last_heartbeat": None, "pods": []} for q in _queues()}
    for hb in db.session.execute(select(WorkerHeartbeat)).scalars():
        if hb.queue_name not in liveness:
            continue
        beat = hb.last_heartbeat
        age = (now - beat).total_seconds()
        entry = liveness[hb.queue_name]
        is_alive = age <= HEARTBEAT_ALIVE_SECONDS
        entry["alive"] += 1 if is_alive else 0
        entry["pods"].append({"hostname": hb.hostname, "alive": is_alive, "age": int(age)})
        if entry["last_heartbeat"] is None or beat > entry["last_heartbeat"]:
            entry["last_heartbeat"] = beat
    for entry in liveness.values():
        entry["last_heartbeat_age"] = (
            None
            if entry["last_heartbeat"] is None
            else int((now - entry["last_heartbeat"]).total_seconds())
        )
    return liveness


def _running_jobs(now: datetime) -> list[dict]:
    rows = db.session.execute(
        text(
            "SELECT j.id, j.queue_name, j.task_name, j.args, j.attempts, "
            "(SELECT max(e.at) FROM procrastinate_events e "
            " WHERE e.job_id = j.id AND e.type = 'started') AS started_at "
            "FROM procrastinate_jobs j WHERE j.status = 'doing' ORDER BY j.id"
        )
    ).mappings()
    jobs = []
    for row in rows:
        target = _target(row["args"])
        step = get_video_step(target) if target and row["task_name"] == "process_video" else None
        started_at = row["started_at"]
        jobs.append(
            {
                "id": row["id"],
                "queue": row["queue_name"],
                "task": row["task_name"],
                "target": target,
                "attempts": row["attempts"],
                "started_at": started_at,
                "elapsed": None
                if started_at is None
                else int((now - started_at).total_seconds()),
                "step": step,
            }
        )
    return jobs


def _failed_jobs() -> list[dict]:
    rows = db.session.execute(
        text(
            "SELECT j.id, j.queue_name, j.task_name, j.args, j.attempts, "
            "(SELECT max(e.at) FROM procrastinate_events e "
            " WHERE e.job_id = j.id AND e.type = 'failed') AS failed_at, "
            "w.error_message "
            "FROM procrastinate_jobs j "
            "LEFT JOIN worker_job_errors w ON w.job_id = j.id "
            "WHERE j.status = 'failed' ORDER BY j.id DESC"
        )
    ).mappings()
    return [
        {
            "id": row["id"],
            "queue": row["queue_name"],
            "task": row["task_name"],
            "target": _target(row["args"]),
            "attempts": row["attempts"],
            "failed_at": row["failed_at"],
            "error": row["error_message"],
        }
        for row in rows
    ]


def _finished_jobs(
    now: datetime,
    pipeline: str | None = None,
    task: str | None = None,
    limit: int = FINISHED_JOBS_LIMIT,
) -> list[dict]:
    """Newest successful jobs within the retention window, optionally for one pipeline/task."""
    where = ["j.status = 'succeeded'"]
    params: dict = {
        "limit": limit,
        "cutoff": now - timedelta(days=FINISHED_JOBS_RETENTION_DAYS),
    }
    if pipeline:
        where.append("j.queue_name = :pipeline")
        params["pipeline"] = pipeline
    if task:
        where.append("j.task_name = :task")
        params["task"] = task
    rows = db.session.execute(
        text(
            "SELECT * FROM ("
            "SELECT j.id, j.queue_name, j.task_name, j.args, j.attempts, "
            "(SELECT max(e.at) FROM procrastinate_events e "
            " WHERE e.job_id = j.id AND e.type = 'started') AS started_at, "
            "(SELECT max(e.at) FROM procrastinate_events e "
            " WHERE e.job_id = j.id AND e.type = 'succeeded') AS finished_at "
            f"FROM procrastinate_jobs j WHERE {' AND '.join(where)}"
            ") f WHERE f.finished_at >= :cutoff "
            "ORDER BY f.id DESC LIMIT :limit"
        ),
        params,
    ).mappings()
    jobs = []
    for row in rows:
        started_at, finished_at = row["started_at"], row["finished_at"]
        duration = None
        if started_at is not None and finished_at is not None:
            duration = max(0.0, (finished_at - started_at).total_seconds())
        jobs.append(
            {
                "id": row["id"],
                "queue": row["queue_name"],
                "task": row["task_name"],
                "target": _target(row["args"]),
                "attempts": row["attempts"],
                "retried": row["attempts"] > 1,
                "finished_at": finished_at,
                "duration": duration,
            }
        )
    return jobs


def _rejected_uploads(limit: int = REJECTED_UPLOADS_LIMIT) -> list[dict]:
    """Newest photos and videos the upload check rejected (not deleted), newest first."""
    images = select(
        literal("photo").label("kind"),
        Image.library_id.label("library_id"),
        Image.uuid.label("uuid"),
        Image.scan_reason.label("reason"),
        Image.created_at.label("created_at"),
    ).where(Image.scan_status == ScanStatus.rejected, Image.deleted_at.is_(None))
    videos = select(
        literal("video").label("kind"),
        Video.library_id.label("library_id"),
        Video.uuid.label("uuid"),
        Video.scan_reason.label("reason"),
        Video.created_at.label("created_at"),
    ).where(Video.scan_status == ScanStatus.rejected, Video.deleted_at.is_(None))
    combined = union_all(images, videos).subquery()
    rows = db.session.execute(
        select(combined).order_by(combined.c.created_at.desc()).limit(limit)
    ).mappings()
    return [dict(row) for row in rows]


def _verdict(pipelines: dict[str, dict]) -> tuple[str, str]:
    for queue, p in pipelines.items():
        needed = queue in REQUIRED_QUEUES or p["queued"] or p["running"]
        if needed and p["alive"] == 0:
            return "error", f"No worker is alive for {queue}"
    if any(p["failed"] for p in pipelines.values()):
        return "warning", "Failed jobs need attention"
    if any(
        p["oldest_queued_age"] is not None and p["oldest_queued_age"] > QUEUE_STALE_SECONDS
        for p in pipelines.values()
    ):
        return "warning", "A job has been waiting for a long time"
    return "ok", "Workers are running"


def _pipelines(now: datetime) -> dict[str, dict]:
    counts = _pipeline_counts(now)
    liveness = _liveness(now)
    return {q: {**counts[q], **liveness[q]} for q in counts}


def get_workers_status(pipeline: str | None = None, task: str | None = None) -> dict:
    now = datetime.now(timezone.utc)
    pipelines = _pipelines(now)
    verdict, summary = _verdict(pipelines)
    return {
        "verdict": verdict,
        "summary": summary,
        "pipelines": pipelines,
        "running": _running_jobs(now),
        "failed": _failed_jobs(),
        "finished": _finished_jobs(now, pipeline, task),
        "rejected_uploads": _rejected_uploads(),
        "selected_pipeline": pipeline,
        "selected_task": task,
        "queues": _queues(),
        "known_tasks": _known_tasks(),
    }


def get_dashboard_workers_summary() -> dict:
    """Counts only; cheap enough for every dashboard load."""
    pipelines = _pipelines(datetime.now(timezone.utc))
    verdict, summary = _verdict(pipelines)
    return {
        "verdict": verdict,
        "summary": summary,
        "running": sum(p["running"] for p in pipelines.values()),
        "queued": sum(p["queued"] for p in pipelines.values()),
        "failed": sum(p["failed"] for p in pipelines.values()),
    }


def _failed_job_row(job_id: int):
    return db.session.execute(
        text(
            "SELECT id, task_name, args FROM procrastinate_jobs "
            "WHERE id = :id AND status = 'failed'"
        ),
        {"id": job_id},
    ).mappings().first()


def retry_failed_job(job_id: int, admin_user_id: int) -> bool:
    """Queue a failed job again; False when it is not (or no longer) failed."""
    job = _failed_job_row(job_id)
    if job is None:
        return False

    from worker import open_for_defer, worker_app

    # Switch the target back to processing and commit *before* the job is
    # queued again: the worker may finish it (and commit ready) before this
    # request ends, and a later commit of processing would overwrite that.
    target = _target(job["args"])
    args = job["args"] or {}
    reset = None  # (row, previous status) to restore if the retry fails
    uncounted_run = None  # (library_id, run_id) whose failure count was taken back
    if job["task_name"] == "process_video" and target:
        video = db.session.execute(
            select(Video).where(Video.uuid == target)
        ).scalar_one_or_none()
        if video is not None:
            reset = (video, video.processing_status)
            video.processing_status = VideoProcessingStatus.processing
    elif job["task_name"] == "process_photo" and target and not args.get("run_id"):
        image = db.session.get(Image, int(target))
        if image is not None and image.processing_status == ImageProcessingStatus.failed:
            reset = (image, image.processing_status)
            image.processing_status = ImageProcessingStatus.processing
    db.session.commit()
    if job["task_name"] == "process_photo" and args.get("run_id"):
        # The failure was counted when the job gave up; the retried job counts
        # again at its new final outcome (also committed before the retry).
        from services.images import uncount_watermark_run_failure

        run_library_id = args.get("library_id")
        if run_library_id is None and target:
            image = db.session.get(Image, int(target))
            run_library_id = image.library_id if image is not None else None
        if run_library_id is not None and uncount_watermark_run_failure(
            run_library_id, args["run_id"]
        ):
            uncounted_run = (run_library_id, args["run_id"])

    try:
        open_for_defer()
        worker_app.job_manager.retry_job_by_id(job_id, retry_at=datetime.now(timezone.utc))
    except Exception:
        db.session.rollback()
        if reset is not None:
            row, previous = reset
            row.processing_status = previous
            db.session.commit()
        if uncounted_run is not None:
            from services.images import record_watermark_run_result

            record_watermark_run_result(*uncounted_run, ok=False)
        raise

    db.session.execute(delete(WorkerJobError).where(WorkerJobError.job_id == job_id))
    write_audit_log(
        AuditLogType.worker_job_retried,
        creator_id=admin_user_id,
        related_object_type="worker_job",
        related_object_id=str(job_id),
    )
    db.session.commit()
    return True


def discard_failed_job(job_id: int, admin_user_id: int) -> bool:
    """Remove a failed job (its events go with it); False when it is not failed."""
    if _failed_job_row(job_id) is None:
        return False

    db.session.execute(
        text("DELETE FROM procrastinate_jobs WHERE id = :id AND status = 'failed'"),
        {"id": job_id},
    )
    db.session.execute(delete(WorkerJobError).where(WorkerJobError.job_id == job_id))
    write_audit_log(
        AuditLogType.worker_job_discarded,
        creator_id=admin_user_id,
        related_object_type="worker_job",
        related_object_id=str(job_id),
    )
    db.session.commit()
    return True
