"""Gunicorn hooks: Prometheus metrics of all workers, served by the master on METRICS_PORT.

Loaded with ``-c /app/gunicorn_conf.py`` (entrypoint.py); every other setting is
passed on the command line. Imports only prometheus_client, never the app: the
master does not load the Flask app.
"""

import os

from prometheus_client import CollectorRegistry, multiprocess, start_http_server


def when_ready(server):
    """Start the metrics server in the master; a port in use is logged, never fatal."""
    port = int(os.environ.get("METRICS_PORT", "9090"))
    if not os.environ.get("PROMETHEUS_MULTIPROC_DIR"):
        server.log.warning("PROMETHEUS_MULTIPROC_DIR is not set; metrics are not served")
        return
    registry = CollectorRegistry()
    multiprocess.MultiProcessCollector(registry)
    try:
        start_http_server(port, registry=registry)
    except OSError as exc:
        server.log.warning("Metrics server not started on port %s: %s", port, exc)
        return
    server.log.info("Metrics served on port %s", port)


def child_exit(server, worker):
    """Drop the live gauges of a dead worker (its counters stay summed)."""
    if os.environ.get("PROMETHEUS_MULTIPROC_DIR"):
        multiprocess.mark_process_dead(worker.pid)
