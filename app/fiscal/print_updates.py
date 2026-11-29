"""Wake pilot readers after a document changes. The database remains authoritative."""
import asyncio
from contextlib import contextmanager
from threading import Lock


_lock = Lock()
_waiters: dict[str, set[tuple[asyncio.AbstractEventLoop, asyncio.Event]]] = {}


@contextmanager
def observe_print_updates(document_id: str):
    event = asyncio.Event()
    listener = (asyncio.get_running_loop(), event)
    with _lock:
        _waiters.setdefault(document_id, set()).add(listener)
    try:
        yield event
    finally:
        with _lock:
            listeners = _waiters[document_id]
            listeners.discard(listener)
            if not listeners:
                del _waiters[document_id]


def notify_print_update(document_id: str):
    # The worker runs in another thread. Only active requests keep a listener.
    with _lock:
        for loop, event in _waiters.get(document_id, ()):
            try:
                loop.call_soon_threadsafe(event.set)
            except RuntimeError:
                # A departing instance can close its loop during a worker commit.
                # This notification is optional and cannot invalidate stored evidence.
                if not loop.is_closed():
                    raise
