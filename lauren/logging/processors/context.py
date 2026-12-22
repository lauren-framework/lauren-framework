"""Processor that merges the contextvars-bound dict into every record.

Pair with :func:`lauren.logging.context.bind_context` so any code under
the bind sees its keys on every emitted log line — request ids set by
middleware, user ids set by an auth guard, tenant scoping set by a
multi-tenant resolver, all without threading a logger argument
through every helper function.
"""

from __future__ import annotations

from typing import Any

from ..._context import current_context
from ..backends import LogEvent
from ..context import get_context


class ContextvarsProcessor:
    """Merge the current task's contextvars bindings into ``record.extra``.

    Fields already on the record win over bindings. That includes
    ``global_tags`` and ``bind()`` tags as well as per-call extras, so a binding
    cannot replace a global tag of the same name.

    The framework's own request context is merged too,
    below the bindings: ``request_id``, the ``route`` template once routing has
    run, and the ``trace_id`` of an inbound W3C ``traceparent``. Lines logged by
    WebSocket gateways, jobs and background tasks are therefore correlated even
    without the request-logging middleware.

    Args:
        prefix: Optional prefix prepended to every merged key. Useful when
            you want to keep request-context fields visually distinct in the
            JSON output (e.g. ``ctx.request_id``).
        request_context: Set ``False`` to merge only what was bound with
            :func:`~lauren.logging.bind_context`.
    """

    __slots__ = ("_prefix", "_request_context")

    def __init__(self, *, prefix: str = "", request_context: bool = True) -> None:
        self._prefix = prefix
        self._request_context = bool(request_context)

    def __call__(self, record: LogEvent) -> LogEvent:
        bound = get_context()
        fields: dict[str, Any] = {}
        trace_id = record.trace_id
        if self._request_context:
            context = current_context()
            if context is not None:
                # Reading ``request_id`` mints one, so only do it when needed.
                if "request_id" not in bound:
                    fields["request_id"] = context.request_id
                if context.route is not None:
                    fields["route"] = context.route
                trace = context.trace
                if trace is not None:
                    fields["trace_id"] = trace.trace_id
                    trace_id = trace_id or trace.trace_id
        fields.update(bound)
        if not fields:
            return record
        if self._prefix:
            fields = {f"{self._prefix}{k}": v for k, v in fields.items()}
        return record.evolve(extra={**fields, **record.extra}, trace_id=trace_id)


__all__ = ["ContextvarsProcessor"]
