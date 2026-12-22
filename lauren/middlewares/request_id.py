"""Request-ID propagation middleware.

* A well-formed ID in the incoming request is kept, so it follows a request across
  services. Anything else is replaced: the value ends up in logs and in the response.
* Without one, the framework's own request ID is used (a fresh UUIDv4 hex, unless
  ``ObservabilityConfig(request_id_factory=...)`` says otherwise).
* The ID is stored on ``request.state``, added to the response, and becomes
  ``current_context().request_id``, so logs, traces and the response name the same one.

``ObservabilityConfig(echo_request_id=True)`` alone also returns an ID. Use this
middleware for the state attribute, another header name or the wider inbound syntax.
"""

from __future__ import annotations

import re
from collections.abc import Callable
from typing import Any

from .._context import assign_request_id
from ..decorators import middleware
from ..exceptions import MiddlewareOptionError
from ..types import CallNext, Request, Response
from ._support import reject_async

# Covers UUIDs, ULIDs, W3C trace IDs, base64 and "Root=1-...;Parent=..." forms, and
# leaves out whitespace, quotes and markup.
_INBOUND_ID = re.compile(r"[A-Za-z0-9._:;,=+/@~|-]{1,200}")


def request_id(
    *,
    header_name: str = "x-request-id",
    state_attr: str = "request_id",
    generator: Callable[[], str] | None = None,
    trust_inbound: bool = True,
) -> type[Any]:
    """Build a configured request-ID middleware class.

    Parameters
    ----------
    header_name:
        Header read from the request and written on the response.
    state_attr:
        Attribute set on ``request.state``.
    generator:
        Returns a fresh ID. By default the framework makes one.
    trust_inbound:
        ``False`` always creates a new ID, for a service at the edge that should be
        the source of truth. ``True`` keeps an inbound ID of at most 200 characters
        from ``A-Z a-z 0-9 . _ : ; , = + / @ ~ | -``. An ID that a middleware
        further out already stored under ``state_attr`` is kept, except one the
        client sent when this is ``False``.
    """
    if not header_name:
        raise MiddlewareOptionError("request_id.header_name must not be empty")
    if generator is not None:
        reject_async("request_id.generator", generator)
    header = header_name.lower()
    trust = bool(trust_inbound)

    async def dispatch(self: Any, request: Request, call_next: CallNext) -> Response:
        rid = assign_request_id(
            request,
            header=header,
            state_attr=state_attr,
            trust=trust,
            accept=_INBOUND_ID,
            generator=generator,
        )
        request.state.set(state_attr, rid)

        response = await call_next(request)
        # A handler may have chosen its own.
        if response.headers.get(header):
            return response
        return response.with_header(header, rid)

    cls = type(
        "ConfiguredRequestIdMiddleware",
        (),
        {
            "dispatch": dispatch,
            "__doc__": "Request-ID middleware configured by lauren.middlewares.request_id().",
            "_request_id_config": {
                "header_name": header,
                "state_attr": state_attr,
                "trust_inbound": trust,
            },
        },
    )
    return middleware()(cls)


# Default-configured class.
RequestIdMiddleware = request_id()
RequestIdMiddleware.__name__ = "RequestIdMiddleware"
RequestIdMiddleware.__qualname__ = "RequestIdMiddleware"
