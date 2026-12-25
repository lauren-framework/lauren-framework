"""Concurrency-limit middleware: bounded queueing and load shedding.

At most ``max_in_flight`` requests run at the same time. The next ``max_queue`` wait in
line, first come first served, for up to ``queue_timeout`` seconds. Every other request is
answered at once with ``503 Service Unavailable`` and ``Retry-After``, so an overloaded
application keeps serving what it can instead of making everybody wait.

* **A slot is held until the request is over**: the last byte of the response was sent,
  also for a stream or server-sent events, or the client left. Background tasks run after
  that and hold no slot.
* **Per process.** Every worker process has its own slots and queue, so ``N`` workers run
  up to ``N`` times ``max_in_flight`` requests.
* **A client that leaves while it waits** gives up its place, once its request body has
  arrived.
"""

from __future__ import annotations

import asyncio
import inspect
import math
from collections import OrderedDict
from collections.abc import Awaitable, Callable, Hashable, Iterable
from typing import Any

from .._asgi._lifetime import abandon
from .._context import RequestContext
from .._disconnect import ensure_watcher
from ..decorators import middleware
from ..exceptions import MiddlewareOptionError
from ..types import CallNext, Request, Response
from ._support import as_tuple, error_response, serving_context

# How a wait in the queue ended.
_ADMITTED, _TIMED_OUT, _CLIENT_GONE = "admitted", "queue_timeout", "client_gone"
_QUEUE_FULL = "queue_full"


class _Slots:
    """The slots and the FIFO queue of one limit (of one key, with ``key=``)."""

    __slots__ = ("active", "_waiters", "_forget")

    def __init__(self, forget: Callable[[], object] | None = None) -> None:
        self.active = 0
        self._waiters: OrderedDict[asyncio.Future[str], None] = OrderedDict()
        #: Called when nothing runs or waits any more.
        self._forget = forget

    def release(self) -> None:
        """Hand the slot to the first request in line, or free it."""
        waiters = self._waiters
        while waiters:
            waiter, _ = waiters.popitem(last=False)
            if not waiter.done():  # a cancelled request may not have left the line yet
                waiter.set_result(_ADMITTED)
                return
        self.active -= 1
        if not self.active and self._forget is not None:
            self._forget()

    async def wait(self, max_queue: int, seconds: float, watched: Request | None) -> str:
        """Wait in line for a slot; the caller owns one only when this returns ``_ADMITTED``.

        ``watched`` is the request whose client is noticed when it leaves.
        """
        waiters = self._waiters
        if len(waiters) >= max_queue:
            return _QUEUE_FULL
        loop = asyncio.get_running_loop()
        waiter: asyncio.Future[str] = loop.create_future()
        waiters[waiter] = None

        def leave(outcome: str) -> None:
            if not waiter.done():
                waiters.pop(waiter, None)
                waiter.set_result(outcome)

        def client_gone() -> None:
            leave(_CLIENT_GONE)

        timer = loop.call_later(seconds, leave, _TIMED_OUT)
        watcher = ensure_watcher(watched) if watched is not None else None
        if watcher is not None:
            watcher.on_fire(client_gone)
        try:
            return await waiter
        except asyncio.CancelledError:
            waiters.pop(waiter, None)
            if not waiter.cancelled() and waiter.result() == _ADMITTED:
                self.release()  # cancelled after it was given the slot, before it could run
            raise
        finally:
            timer.cancel()
            if watcher is not None:
                watcher.discard(client_gone)


def _whole_number(option: str, value: Any, minimum: int) -> int:
    if isinstance(value, bool) or not isinstance(value, int) or value < minimum:
        raise MiddlewareOptionError(f"concurrency_limit.{option} must be an integer ≥ {minimum}")
    return value


def concurrency_limit(
    *,
    max_in_flight: int,
    max_queue: int | None = None,
    queue_timeout: float = 1.0,
    key: Callable[[Request], Hashable | Awaitable[Hashable]] | None = None,
    exempt_paths: str | Iterable[str] = (),
    exempt: Callable[[Request], bool | Awaitable[bool]] | None = None,
    retry_after: int = 1,
) -> type[Any]:
    """Build a configured concurrency-limit middleware class.

    Parameters
    ----------
    max_in_flight:
        How many requests may run at the same time, in this process.
    max_queue:
        How many more may wait for a slot. Defaults to ``max_in_flight``; ``0`` refuses
        a request as soon as every slot is taken.
    queue_timeout:
        How long a request may wait, in seconds.
    key:
        ``(request) -> hashable``, sync or async: every key gets slots and a queue of its
        own. Nothing is kept for a key without requests. This does not limit the total;
        add a second ``concurrency_limit()`` without ``key`` for that.
    exempt_paths:
        Path prefixes that are never limited, such as health checks. ``"/health"`` also
        covers ``"/healthz"``.
    exempt:
        ``(request) -> bool``, sync or async: ``True`` skips the limit.
    retry_after:
        Seconds a refused client is told to wait, in ``Retry-After``.

    Notes
    -----
    One class is one limit within an application, wherever it is used. Call the factory
    again for a separate limit.

    Examples
    --------
    Protect the application, and keep one tenant from taking every slot::

        concurrency_limit(max_in_flight=100, exempt_paths=["/health"])
        concurrency_limit(max_in_flight=20, key=lambda req: req.state.get("tenant"))
    """
    limit = _whole_number("max_in_flight", max_in_flight, 1)
    queue = limit if max_queue is None else _whole_number("max_queue", max_queue, 0)
    if (
        isinstance(queue_timeout, bool)
        or not isinstance(queue_timeout, (int, float))
        or not (math.isfinite(queue_timeout) and queue_timeout > 0)
    ):
        raise MiddlewareOptionError("concurrency_limit.queue_timeout must be a finite number > 0")
    patience = float(queue_timeout)
    delay = _whole_number("retry_after", retry_after, 1)
    exempt_prefixes = as_tuple(exempt_paths)

    def refuse(reason: str) -> Response:
        return error_response(
            503,
            "overloaded",
            "the server is at capacity, try again later",
            {"reason": reason, "retry_after": delay},
        ).with_header("retry-after", str(delay))

    def __init__(self: Any) -> None:
        self._shared = _Slots()
        self._by_key = {}

    def slots_of(by_key: dict[Hashable, _Slots], found: Hashable) -> _Slots:
        slots = by_key.get(found)
        if slots is None:
            slots = by_key[found] = _Slots(lambda: by_key.pop(found, None))
        return slots

    async def dispatch(self: Any, request: Request, call_next: CallNext) -> Response:
        if exempt_prefixes and request.path.startswith(exempt_prefixes):
            return await call_next(request)
        if exempt is not None:
            skip = exempt(request)
            if inspect.isawaitable(skip):
                skip = await skip
            if skip:
                return await call_next(request)

        slots: _Slots = self._shared
        if key is not None:
            found = key(request)
            if inspect.isawaitable(found):
                found = await found
            slots = slots_of(self._by_key, found)

        context: RequestContext | None = serving_context()
        # Nobody waits while a slot is free: ``release`` hands it over. So this cannot
        # overtake the queue.
        if slots.active < limit:
            slots.active += 1
        else:
            outcome = await slots.wait(queue, patience, request if context is not None else None)
            if outcome is _CLIENT_GONE:
                return abandon(request)
            if outcome is not _ADMITTED:
                return refuse(outcome)

        # No ``await`` between taking the slot and arranging its release.
        if context is None:  # ``dispatch`` called outside an application
            try:
                return await call_next(request)
            finally:
                slots.release()
        # Not when ``call_next`` returns: a stream has not even started by then.
        if context._on_finish is None:
            context._on_finish = [slots.release]
        else:
            context._on_finish.append(slots.release)
        return await call_next(request)

    cls = type(
        "ConfiguredConcurrencyLimitMiddleware",
        (),
        {
            "__init__": __init__,
            "dispatch": dispatch,
            "__doc__": "Concurrency-limit middleware built by lauren.middlewares.concurrency_limit().",
            "_concurrency_limit_config": {
                "max_in_flight": limit,
                "max_queue": queue,
                "queue_timeout": patience,
            },
        },
    )
    return middleware()(cls)


# Default-configured class: 100 requests at a time.
ConcurrencyLimitMiddleware = concurrency_limit(max_in_flight=100)
ConcurrencyLimitMiddleware.__name__ = "ConcurrencyLimitMiddleware"
ConcurrencyLimitMiddleware.__qualname__ = "ConcurrencyLimitMiddleware"
