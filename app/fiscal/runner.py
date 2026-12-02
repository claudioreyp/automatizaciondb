"""Run the durable pilot queue alongside the existing web process."""
import logging
from concurrent.futures import ThreadPoolExecutor
from contextlib import contextmanager
from datetime import datetime, timezone
from threading import Event, Lock, Thread

from .config import FiscalSettings
from .transport import pilot_http_client
from .worker import run_once


logger = logging.getLogger(__name__)
_sales_ready = Event()


def wake_pilot_worker():
    """Notify the in-process sender; the committed database job remains authoritative."""
    _sales_ready.set()


def _poll(session_factory, settings, stop, ready, *, artifacts, archives_ready, pending_ticket=None):
    while not stop.is_set():
        try:
            with pilot_http_client() as http_client:
                _process_queue(session_factory, settings, stop, ready, artifacts, archives_ready,
                               pending_ticket, http_client)
        except Exception:
            logger.error("FISCAL_WORKER_CLIENT_FAILED")
            stop.wait(10)


def _process_queue(session_factory, settings, stop, ready, artifacts, archives_ready, pending_ticket, http_client):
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
                              http_client=http_client, on_pending_ticket=pending_ticket)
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
    if not settings or not settings.enabled or not (settings.production_scope or settings.development_network_allowed):
        yield
        return
    stop, archives_ready = Event(), Event()
    # Status observations are durable. A busy probe can be skipped until the next poll.
    # Keep downloads independent of the sender and avoid an unbounded executor queue.
    early_pool = ThreadPoolExecutor(max_workers=2, thread_name_prefix="fiscal-early")
    active, lock = set(), Lock()
    retry_after = None

    def pending_ticket(document_id, probe):
        nonlocal retry_after
        with lock:
            if (document_id in active or len(active) >= 2 or stop.is_set()
                    or retry_after and retry_after > datetime.now(timezone.utc)):
                return
            active.add(document_id)

        def run():
            nonlocal retry_after
            try:
                later = probe()
                if later:
                    with lock:
                        retry_after = max(retry_after, later) if retry_after else later
            except Exception:
                logger.warning("FISCAL_EARLY_TICKET_PROBE_FAILED")
            finally:
                with lock:
                    active.discard(document_id)
        early_pool.submit(run)
    # Only the sales thread may send. A slow download cannot hold up the next order.
    workers = [
        Thread(target=_poll, args=(session_factory, settings, stop, ready),
               kwargs={"artifacts": artifacts, "archives_ready": archives_ready, "pending_ticket": pending_ticket},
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
        early_pool.shutdown(wait=False, cancel_futures=True)
