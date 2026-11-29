"""Run the durable pilot queue alongside the existing web process."""
import logging
from contextlib import contextmanager
from threading import Event, Thread

from .config import FiscalSettings
from .worker import run_once


logger = logging.getLogger(__name__)


def _poll(session_factory, settings, stop):
    while not stop.is_set():
        try:
            worked = run_once(session_factory, settings=settings)
        except Exception:
            # Driver exceptions can contain SQL parameters, including fiscal identities.
            logger.error("FISCAL_WORKER_CYCLE_FAILED")
            stop.wait(10)
        else:
            if not worked:
                stop.wait(2)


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
    stop = Event()
    worker = Thread(target=_poll, args=(session_factory, settings, stop),
                    name="fiscal-pilot", daemon=True)
    worker.start()
    try:
        yield
    finally:
        stop.set()
        # An unfinished claim is recovered from its persisted lease after restart.
        worker.join(timeout=4)
