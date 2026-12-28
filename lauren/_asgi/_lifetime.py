"""Request lifetime: disconnect policy, time budgets and stream cancellation.

The dispatcher stays untouched for a route that neither opts in nor streams: a
route's policy is resolved once at startup (:func:`compile_policy`) into a
:class:`RoutePolicy`, or ``None``, and the request path only asks
``compiled.lifetime is not None``. Everything that runs per request lives here:

* :meth:`RoutePolicy.run` wraps the guards + interceptors + extraction + handler
  stage in one ``anyio.CancelScope`` that a client disconnect
  (``on_disconnect="cancel"``) or an expired budget (``timeout=``) cancels;
* :func:`send_stream` races a streaming response body against the disconnect
  watcher, so a producer stops (and its ``finally`` runs) when the client leaves;
* :func:`abandon` produces the 499 outcome of a request whose client left before
  any response was started.
"""

from __future__ import annotations

import asyncio
import contextvars
import inspect
import logging
import math
import time
from dataclasses import dataclass
from typing import Any, Awaitable, Callable

import anyio
import anyio.to_thread

from .._context import current_context
from .._deadline import DEADLINE_HEADER, UNSET_TIMEOUT, Deadline, is_valid_timeout
from .._disconnect import ensure_watcher, life_of
from .._stalled import SENDING, Sending
from .._stream_shutdown import OpenStream, OpenStreams, log_failed_cleanup
from ..decorators import ON_DISCONNECT_POLICIES
from ..exceptions import RequestTimeoutError, StartupError
from ..types import Request, Response

#: The status of a request whose client left before the response started
#: (nginx's "client closed request"); it exists in telemetry, never on the wire.
CLIENT_CLOSED_STATUS = 499

#: ``to_thread.run_sync`` spells "let the caller go while the thread finishes"
#: ``abandon_on_cancel`` since anyio 4.1 and ``cancellable`` before.
_ABANDON_KWARG = (
    "abandon_on_cancel"
    if "abandon_on_cancel" in inspect.signature(anyio.to_thread.run_sync).parameters
    else "cancellable"
)

_ABANDON_OPTIONS: dict[str, Any] = {_ABANDON_KWARG: True}

#: The deadline of a request without a budget (a shared, stateless value).
UNBOUNDED = Deadline(math.inf)


@dataclass(frozen=True, slots=True)
class AppLifetime:
    """The app-wide defaults a route's policy falls back to."""

    on_disconnect: str = "continue"
    default_timeout: float | None = None
    trust_deadline_header: bool = False
    #: Seconds a client may take nothing of what is sent to it.
    send_timeout: float | None = 60.0


def check_app_lifetime(
    on_disconnect: Any, default_timeout: Any, trust_deadline_header: Any, send_timeout: Any = 60.0
) -> AppLifetime:
    """Validate the ``LaurenFactory.create`` options of the lifetime feature."""
    if on_disconnect not in ON_DISCONNECT_POLICIES:
        raise StartupError(
            f"on_disconnect must be one of {', '.join(map(repr, ON_DISCONNECT_POLICIES))}, got {on_disconnect!r}",
            detail={"reason": "invalid_on_disconnect", "got": repr(on_disconnect)},
        )
    for name, seconds in (("default_timeout", default_timeout), ("send_timeout", send_timeout)):
        if seconds is not None and not is_valid_timeout(seconds):
            raise StartupError(
                f"{name} must be a positive, finite number of seconds or None, got {seconds!r}",
                detail={"reason": "invalid_timeout", "got": repr(seconds)},
            )
    if not isinstance(trust_deadline_header, bool):
        raise StartupError(
            f"trust_deadline_header must be a bool, got {trust_deadline_header!r}",
            detail={"reason": "invalid_trust_deadline_header", "got": repr(trust_deadline_header)},
        )
    return AppLifetime(
        on_disconnect,
        None if default_timeout is None else float(default_timeout),
        trust_deadline_header,
        None if send_timeout is None else float(send_timeout),
    )


@dataclass(frozen=True, slots=True)
class RoutePolicy:
    """What the dispatcher does around one route's request stage (built at startup)."""

    #: Cancel the stage when the client disconnects (``on_disconnect="cancel"``).
    cancel: bool
    #: The time budget in seconds, or ``None``.
    timeout: float | None
    #: Adopt a budget the caller sent in ``X-Request-Deadline-Ms`` (``trust_deadline_header=True``).
    inbound: bool

    @property
    def can_time_out(self) -> bool:
        """``True`` when the route can answer 504 (a budget of its own or an adopted one)."""
        return self.timeout is not None or self.inbound

    async def run(self, call: Callable[[Request], Awaitable[Response]], request: Request) -> Response:
        """Run ``call(request)`` under this route's scope.

        A client that leaves yields the 499 outcome (:func:`abandon`); an
        exhausted budget raises ``RequestTimeoutError`` (504) into the normal
        error pipeline. Anything else — including the cancellation of the whole
        request task — passes through untouched.
        """
        timeout = self.timeout
        if self.inbound:
            timeout = _adopt_inbound_budget(request, timeout)
        life = life_of(request)
        scope = anyio.CancelScope(
            deadline=anyio.current_time() + timeout if timeout is not None else math.inf
        )
        response: Response | None = None
        with scope:
            if timeout is not None:
                life.deadline = Deadline(time.monotonic() + timeout, scope=scope)
                context = current_context()
                if context is not None:
                    context.deadline = life.deadline  # library code reads the budget without a parameter
            cancel = scope.cancel
            watcher = ensure_watcher(request) if self.cancel else None
            if watcher is not None:
                watcher.on_fire(cancel)
            try:
                response = await call(request)
            finally:
                if watcher is not None:
                    watcher.discard(cancel)
        if response is not None:
            return response
        # No response: the scope absorbed a cancellation (another exception would have propagated).
        if request._disconnected:
            return abandon(request)
        budget = "a time budget" if timeout is None else f"its {timeout:g}s time budget"
        raise RequestTimeoutError(f"the request exceeded {budget}", detail={"timeout": timeout})

    async def run_sync(self, request: Request, fn: Callable[..., Any], kwargs: dict[str, Any]) -> Any:
        """Run a sync handler in a worker thread the scope may abandon.

        A thread cannot be interrupted: when the scope is cancelled the caller
        is released and the thread's result is dropped. The pooled ``kwargs``
        are copied (the arena clears them), and the ``Request`` is kept out of
        the pool because the abandoned thread may still read it.
        """
        arguments = dict(kwargs)
        try:
            return await anyio.to_thread.run_sync(lambda: fn(**arguments), **_ABANDON_OPTIONS)
        except asyncio.CancelledError:
            life_of(request).no_pool = True
            raise


def _adopt_inbound_budget(request: Request, own: float | None) -> float | None:
    """The tighter of the route's budget and the caller's ``X-Request-Deadline-Ms`` header."""
    raw = request.headers.get(DEADLINE_HEADER)
    if raw is None:
        return own
    try:
        milliseconds = float(raw)
    except ValueError:
        return own
    if not 0 <= milliseconds < math.inf:  # negative, NaN and infinite budgets are ignored
        return own
    seconds = milliseconds / 1000
    return seconds if own is None else min(own, seconds)


class _NoModuleDefaults:
    """The module level of a route whose module declares no ``on_disconnect=`` / ``timeout=``."""

    on_disconnect: str | None = None
    timeout: Any = UNSET_TIMEOUT


def compile_policy(
    route_meta: Any, controller_meta: Any, app: AppLifetime, module_meta: Any = _NoModuleDefaults
) -> tuple[str, float | None, RoutePolicy | None]:
    """Resolve route > controller > module > app into ``(on_disconnect, timeout, policy)``.

    ``module_meta`` is anything with ``on_disconnect`` / ``timeout`` attributes: the
    owning module's effective :class:`~lauren._modules._routing.ModulePolicies` (the
    closest module of its routing tree that declares one).

    ``policy`` is ``None`` when the route needs nothing around its request
    stage: it neither cancels on disconnect nor has a time budget (nor adopts
    an inbound one). A ``timeout=None`` on the route, the controller or the
    module opts out of the app default *and* of an inbound budget.
    """
    on_disconnect = (
        route_meta.on_disconnect
        or controller_meta.on_disconnect
        or module_meta.on_disconnect
        or app.on_disconnect
    )
    opted_out = False
    timeout: float | None = app.default_timeout
    for level in (route_meta, controller_meta, module_meta):
        declared = level.timeout
        if declared is not UNSET_TIMEOUT:
            timeout = declared
            opted_out = declared is None
            break
    cancel = on_disconnect == "cancel"
    inbound = app.trust_deadline_header and not opted_out
    if not cancel and timeout is None and not inbound:
        return on_disconnect, timeout, None
    return on_disconnect, timeout, RoutePolicy(cancel=cancel, timeout=timeout, inbound=inbound)


def deadline_of(request: Request) -> Deadline:
    """The ``Deadline`` a handler parameter receives: the route's budget, else an unbounded one."""
    life = request._life
    if life is not None and life.deadline is not None:
        deadline: Deadline = life.deadline
        return deadline
    return UNBOUNDED


def abandon(request: Request) -> Response:
    """The outcome of a request whose client left before a response started.

    Nothing is sent; the 499 response only carries the status to telemetry
    (``RequestComplete``) and the request log.
    """
    life_of(request).abandoned = True
    return Response(b"", status=CLIENT_CLOSED_STATUS)


def is_client_gone(request: Request, exc: BaseException) -> bool:
    """``True`` for a connection error raised while the client is known to be gone."""
    return request._disconnected and isinstance(exc, ConnectionError)


async def close_unread_stream(stream: Any) -> None:
    """``aclose()`` a streaming body whose rest nobody reads; errors are logged."""
    aclose = getattr(stream, "aclose", None)
    if aclose is None:
        return
    try:
        await aclose()
    except asyncio.CancelledError:
        raise
    except Exception:
        logging.getLogger("lauren").warning("closing an unread streaming body failed", exc_info=True)


#: A stream lets the event loop go on at least this often (seconds), also when neither its
#: producer nor the server ever waits. Nothing else would run then, and nobody would notice
#: that the client has left.
_TURN = 0.02


async def send_stream(
    request: Request,
    stream: Any,
    send: Callable[[dict[str, Any]], Awaitable[None]],
    endable: OpenStreams | None = None,
) -> None:
    """Send a streaming response body, stopping as soon as the client disconnects.

    With ``endable`` the app may also end it (``close_connections()``): the producer is
    closed the same way, but the body is completed, so the client sees a normal end.

    The body loop runs under a cancel scope the request's disconnect watcher
    cancels, so a producer blocked in ``await`` gets ``CancelledError`` (its
    ``finally`` runs) and one suspended at a ``yield`` is closed with
    ``aclose()``. Whatever the reason the loop ended early — a disconnect, a
    ``send`` that raised (``OSError`` on ASGI >= 2.4 servers), a producer error
    — the response has started and cannot be replaced, so the failure ends the
    body silently and the server closes the connection.
    """
    watcher = ensure_watcher(request)
    opened = endable.add() if endable is not None else None
    finished = False
    progress = Sending()
    progress.request, progress.send, progress.context = request, send, contextvars.copy_context()
    token = SENDING.set(progress)
    turn = time.monotonic()  # when the event loop last ran something else, at the latest
    try:
        with anyio.CancelScope() as scope:
            watcher.on_fire(scope.cancel)
            try:
                if opened is not None:
                    await _send_until_ended(stream, send, opened, progress)
                else:
                    async for chunk in stream:
                        if isinstance(chunk, str):
                            chunk = chunk.encode("utf-8")
                        progress.steps += 1
                        await send({"type": "http.response.body", "body": chunk, "more_body": True})
                        progress.steps += 1
                        if time.monotonic() - turn > _TURN:
                            await asyncio.sleep(0)
                            turn = time.monotonic()
                # Servers answer ``receive()`` with ``http.disconnect`` once a response
                # completes: stop watching before the last chunk so that is not
                # mistaken for a client that left.
                watcher.discard(scope.cancel)
                watcher.stop()
                progress.steps += 1
                await send({"type": "http.response.body", "body": b"", "more_body": False})
                finished = True
            except asyncio.CancelledError:
                raise
            except Exception as exc:
                # Inside ``send()``, an OSError is the connection, not the producer.
                sending = progress.steps % 2 or (opened is not None and not opened.waiting)
                if sending and isinstance(exc, OSError):
                    request._note_disconnect()
            finally:
                watcher.discard(scope.cancel)
    finally:
        progress.request = progress.send = progress.context = None
        SENDING.reset(token)
        try:
            if not finished:
                # The loop stopped early (disconnect, failed send, producer error, server
                # shutdown): a producer suspended at a ``yield`` still has its ``finally`` to run.
                await close_unread_stream(stream)
        finally:
            if endable is not None and opened is not None:
                endable.discard(opened)


async def _send_until_ended(
    stream: Any,
    send: Callable[[dict[str, Any]], Awaitable[None]],
    opened: OpenStream,
    progress: Sending,
) -> None:
    """Send the chunks of ``stream`` until it is exhausted or ``opened`` is told to end.

    Everything but the final empty chunk is sent: the producer is closed here when it was ended,
    and a compressed body gets its trailer.
    """
    if not opened.ended:
        turn = time.monotonic()
        try:
            opened.waiting = True
            async for chunk in stream:
                opened.waiting = False
                if isinstance(chunk, str):
                    chunk = chunk.encode("utf-8")
                progress.steps += 1
                await send({"type": "http.response.body", "body": chunk, "more_body": True})
                progress.steps += 1
                if time.monotonic() - turn > _TURN:
                    await asyncio.sleep(0)
                    turn = time.monotonic()
                if opened.ended:
                    break
                opened.waiting = True
        except asyncio.CancelledError:
            if not opened.absorb():
                raise
        except Exception:
            if not opened.absorb():
                raise
            # The producer was interrupted and its cleanup failed: the body is complete all the same.
            log_failed_cleanup()
        else:
            opened.absorb()  # a producer that returned instead of raising ``CancelledError``
        opened.waiting = False
    if opened.ended:
        trailer = getattr(stream, "_trailer", None)
        tail = trailer() if trailer is not None else b""
        await close_unread_stream(stream)
        if tail:
            progress.steps += 1
            await send({"type": "http.response.body", "body": tail, "more_body": True})
            progress.steps += 1


__all__ = [
    "AppLifetime",
    "CLIENT_CLOSED_STATUS",
    "RoutePolicy",
    "UNBOUNDED",
    "abandon",
    "check_app_lifetime",
    "close_unread_stream",
    "compile_policy",
    "deadline_of",
    "is_client_gone",
    "send_stream",
]
