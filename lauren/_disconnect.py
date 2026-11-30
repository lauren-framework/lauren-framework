"""Client-disconnect detection: the watcher, shielding and per-request lifetime state.

ASGI servers that advertise HTTP spec 2.3 (uvicorn among them) never cancel the
application when the client goes away: ``send()`` silently drops data and the
only signal is ``receive()`` returning ``{"type": "http.disconnect"}``. Lauren
reads that signal itself, through the one :class:`Watcher` per request that
needs it, and never before the request body is complete, so a body chunk can
never be swallowed.

Nothing here runs for a request that neither opts in (``on_disconnect="cancel"``,
``timeout=``) nor streams nor calls ``request.wait_disconnected()``: the state
lives behind ``Request._life``, a class attribute that is ``None`` until one of
those needs it.
"""

from __future__ import annotations

import asyncio
import logging
from collections import deque
from typing import Any, Callable, Protocol

import anyio

logger = logging.getLogger("lauren")


class RequestLike(Protocol):
    """What this module needs of :class:`lauren.types.Request` (which imports this module, not the reverse)."""

    _receive: Any
    _life: Any
    _disconnected: bool
    _body_waiter: Any

    def _body_is_complete(self, trust_headers: bool = True) -> bool: ...

    def _note_disconnect(self) -> None: ...


#: The message of the ``ConnectionResetError`` raised for a truncated request body.
TRUNCATED_BODY_MESSAGE = "client disconnected before the request body was complete"


class Shield:
    """A critical section the surrounding cancellation cannot interrupt.

    ``with request.shield():`` (or ``async with``) wraps ``anyio.CancelScope(shield=True)``:
    a client disconnect (``on_disconnect="cancel"``) or an expired deadline that
    arrives inside the block takes effect at the first ``await`` after it::

        async with request.shield():
            receipt = await payments.capture(order)   # never cancelled half-way
    """

    __slots__ = ("_scope",)

    def __init__(self) -> None:
        self._scope = anyio.CancelScope(shield=True)

    @property
    def cancel_scope(self) -> anyio.CancelScope:
        """The underlying ``anyio.CancelScope`` (``shield=True``)."""
        return self._scope

    def __enter__(self) -> "Shield":
        self._scope.__enter__()
        return self

    def __exit__(self, exc_type: Any, exc: Any, tb: Any) -> bool:
        return self._scope.__exit__(exc_type, exc, tb)

    async def __aenter__(self) -> "Shield":
        return self.__enter__()

    async def __aexit__(self, exc_type: Any, exc: Any, tb: Any) -> bool:
        return self.__exit__(exc_type, exc, tb)


class _Replay:
    """A ``receive()`` that first hands back messages read ahead of their reader.

    Once a request has no body left to read, the only message a server may still
    hold for it is the final, empty ``http.request`` of a request nobody read
    (a ``GET``). The watcher (or an ``is_disconnected()`` peek) that reads it
    puts it back here, so a body reader that arrives later still gets it
    instead of waiting for a message that will never come.
    """

    __slots__ = ("original", "pending")

    def __init__(self, original: Callable[[], Any]) -> None:
        self.original = original
        self.pending: deque[dict[str, Any]] = deque()

    async def __call__(self) -> dict[str, Any]:
        if self.pending:
            return self.pending.popleft()
        message: dict[str, Any] = await self.original()
        return message


def underlying_receive(request: RequestLike) -> Callable[[], Any]:
    """The server's own ``receive`` (what readers of ``request._receive`` are built on)."""
    receive = request._receive
    return receive.original if isinstance(receive, _Replay) else receive


def replay_message(request: RequestLike, message: dict[str, Any]) -> None:
    """Give an ``http.request`` message the watcher read ahead back to the body readers."""
    receive = request._receive
    if not isinstance(receive, _Replay):
        receive = request._receive = _Replay(receive)  # type: ignore[assignment]
    receive.pending.append(message)


class Watcher:
    """The single reader of ``receive()`` after the request body, for one request.

    It waits until the body is complete, then reads messages until
    ``http.disconnect`` arrives; at that moment it sets ``request.disconnected``,
    wakes every :meth:`wait` and runs the registered callbacks (a route's cancel
    scope, a stream's cancel scope). It is cancelled by the dispatcher before
    the request's pooled ``Request`` is released, so it can never outlive it.
    """

    __slots__ = ("_request", "_task", "_event", "_callbacks", "fired")

    def __init__(self, request: RequestLike) -> None:
        self._request = request
        self._event = asyncio.Event()
        self._callbacks: list[Callable[[], None]] = []
        self.fired = False
        self._task: asyncio.Task[None] = asyncio.get_running_loop().create_task(
            self._run(), name="lauren-disconnect-watcher"
        )

    def on_fire(self, callback: Callable[[], None]) -> None:
        """Call ``callback`` once the client is gone (immediately when it already is)."""
        if self.fired:
            callback()
        else:
            self._callbacks.append(callback)

    def discard(self, callback: Callable[[], None]) -> None:
        """Forget ``callback`` (a scope that already exited)."""
        if callback in self._callbacks:
            self._callbacks.remove(callback)

    def fire(self) -> None:
        """Record the disconnect and wake whoever waits for it (idempotent)."""
        if self.fired:
            return
        self.fired = True
        request = self._request
        request._disconnected = True
        from ._context import note_disconnect  # noqa: PLC0415 - cold path; keeps module import acyclic

        note_disconnect()  # the request's context learns it as soon as the watcher does
        waiter = request._body_waiter
        if waiter is not None and not waiter.done():
            waiter.set_result(None)  # the task waiting for a body that will never complete can end
        self._event.set()
        callbacks, self._callbacks = self._callbacks, []
        for callback in callbacks:
            callback()

    async def wait(self) -> None:
        """Resolve when the client is gone."""
        await self._event.wait()

    def stop(self) -> None:
        """Stop reading ``receive()`` (does not wait for the task to finish)."""
        if not self._task.done():
            self._task.cancel()

    async def aclose(self) -> None:
        """Stop the watcher and wait until its task is gone."""
        self.stop()
        await asyncio.wait({self._task})
        if not self._task.cancelled():
            self._task.exception()  # retrieved: nothing is reported as "never retrieved"

    async def _run(self) -> None:
        request = self._request
        receive = underlying_receive(request)
        trust_headers = True
        try:
            while not request._disconnected:
                if not request._body_is_complete(trust_headers):
                    waiter: asyncio.Future[None] = asyncio.get_running_loop().create_future()
                    request._body_waiter = waiter
                    await waiter
                    continue
                message = await receive()
                kind = message.get("type")
                if kind == "http.disconnect":
                    break
                if kind == "http.request":
                    # Not ours to consume: hand it to whoever reads the body.
                    replay_message(request, message)
                    if message.get("more_body"):
                        trust_headers = False  # the headers promised no body; wait for a reader to finish it
                        continue
                # A stray message after the final chunk is ignored; yield so a
                # receive() that never blocks cannot starve the loop.
                await asyncio.sleep(0)
        except OSError:
            pass  # a transport that raises on receive() is a transport that is gone
        except asyncio.CancelledError:
            raise
        except Exception:
            logger.warning("the disconnect watcher failed; this request is no longer watched", exc_info=True)
            return
        self.fire()


class RequestLife:
    """Per-request state of the disconnect / deadline machinery (``request._life``)."""

    __slots__ = ("watcher", "deadline", "abandoned", "no_pool")

    def __init__(self) -> None:
        self.watcher: Watcher | None = None
        #: The request's :class:`~lauren.Deadline` when its route has a budget.
        self.deadline: Any = None
        #: The request ended because the client left before the response started.
        self.abandoned = False
        #: A sync handler thread was abandoned and may still read the ``Request``:
        #: it must not go back to the arena's pool.
        self.no_pool = False

    async def aclose(self) -> None:
        """Stop the watcher (the dispatcher calls this before the request is released)."""
        watcher = self.watcher
        if watcher is not None:
            self.watcher = None
            await watcher.aclose()


def life_of(request: RequestLike) -> RequestLife:
    """The request's :class:`RequestLife`, created on first use."""
    life = request._life
    if life is None:
        life = request._life = RequestLife()
    return life


def ensure_watcher(request: RequestLike) -> Watcher:
    """The request's disconnect :class:`Watcher`, started on first use (needs a running loop)."""
    life = life_of(request)
    watcher = life.watcher
    if watcher is None:
        watcher = life.watcher = Watcher(request)
    return watcher


async def peek_disconnect(request: RequestLike) -> bool:
    """``True`` if ``receive()`` reports the client gone right now; never blocks.

    Starlette's technique: ``receive()`` runs inside an already-cancelled scope,
    so it only completes when a message is ready. Callers guarantee the body
    is complete, so nothing but ``http.disconnect`` can be waiting.
    """
    with anyio.CancelScope() as scope:
        scope.cancel()
        message = await underlying_receive(request)()
    if scope.cancelled_caught:
        return False
    kind = message.get("type")
    if kind == "http.disconnect":
        request._note_disconnect()
        return True
    if kind == "http.request":
        replay_message(request, message)
    return False
