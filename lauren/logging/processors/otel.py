"""OpenTelemetry trace-correlation processor.

Reads the active OTel span from ``opentelemetry.trace.get_current_span``
and copies its ``trace_id`` / ``span_id`` onto every log record.
Aggregators like Datadog, Honeycomb, Grafana Cloud, and the
OTLP-flavoured stacks then auto-link the log line to the distributed
trace it belongs to.

``opentelemetry-api`` is optional (``pip install "lauren[otel]"``) and imported only
when a processor is created; without it the constructor raises :class:`ImportError`.
"""

from __future__ import annotations

from ..backends import LogEvent


class OpenTelemetryProcessor:
    """Attach the active OTel span's trace and span ids to every record.

    The span is fetched via ``trace.get_current_span()`` which is
    contextvar-aware and therefore safe under asyncio. When no span
    is active, the ``INVALID_SPAN`` sentinel is returned and the
    processor leaves the record unchanged — no garbage trace ids.

    Args:
        write_extras: When ``True`` (default), also writes ``trace_id``
            / ``span_id`` keys into ``record.extra`` so backends that
            only render ``extra`` (without inspecting the dataclass
            fields) still surface the correlation ids in their JSON
            output.
    """

    __slots__ = ("_current_span", "_write_extras")

    def __init__(self, *, write_extras: bool = True) -> None:
        try:
            from opentelemetry.trace import get_current_span
        except ImportError as exc:
            raise ImportError(
                "OpenTelemetryProcessor needs the 'opentelemetry-api' package: install lauren with "
                "its [otel] extra, or add opentelemetry-api>=1.20 to your dependencies"
            ) from exc
        self._current_span = get_current_span
        self._write_extras = bool(write_extras)

    def __call__(self, record: LogEvent) -> LogEvent:
        span = self._current_span()
        ctx = span.get_span_context() if span else None
        if ctx is None or not ctx.is_valid:
            return record
        # The OTel SDK exposes ints; format as 32-/16-char hex strings
        # to match the W3C tracecontext header convention.
        trace_id = format(ctx.trace_id, "032x")
        span_id = format(ctx.span_id, "016x")
        new_extra = record.extra
        if self._write_extras:
            new_extra = {**record.extra, "trace_id": trace_id, "span_id": span_id}
        return record.evolve(
            trace_id=trace_id,
            span_id=span_id,
            extra=new_extra,
        )


__all__ = ["OpenTelemetryProcessor"]
