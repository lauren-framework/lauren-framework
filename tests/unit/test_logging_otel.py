"""OpenTelemetry processor.

Skipped automatically if ``opentelemetry-api`` is not installed.
The dev extras pull it in, so CI runs the full suite.
"""

from __future__ import annotations

import pytest

otel = pytest.importorskip("opentelemetry")
trace = pytest.importorskip("opentelemetry.trace")
sdk_trace = pytest.importorskip("opentelemetry.sdk.trace")

from lauren.logging import InMemoryBackend, LoggingConfig, LoggingService, LogLevel  # noqa: E402
from lauren.logging.backends import LogEvent  # noqa: E402
from lauren.logging.processors.otel import OpenTelemetryProcessor  # noqa: E402


def _record(message="hi", **extra) -> LogEvent:
    return LogEvent(
        level=LogLevel.INFO,
        message=message,
        logger_name="t",
        extra=dict(extra),
    )


@pytest.fixture(scope="module", autouse=True)
def _otel_provider():
    """Install a real (in-memory) tracer provider for the module."""
    from opentelemetry.sdk.trace import TracerProvider

    provider = TracerProvider()
    # Only install once; OTel forbids re-setting after the first call.
    if not isinstance(trace.get_tracer_provider(), TracerProvider):
        trace.set_tracer_provider(provider)
    yield


class TestOpenTelemetryProcessor:
    def test_no_active_span_passes_record_unchanged(self):
        p = OpenTelemetryProcessor()
        rec = _record()
        out = p(rec)
        assert out.trace_id is None
        assert out.span_id is None
        # Hot-path optimisation: returns the same instance.
        assert out is rec

    def test_attaches_ids_under_active_span(self):
        tracer = trace.get_tracer("test")
        with tracer.start_as_current_span("op"):
            out = OpenTelemetryProcessor()(_record())
        assert out.trace_id is not None
        assert len(out.trace_id) == 32  # 128-bit trace_id as hex
        assert out.span_id is not None
        assert len(out.span_id) == 16  # 64-bit span_id as hex

    def test_writes_extras_by_default(self):
        tracer = trace.get_tracer("test")
        with tracer.start_as_current_span("op"):
            out = OpenTelemetryProcessor()(_record())
        assert out.extra.get("trace_id") == out.trace_id
        assert out.extra.get("span_id") == out.span_id

    def test_write_extras_off(self):
        tracer = trace.get_tracer("test")
        with tracer.start_as_current_span("op"):
            out = OpenTelemetryProcessor(write_extras=False)(_record())
        assert "trace_id" not in out.extra
        assert "span_id" not in out.extra
        # Still on the dataclass field.
        assert out.trace_id is not None

    def test_pipeline_integration(self):
        tracer = trace.get_tracer("test")
        backend = InMemoryBackend()
        cfg = LoggingConfig(
            backend=backend,
            level="DEBUG",
            processors=[OpenTelemetryProcessor()],
        )
        svc = LoggingService(cfg)
        with tracer.start_as_current_span("op"):
            svc.info("inside trace")
        rec = backend.records[0]
        assert rec.trace_id is not None
        assert rec.span_id is not None
        assert rec.extra["trace_id"] == rec.trace_id
