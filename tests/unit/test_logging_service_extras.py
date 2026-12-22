"""New service surface: exception(), getChild(), structured exception info."""

from __future__ import annotations

from lauren.logging import (
    InMemoryBackend,
    LoggingConfig,
    LoggingService,
    LogLevel,
)
from lauren.logging.backends import ExceptionInfo


def _service(level=LogLevel.DEBUG, **cfg_kw):
    backend = InMemoryBackend()
    cfg = LoggingConfig(backend=backend, level=level, **cfg_kw)
    return LoggingService(cfg), backend


# ---------------------------------------------------------------------------
# exception()
# ---------------------------------------------------------------------------


class TestException:
    def test_extracts_current_exc_info(self):
        svc, backend = _service()
        try:
            raise ValueError("boom")
        except ValueError:
            svc.exception("oops", customer=42)
        rec = backend.records[0]
        assert rec.level is LogLevel.ERROR
        assert isinstance(rec.exc_info, ValueError)
        assert rec.exception is not None
        assert rec.exception.type == "ValueError"
        assert rec.exception.message == "boom"
        assert "Traceback" in rec.exception.traceback
        assert rec.extra == {"customer": 42}

    def test_outside_except_no_exc(self):
        svc, backend = _service()
        svc.exception("standalone")
        rec = backend.records[0]
        assert rec.level is LogLevel.ERROR
        assert rec.exc_info is None
        assert rec.exception is None

    def test_bound_logger_exception(self):
        svc, backend = _service()
        bound = svc.bind(request_id="r-1")
        try:
            raise RuntimeError("fail")
        except RuntimeError:
            bound.exception("failed", op="charge")
        rec = backend.records[0]
        assert rec.exception.type == "RuntimeError"
        assert rec.extra == {"request_id": "r-1", "op": "charge"}


class TestExceptionInfo:
    def test_from_exception_captures_chain(self):
        try:
            try:
                raise ValueError("inner")
            except ValueError as e:
                raise RuntimeError("outer") from e
        except RuntimeError as outer:
            ei = ExceptionInfo.from_exception(outer)
        assert ei.type == "RuntimeError"
        assert ei.message == "outer"
        # Traceback string should mention both exceptions because
        # traceback.format_exception walks __cause__.
        assert "ValueError" in ei.traceback
        assert "RuntimeError" in ei.traceback

    def test_to_dict_is_json_safe(self):
        try:
            raise KeyError("x")
        except KeyError as e:
            ei = ExceptionInfo.from_exception(e)
        import json

        # Must serialise without errors and exclude the live exception.
        s = json.dumps(ei.to_dict())
        d = json.loads(s)
        assert d["type"] == "KeyError"
        assert "cause" not in d


# ---------------------------------------------------------------------------
# getChild()
# ---------------------------------------------------------------------------


class TestGetChild:
    def test_child_logger_name_is_dotted(self):
        svc, backend = _service()
        child = svc.getChild("billing")
        child.info("hi")
        assert backend.records[0].logger_name == "lauren.billing"

    def test_child_can_chain(self):
        svc, backend = _service()
        child = svc.getChild("billing").getChild("stripe")
        child.info("hi")
        assert backend.records[0].logger_name == "lauren.billing.stripe"

    def test_child_can_bind(self):
        svc, backend = _service()
        child = svc.getChild("billing").bind(customer=42)
        child.info("hi")
        rec = backend.records[0]
        assert rec.logger_name == "lauren.billing"
        assert rec.extra == {"customer": 42}

    def test_child_supports_exception(self):
        svc, backend = _service()
        child = svc.getChild("billing")
        try:
            raise ValueError("x")
        except ValueError:
            child.exception("oops")
        rec = backend.records[0]
        assert rec.logger_name == "lauren.billing"
        assert rec.exception.type == "ValueError"

    def test_empty_suffix_rejected(self):
        svc, _ = _service()
        import pytest

        with pytest.raises(ValueError):
            svc.getChild("")


# ---------------------------------------------------------------------------
# Convenience predicates
# ---------------------------------------------------------------------------


class TestIsEnabledShortcuts:
    def test_is_debug_enabled(self):
        svc, _ = _service(level=LogLevel.INFO)
        assert not svc.is_debug_enabled
        svc2, _ = _service(level=LogLevel.DEBUG)
        assert svc2.is_debug_enabled

    def test_is_info_enabled(self):
        svc, _ = _service(level=LogLevel.WARN)
        assert not svc.is_info_enabled
        svc2, _ = _service(level=LogLevel.INFO)
        assert svc2.is_info_enabled


# ---------------------------------------------------------------------------
# Service-level processor pipeline integration
# ---------------------------------------------------------------------------


class TestPipelineThroughService:
    def test_processor_drops_record_via_service(self):
        from lauren.logging import Sampler

        backend = InMemoryBackend()
        cfg = LoggingConfig(
            backend=backend,
            level="DEBUG",
            processors=[Sampler(rate=1000, threshold=LogLevel.WARN)],
        )
        svc = LoggingService(cfg)
        for _ in range(50):
            svc.debug("noisy")
        # 50 / 1000 = 0 records kept; threshold WARN keeps errors only.
        assert backend.messages() == []

        for _ in range(3):
            svc.error("bad")
        assert backend.messages() == ["bad", "bad", "bad"]

    def test_redaction_runs_via_service(self):
        from lauren.logging import RedactSecrets

        backend = InMemoryBackend()
        cfg = LoggingConfig(backend=backend, level="DEBUG", processors=[RedactSecrets()])
        svc = LoggingService(cfg)
        svc.info("login attempt", password="hunter2", user="alice")
        rec = backend.records[0]
        assert rec.extra["password"] == "[REDACTED]"
        assert rec.extra["user"] == "alice"
