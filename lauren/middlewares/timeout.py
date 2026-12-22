"""Per-request timeout middleware.

If the rest of the chain has not produced a response in time, it is cancelled and the
client gets a ``504`` with a structured error envelope.

* **Streaming.** The clock stops when the handler returns its response; the body of a
  stream or an SSE response may take as long as it likes.
* **Cancellation.** The handler gets :class:`asyncio.CancelledError` at its current
  ``await``. Release resources in ``finally`` blocks, and put work that must not be
  interrupted inside ``async with request.shield():``.
* **Sync handlers.** A ``def`` handler runs in a thread, which cannot be cancelled: the
  ``504`` is only sent once the thread finishes. Use Lauren's own ``timeout=`` route
  option or ``default_timeout=`` for those; it answers on time and abandons the thread.
"""

from __future__ import annotations

import asyncio
import math
from typing import Any

from ..decorators import middleware
from ..exceptions import MiddlewareOptionError
from ..types import CallNext, Request, Response
from ._support import error_response


def timeout(*, seconds: float) -> type[Any]:
    """Build a configured timeout middleware class.

    Parameters
    ----------
    seconds:
        How long the rest of the chain may take to produce a response. Fractions are
        accepted.
    """
    if not (math.isfinite(seconds) and seconds > 0):
        raise MiddlewareOptionError("timeout.seconds must be a finite number > 0")
    limit = float(seconds)

    async def dispatch(self: Any, request: Request, call_next: CallNext) -> Response:
        clock = asyncio.timeout(limit)
        try:
            async with clock:
                return await call_next(request)
        except TimeoutError:
            if not clock.expired():
                raise  # raised by the application itself, not by this limit
            return error_response(
                504,
                "request_timeout",
                f"request did not complete within {limit:g}s",
                {"timeout_seconds": limit},
            )

    cls = type(
        "ConfiguredTimeoutMiddleware",
        (),
        {
            "dispatch": dispatch,
            "__doc__": "Timeout middleware configured by lauren.middlewares.timeout().",
            "_timeout_config": {"seconds": limit},
        },
    )
    return middleware()(cls)


# Default-configured class — 30 seconds.
TimeoutMiddleware = timeout(seconds=30)
TimeoutMiddleware.__name__ = "TimeoutMiddleware"
TimeoutMiddleware.__qualname__ = "TimeoutMiddleware"
