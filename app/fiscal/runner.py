"""Run the durable pilot queue alongside the existing web process."""
import logging
from contextlib import contextmanager
from threading import Event, Thread

from .config import FiscalSettings
from .transport import pilot_http_client
from .worker import run_once


logger = logging.getLogger(__name__)
_sales_ready = Event()


def wake_pilot_worker():
    """Notify the in-process sender; the committed database job remains authoritative."""
    _sales_ready.set()


def _poll(session_factory, settings, stop, ready, *, artifacts, archives_ready):
    while not stop.is_set():
        try:
            with pilot_http_client() as http_client:
                _process_queue(session_factory, settings, stop, ready, artifacts, archives_ready, http_client)
        except Exception:
            logger.error("FISCAL_WORKER_CLIENT_FAILED")
            stop.wait(10)


def _process_queue(session_factory, settings, stop, ready, artifacts, archives_ready, http_client):
    while not stop.is_set():
        # Clear before inspecting the database so a commit during the scan wakes wait().
        ready.clear()
        if stop.is_set():
            break
        timeout = 2

        def next_due(seconds):
            nonlocal timeout
            timeout = min(timeout, seconds)

        try:
            worked = run_once(session_factory, settings=settings, artifacts_only=artifacts,
                              on_next_due=next_due, on_artifacts_queued=archives_ready.set,
                              http_client=http_client)
        except Exception:
            # Driver exceptions can contain SQL parameters, including fiscal identities.
            logger.error("FISCAL_WORKER_CYCLE_FAILED")
            stop.wait(10)
        else:
            if not worked:
                ready.wait(timeout)


@contextmanager
def pilot_worker(session_factory):
    try:
        settings = FiscalSettings.from_env()
    except ValueError:
        logger.error("FISCAL_WORKER_CONFIGURATION_INVALID")
        settings = None
    if not settings or not settings.production_scope:
        yield
        return
    stop, archives_ready = Event(), Event()
    # Only the sales thread may send. A slow download cannot hold up the next order.
    workers = [
        Thread(target=_poll, args=(session_factory, settings, stop, ready),
               kwargs={"artifacts": artifacts, "archives_ready": archives_ready},
               name=name, daemon=True)
        for name, artifacts, ready in (("fiscal-pilot", False, _sales_ready),
                                      ("fiscal-pilot-archives", True, archives_ready))
    ]
    for worker in workers:
        worker.start()
    try:
        yield
    finally:
        stop.set()
        _sales_ready.set()
        archives_ready.set()
        # An unfinished claim is recovered from its persisted lease after restart.
        for worker in workers:
            worker.join(timeout=4)
