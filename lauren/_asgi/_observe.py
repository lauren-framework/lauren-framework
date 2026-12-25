"""Dispatcher-side observability: opening and closing the request context, ``RequestFinished``, phase timings.

``LaurenApp.__call__`` / ``handle`` stay readable by calling the few functions
here. Nothing in this module runs per request unless the feature is used: the
context is one slotted object and one ``ContextVar`` set / reset, events are
built only when ``SignalBus.wants()`` says somebody listens, and the byte-counting
``send`` wrapper and the phase-timing seams exist only when a listener or
``ObservabilityConfig(phase_timings=...)`` asks for them.
"""

from __future__ import annotations

import asyncio
from time import monotonic, perf_counter
from typing import Any, Awaitable, Callable

import anyio.to_thread

from .._context import _CURRENT, ObservabilityRuntime, RequestContext
from ..exceptions import RequestTimeoutError
from ..signals import RequestFinished
from ..types import Request, Response
from ._lifetime import CLIENT_CLOSED_STATUS

_Send = Callable[[dict[str, Any]], Awaitable[None]]


def open_http(obs: ObservabilityRuntime, method: str, path: str, hdr: Any) -> RequestContext:
    """Create the context of one HTTP request and make it current (``close_context`` undoes it).

    When a context is already current (the request is served inside another
    lauren app's mount, or inside a job) the new one derives from it, so the
    request id and trace follow the work and the route is prefixed.
    """
    enclosing = _CURRENT.get()
    if enclosing is None:
        ctx = RequestContext._http(obs, method, path, hdr)
    else:
        ctx = enclosing.child("http", method=method, path=path, route=None)
        ctx._obs = obs
        ctx.timings = {} if obs.timings else None
    ctx._token = _CURRENT.set(ctx)
    return ctx


def open_websocket(obs: ObservabilityRuntime, path: str, hdr: Any) -> RequestContext:
    """Create the context of one WebSocket connection and make it current."""
    enclosing = _CURRENT.get()
    if enclosing is None:
        ctx = RequestContext("websocket", None, path, runtime=obs)
        ctx._hdr = hdr
    else:
        ctx = enclosing.child("websocket", method=None, path=path, route=None)
        ctx._obs = obs
    ctx._token = _CURRENT.set(ctx)
    return ctx


def close_context(ctx: RequestContext) -> None:
    """Reset the slot to what it held before ``open_*`` and drop the pooled DI scope."""
    ctx._lease = None
    token, ctx._token = ctx._token, None
    if token is not None:
        _CURRENT.reset(token)


def enter_mount(obs: ObservabilityRuntime, scope: dict[str, Any], prefix: str) -> Any:
    """Make a context current for a request handed to a mounted app; returns the reset token.

    A lauren sub-app derives its own context from it (same request id and
    trace, route prefixed with the mount prefix); a foreign ASGI app just sees
    ``route == "<mount:/prefix>"`` through ``current_context()``.
    """
    enclosing = _CURRENT.get()
    kind = "websocket" if scope["type"] == "websocket" else "http"
    base = enclosing._prefix if enclosing is not None else ""
    if enclosing is None:
        ctx = RequestContext(kind, scope.get("method"), scope.get("path", ""), runtime=obs)
        ctx._hdr = scope.get("headers")
    else:
        ctx = enclosing.child(kind, method=scope.get("method"), path=scope.get("path", ""), route=None)
    ctx.route = f"<mount:{base}{prefix}>"
    ctx._prefix = base + prefix
    return _CURRENT.set(ctx)


def exit_mount(token: Any) -> None:
    """Undo :func:`enter_mount`."""
    _CURRENT.reset(token)


def detached_context(request: Request) -> RequestContext:
    """A context for a handler that asks for one although the app was not entered through ASGI."""
    return RequestContext("http", request.method, request.path)


# ---------------------------------------------------------------------------
# RequestFinished
# ---------------------------------------------------------------------------


class CountingSend:
    """Wraps ``send`` to learn what actually reached the server: status, body bytes, whether it started.

    Built only for a request somebody listens to :class:`RequestFinished` for.
    A chunk counts once ``send`` returned, so a chunk the server refused
    (``OSError``) is not "sent".
    """

    __slots__ = ("_send", "bytes", "started", "status", "pathsend")

    def __init__(self, send: _Send) -> None:
        self._send = send
        self.bytes = 0
        self.started = False
        self.status = 0
        self.pathsend = False

    async def __call__(self, message: dict[str, Any]) -> None:
        await self._send(message)
        kind = message["type"]
        if kind == "http.response.body":
            body = message.get("body")
            if body:
                self.bytes += len(body)
        elif kind == "http.response.start":
            self.started = True
            self.status = message["status"]
        elif kind == "http.response.pathsend":
            self.pathsend = True


async def finish_http(
    ctx: RequestContext, request: Request, response: Response | None, *, cancelled: bool = False
) -> None:
    """Close out one HTTP request: flag the disconnect, total the timings, emit ``RequestFinished`` once.

    ``response`` is what the pipeline produced (``None`` when it never did);
    ``cancelled`` means the request task was cancelled, where only the
    non-awaiting ``emit_sync`` is safe.
    """
    if ctx._finished:
        return
    ctx._finished = True
    if ctx._on_finish is not None:
        callbacks, ctx._on_finish = ctx._on_finish, None
        for callback in callbacks:
            callback()
    obs = ctx._obs
    if request._disconnected:
        ctx.client_disconnected = True
    duration = perf_counter() - ctx.started_at
    timings = ctx.timings
    if timings is not None:
        timings["total"] = duration
    if ctx.route is None:
        ctx.route = obs.unmatched
    signals = obs.signals
    if signals is None or not signals.wants(RequestFinished):
        return
    life = request._life
    counter: CountingSend | None = ctx._counter
    error = ctx._error
    disconnected = ctx.client_disconnected
    started = counter.started if counter is not None else response is not None
    if life is not None and life.abandoned:
        status, sent, streamed, disconnected = CLIENT_CLOSED_STATUS, 0, False, True
    else:
        streamed = response is not None and response.stream_body is not None
        sent = counter.bytes if counter is not None else 0
        if counter is not None and counter.pathsend and response is not None:
            sent = _declared_length(response)
        if started and counter is not None and counter.status:
            status = counter.status
        elif response is not None and (started or not disconnected):
            status = response.status
        elif error is not None and not disconnected and not isinstance(error, asyncio.CancelledError):
            status = 500
        else:
            status = CLIENT_CLOSED_STATUS
    timed_out = isinstance(error, RequestTimeoutError)
    event = RequestFinished(  # positional, in field order: half the cost of keywords
        monotonic(),
        ctx,
        status,
        sent,
        streamed,
        disconnected,
        timed_out,
        duration,
        None if disconnected and not timed_out else error,
    )
    if cancelled:
        signals.emit_sync(event)
    else:
        await signals.emit(event)


async def end_http(ctx: RequestContext, request: Request, response: Response | None, cancelled: bool) -> None:
    """The last step of ``__call__``: finish the request if nothing did yet, then reset the slot."""
    try:
        if not ctx._finished:
            await finish_http(ctx, request, response, cancelled=cancelled)
    finally:
        close_context(ctx)


def _declared_length(response: Response) -> int:
    declared = response.headers.get("content-length")
    try:
        return int(declared) if declared is not None else 0
    except ValueError:
        return 0


# ---------------------------------------------------------------------------
# Response headers: request id echo, Server-Timing
# ---------------------------------------------------------------------------

#: The phases ``Server-Timing`` can carry: the ones that are over before the headers are sent.
_HEADER_PHASES = ("routing", "guards", "extraction", "handler", "serialization")


def stamp_response(ctx: RequestContext, response: Response) -> Response:
    """Add the request id (``echo_request_id``) and ``Server-Timing`` to ``response``.

    Returns a copy when it adds anything — a response object may be shared
    (a module-level constant, a cached value), so it is never mutated. A header
    the application already set is left alone.
    """
    obs = ctx._obs
    existing = response.headers
    added: dict[str, str] = {}
    if obs.echo and obs.header not in existing:
        added[obs.header] = ctx.request_id
    if obs.server_timing and ctx.timings and "server-timing" not in existing:
        timings = ctx.timings
        parts = [f"{name};dur={timings[name] * 1000:.2f}" for name in _HEADER_PHASES if name in timings]
        if parts:
            added["server-timing"] = ", ".join(parts)
    return response.with_headers(added) if added else response


# ---------------------------------------------------------------------------
# Phase timings
# ---------------------------------------------------------------------------


async def timed_call(
    compiled: Any,
    bound: Callable[..., Any],
    kwargs: dict[str, Any],
    request: Request,
    timings: dict[str, float],
    started: float,
) -> Any:
    """Call the handler (as the dispatcher does) recording the ``extraction`` and ``handler`` phases.

    ``started`` is when the controller was being resolved and the arguments
    bound; the handler's own time starts now.
    """
    began = perf_counter()
    timings["extraction"] = began - started
    try:
        if compiled.is_coroutine:
            return await bound(**kwargs)
        if compiled.lifetime is not None:
            return await compiled.lifetime.run_sync(request, bound, kwargs)
        return await anyio.to_thread.run_sync(lambda: bound(**kwargs))
    finally:
        timings["handler"] = perf_counter() - began


def timed_coerce(
    inner: Callable[[], Awaitable[Response]], timings: dict[str, float]
) -> Callable[[], Awaitable[Response]]:
    """Wrap the handler-plus-coercion step: what the handler did not take is ``serialization``."""

    async def run() -> Response:
        began = perf_counter()
        response = await inner()
        spent = perf_counter() - began - timings.get("extraction", 0.0) - timings.get("handler", 0.0)
        timings["serialization"] = spent if spent > 0.0 else 0.0
        return response

    return run


__all__ = [
    "CountingSend",
    "close_context",
    "detached_context",
    "end_http",
    "enter_mount",
    "exit_mount",
    "finish_http",
    "open_http",
    "open_websocket",
    "stamp_response",
    "timed_call",
    "timed_coerce",
]
