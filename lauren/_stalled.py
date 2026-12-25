"""Clients that stay connected and stop reading.

The server's ``send()`` then waits, without a limit, and ASGI has no message that drops the
connection. Whoever gives up on such a client calls :func:`drop_connection`.
"""

from __future__ import annotations

from contextvars import Context, ContextVar, copy_context
from typing import Any

#: The response body that is being sent, for its producer; see :class:`Sending`.
SENDING: ContextVar[Sending | None] = ContextVar("lauren_sending", default=None)


class Sending:
    """How far a response body has got. ``request`` is ``None`` before and after it is sent."""

    request: Any = None
    send: Any = None
    context: Context | None = None
    #: Counts the messages handed to the server; odd while it has not taken the last one.
    steps = 0

    def begin(self, request: Any, send: Any) -> None:
        self.request, self.send, self.context = request, send, copy_context()

    def end(self) -> None:
        self.request = self.send = self.context = None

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
    send = getattr(send, "_send", send)  # ``CountingSend``
    server = getattr(send, "__self__", None)
    if type(server).__module__.startswith("uvicorn."):
        abort = getattr(getattr(server, "transport", None), "abort", None)
        if abort is not None:
            abort()


__all__ = ["SENDING", "Sending", "drop_connection"]
