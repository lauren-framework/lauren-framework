"""Clients that stay connected and stop reading.

The server's ``send()`` then waits, without a limit, and ASGI has no message that drops the
connection. Every connection therefore gets a :class:`LimitedSend`. Whoever gives up on a client
earlier, such as a broadcast, calls :func:`drop_connection`.
"""

from __future__ import annotations

import asyncio
import logging
import sys
import types
from collections.abc import Awaitable, Callable, Generator
from contextvars import Context, ContextVar
from typing import Any

#: The ``ioctl`` for what a socket has not delivered yet (``SIOCOUTQ``).
_OUTQ: int | None = None
if sys.platform == "linux":
    import fcntl
    import termios

    _OUTQ = termios.TIOCOUTQ

#: Where the server does not tell whether a client reads, a message gets the time that a client
#: needs at this speed, in bytes per second, in addition to the limit.
_SLOWEST = 8 * 1024

#: The response body that is being sent, for its producer; see :class:`Sending`.
SENDING: ContextVar[Sending | None] = ContextVar("lauren_sending", default=None)


class Sending:
    """How far a response body has got. ``request`` is ``None`` before and after it is sent."""

    request: Any = None
    send: Any = None
    context: Context | None = None
    #: Counts the messages handed to the server; odd while it has not taken the last one.
    steps = 0

    def give_up(self) -> None:
        """Treat the client as gone: its producer is closed and the request ends."""
        if self.request is not None and self.context is not None:
            drop_connection(self.send)
            self.context.run(self.request._note_disconnect)


def drop_connection(send: Any) -> None:
    """End the TCP connection behind an ASGI ``send`` at once, where that is possible.

    Only uvicorn lets its transport be found. It has no HTTP/2, so nobody else uses the
    connection. With other servers the socket stays until the client reads or leaves.
    """
    abort = getattr(_transport(send), "abort", None)
    if abort is not None:
        abort()


def _transport(send: Any) -> Any:
    while hasattr(send, "_send"):  # ``LimitedSend``, ``CountingSend``
        send = send._send
    server = getattr(send, "__self__", None)
    return getattr(server, "transport", None) if type(server).__module__.startswith("uvicorn.") else None


def _in_kernel(transport: Any) -> int:
    """The bytes that the system still has to deliver; 0 where it does not tell.

    It takes more from the transport only once about a third of its own buffer is free. That can be more
    than a megabyte, so a slow client would seem to take nothing for a long time.
    """
    if _OUTQ is None:
        return 0
    try:
        answer = fcntl.ioctl(transport.get_extra_info("socket").fileno(), _OUTQ, bytes(4))
    except (OSError, AttributeError, ValueError):
        return 0
    return int.from_bytes(answer, sys.byteorder)


class LimitedSend:
    """An ASGI ``send`` that gives up on a client that takes nothing for ``limit`` seconds.

    The connection is dropped, and this and every later call raises ``ConnectionAbortedError``,
    an ``OSError`` as servers raise it for a client that has left. A client that reads slowly is
    left alone. A message the server takes at once costs no timer.
    """

    __slots__ = ("_send", "limit", "on_stall", "gone", "_size")

    def __init__(self, send: Callable[[dict[str, Any]], Awaitable[None]], limit: float) -> None:
        self._send = send
        self.limit = limit
        #: Called when the client is given up.
        self.on_stall: Callable[[], None] | None = None
        self.gone = False
        #: The size of the last message; some servers wait for it before they take the next one.
        self._size = 0

    @types.coroutine
    def __call__(self, message: dict[str, Any]) -> Generator[Any, Any, None]:
        if self.gone:
            raise ConnectionAbortedError("the client takes nothing")
        data = message.get("body") or message.get("text") or message.get("bytes")
        before, self._size = self._size, len(data) if data else 0
        sending: Any = self._send(message)
        if type(sending) is not types.CoroutineType:
            sending = _await(sending)
        # The coroutine is driven by hand: only one that has to wait is watched.
        try:
            waits_for = sending.send(None)
        except StopIteration:
            return
        watch = _Watch(self, before + self._size)
        try:
            while True:
                try:
                    value = yield waits_for
                except GeneratorExit:
                    sending.close()
                    raise
                except BaseException as exc:
                    waits_for = sending.throw(exc)
                else:
                    waits_for = sending.send(value)
        except StopIteration:
            watch.absorb()
        except BaseException as exc:
            if watch.absorb():
                raise ConnectionAbortedError("the client takes nothing") from exc
            raise
        finally:
            watch.timer.cancel()


async def _await(sending: Awaitable[None]) -> None:
    await sending


class _Watch:
    """Watches one message that the server has not taken yet."""

    __slots__ = ("send", "limit", "transport", "unsent", "since", "task", "cancelling", "timer")

    def __init__(self, send: LimitedSend, size: int) -> None:
        self.send = send
        self.limit = send.limit
        self.transport = _transport(send)
        # With TLS the transport does not count what the one below it still has to write.
        if self.transport is None or self.transport.get_extra_info("sslcontext") is not None:
            self.limit += size / _SLOWEST
        self.unsent = self._unsent()
        self.task = asyncio.current_task()
        #: ``task.cancelling()`` before :meth:`check` cancelled the send.
        self.cancelling: int | None = None
        loop = asyncio.get_running_loop()
        self.since = loop.time()
        self.timer = loop.call_later(send.limit / 4, self.check)

    def _unsent(self) -> int:
        size = getattr(self.transport, "get_write_buffer_size", None)
        return 0 if size is None else size() + _in_kernel(self.transport)

    def check(self) -> None:
        loop = asyncio.get_running_loop()
        now = loop.time()  # taken first: what the client reads from here on counts for it
        unsent = self._unsent()
        if unsent < self.unsent:  # the client reads
            self.since = now
        self.unsent = unsent
        if now - self.since < self.limit:
            self.timer = loop.call_later(self.send.limit / 4, self.check)
            return
        logging.getLogger("lauren").info(
            "ending a connection: its client took nothing for %gs (send_timeout)", self.send.limit
        )
        self.send.gone = True
        drop_connection(self.send)
        if self.task is not None:
            self.cancelling = self.task.cancelling()
            self.task.cancel()
        if self.send.on_stall is not None:
            self.send.on_stall()

    def absorb(self) -> bool:
        """Take back the cancellation of :meth:`check`; ``False`` when somebody else cancelled too."""
        before, self.cancelling = self.cancelling, None
        return before is not None and self.task is not None and self.task.uncancel() <= before


__all__ = ["SENDING", "LimitedSend", "Sending", "drop_connection"]
