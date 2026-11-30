"""Request context, request ids, trace propagation and instrumentation events.

Every request, WebSocket connection, background task (and anything run under
:meth:`LaurenApp.context_scope <lauren.LaurenApp.context_scope>`) has a
:class:`RequestContext`: request id, route *template*, handler, W3C trace
context and user baggage, readable from anywhere with :func:`current_context`
and injectable into handlers::

    from lauren import RequestContext, current_context

    @injectable()
    class AuditLog:
        def record(self, action: str) -> None:
            ctx = current_context()          # None outside any request / job
            write(action, request_id=ctx.request_id if ctx else None,
                  route=ctx.route if ctx else None)

    @controller("/orders")
    class OrderController:
        @post("/")
        async def create(self, body: Json[OrderIn], ctx: RequestContext) -> OrderOut:
            ctx.baggage["order_source"] = "web"
            ...

The events (:class:`~lauren.RequestRouted`, :class:`~lauren.RequestFinished`,
``WebSocket*``) carry the context, so metrics and spans label by
``context.route`` instead of the raw path. :class:`ObservabilityConfig`
configures request ids, ``Server-Timing`` and phase timings
(``LaurenFactory.create(observability=...)``).
"""

from __future__ import annotations

from ._context import (
    CONTEXT_KINDS,
    ContextKind,
    ContextScope,
    ObservabilityConfig,
    RequestContext,
    current_context,
    require_context,
)
from ._trace import TraceContext
from .signals import (
    RequestComplete,
    RequestFinished,
    RequestReceived,
    RequestRouted,
    WebSocketClosed,
    WebSocketConnected,
    WebSocketMessageHandled,
)

__all__ = [
    "CONTEXT_KINDS",
    "ContextKind",
    "ContextScope",
    "ObservabilityConfig",
    "RequestComplete",
    "RequestContext",
    "RequestFinished",
    "RequestReceived",
    "RequestRouted",
    "TraceContext",
    "WebSocketClosed",
    "WebSocketConnected",
    "WebSocketMessageHandled",
    "current_context",
    "require_context",
]
