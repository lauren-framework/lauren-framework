"""Lifecycle signals — OS signal handlers *and* a typed event bus.

This module exposes two complementary surfaces that both happen to
deal with "signals" in the general sense:

1. **OS signal handlers** (:func:`install_signal_handlers`,
   :func:`wait_for_shutdown`) — wire ``SIGTERM`` / ``SIGINT`` to a
   graceful :meth:`LaurenApp.shutdown`. This has been around since
   the framework's first release and is used by standalone scripts
   and production containers that need a deterministic drain.

2. **Lifecycle event bus** (:class:`SignalBus`,
   :class:`LifecycleEvent` subclasses, the :func:`on` decorator) —
   emit typed events at well-known points in the request/app
   lifecycle so user code can plug in tracing, metrics, audit
   logging, or any other cross-cutting concern without touching the
   framework internals. Inspired by NestJS's ``LifecycleEvent`` and
   FastAPI's startup/shutdown hooks.

The two surfaces share the word "signal" but do not share state —
OS signals go through :mod:`signal`, lifecycle events through an
in-process pub/sub bus. They are in the same module because they
are in the same conceptual domain: "things that happen around the
app's running lifetime".

Event taxonomy
--------------

These built-in events are fired by the framework:

* :class:`StartupBegin` — the first ``lifespan.startup`` message has
  arrived; the DI graph is compiled but no ``@post_construct`` hooks
  have run yet.
* :class:`StartupComplete` — every ``@post_construct`` hook has
  finished; the app is ready to accept traffic.
* :class:`RequestReceived` — a new HTTP request has been decoded;
  the router has NOT run yet.
* :class:`RequestRouted` — the router matched a route; ``context.route``,
  ``handler`` and ``controller`` are set. Not fired for a 404 / 405.
* :class:`RequestComplete` — the request pipeline has produced the final
  response, which is sent right after the listeners return. Also fires on
  error paths, with the captured exception on the event. It does **not** mean
  the response was sent: use :class:`RequestFinished` for that.
* :class:`RequestFinished` — the request is over: the response was sent (streamed
  bodies included), the client left, or the request timed out. Exactly once per
  HTTP request.
* :class:`ShutdownBegin` — a ``lifespan.shutdown`` message arrived
  or a graceful-shutdown signal was received.

:class:`LifecycleStateChanged` accompanies every transition of
``app.lifecycle_state`` (:class:`AppLifecycleState`), and
:class:`HealthChanged` every status change of a ``lauren.health`` check.
Background work adds its own events: ``BackgroundTask*`` for
:class:`~lauren.BackgroundTasks`, ``HostedService*`` and ``Job*`` for hosted
services and scheduled jobs (:mod:`lauren.scheduling`), and the application event
bus (:mod:`lauren.events`) adds :class:`EventHandlerFailed`. Domain events
themselves do **not** go through this bus: they are delivered by
:class:`~lauren.events.EventBus` to DI-aware ``@on_event`` handlers.

User code registers listeners via :meth:`SignalBus.on` (also
available as :func:`on` for convenience) and the framework emits
events via :meth:`SignalBus.emit` during the request lifecycle.
Listeners may be sync or async; errors in listeners are logged but
never propagate out of ``emit`` — observability must not break the
request path.
"""

from __future__ import annotations

import asyncio
import enum
import inspect as _inspect
import logging as _stdlib_logging
import math
import signal
import warnings
import time
from contextvars import ContextVar
from dataclasses import dataclass, field
from typing import TYPE_CHECKING, Any, Awaitable, Callable, Iterable, TypeVar, cast

from .logging import Logger

if TYPE_CHECKING:
    from ._asgi import LaurenApp
    from ._health._types import HealthStatus


DEFAULT_SIGNALS: tuple[int, ...] = (
    signal.SIGINT,
    signal.SIGTERM,
)


# ---------------------------------------------------------------------------
# Application lifecycle state
# ---------------------------------------------------------------------------


class AppLifecycleState(enum.Enum):
    """Where an application is in its lifetime, read from ``app.lifecycle_state``.

    ``CREATED`` (``LaurenFactory.create`` returned) → ``STARTING``
    (``startup()`` running) → ``READY`` (serving) → ``DRAINING``
    (termination requested: readiness fails, requests are still served) →
    ``STOPPED`` (``shutdown()`` finished, terminal). ``FAILED`` means
    ``startup()`` raised; it lasts until ``startup()`` is retried
    (``FAILED → STARTING``) — a ``FAILED`` app that shuts down stays
    ``FAILED``. Every transition emits a :class:`LifecycleStateChanged` on
    the app's :class:`SignalBus`.
    """

    CREATED = "created"
    STARTING = "starting"
    READY = "ready"
    DRAINING = "draining"
    STOPPED = "stopped"
    FAILED = "failed"


# ---------------------------------------------------------------------------
# Typed lifecycle events
# ---------------------------------------------------------------------------


@dataclass
class LifecycleEvent:
    """Base class for every event published on the :class:`SignalBus`.

    Subclasses carry event-specific context (the live ``Request``,
    the duration, the captured exception, ...). The base class only
    holds a monotonic timestamp so listeners can compute deltas
    without having to record wall-clock time themselves.
    """

    #: ``time.monotonic()`` reading at the moment the framework
    #: emitted the event. Use deltas between events rather than
    #: treating this as an absolute time \u2014 ``time.monotonic`` is
    #: arbitrary across process restarts.
    timestamp: float = field(default_factory=time.monotonic)


@dataclass
class StartupBegin(LifecycleEvent):
    """Emitted when the app receives its first ``lifespan.startup``.

    At this point the DI graph is compiled but ``@post_construct``
    hooks have NOT run yet. Listeners observing this event are
    typically interested in recording "app build completed" telemetry
    without depending on user services being constructed.
    """

    #: The live :class:`LaurenApp` \u2014 useful for reading the router
    #: table or the DI container's provider list.
    app: Any = None


@dataclass
class StartupComplete(LifecycleEvent):
    """Fired once every ``@post_construct`` hook has finished running.

    The app is fully ready to accept traffic at this point. Metrics
    pipelines typically record a "ready" counter here; health-check
    endpoints can be wired to flip a readiness flag.
    """

    app: Any = None
    #: Seconds elapsed between the matching :class:`StartupBegin` and
    #: this event \u2014 i.e. the duration of the lifecycle-hook phase.
    #: ``0.0`` if the framework could not measure (shouldn't happen
    #: in practice).
    duration_s: float = 0.0


@dataclass
class RequestReceived(LifecycleEvent):
    """Fired as soon as the ASGI scope has been parsed into a :class:`Request`.

    The router has NOT yet run, so ``request.get_matched_route()``
    returns ``None``. Listeners should avoid reading the body here
    unless they also intend to be the sole consumer \u2014 doing so
    would flip the body into buffered mode and defeat any downstream
    :class:`~lauren.extractors.ByteStream` handler.
    """

    #: The live incoming request. Safe to read path/method/headers;
    #: avoid calling ``.body()`` or iterating a ``ByteStream``.
    request: Any = None
    #: The request's :class:`~lauren.RequestContext` (``None`` when the request
    #: was not served through the ASGI entry point).
    context: Any = None


@dataclass
class RequestComplete(LifecycleEvent):
    """Fired once the request pipeline has produced its final response.

    Emitted just *before* the response is written to the client (the
    status, headers and body are final at this point), so listeners add
    to the request's latency, and :attr:`duration_s` excludes sending the
    body — a streamed body in particular. Use :class:`RequestFinished`
    for "the request is over".

    Fires on both success and error paths. When the handler raised
    an exception that escaped the middleware chain, the exception
    instance is attached to :attr:`error` and :attr:`status`
    reflects the final HTTP status surfaced to the client.
    """

    request: Any = None
    #: The :class:`Response` object delivered to the client. May be
    #: an error envelope for failed requests.
    response: Any = None
    #: Final HTTP status code seen by the client.
    status: int = 0
    #: Request processing duration in seconds (monotonic).
    duration_s: float = 0.0
    #: The exception that was raised during handling, if any.
    #: ``None`` on success. Listeners can use this for error-budget
    #: tracking without having to hook a separate ``on_error`` path.
    error: BaseException | None = None
    #: ``True`` when the client is known to have gone away while the request was
    #: handled. With ``on_disconnect="cancel"`` (or a truncated request body) the
    #: request ends before a response starts: :attr:`status` is ``499`` ("client
    #: closed request") and nothing is sent. A handler that finished anyway
    #: (``on_disconnect="continue"``, a shielded section) keeps its real status.
    client_disconnected: bool = False
    #: The request's :class:`~lauren.RequestContext` (``None`` when the request
    #: was not served through the ASGI entry point).
    context: Any = None
    #: The matched route template (``"<unmatched>"`` for a 404 / 405), the
    #: low-cardinality label to use in metrics instead of ``request.path``.
    route: str | None = None


@dataclass
class RequestRouted(LifecycleEvent):
    """Fired right after the router matched a route, before middleware, guards and the handler.

    Not fired for a request no route matched (404, 405, a trailing-slash
    redirect): its ``context.route`` is the app's unmatched label.
    """

    #: The request's :class:`~lauren.RequestContext`.
    context: Any = None
    #: The route template, e.g. ``"/users/{id}"``.
    route: str | None = None
    #: ``"UserController.get_user"``.
    handler: str | None = None
    controller: str | None = None


@dataclass
class RequestFinished(LifecycleEvent):
    """Fired exactly once per HTTP request, when the request is over.

    That is after the last byte of the response was handed to the server
    (:attr:`duration_s` therefore includes streaming), or when the client left
    first, or when the request timed out. It is not "response sent": a client
    that disconnects before any response starts is sent nothing, yet the request
    still finishes. It fires before the request's background tasks run.

    ========================================  ========  ==========================  =============
    Outcome                                   status    ``client_disconnected``     ``timed_out``
    ========================================  ========  ==========================  =============
    Completed                                 as sent   ``False``                   ``False``
    Client left before the response started   ``499``   ``True``                    ``False``
    Client left mid-stream                    as sent   ``True``                    ``False``
    Route ``timeout=`` expired                ``504``   ``False``                   ``True``
    ========================================  ========  ==========================  =============

    ``499`` never goes on the wire. Compute "error rate" from ``4xx`` / ``5xx``
    without ``499`` (a client walking away is not a server fault).
    """

    #: The request's :class:`~lauren.RequestContext` (route, handler, baggage, timings, ...).
    context: Any = None
    #: The status sent (``499`` when the client left before a response started).
    status: int = 0
    #: Response body bytes handed to the server (``0`` for a file served through ``pathsend``).
    bytes_sent: int = 0
    #: The body was a stream (``StreamingResponse``, ``EventStream``, a file, ...).
    streamed: bool = False
    #: The client went away before the request completed.
    client_disconnected: bool = False
    #: The request exceeded its time budget (``timeout=``) and answered 504.
    timed_out: bool = False
    #: Seconds from the start of the request to this event, streaming included.
    duration_s: float = 0.0
    #: The exception that ended the request (an ``HTTPError`` that became the
    #: response, the timeout, an unhandled error); ``None`` when the client left.
    error: BaseException | None = None


@dataclass
class ShutdownBegin(LifecycleEvent):
    """Fired when ``lifespan.shutdown`` arrives or a signal triggered.

    Listeners are typically used to flush buffers, close external
    connections, or emit a final heartbeat. The event does NOT
    block shutdown \u2014 listeners run concurrently with the framework's
    own ``@pre_destruct`` machinery.
    """

    app: Any = None


@dataclass
class LifecycleStateChanged(LifecycleEvent):
    """Emitted on every transition of ``app.lifecycle_state``.

    Transitions happen in ``startup()`` (``CREATED`` or ``FAILED`` →
    ``STARTING``, then ``READY`` or ``FAILED``), in ``app.begin_draining()``
    or at the start of ``shutdown()`` (``READY → DRAINING``) and at the end
    of ``shutdown()`` (``→ STOPPED``). Listeners run in transition order.
    """

    app: Any = None
    #: The state before the transition.
    previous: AppLifecycleState | None = None
    #: The state after the transition (also ``app.lifecycle_state``).
    current: AppLifecycleState | None = None
    #: Free-form cause, e.g. ``"signal SIGTERM"`` from ``begin_draining(reason=...)``.
    reason: str = ""


@dataclass
class HealthChanged(LifecycleEvent):
    """Emitted when a health check's status, or the full report's aggregate status, changes.

    Fired by ``lauren.health`` whenever a check runs and its
    :class:`~lauren.health.HealthStatus` differs from the previous run
    (``previous`` is ``None`` the first time a check runs), and when a full
    report's aggregate status changes (``name`` is ``None``).
    """

    app: Any = None
    #: The check's name; ``None`` for the aggregate status of the full report.
    name: str | None = None
    previous: HealthStatus | None = None
    current: HealthStatus | None = None
    #: The check's details (including ``error`` / ``reason`` when it is down).
    details: dict[str, Any] = field(default_factory=dict)


@dataclass
class BackgroundTaskStarted(LifecycleEvent):
    """Emitted just before a background task begins executing."""

    task_id: str = ""
    func: Any = None  # Callable[..., Any]
    #: The task's own :class:`~lauren.RequestContext` (kind ``"background"``);
    #: its ``parent`` is the request that queued it.
    context: Any = None


@dataclass
class BackgroundTaskComplete(LifecycleEvent):
    """Emitted after a background task finishes successfully."""

    task_id: str = ""
    func: Any = None
    duration_s: float = 0.0
    context: Any = None


@dataclass
class BackgroundTaskFailed(LifecycleEvent):
    """Emitted when a background task raises an exception."""

    task_id: str = ""
    func: Any = None
    error: BaseException | None = None
    context: Any = None


@dataclass
class EventHandlerFailed(LifecycleEvent):
    """Emitted when an ``@on_event`` handler raises, or is cancelled at shutdown.

    Fired by the application :class:`~lauren.events.EventBus` for every
    handler failure, whatever the handler's error policy: ``"isolate"``
    failures are also logged and returned in
    :attr:`EmitResult.errors <lauren.events.EmitResult.errors>`,
    ``"propagate"`` failures re-raise from ``emit()``. A deferred handler
    cancelled by the shutdown drain carries an :class:`asyncio.CancelledError`.
    """

    #: The class of the event being delivered.
    event_type: Any = None
    #: ``"Class.method"`` of the handler.
    handler: str = ""
    error: BaseException | None = None
    #: The handler's delivery mode: ``"inline"``, ``"concurrent"`` or ``"background"``.
    mode: str = ""
    #: The event instance itself.
    event: Any = None


@dataclass
class HostedServiceStarted(LifecycleEvent):
    """Emitted each time a hosted service's ``run()`` starts (first start and every restart)."""

    name: str = ""


@dataclass
class HostedServiceStopped(LifecycleEvent):
    """Emitted once a hosted service has finished for good (stopped, completed or out of restarts)."""

    name: str = ""
    #: Seconds since the service first started.
    duration_s: float = 0.0


@dataclass
class HostedServiceFailed(LifecycleEvent):
    """Emitted when a hosted service's ``run()`` raises."""

    name: str = ""
    error: BaseException | None = None
    #: Restarts performed before this failure.
    restart_count: int = 0
    #: ``False`` when the restart policy is exhausted (or stop was requested).
    will_restart: bool = False


@dataclass
class JobStarted(LifecycleEvent):
    """Emitted when a scheduled job run begins (after an ``exclusive`` lock was won)."""

    name: str = ""
    #: The nominal fire time (aware, in the job's time zone).
    scheduled_at: Any = None


@dataclass
class JobCompleted(LifecycleEvent):
    """Emitted when a scheduled job run returns normally."""

    name: str = ""
    duration_s: float = 0.0
    scheduled_at: Any = None


@dataclass
class JobFailed(LifecycleEvent):
    """Emitted when a scheduled job run raises, times out (``TimeoutError``) or is cancelled."""

    name: str = ""
    error: BaseException | None = None
    duration_s: float = 0.0
    scheduled_at: Any = None


@dataclass
class JobSkipped(LifecycleEvent):
    """Emitted when a fire does not run: ``reason`` is ``"overlap"``, ``"locked"``, ``"misfire"`` or ``"disabled"``."""

    name: str = ""
    reason: str = ""
    scheduled_at: Any = None


@dataclass
class WebSocketConnected(LifecycleEvent):
    """Emitted once a WebSocket connection was accepted (guards passed, ``@on_connect`` ran)."""

    #: The connection's :class:`~lauren.RequestContext` (kind ``"websocket"``; ``route`` is the gateway path template).
    context: Any = None
    #: The negotiated subprotocol, or ``None``.
    subprotocol: str | None = None


@dataclass
class WebSocketMessageHandled(LifecycleEvent):
    """Emitted after each inbound frame was dispatched to its ``@on_message`` handler."""

    #: The frame's own context: a child of the connection's, with ``baggage["event"]``.
    context: Any = None
    #: The frame's event name (``"__binary__"`` for binary frames).
    event: str = ""
    #: Seconds spent validating, running guards and the handler, and replying.
    duration_s: float = 0.0
    #: The exception the frame failed with (``None`` on success).
    error: BaseException | None = None


@dataclass
class WebSocketClosed(LifecycleEvent):
    """Emitted once for every :class:`WebSocketConnected`, however the connection ended.

    That is after the ``@on_disconnect`` hook ran and the connection's scope was
    finalised. When the connection's task is cancelled (a server shutting down),
    that cleanup may be cut short; the event follows it all the same, and async
    listeners run as tasks of their own so that they do not delay the cancellation.
    """

    #: The connection's :class:`~lauren.RequestContext`.
    context: Any = None
    #: The code the client or the server closed with. ``1001`` (going away) when the task was
    #: cancelled first, even if no close frame could be sent; ``None`` when no code became known.
    close_code: int | None = None
    #: Seconds from the upgrade to this event.
    duration_s: float = 0.0


# ---------------------------------------------------------------------------
# Listener registration types
# ---------------------------------------------------------------------------


#: A synchronous or asynchronous listener callable. Sync listeners
#: run inline on the event loop thread; async listeners are awaited
#: sequentially (never in parallel) so relative ordering across
#: events for a single listener is preserved.
Listener = Callable[[LifecycleEvent], Any | Awaitable[Any]]

E = TypeVar("E", bound=LifecycleEvent)


# ---------------------------------------------------------------------------
# The bus itself
# ---------------------------------------------------------------------------


#: Seconds a listener cancelled at shutdown gets to clean up before it is left behind.
_CANCEL_GRACE_S = 1.0

#: Unfinished calls one ``background=True`` listener may have, unless it says otherwise.
_MAX_RUNNING = 1000

#: The task of the listener this code runs in or was started by.
_listener_task: ContextVar[asyncio.Task[None] | None] = ContextVar("lauren_listener_task", default=None)


class _Managed:
    """What a bus calls in place of a listener registered with options."""

    __slots__ = ("_bus", "_dropped", "_in_thread", "_running", "fn", "options")

    def __init__(self, bus: "SignalBus", fn: Listener, options: tuple[bool, float | None, int]) -> None:
        self._bus = bus
        self.fn = fn
        self.options = options
        self._in_thread = not (
            _inspect.iscoroutinefunction(fn) or _inspect.iscoroutinefunction(getattr(fn, "__call__", None))
        )
        self._running: set[asyncio.Task[None]] = set()
        self._dropped = 0

    def __call__(self, event: LifecycleEvent) -> Any:
        background, timeout, max_running = self.options
        try:
            asyncio.get_running_loop()
        except RuntimeError:  # nothing to start a task on or to measure time with
            return self.fn(event)
        if not background:
            result = self.fn(event)
            return self._limited(result, timeout) if _inspect.isawaitable(result) else None
        if len(self._running) >= max_running:
            if not self._dropped:
                self._warn(f"has {max_running} unfinished calls; events are dropped while it does")
            self._dropped += 1
            return None
        task = self._bus._start(self.fn, event, self._limited(self._run(event), timeout))
        self._running.add(task)
        task.add_done_callback(self._ended)
        return None

    async def _run(self, event: LifecycleEvent) -> None:
        # A sync function would block the event loop, and with it the response.
        result = await asyncio.to_thread(self.fn, event) if self._in_thread else self.fn(event)
        if _inspect.isawaitable(result):
            await result

    @staticmethod
    async def _limited(result: Awaitable[Any], timeout: float | None) -> None:
        limit = asyncio.timeout(timeout)
        try:
            async with limit:
                await result
        except TimeoutError as exc:
            if limit.expired():
                raise TimeoutError(f"not finished after {timeout:g} s") from exc
            raise

    def _ended(self, task: asyncio.Task[None]) -> None:
        self._running.discard(task)
        if self._dropped and len(self._running) <= self.options[2] // 2:
            self._warn(f"caught up; {self._dropped} event(s) dropped")
            self._dropped = 0

    def _warn(self, what: str) -> None:
        self._bus._warn(f"background signal listener {_name_of(self.fn)} {what}", context="SignalBus")


def _name_of(fn: Listener) -> str:
    return getattr(fn, "__qualname__", None) or getattr(fn, "__name__", None) or repr(fn)


def _registered(entry: Listener) -> Listener:
    """The function the user registered, for an entry of ``SignalBus._listeners``."""
    return entry.fn if isinstance(entry, _Managed) else entry


class SignalBus:
    """In-process pub/sub bus for :class:`LifecycleEvent` subclasses.

    The bus is owned by a :class:`LaurenApp` \u2014 there is one bus per
    application so multiple apps in the same process do not share
    listeners. The bus is thread-agnostic in that listener lookup
    is a plain dict read; concurrent emission from multiple
    coroutines is safe because each :meth:`emit` iterates an
    immutable snapshot of the listeners.

    Listener discipline
    -------------------

    * Listener errors are *logged but swallowed*. Observability code
      must not be able to break the request path.
    * Async listeners are awaited sequentially, not concurrently,
      so subsequent listeners see the side-effects of earlier ones
      in a deterministic order.
    * A listener registered for a base-class event receives every
      instance of that class, including subclasses \u2014 so
      ``bus.on(LifecycleEvent)`` is a firehose of every event.

    Basic usage::

        bus = app.signals  # SignalBus owned by the app

        @bus.on(RequestComplete)
        def log_slow(event: RequestComplete) -> None:
            if event.duration_s > 1.0:
                app.logger.warn(\"slow request\", path=event.request.path)
    """

    __slots__ = ("_listeners", "_logger", "_resolved", "_tasks", "_wants")

    def __init__(self, logger: Logger | None = None) -> None:
        # Keyed on the exact event class registered. We emit by
        # walking the event's MRO so a listener on
        # ``LifecycleEvent`` (or any intermediate base class) picks
        # up every subclass event.
        self._listeners: dict[type, list[Listener]] = {}
        self._logger = logger
        #: Per event class: the listeners an event reaches, in calling order, and the
        #: ``wants()`` answer. Both are replaced whenever the listener set changes.
        self._resolved: dict[type, tuple[Listener, ...]] = {}
        self._wants: dict[type, bool] = {}
        #: Listeners nobody awaits that are still running: ``background=True``, or async
        #: ones :meth:`emit_sync` started.
        self._tasks: set[asyncio.Task[None]] = set()

    # ------------------------------------------------------------------
    # Registration
    # ------------------------------------------------------------------

    def on(
        self,
        event_type: type[E],
        *,
        background: bool = False,
        timeout: float | None = None,
        max_running: int | None = None,
    ) -> Callable[[Listener], Listener]:
        """Register ``fn`` as a listener for ``event_type``.

        Returns the original callable so ``@bus.on(StartupComplete)``
        can decorate a function idiomatically. The callable may be
        sync or async; both work identically from the caller's
        perspective.

        A listener is registered at most once per ``(event_type, fn)``
        pair \u2014 re-registration is silently idempotent so module
        reloads during development do not create duplicate
        subscriptions. Registering it again with other options
        replaces the options.

        ``background=True`` runs each call in a task of its own: :meth:`emit`
        does not wait for it, so it cannot hold up a response. A ``def`` function
        then runs in a worker thread. Calls start in the order of the events but may
        overlap and finish in any order. ``app.shutdown()`` waits for them within its
        ``drain_timeout`` and cancels the rest. While a listener has ``max_running``
        unfinished calls (default 1000), further events are dropped for it, with a
        logged warning.

        ``timeout`` cancels a call after that many seconds and logs it as a
        failure of the listener. It works with and without ``background``, but a
        ``def`` function cannot be interrupted: without ``background`` it has no
        limit, and with it the thread is left to finish.
        """
        if timeout is not None and (
            isinstance(timeout, bool) or not isinstance(timeout, (int, float)) or not 0 < timeout < math.inf
        ):
            raise ValueError(f"timeout must be a positive number of seconds or None, got {timeout!r}")
        if max_running is not None:
            if not background:
                raise ValueError("max_running limits background listeners; pass background=True with it")
            if isinstance(max_running, bool) or not isinstance(max_running, int) or max_running < 1:
                raise ValueError(f"max_running must be a whole number of at least 1, got {max_running!r}")
        options = (background, timeout, max_running or _MAX_RUNNING)
        plain = not background and timeout is None

        def decorator(fn: Listener) -> Listener:
            listeners = self._listeners.setdefault(event_type, [])
            for index, entry in enumerate(listeners):
                if _registered(entry) == fn:
                    if (entry.options if isinstance(entry, _Managed) else None) != (
                        None if plain else options
                    ):
                        listeners[index] = fn if plain else _Managed(self, fn, options)
                        self._changed()
                    return fn
            listeners.append(fn if plain else _Managed(self, fn, options))
            self._changed()
            return fn

        return decorator

    def off(self, event_type: type[E], fn: Listener) -> bool:
        """Remove a previously-registered listener.

        Returns ``True`` when the listener was removed, ``False``
        when it wasn't registered in the first place. Never raises \u2014
        callers typically use this during test teardown where a
        missing listener is not a bug.
        """
        listeners = self._listeners.get(event_type)
        if not listeners:
            return False
        for index, entry in enumerate(listeners):
            if _registered(entry) == fn:
                del listeners[index]
                self._changed()
                return True
        return False

    def listener_count(self, event_type: type[LifecycleEvent]) -> int:
        """Total listeners that would be invoked for ``event_type``.

        Walks the MRO the same way :meth:`emit` does, so a listener
        on ``LifecycleEvent`` is counted once for every concrete
        subclass. Primarily useful for tests and diagnostics.
        """
        return len(self._listeners_for(event_type))

    def wants(self, event_type: type[LifecycleEvent]) -> bool:
        """``True`` when emitting ``event_type`` would reach at least one listener.

        The framework asks before *building* an event, so an app nobody
        subscribes to pays neither the object nor the call. The answer is cached
        per event class and dropped whenever a listener is added, removed or
        cleared (a listener on a base class such as ``LifecycleEvent`` counts).
        """
        try:
            return self._wants[event_type]
        except KeyError:
            cache = self._wants
            wanted = cache[event_type] = self.listener_count(event_type) > 0
            return wanted

    def clear(self) -> None:
        """Remove every listener.

        Primarily useful between tests when the same ``SignalBus``
        is reused across cases.
        """
        self._listeners.clear()
        self._changed()

    # ------------------------------------------------------------------
    # Emission
    # ------------------------------------------------------------------

    async def emit(self, event: LifecycleEvent) -> None:
        """Fire ``event`` to every registered listener.

        Listeners registered on any class in the event's MRO are
        invoked, in registration order within a class and
        most-specific-first across classes. Async listeners are
        awaited sequentially; sync listeners run inline.

        Exceptions inside listeners are logged through the bus's
        :class:`~lauren.logging.Logger` and then swallowed so a
        misbehaving listener can never break the request path.
        """
        # Fast path: if the bus has no listeners at all we skip the
        # MRO walk entirely. This matters because ``emit`` is called
        # on every request and the typical app starts with zero
        # listeners registered.
        if not self._listeners:
            return
        # A tuple nothing mutates: a listener removing itself or registering
        # a sibling during emission affects the next event, not this one.
        try:
            listeners = self._resolved[type(event)]
        except KeyError:
            listeners = self._listeners_for(type(event))
        for fn in listeners:
            try:
                result = fn(event)
                if result is not None and _inspect.isawaitable(result):
                    await result
            except Exception as exc:
                # Keep observability failures out of the request path.
                # We log through the bus's Logger if provided, else
                # fall back to the root stdlib logger so nothing is
                # silently lost.
                self._log_listener_error(fn, event, exc)

    async def _emit_to_all(self, event: LifecycleEvent) -> None:
        """:meth:`emit`, but a cancellation does not skip the listeners still to be called.

        For events that come in pairs: whoever saw the first must see the second.
        When the task is cancelled while a listener runs, the later ones are
        called as :meth:`emit_sync` does, and the cancellation propagates.
        """
        listeners = self._listeners_for(type(event))
        for index, fn in enumerate(listeners):
            try:
                result = fn(event)
                if result is not None and _inspect.isawaitable(result):
                    await result
            except asyncio.CancelledError:
                self._call_now(listeners[index + 1 :], event)
                raise
            except Exception as exc:
                self._log_listener_error(fn, event, exc)

    def emit_sync(self, event: LifecycleEvent) -> None:
        """Synchronous variant of :meth:`emit`.

        Used from framework code paths that are not themselves async
        (startup / shutdown construction). Async listeners are
        scheduled on the running loop when one is available and
        otherwise skipped \u2014 we never create an event
        loop just to run a listener, because doing so would subtly
        break applications that rely on a specific loop policy.
        The bus keeps those tasks until they finish and logs their
        failures; ``LaurenApp.shutdown`` waits for them within its
        ``drain_timeout`` and cancels the rest.
        """
        if self._listeners:
            self._call_now(self._listeners_for(type(event)), event)

    # ------------------------------------------------------------------
    # Internals
    # ------------------------------------------------------------------

    def _copy_from(self, other: "SignalBus") -> None:
        """Register the listeners of ``other`` here too, with their options."""
        for event_type, entries in other._listeners.items():
            for entry in entries:
                if isinstance(entry, _Managed):
                    background, timeout, max_running = entry.options
                    self.on(
                        event_type,
                        background=background,
                        timeout=timeout,
                        max_running=max_running if background else None,
                    )(entry.fn)
                else:
                    self.on(event_type)(entry)

    def _changed(self) -> None:
        """Forget what was resolved; call it *after* changing ``_listeners``.

        New dicts rather than ``clear()``: a thread resolving at this moment stores
        its outdated answer in the dict it started with, where nobody looks again.
        """
        self._resolved = {}
        self._wants = {}

    def _listeners_for(self, event_type: type[LifecycleEvent]) -> tuple[Listener, ...]:
        """The listeners an ``event_type`` event reaches, in the order :meth:`emit` calls them."""
        cache = self._resolved
        found = cache.get(event_type)
        if found is None:
            listeners: list[Listener] = []
            for base in event_type.__mro__:
                listeners.extend(self._listeners.get(base, ()))
                if base is LifecycleEvent:
                    break
            found = cache[event_type] = tuple(listeners)
        return found

    def _call_now(self, listeners: tuple[Listener, ...], event: LifecycleEvent) -> None:
        """Call sync listeners inline and start async ones as tasks; awaits nothing."""
        for fn in listeners:
            try:
                result = fn(event)
                if result is not None and _inspect.isawaitable(result):
                    # Best-effort: schedule on the current loop if any.
                    try:
                        asyncio.get_running_loop()
                    except RuntimeError:
                        # No loop \u2014 drop the coroutine to avoid a
                        # "never awaited" warning storm; a sync
                        # callsite cannot meaningfully await here.
                        if hasattr(result, "close"):
                            result.close()
                    else:
                        self._start(fn, event, result)
            except Exception as exc:
                self._log_listener_error(fn, event, exc)

    def _start(self, fn: Listener, event: LifecycleEvent, result: Awaitable[Any]) -> asyncio.Task[None]:
        """Await ``result`` in a task that shutdown drains."""
        # The loop itself only keeps a weak reference to a task.
        task = asyncio.get_running_loop().create_task(self._finish(fn, event, result))
        self._tasks.add(task)
        task.add_done_callback(self._tasks.discard)
        return task

    async def _finish(self, fn: Listener, event: LifecycleEvent, result: Awaitable[Any]) -> None:
        _listener_task.set(asyncio.current_task())
        try:
            await result
        except Exception as exc:
            self._log_listener_error(fn, event, exc)

    async def _drain(self, timeout: float) -> None:
        """Shutdown: await the listeners nobody awaits, then cancel the rest.

        Takes ``timeout`` seconds at most, plus ``_CANCEL_GRACE_S`` for listeners that
        resist their cancellation. Skips the listener that is shutting the app down, also
        when it does so in a task of its own (``wait_for(app.shutdown(), 5)``): it waits for
        this very call, and cancelling it would cancel the shutdown. Skips tasks of other
        event loops too (a bus can be shared).
        """
        loop = asyncio.get_running_loop()
        deadline = loop.time() + timeout
        this = _listener_task.get()
        while tasks := [t for t in tuple(self._tasks) if t is not this and t.get_loop() is loop]:
            # Again after each round: a listener may have emitted something itself.
            remaining = max(0.0, deadline - loop.time())
            _, late = await asyncio.wait(tasks, timeout=remaining)
            if late:
                self._warn(
                    f"Signal listener drain timeout after {timeout:.1f}s; cancelling {len(late)} task(s)",
                    context="Shutdown",
                    tasks=len(late),
                )
                for task in late:
                    task.cancel()
                await asyncio.wait(late, timeout=_CANCEL_GRACE_S)
            if late or not remaining:
                return

    def _warn(self, message: str, *, context: str, **fields: Any) -> None:
        if self._logger is not None:
            self._logger.warn(message, context=context, **fields)
        else:
            _stdlib_logging.getLogger("lauren.signals").warning(message)

    def _log_listener_error(self, fn: Listener, event: LifecycleEvent, exc: BaseException) -> None:
        """Record a listener failure without escalating it."""
        name = _name_of(_registered(fn))
        event_name = type(event).__name__
        if self._logger is not None:
            self._logger.error(
                f"signal listener {name} failed on {event_name}: {exc}",
                context="SignalBus",
                listener=name,
                event=event_name,
                error=type(exc).__name__,
            )
        else:  # pragma: no cover - fallback for tests without a logger
            _stdlib_logging.getLogger("lauren.signals").exception(
                "signal listener %s failed on %s", name, event_name
            )


# ---------------------------------------------------------------------------
# Module-level convenience
# ---------------------------------------------------------------------------


_default_bus: SignalBus | None = None


def get_default_bus() -> SignalBus:
    """Return (and lazily create) the process-wide default bus.

    Apps that don't care about multi-app isolation can register on
    this bus and every :class:`LaurenApp` built without an explicit
    bus will copy its listeners at construction time. Multi-app
    setups should create an explicit :class:`SignalBus` and pass it
    via ``LaurenFactory.create(signals=...)``.
    """
    global _default_bus
    if _default_bus is None:
        _default_bus = SignalBus()
    return _default_bus


def on(
    event_type: type[E],
    *,
    background: bool = False,
    timeout: float | None = None,
    max_running: int | None = None,
) -> Callable[[Listener], Listener]:
    """Decorator that registers against the process-wide default bus.

    Convenience shortcut so user code can write ``@on(RequestComplete)``
    at module level without threading an app instance around. When a
    :class:`LaurenApp` is later constructed, its bus is seeded with
    the default bus's listeners. The options are those of
    :meth:`SignalBus.on`.
    """
    return get_default_bus().on(event_type, background=background, timeout=timeout, max_running=max_running)


# ---------------------------------------------------------------------------
# OS-signal handlers (kept from the original module)
# ---------------------------------------------------------------------------


def _handler_owner(sig: int) -> str:
    """The module whose handler ``sig`` has now; ``""`` when no server or program set one."""
    handler = signal.getsignal(sig)
    if not callable(handler) or handler is signal.default_int_handler:
        return ""
    # A ``functools.partial`` or bound method says where its function comes from.
    owner = str(getattr(getattr(handler, "func", handler), "__module__", None) or "unknown code")
    if owner in ("asyncio.runners", "anyio._backends._asyncio"):
        return ""  # Ctrl-C of ``asyncio.run()``: it cancels the main task, no server depends on it
    return owner


def install_signal_handlers(
    app: "LaurenApp",
    *,
    signals: Iterable[int] = DEFAULT_SIGNALS,
    drain_timeout: float = 10.0,
    shutdown_delay: float = 0.0,
    hand_over: bool = False,
    loop: asyncio.AbstractEventLoop | None = None,
) -> asyncio.Event:
    """Install async signal handlers that shut the app down gracefully.

    On the first handled signal the handler calls ``app.begin_draining()``
    (``READY → DRAINING``: readiness probes answer 503 while requests are
    still served), waits ``shutdown_delay`` seconds so load balancers polling
    readiness notice, then schedules ``app.shutdown(drain_timeout=...)``.

    ``hand_over=True`` is for a server that handles the signals itself, such as
    uvicorn; call this function while the app starts, when the server's handlers
    are in place. After ``shutdown_delay`` the app's WebSocket connections and
    endless streams (``on_shutdown="end"``) are ended (``app.close_connections()``),
    then the server's own handler is called, which stops the server and with it
    the app. A second signal reaches the server at once. Without an earlier
    handler ``app.shutdown()`` runs as usual; a handler set with
    ``loop.add_signal_handler`` cannot be called and is left alone, with a
    ``RuntimeWarning``: use ``lauren.servers.serve_hypercorn`` for hypercorn.

    Without ``hand_over`` the handlers of a server are replaced: the app stops and
    the server keeps running. A ``RuntimeWarning`` says so.

    Returns an :class:`asyncio.Event` that fires once a handled signal has
    been received. Callers can ``await event.wait()`` to block until that
    moment (useful in a ``run_forever`` loop).

    The handlers are idempotent \u2014 delivering multiple signals never produces
    a second shutdown; the first wins and subsequent ones are logged.
    """
    if isinstance(shutdown_delay, bool) or not isinstance(shutdown_delay, (int, float)) or shutdown_delay < 0:
        raise ValueError(f"shutdown_delay must be a number of seconds >= 0, got {shutdown_delay!r}")
    loop = loop or asyncio.get_event_loop()
    event = asyncio.Event()
    logger = app.logger
    tasks: set[asyncio.Task[Any]] = set()

    servers: dict[int, Callable[[int, Any], Any]] = {}
    server_knows = False

    def _tell_server(signum: int) -> None:
        nonlocal server_knows
        server_knows = True
        servers[signum](signum, None)

    async def _hand_over(signum: int) -> None:
        try:
            await app.close_connections()
        finally:
            if not server_knows:  # a second signal is an order to hurry
                _tell_server(signum)

    def _shutdown(signum: int) -> None:
        work = _hand_over(signum) if signum in servers else app.shutdown(drain_timeout=drain_timeout)
        task = loop.create_task(work)
        tasks.add(task)  # keep a reference until it finishes
        task.add_done_callback(tasks.discard)

    def _handler(signum: int) -> None:
        sig_name = signal.Signals(signum).name
        if event.is_set():
            if signum in servers:
                _tell_server(signum)
                return
            logger.warn(
                f"Signal {sig_name} received during shutdown; ignoring.",
                context="Shutdown",
                signal=sig_name,
            )
            return
        logger.log(
            f"Signal {sig_name} received \u2014 beginning graceful shutdown",
            context="Shutdown",
            signal=sig_name,
        )
        event.set()
        app.begin_draining(reason=f"signal {sig_name}")
        if shutdown_delay > 0:
            logger.log(
                f"Shutdown starts in {shutdown_delay}s (readiness now fails)",
                context="Shutdown",
                shutdown_delay=shutdown_delay,
            )
            loop.call_later(shutdown_delay, lambda: _shutdown(signum))
        else:
            _shutdown(signum)

    replaced: list[tuple[str, str]] = []
    left: list[str] = []
    for sig in signals:
        owner = _handler_owner(sig)
        if owner:
            # Set with ``loop.add_signal_handler``: such a handler cannot be read back, only replaced.
            of_the_loop = owner.split(".")[0] in ("asyncio", "uvloop")
            if not hand_over:
                replaced.append((signal.Signals(sig).name, "" if of_the_loop else owner))
            elif of_the_loop:
                left.append(signal.Signals(sig).name)
                continue
            else:
                servers[int(sig)] = cast("Callable[[int, Any], Any]", signal.getsignal(sig))
        try:
            loop.add_signal_handler(sig, _handler, sig)
        except (NotImplementedError, RuntimeError):
            # Windows or non-main-thread loops: fall back to signal.signal.
            try:
                signal.signal(sig, lambda s, f, _h=_handler: _h(s))  # type: ignore[misc]
            except (ValueError, OSError):  # pragma: no cover - platform-dep
                logger.warn(
                    f"Could not install handler for {signal.Signals(sig).name}",
                    context="Shutdown",
                )
    # ``warnings`` rather than the app's logger, which is silent unless one is configured.
    if left:
        warnings.warn(
            f"install_signal_handlers(hand_over=True): the {', '.join(left)} handler belongs to the event "
            "loop (hypercorn sets it there) and cannot be called; it was left in place. Start hypercorn with "
            "lauren.servers.serve_hypercorn(), or await app.close_connections() in the server's shutdown trigger.",
            RuntimeWarning,
            stacklevel=2,
        )
    if replaced:
        owners = sorted({owner for _, owner in replaced if owner})
        fix = (
            "Pass hand_over=True to call them after the app has closed its connections."
            if owners
            else "Leave the signals to the server and await app.close_connections() in its shutdown trigger."
        )
        warnings.warn(
            f"install_signal_handlers() replaced the {', '.join(name for name, _ in replaced)} handlers of "
            f"{', '.join(owners) or 'the event loop'}. If they belong to the server, it will keep running "
            f"after the app has stopped. {fix}",
            RuntimeWarning,
            stacklevel=2,
        )
    return event


async def wait_for_shutdown(event: asyncio.Event) -> None:
    """Convenience: ``await wait_for_shutdown(event)`` to block until set."""
    await event.wait()


__all__ = [
    # Lifecycle state
    "AppLifecycleState",
    # Lifecycle event types
    "LifecycleEvent",
    "LifecycleStateChanged",
    "HealthChanged",
    "StartupBegin",
    "StartupComplete",
    "RequestReceived",
    "RequestRouted",
    "RequestComplete",
    "RequestFinished",
    "WebSocketConnected",
    "WebSocketMessageHandled",
    "WebSocketClosed",
    "ShutdownBegin",
    "BackgroundTaskStarted",
    "BackgroundTaskComplete",
    "BackgroundTaskFailed",
    "EventHandlerFailed",
    "HostedServiceStarted",
    "HostedServiceStopped",
    "HostedServiceFailed",
    "JobStarted",
    "JobCompleted",
    "JobFailed",
    "JobSkipped",
    # Bus
    "SignalBus",
    "on",
    "get_default_bus",
    # OS signals (legacy)
    "DEFAULT_SIGNALS",
    "install_signal_handlers",
    "wait_for_shutdown",
]
