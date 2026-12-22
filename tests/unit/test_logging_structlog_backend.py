"""StructlogBackend tests (optional dependency: structlog).

This module skips as a whole when ``structlog`` is not installed, so that
optional-dependency tests stay in their own file.  Keeping them separate from ``test_backends.py`` means the mandatory
backend tests (stdlib, null, in-memory, fanout, queue, ...) always run even
in minimal environments without the ``[structlog]`` extra.
"""

from __future__ import annotations

import pytest

structlog = pytest.importorskip("structlog")

from lauren.logging import LogLevel  # noqa: E402
from lauren.logging.backends import LogEvent  # noqa: E402


def _record(message: str = "hi", *, level: LogLevel = LogLevel.INFO, **extra) -> LogEvent:
    return LogEvent(
        level=level,
        message=message,
        logger_name="test",
        extra=dict(extra),
    )


class TestStructlogBackend:
    def test_emit_via_capturing_logger(self):
        from lauren.logging.backends.structlog_backend import StructlogBackend

        captured: list[dict] = []

        def capture_processor(_, __, event_dict):
            captured.append(dict(event_dict))
            return ""  # final renderer must return a string

        # Configure structlog with our capturing renderer and disable
        # the backend's own configure() pass so it doesn't overwrite us.
        structlog.configure(
            processors=[
                structlog.processors.add_log_level,
                capture_processor,
            ]
        )
        b = StructlogBackend(configure=False)
        b.emit(_record("hello", user="alice"))
        assert len(captured) == 1
        assert captured[0]["event"] == "hello"
        assert captured[0]["user"] == "alice"
        # Reset structlog so other tests aren't affected.
        structlog.reset_defaults()

    def test_warning_method_used_for_warn_level(self):
        from lauren.logging.backends.structlog_backend import StructlogBackend

        captured: list[dict] = []

        def capture_processor(_, __, event_dict):
            captured.append(dict(event_dict))
            return ""

        structlog.configure(
            processors=[
                structlog.processors.add_log_level,
                capture_processor,
            ]
        )
        b = StructlogBackend(configure=False)
        b.emit(_record("warn-event", level=LogLevel.WARN))
        assert captured[0]["level"] == "warning"
        structlog.reset_defaults()

    def test_critical_level_maps_to_critical(self):
        from lauren.logging.backends.structlog_backend import StructlogBackend

        captured: list[dict] = []

        def capture_processor(_, __, event_dict):
            captured.append(dict(event_dict))
            return ""

        structlog.configure(
            processors=[
                structlog.processors.add_log_level,
                capture_processor,
            ]
        )
        b = StructlogBackend(configure=False)
        b.emit(_record("boom", level=LogLevel.CRITICAL))
        assert captured[0]["level"] == "critical"
        structlog.reset_defaults()

    def test_default_configure_installs_pipeline(self):
        """With configure=True the backend installs its own processor chain."""
        from lauren.logging.backends.structlog_backend import StructlogBackend

        b = StructlogBackend(configure=True)
        assert b._configured is False
        b.emit(_record("hello"))
        assert b._configured is True
        # A second emit must not reconfigure.
        b.emit(_record("again"))
        structlog.reset_defaults()

    def test_default_configure_with_custom_wrapper_class(self):
        """configure=True honours an explicit wrapper_class."""
        from lauren.logging.backends.structlog_backend import StructlogBackend

        b = StructlogBackend(configure=True, wrapper_class=structlog.BoundLogger)
        assert b._configured is False
        b.emit(_record("wrapped"))
        assert b._configured is True
        structlog.reset_defaults()

    def test_unknown_level_falls_back_to_info(self):
        """Levels outside the enum map to structlog's 'info' method."""
        from lauren.logging.backends.structlog_backend import StructlogBackend

        captured: list[dict] = []

        def capture_processor(_, __, event_dict):
            captured.append(dict(event_dict))
            return ""

        structlog.configure(processors=[capture_processor])

        class _WeirdLevel:
            name = "weird"

        b = StructlogBackend(configure=False)
        b.emit(_record("fallback", level=_WeirdLevel()))  # type: ignore[arg-type]
        assert captured[0]["event"] == "fallback"
        structlog.reset_defaults()

    def test_exc_info_is_forwarded(self):
        """A record with exc_info passes it through to structlog."""
        from lauren.logging.backends.structlog_backend import StructlogBackend

        captured: list[dict] = []

        def capture_processor(_, __, event_dict):
            captured.append(dict(event_dict))
            return ""

        structlog.configure(processors=[capture_processor])
        try:
            raise ValueError("boom")
        except ValueError as exc:
            rec = LogEvent(
                level=LogLevel.ERROR,
                message="oops",
                logger_name="test",
                extra={},
                exc_info=exc,
            )
            b = StructlogBackend(configure=False)
            b.emit(rec)
        assert captured[0]["event"] == "oops"
        assert captured[0]["exc_info"] is not None
        structlog.reset_defaults()

    def test_raises_import_error_when_structlog_missing(self, monkeypatch):
        """Backend raises a friendly ImportError if structlog is unavailable."""
        import builtins

        from lauren.logging.backends.structlog_backend import StructlogBackend

        real_import = builtins.__import__

        def fake_import(name, *args, **kwargs):
            if name == "structlog":
                raise ImportError("No module named 'structlog'")
            return real_import(name, *args, **kwargs)

        monkeypatch.setattr(builtins, "__import__", fake_import)
        with pytest.raises(ImportError, match=r"\[structlog\] extra"):
            StructlogBackend()


class TestStructlogRegressions:
    """The application's structlog setup and the record's fields both survive."""

    def setup_method(self):
        structlog.reset_defaults()

    def teardown_method(self):
        structlog.reset_defaults()

    def _capture(self) -> list[dict]:
        captured: list[dict] = []

        def capture(_, __, event_dict):
            captured.append(dict(event_dict))
            return ""

        structlog.configure(processors=[capture])
        return captured

    def test_an_existing_configuration_is_not_overwritten(self):
        from lauren.logging.backends.structlog_backend import StructlogBackend

        captured = self._capture()
        StructlogBackend().emit(_record("mine"))
        assert captured[0]["event"] == "mine"

    def test_name_trace_ids_and_an_event_key_are_kept(self):
        from lauren.logging.backends.structlog_backend import StructlogBackend

        captured = self._capture()
        record = _record("m", event="user value").evolve(trace_id="t", span_id="s")
        StructlogBackend().emit(record)
        assert captured[0] == {
            "event": "m",
            "extra_event": "user value",
            "logger": "test",
            "trace_id": "t",
            "span_id": "s",
        }

    def test_a_redacted_traceback_is_still_written(self):
        from lauren.logging import RedactSecrets
        from lauren.logging.backends.structlog_backend import StructlogBackend

        captured = self._capture()
        error = ValueError("password=hunter2 rejected")
        StructlogBackend().emit(RedactSecrets()(_record("m").evolve(exc_info=error)))
        assert "exc_info" not in captured[0]
        assert "ValueError" in captured[0]["exception"]
        assert "hunter2" not in captured[0]["exception"]
