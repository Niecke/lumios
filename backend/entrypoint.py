import argparse
import inspect
import json
import multiprocessing
import os
import shutil
import subprocess
import sys
import time

PYTHON = sys.executable

# Gunicorn workers write their Prometheus counters here; the master sums them.
DEFAULT_PROMETHEUS_MULTIPROC_DIR = "/dev/shm/prometheus"


def _log(msg: str, level: str = "info") -> None:
    frame = inspect.currentframe().f_back
    print(
        json.dumps(
            {
                "timestamp": time.time(),
                "type": "startup",
                "msg": msg,
                "level": level,
                "method": f"entrypoint.{frame.f_code.co_name}",
            }
        ),
        flush=True,
    )


def _flask_db_current() -> bool:
    result = subprocess.run(
        [PYTHON, "-m", "flask", "db", "current"],
        capture_output=True,
    )
    if result.returncode != 0:
        out = (result.stdout + result.stderr).decode(errors="replace").strip()
        _log(f"flask db current failed: {out}", level="error")
    return result.returncode == 0


MIGRATE_ATTEMPTS = 30
MIGRATE_RETRY_SECONDS = 5


def wait_for_db() -> None:
    _log("Testing database connection...")
    while not _flask_db_current():
        _log("Database not ready - waiting...", level="warning")
        time.sleep(5)


def migrate_db() -> None:
    _log("Running database migrations...")
    subprocess.run([PYTHON, "-m", "flask", "db", "upgrade"], check=True)
    _log("Migrations complete!")


def migrate_with_retry() -> int:
    # The migration Job of a first install starts while PostgreSQL is still
    # coming up, so retry only while the database is unreachable. Once it
    # answers, `flask db upgrade` runs exactly once: a real migration error
    # fails the Job at once instead of being retried.
    for attempt in range(1, MIGRATE_ATTEMPTS + 1):
        if _flask_db_current():
            break
        _log(
            f"Database not ready (attempt {attempt}/{MIGRATE_ATTEMPTS}) - "
            f"retrying in {MIGRATE_RETRY_SECONDS}s",
            level="warning",
        )
        if attempt < MIGRATE_ATTEMPTS:
            time.sleep(MIGRATE_RETRY_SECONDS)
    else:
        _log(f"Database not reachable after {MIGRATE_ATTEMPTS} attempts", level="error")
        return 1

    _log("Running database migrations...")
    result = subprocess.run([PYTHON, "-m", "flask", "db", "upgrade"])
    if result.returncode != 0:
        _log("Migration failed", level="error")
        return 1
    _log("Migrations complete!")
    return 0


def check_storage() -> bool:
    # `flask check-storage` retries briefly itself and prints bucket and
    # endpoint (never the keys) when it gives up.
    _log("Checking object storage bucket...")
    result = subprocess.run([PYTHON, "-m", "flask", "check-storage"])
    return result.returncode == 0


def _import_worker():
    # The app modules sit in the working directory (/app), not next to this script.
    sys.path.insert(0, os.getcwd())
    import worker

    return worker


def _import_metrics():
    from services import metrics

    return metrics


def prepare_multiproc_dir() -> str:
    """Set PROMETHEUS_MULTIPROC_DIR (default /dev/shm/prometheus) and empty it.

    Files left by an earlier run would be summed into the new counters.
    """
    path = os.environ.get("PROMETHEUS_MULTIPROC_DIR") or DEFAULT_PROMETHEUS_MULTIPROC_DIR
    os.environ["PROMETHEUS_MULTIPROC_DIR"] = path
    shutil.rmtree(path, ignore_errors=True)
    os.makedirs(path, exist_ok=True)
    return path


def run_worker(argv: list[str]) -> int:
    parser = argparse.ArgumentParser(prog="entrypoint.py worker")
    parser.add_argument("--queue", required=True)
    parser.add_argument("--concurrency", type=int, default=1)
    args = parser.parse_args(argv)

    # A worker pod is one process: its metrics use the default registry, not the
    # multiprocess files of the Gunicorn backend. Must happen before prometheus_client
    # is imported.
    os.environ.pop("PROMETHEUS_MULTIPROC_DIR", None)
    worker = _import_worker()
    if args.queue not in worker.QUEUES:
        _log(f"Unknown queue {args.queue!r}, expected one of {worker.QUEUES}", level="error")
        return 2

    # The probe server answers /live (200) and /ready (503) from the start, also
    # while the pod waits for the database and the schema.
    state = worker.ProbeState()
    probe_server = worker.start_probe_server(state, worker.WORKER_PROBE_PORT)
    metrics = _import_metrics()
    worker.init_failure_metrics(args.queue)
    if args.queue == "default":
        # Queue gauges come from one pipeline only, so there are no duplicate series.
        metrics.REGISTRY.register(metrics.QueueCollector())
    metrics_server = metrics.start_metrics_server(metrics.METRICS_PORT)
    wait_for_db()
    worker.wait_for_schema(state)
    monitor_stop, monitor = worker.start_schema_monitor(state)
    _log(f"Starting worker for queue {args.queue} (concurrency {args.concurrency})...")
    stop_heartbeat, heartbeat = worker.start_heartbeat(args.queue)
    try:
        worker.worker_app.run_worker(queues=[args.queue], concurrency=args.concurrency)
    finally:
        stop_heartbeat.set()
        heartbeat.join(timeout=5)
        monitor_stop.set()
        monitor.join(timeout=5)
        probe_server.shutdown()
        metrics_server.shutdown()
        worker.close_worker_app()
    return 0


def main() -> None:
    if len(sys.argv) > 1 and sys.argv[1] == "migrate":
        _log("Running migrations only...")
        sys.exit(migrate_with_retry())

    if len(sys.argv) > 1 and sys.argv[1] == "worker":
        sys.exit(run_worker(sys.argv[2:]))

    _log("Starting Lumios Backend...")

    wait_for_db()

    if os.environ.get("RUN_MIGRATIONS", "true").lower() in ("true", "1", "yes"):
        migrate_db()
    else:
        _log("Skipping database migrations (RUN_MIGRATIONS is not true).")

    if os.environ.get("SEED_TEST_DATA") == "true":
        _log("Seeding test data (SEED_TEST_DATA=true)...")
        subprocess.run([PYTHON, "-m", "flask", "seed-test-data"], check=True)
        _log("Test data seeded.")

    # Only an explicit opt-out skips the check: an empty value or a typo runs it.
    if os.environ.get("STORAGE_STARTUP_CHECK", "true").strip().lower() in ("false", "0", "no"):
        _log("Skipping object storage check (STORAGE_STARTUP_CHECK is false).")
    else:
        if not check_storage():
            _log("Object storage check failed - not starting", level="error")
            sys.exit(1)
        _log("Object storage check passed.")

    prepare_multiproc_dir()
    _log("Starting Gunicorn...")
    workers = os.environ.get(
        "GUNICORN_WORKERS", str(2 * multiprocessing.cpu_count() + 1)
    )
    # Threaded workers: a long request (ZIP download) holds one thread, not the
    # whole process, so the other threads keep answering. 4 threads stay below
    # the per-process SQLAlchemy pool (pool_size 3 + max_overflow 3).
    threads = os.environ.get("GUNICORN_THREADS", "4")
    args = [
        PYTHON,
        "-m",
        "gunicorn",
        "-c",
        "/app/gunicorn_conf.py",
        "--bind",
        "0.0.0.0:8080",
        "--workers",
        workers,
        "--worker-class",
        "gthread",
        "--threads",
        threads,
        "--worker-tmp-dir",
        "/dev/shm",
        "--control-socket",
        "/dev/shm/gunicorn.ctl",
        "--log-level",
        "info",
        "--log-config",
        "/app/gunicorn_logging.conf",
        # With gthread this is only the worker heartbeat timeout, not a limit
        # per request, so a download longer than 60 s is not killed
        # (https://docs.gunicorn.org/en/stable/settings.html#timeout).
        "--timeout",
        "60",
        "--graceful-timeout",
        "30",
    ]
    if os.environ.get("DEBUG") == "true":
        args += ["--reload", "--reload-engine", "poll"]

    args.append("main:create_app()")
    os.execv(PYTHON, args)


if __name__ == "__main__":
    main()
