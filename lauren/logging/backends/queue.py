"""Non-blocking emission queue.

Production logging sinks often involve I/O that can stall the request
path: shipping to an HTTP aggregator, writing to a slow disk, calling
out to syslog over the network. The :class:`QueueBackend` decouples
the producer (the request handler) from the consumer (the actual
backend) by buffering records in a bounded queue and draining them
on a daemon thread.

Behaviour
---------

* :meth:`emit` copies the containers in the record, puts it on the queue
  and returns. The copy means that a dict the caller changes afterwards
  is written as it was when it was logged.
* A single drainer thread pulls records and forwards them to the
  wrapped backend, in order.
* When the queue is full, the *new* record is dropped and counted in
  :attr:`dropped` (default), or :meth:`emit` blocks for up to
  ``put_timeout`` seconds. Blocking stops the event loop when ``emit`` is
  called from a coroutine, so ``drop_on_full=False`` is for batch jobs.
* :meth:`flush` blocks until the drainer has caught up. The
  :class:`~lauren.logging.LoggingService` calls it when the application
  shuts down, and an ``atexit`` hook closes a backend that is still open
  when the interpreter exits (waiting up to five seconds).
* :meth:`close` drains, stops the thread and closes the wrapped backend.
* After ``os.fork`` (a pre-forking server that loads the app first) the
  child starts its own queue and thread on its first record; threads do
  not survive a fork.
"""

from __future__ import annotations

import atexit
import os
import queue
import threading
import time
import weakref
from typing import Any

from .._render import Warner, safe_str, snapshot
from . import Backend, LogEvent, close_backend, flush_backend


class QueueBackend:
    """Non-blocking facade around another backend.

    Args:
        wrapped: The real backend that receives records. May do
            blocking I/O — that's the whole point.
        max_queue: Maximum number of records buffered before
            :meth:`emit` either drops or blocks (depending on
            ``drop_on_full``). Default 10 000 — large enough that
            realistic bursts don't trip the limit, small enough
            that a hung downstream doesn't eat memory.
        drop_on_full: When ``True`` (default), records arriving on
            a full queue are discarded; a counter is incremented
            and the operator is warned once via stderr. ``False`` makes
            :meth:`emit` block instead.
        put_timeout: When ``drop_on_full`` is ``False``, how long
            :meth:`emit` waits for queue space before raising
            :class:`queue.Full`. ``None`` means unbounded.
    """

    __slots__ = (
        "__weakref__",
        "_closed",
        "_drop_on_full",
        "_dropped",
        "_lock",
        "_max_queue",
        "_pid",
        "_put_timeout",
        "_queue",
        "_stop_evt",
        "_thread",
        "_warner",
        "_wrapped",
    )

    def __init__(
        self,
        wrapped: Backend,
        *,
        max_queue: int = 10_000,
        drop_on_full: bool = True,
        put_timeout: float | None = None,
    ) -> None:
        if max_queue < 1:
            raise ValueError("QueueBackend.max_queue must be >= 1")
        self._wrapped = wrapped
        self._max_queue = int(max_queue)
        self._drop_on_full = bool(drop_on_full)
        self._put_timeout = put_timeout
        self._dropped = 0
        self._closed = False
        self._start()
        _OPEN.add(self)

    def _start(self) -> None:
        """Create the queue, its lock and the drainer thread for this process."""
        self._pid = os.getpid()
        self._lock = threading.Lock()
        self._warner = Warner()
        self._queue: queue.Queue[Any] = queue.Queue(maxsize=self._max_queue)
        self._stop_evt = threading.Event()
        # Daemon, so that a stuck sink cannot keep the interpreter alive; the
        # ``atexit`` hook below gives it a bounded time to drain.
        self._thread = threading.Thread(
            target=self._drain,
            args=(self._queue, self._stop_evt),
            name=f"lauren-log-queue-{id(self):x}",
            daemon=True,
        )
        self._thread.start()

    # ------------------------------------------------------------------

    def emit(self, record: LogEvent) -> None:
        if self._closed:
            # After close(), discard so late-firing log calls during teardown
            # don't raise.
            return
        if self._pid != os.getpid():
            # Forked: the parent's thread is not here, and its locks may have been
            # held at the moment of the fork. Its queued records are the parent's.
            self._start()
        record = record.evolve(extra=snapshot(record.extra))
        if self._drop_on_full:
            try:
                self._queue.put_nowait(record)
            except queue.Full:
                with self._lock:
                    self._dropped += 1
                self._warner.warn(
                    "full",
                    f"QueueBackend full ({self._max_queue} records); dropping. "
                    "Subsequent drops are counted silently — "
                    "see QueueBackend.dropped.",
                )
        else:
            # ``put`` raises queue.Full on timeout; let it bubble so
            # callers configured for backpressure see the failure.
            self._queue.put(record, timeout=self._put_timeout)

    def flush(self, timeout: float | None = 5.0) -> bool:
        """Block until the queue is drained (or timeout elapses).

        Returns ``True`` when every record queued so far was forwarded
        within the timeout, ``False`` otherwise. ``None`` waits forever.
        """
        if self._pid != os.getpid():
            return True  # forked and nothing logged since: nothing is ours
        if not _join(self._queue, timeout):
            return False
        flush_backend(self._wrapped)
        return True

    def close(self, *, drain_timeout: float | None = 5.0) -> None:
        """Drain the queue, stop the thread and close the wrapped backend.

        Idempotent. Records that could not be written within
        ``drain_timeout`` seconds are lost and added to :attr:`dropped`; the
        wrapped backend is then left open, because the thread is still using it.
        """
        with self._lock:
            if self._closed:
                return
            self._closed = True
        _OPEN.discard(self)
        if self._pid != os.getpid():
            return
        _join(self._queue, drain_timeout)
        self._stop_evt.set()
        self._thread.join(timeout=drain_timeout)
        lost = 0
        while True:
            try:
                self._queue.get_nowait()
            except queue.Empty:
                break
            self._queue.task_done()
            lost += 1
        if lost:
            with self._lock:
                self._dropped += lost
            self._warner.warn("lost", f"QueueBackend closed with {lost} records unwritten")
        if not self._thread.is_alive():
            close_backend(self._wrapped)

    @property
    def dropped(self) -> int:
        """Records discarded: the queue was full, or close() ran out of time."""
        return self._dropped

    @property
    def qsize(self) -> int:
        return self._queue.qsize()

    # ------------------------------------------------------------------

    def _drain(self, records: queue.Queue[Any], stop: threading.Event) -> None:
        # The queue and event are arguments, not attributes: after a fork the
        # attributes belong to the child's replacement thread.
        while not stop.is_set():
            try:
                item = records.get(timeout=0.1)
            except queue.Empty:
                continue
            try:
                self._wrapped.emit(item)
            except Exception as exc:
                # A misbehaving sink must not end the drainer thread.
                self._warner.warn(
                    ("emit", type(exc)),
                    f"QueueBackend wrapped {type(self._wrapped).__name__} failed: "
                    f"{type(exc).__name__}: {safe_str(exc)}. "
                    "Further failures of this kind are silent.",
                )
            finally:
                records.task_done()


def _join(q: queue.Queue[Any], timeout: float | None) -> bool:
    """``Queue.join()`` with a timeout, without a helper thread."""
    deadline = None if timeout is None else time.monotonic() + timeout
    with q.all_tasks_done:
        while q.unfinished_tasks:
            remaining = None if deadline is None else deadline - time.monotonic()
            if remaining is not None and remaining <= 0:
                return False
            q.all_tasks_done.wait(remaining)
    return True


#: Backends to drain at interpreter exit.
_OPEN: weakref.WeakSet[QueueBackend] = weakref.WeakSet()


@atexit.register
def _close_open_backends() -> None:
    for backend in list(_OPEN):
        backend.close()


__all__ = ["QueueBackend"]
