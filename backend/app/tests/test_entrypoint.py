import importlib.util
import os
import subprocess
import threading
import types

import pytest

ENTRYPOINT = os.path.join(os.path.dirname(__file__), "..", "..", "entrypoint.py")


@pytest.fixture
def entrypoint(monkeypatch, tmp_path):
    spec = importlib.util.spec_from_file_location("lumios_entrypoint", ENTRYPOINT)
    module = importlib.util.module_from_spec(spec)
    spec.loader.exec_module(module)
    monkeypatch.setattr(module.time, "sleep", lambda _s: None)
    monkeypatch.delenv("RUN_MIGRATIONS", raising=False)
    monkeypatch.delenv("SEED_TEST_DATA", raising=False)
    monkeypatch.delenv("DEBUG", raising=False)
    monkeypatch.delenv("STORAGE_STARTUP_CHECK", raising=False)
    # main() empties this directory: never the real /dev/shm/prometheus in a test
    monkeypatch.setenv("PROMETHEUS_MULTIPROC_DIR", str(tmp_path / "prometheus"))
    return module


@pytest.fixture
def calls(entrypoint, monkeypatch):
    """Record subprocess.run and os.execv calls; `flask db current` succeeds."""
    recorded = {"run": [], "execv": []}

    def fake_run(cmd, **kwargs):
        recorded["run"].append(cmd[3:])
        return subprocess.CompletedProcess(cmd, 0, stdout=b"", stderr=b"")

    monkeypatch.setattr(entrypoint.subprocess, "run", fake_run)
    monkeypatch.setattr(
        entrypoint.os, "execv", lambda *a: recorded["execv"].append(a)
    )
    return recorded


def test_migrate_command_runs_upgrade_without_gunicorn(entrypoint, calls, monkeypatch):
    monkeypatch.setattr(entrypoint.sys, "argv", ["entrypoint.py", "migrate"])

    with pytest.raises(SystemExit) as exc:
        entrypoint.main()

    assert exc.value.code == 0
    assert calls["run"] == [["db", "current"], ["db", "upgrade"]]
    assert calls["execv"] == []


def test_migrate_command_retries_until_database_is_ready(entrypoint, monkeypatch):
    results = {"current": [1, 1, 0], "upgrade": [0]}
    runs = []

    def fake_run(cmd, **kwargs):
        runs.append(cmd[4])
        return subprocess.CompletedProcess(
            cmd, results[cmd[4]].pop(0), stdout=b"", stderr=b""
        )

    monkeypatch.setattr(entrypoint.subprocess, "run", fake_run)
    monkeypatch.setattr(entrypoint.sys, "argv", ["entrypoint.py", "migrate"])

    with pytest.raises(SystemExit) as exc:
        entrypoint.main()

    assert exc.value.code == 0
    assert runs == ["current", "current", "current", "upgrade"]


def test_migrate_command_does_not_retry_failed_upgrade(entrypoint, monkeypatch):
    runs = []

    def fake_run(cmd, **kwargs):
        runs.append(cmd[4])
        code = 1 if cmd[4] == "upgrade" else 0
        return subprocess.CompletedProcess(cmd, code, stdout=b"", stderr=b"")

    monkeypatch.setattr(entrypoint.subprocess, "run", fake_run)
    monkeypatch.setattr(entrypoint.sys, "argv", ["entrypoint.py", "migrate"])

    with pytest.raises(SystemExit) as exc:
        entrypoint.main()

    assert exc.value.code == 1
    assert runs == ["current", "upgrade"]


def test_migrate_command_fails_when_database_never_ready(entrypoint, monkeypatch):
    runs = []

    def fake_run(cmd, **kwargs):
        runs.append(cmd[4])
        return subprocess.CompletedProcess(cmd, 1, stdout=b"", stderr=b"")

    monkeypatch.setattr(entrypoint.subprocess, "run", fake_run)
    monkeypatch.setattr(entrypoint.sys, "argv", ["entrypoint.py", "migrate"])

    with pytest.raises(SystemExit) as exc:
        entrypoint.main()

    assert exc.value.code == 1
    assert runs == ["current"] * entrypoint.MIGRATE_ATTEMPTS


@pytest.mark.parametrize("value", [None, "true", "TRUE", "1", "yes"])
def test_start_runs_migrations(entrypoint, calls, monkeypatch, value):
    monkeypatch.setattr(entrypoint.sys, "argv", ["entrypoint.py"])
    if value is not None:
        monkeypatch.setenv("RUN_MIGRATIONS", value)

    entrypoint.main()

    assert calls["run"] == [["db", "current"], ["db", "upgrade"], ["check-storage"]]
    assert len(calls["execv"]) == 1


@pytest.mark.parametrize("value", ["false", "0", "no"])
def test_start_skips_migrations_but_waits_for_database(
    entrypoint, calls, monkeypatch, value
):
    monkeypatch.setattr(entrypoint.sys, "argv", ["entrypoint.py"])
    monkeypatch.setenv("RUN_MIGRATIONS", value)

    entrypoint.main()

    assert calls["run"] == [["db", "current"], ["check-storage"]]
    assert len(calls["execv"]) == 1


def _gunicorn_option(args, name):
    return args[args.index(name) + 1]


def test_start_uses_threaded_gunicorn_workers(entrypoint, calls, monkeypatch):
    monkeypatch.setattr(entrypoint.sys, "argv", ["entrypoint.py"])
    monkeypatch.setenv("RUN_MIGRATIONS", "false")
    monkeypatch.delenv("GUNICORN_THREADS", raising=False)

    entrypoint.main()

    (_path, args), = calls["execv"]
    assert _gunicorn_option(args, "--worker-class") == "gthread"
    assert _gunicorn_option(args, "--threads") == "4"
    # With gthread the timeout is a heartbeat timeout, not a per-request limit.
    assert _gunicorn_option(args, "--timeout") == "60"
    assert args[-1] == "main:create_app()"


def test_start_reads_gunicorn_threads_from_env(entrypoint, calls, monkeypatch):
    monkeypatch.setattr(entrypoint.sys, "argv", ["entrypoint.py"])
    monkeypatch.setenv("RUN_MIGRATIONS", "false")
    monkeypatch.setenv("GUNICORN_THREADS", "8")

    entrypoint.main()

    (_path, args), = calls["execv"]
    assert _gunicorn_option(args, "--threads") == "8"


def test_start_fails_when_upgrade_fails(entrypoint, monkeypatch):
    def fake_run(cmd, **kwargs):
        if cmd[3:5] == ["db", "upgrade"]:
            raise subprocess.CalledProcessError(1, cmd)
        return subprocess.CompletedProcess(cmd, 0, stdout=b"", stderr=b"")

    execv = []
    monkeypatch.setattr(entrypoint.subprocess, "run", fake_run)
    monkeypatch.setattr(entrypoint.os, "execv", lambda *a: execv.append(a))
    monkeypatch.setattr(entrypoint.sys, "argv", ["entrypoint.py"])

    with pytest.raises(subprocess.CalledProcessError):
        entrypoint.main()

    assert execv == []


def test_start_checks_storage_after_migrations_and_before_gunicorn(
    entrypoint, monkeypatch
):
    order = []

    def fake_run(cmd, **kwargs):
        order.append(cmd[3:])
        return subprocess.CompletedProcess(cmd, 0, stdout=b"", stderr=b"")

    monkeypatch.setattr(entrypoint.subprocess, "run", fake_run)
    monkeypatch.setattr(entrypoint.os, "execv", lambda *a: order.append("gunicorn"))
    monkeypatch.setattr(entrypoint.sys, "argv", ["entrypoint.py"])

    entrypoint.main()

    assert order == [["db", "current"], ["db", "upgrade"], ["check-storage"], "gunicorn"]


def test_start_exits_without_gunicorn_when_storage_check_fails(entrypoint, monkeypatch):
    def fake_run(cmd, **kwargs):
        code = 1 if cmd[3:] == ["check-storage"] else 0
        return subprocess.CompletedProcess(cmd, code, stdout=b"", stderr=b"")

    execv = []
    monkeypatch.setattr(entrypoint.subprocess, "run", fake_run)
    monkeypatch.setattr(entrypoint.os, "execv", lambda *a: execv.append(a))
    monkeypatch.setattr(entrypoint.sys, "argv", ["entrypoint.py"])

    with pytest.raises(SystemExit) as exc:
        entrypoint.main()

    assert exc.value.code == 1
    assert execv == []


@pytest.mark.parametrize("value", ["", "ture", "TRUE", "1"])
def test_start_runs_storage_check_unless_explicitly_disabled(
    entrypoint, calls, monkeypatch, value
):
    monkeypatch.setattr(entrypoint.sys, "argv", ["entrypoint.py"])
    monkeypatch.setenv("STORAGE_STARTUP_CHECK", value)

    entrypoint.main()

    assert ["check-storage"] in calls["run"]


@pytest.mark.parametrize("value", ["false", "0", "no", "FALSE"])
def test_start_skips_storage_check_when_disabled(entrypoint, calls, monkeypatch, value):
    monkeypatch.setattr(entrypoint.sys, "argv", ["entrypoint.py"])
    monkeypatch.setenv("STORAGE_STARTUP_CHECK", value)

    entrypoint.main()

    assert ["check-storage"] not in calls["run"]
    assert len(calls["execv"]) == 1


def test_migrate_command_does_not_check_storage(entrypoint, calls, monkeypatch):
    monkeypatch.setattr(entrypoint.sys, "argv", ["entrypoint.py", "migrate"])

    with pytest.raises(SystemExit):
        entrypoint.main()

    assert ["check-storage"] not in calls["run"]


@pytest.fixture
def fake_worker(entrypoint, monkeypatch):
    """Stand-in for worker.py so no database or Procrastinate is needed."""
    def start_probe_server(state, port):
        order.append("probe_server")
        servers.append(port)
        return types.SimpleNamespace(shutdown=lambda: order.append("probe_shutdown"))

    def start_schema_monitor(state):
        order.append("monitor")
        return threading.Event(), types.SimpleNamespace(join=lambda timeout=None: None)

    def start_heartbeat(queue):
        order.append("heartbeat")
        stop = threading.Event()
        beats.append({"queue": queue, "stop": stop})
        return stop, types.SimpleNamespace(join=lambda timeout=None: None)

    module = types.SimpleNamespace(
        QUEUES=("default", "video", "photo"),
        worker_app=types.SimpleNamespace(
            run_worker=lambda **kw: (order.append("run_worker"), runs.append(kw))
        ),
        ProbeState=lambda: types.SimpleNamespace(),
        WORKER_PROBE_PORT=8081,
        start_probe_server=start_probe_server,
        wait_for_schema=lambda state: order.append("wait_for_schema"),
        start_schema_monitor=start_schema_monitor,
        start_heartbeat=start_heartbeat,
        close_worker_app=lambda: closed.append(True),
        init_failure_metrics=lambda queue: failure_series.append(queue),
    )
    failure_series = []
    runs = []
    closed = []
    beats = []
    order = []
    servers = []
    monkeypatch.setattr(entrypoint, "_import_worker", lambda: module)

    def start_metrics_server(port):
        metrics_events.append(("start", port))
        return types.SimpleNamespace(shutdown=lambda: metrics_events.append(("shutdown",)))

    metrics_events = []
    metrics = types.SimpleNamespace(
        METRICS_PORT=9090,
        REGISTRY=types.SimpleNamespace(
            register=lambda collector: metrics_events.append(("register", collector))
        ),
        QueueCollector=lambda: "queue-collector",
        start_metrics_server=start_metrics_server,
    )
    monkeypatch.setattr(entrypoint, "_import_metrics", lambda: metrics)
    module.metrics_events = metrics_events
    module.failure_series = failure_series
    module.runs = runs
    module.beats = beats
    module.closed = closed
    module.order = order
    module.servers = servers
    return module


def test_worker_command_waits_for_database_then_runs_worker(
    entrypoint, calls, fake_worker, monkeypatch
):
    monkeypatch.setattr(
        entrypoint.sys,
        "argv",
        ["entrypoint.py", "worker", "--queue", "video", "--concurrency", "2"],
    )

    with pytest.raises(SystemExit) as exc:
        entrypoint.main()

    assert exc.value.code == 0
    assert calls["run"] == [["db", "current"]]
    assert fake_worker.runs == [{"queues": ["video"], "concurrency": 2}]
    # the pod reports a heartbeat for its queue while the worker runs, and stops it after
    assert [b["queue"] for b in fake_worker.beats] == ["video"]
    assert fake_worker.beats[0]["stop"].is_set()
    # the connection pool is closed on shutdown
    assert fake_worker.closed == [True]
    assert calls["execv"] == []


def test_worker_command_does_not_check_storage(entrypoint, calls, fake_worker, monkeypatch):
    monkeypatch.setattr(entrypoint.sys, "argv", ["entrypoint.py", "worker", "--queue", "photo"])

    with pytest.raises(SystemExit):
        entrypoint.main()

    assert ["check-storage"] not in calls["run"]
    assert fake_worker.runs


def test_worker_command_defaults_to_one_job_at_a_time(
    entrypoint, calls, fake_worker, monkeypatch
):
    monkeypatch.setattr(entrypoint.sys, "argv", ["entrypoint.py", "worker", "--queue", "photo"])

    with pytest.raises(SystemExit):
        entrypoint.main()

    assert fake_worker.runs == [{"queues": ["photo"], "concurrency": 1}]


def test_worker_command_rejects_unknown_queue(entrypoint, calls, fake_worker, monkeypatch):
    monkeypatch.setattr(entrypoint.sys, "argv", ["entrypoint.py", "worker", "--queue", "mail"])

    with pytest.raises(SystemExit) as exc:
        entrypoint.main()

    assert exc.value.code == 2
    assert fake_worker.runs == []
    assert calls["run"] == []


def test_worker_command_requires_queue(entrypoint, calls, fake_worker, monkeypatch):
    monkeypatch.setattr(entrypoint.sys, "argv", ["entrypoint.py", "worker"])

    with pytest.raises(SystemExit) as exc:
        entrypoint.main()

    assert exc.value.code == 2
    assert fake_worker.runs == []


def test_worker_waits_for_schema_between_database_and_worker_loop(
    entrypoint, calls, fake_worker, monkeypatch
):
    monkeypatch.setattr(
        entrypoint.sys, "argv", ["entrypoint.py", "worker", "--queue", "video"]
    )

    with pytest.raises(SystemExit):
        entrypoint.main()

    # the probe server is up before anything blocks, the loop starts last
    assert fake_worker.servers == [8081]
    assert fake_worker.order == [
        "probe_server",
        "wait_for_schema",
        "monitor",
        "heartbeat",
        "run_worker",
        "probe_shutdown",
    ]
    assert calls["run"][0] == ["db", "current"]


def test_start_runs_gunicorn_with_metrics_config(entrypoint, calls, monkeypatch, tmp_path):
    multiproc = tmp_path / "prometheus"
    multiproc.mkdir()
    (multiproc / "counter_123.db").write_bytes(b"stale")
    monkeypatch.setattr(entrypoint.sys, "argv", ["entrypoint.py"])

    entrypoint.main()

    args = calls["execv"][0][1]
    assert args[args.index("-c") + 1] == "/app/gunicorn_conf.py"
    # stale files of an earlier run would be summed into the new counters
    assert multiproc.is_dir()
    assert list(multiproc.iterdir()) == []


def test_start_sets_default_multiproc_dir(entrypoint, calls, monkeypatch):
    monkeypatch.delenv("PROMETHEUS_MULTIPROC_DIR")
    created = []
    monkeypatch.setattr(entrypoint.shutil, "rmtree", lambda *a, **kw: None)
    monkeypatch.setattr(entrypoint.os, "makedirs", lambda p, **kw: created.append(p))
    monkeypatch.setattr(entrypoint.sys, "argv", ["entrypoint.py"])

    entrypoint.main()

    assert os.environ["PROMETHEUS_MULTIPROC_DIR"] == "/dev/shm/prometheus"
    assert created == ["/dev/shm/prometheus"]


def test_worker_starts_and_stops_metrics_server(entrypoint, calls, fake_worker, monkeypatch):
    monkeypatch.setattr(entrypoint.sys, "argv", ["entrypoint.py", "worker", "--queue", "video"])

    with pytest.raises(SystemExit):
        entrypoint.main()

    assert fake_worker.metrics_events == [("start", 9090), ("shutdown",)]
    assert fake_worker.failure_series == ["video"]
    # a worker pod is one process and uses the default registry
    assert "PROMETHEUS_MULTIPROC_DIR" not in os.environ


def test_default_worker_registers_queue_collector(entrypoint, calls, fake_worker, monkeypatch):
    monkeypatch.setattr(entrypoint.sys, "argv", ["entrypoint.py", "worker", "--queue", "default"])

    with pytest.raises(SystemExit):
        entrypoint.main()

    assert fake_worker.metrics_events == [
        ("register", "queue-collector"),
        ("start", 9090),
        ("shutdown",),
    ]
