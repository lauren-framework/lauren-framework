"""Backend implementations \u2014 stdlib, structlog, null, in-memory."""

from __future__ import annotations

import io
import json
import logging

import pytest

from lauren.logging import (
    InMemoryBackend,
    LogLevel,
    NullBackend,
    StdlibBackend,
)
from lauren.logging.backends import LogEvent


def _record(message: str = "hi", *, level: LogLevel = LogLevel.INFO, **extra) -> LogEvent:
    return LogEvent(
        level=level,
        message=message,
        logger_name="test",
        extra=dict(extra),
    )


# ---------------------------------------------------------------------------
# NullBackend
# ---------------------------------------------------------------------------


class TestNullBackend:
    def test_emit_returns_none(self):
        b = NullBackend()
        assert b.emit(_record()) is None


# ---------------------------------------------------------------------------
# InMemoryBackend
# ---------------------------------------------------------------------------


class TestInMemoryBackend:
    def test_records_are_appended(self):
        b = InMemoryBackend()
        b.emit(_record("a"))
        b.emit(_record("b"))
        assert b.messages() == ["a", "b"]

    def test_filter_by_level(self):
        b = InMemoryBackend()
        b.emit(_record("info", level=LogLevel.INFO))
        b.emit(_record("err", level=LogLevel.ERROR))
        assert b.messages(level=LogLevel.ERROR) == ["err"]

    def test_find_substring(self):
        b = InMemoryBackend()
        b.emit(_record("user 42 created"))
        b.emit(_record("user 7 deleted"))
        hits = b.find("user 42")
        assert len(hits) == 1
        assert hits[0].message == "user 42 created"

    def test_clear(self):
        b = InMemoryBackend()
        b.emit(_record("x"))
        b.clear()
        assert len(b) == 0


# ---------------------------------------------------------------------------
# StdlibBackend (text + json)
# ---------------------------------------------------------------------------


class TestStdlibBackend:
    def setup_method(self):
        # Reset the named logger between cases so handlers don't pile
        # up across tests in the same process.
        for name in ("test", "lauren-stdlib-test"):
            logger = logging.getLogger(name)
            logger.handlers.clear()

    def test_text_format(self):
        stream = io.StringIO()
        b = StdlibBackend(format="text", stream=stream)
        b.emit(_record("hello", who="world"))
        out = stream.getvalue()
        assert "hello" in out
        assert "who=world" in out

    def test_json_format(self):
        stream = io.StringIO()
        b = StdlibBackend(format="json", stream=stream)
        b.emit(_record("event", user="alice"))
        line = stream.getvalue().strip()
        payload = json.loads(line)
        assert payload["message"] == "event"
        assert payload["user"] == "alice"
        assert payload["level"] == "info"
        assert payload["logger"] == "test"

    def test_invalid_format_rejected(self):
        with pytest.raises(ValueError):
            StdlibBackend(format="xml")  # type: ignore[arg-type]

    def test_level_mapping(self):
        stream = io.StringIO()
        b = StdlibBackend(format="json", stream=stream)
        b.emit(_record("e", level=LogLevel.ERROR))
        # Each emit() call writes one JSON line.
        line = stream.getvalue().strip()
        assert json.loads(line)["level"] == "error"

    def test_attach_default_handler_can_be_disabled(self, caplog):
        # When the operator has wired logging themselves, our backend
        # must NOT install a second handler. Verify by passing
        # attach_default_handler=False and confirming no handler is
        # added to a fresh logger.
        b = StdlibBackend(attach_default_handler=False)
        logger = b._get_logger("lauren-stdlib-test")
        assert logger.handlers == []
        # And operator-installed handlers still receive the record.
        with caplog.at_level(logging.DEBUG, logger="lauren-stdlib-test"):
            b.emit(_record("flow", logger_name_unused=True))
            # Pytest's caplog catches via the root propagator. We just
            # need to confirm emit() did not crash.

    def test_exc_info_propagates(self):
        stream = io.StringIO()
        b = StdlibBackend(format="json", stream=stream)
        try:
            raise ValueError("boom")
        except ValueError as e:
            rec = LogEvent(
                level=LogLevel.ERROR,
                message="oops",
                logger_name="test",
                extra={},
                exc_info=e,
            )
            b.emit(rec)
        line = stream.getvalue().strip()
        payload = json.loads(line)
        assert "ValueError" in payload.get("exc_info", "")


class TestCustomBackend:
    def test_custom_backend_satisfies_protocol(self):
        """A plain class with emit() satisfies the Backend protocol (docs/backends.md)."""
        from lauren.logging import Backend

        class MyBackend:
            def emit(self, record: LogEvent) -> None:
                pass

        assert isinstance(MyBackend(), Backend)

    def test_custom_backend_integrated_in_service(self):
        """Custom backend receives records routed through LoggingService."""
        from lauren.logging import LoggingConfig, LoggingService

        captured: list[LogEvent] = []

        class CapturingBackend:
            def emit(self, record: LogEvent) -> None:
                captured.append(record)

        cfg = LoggingConfig(backend=CapturingBackend(), level="DEBUG")
        svc = LoggingService(cfg)
        svc.info("hello from custom backend", foo="bar")

        assert len(captured) == 1
        assert captured[0].message == "hello from custom backend"
        assert captured[0].extra["foo"] == "bar"
