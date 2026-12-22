"""Behaviour of :class:`LoggingService` independent of lauren's DI.

We construct the service directly here because the value of these
tests is the service's *internal* contract: level filtering, tag
merging, ``bind`` semantics, backend-error containment. The
DI-integration story is covered in ``test_module.py``.
"""

from __future__ import annotations

import pytest

from lauren.logging import (
    InMemoryBackend,
    LoggingConfig,
    LoggingService,
    LogLevel,
)


def _service(
    *,
    level=LogLevel.DEBUG,
    global_tags=None,
    backend=None,
):
    backend = backend or InMemoryBackend()
    cfg = LoggingConfig(
        backend=backend,
        level=level,
        global_tags=global_tags or {},
    )
    return LoggingService(cfg), backend


class TestLevelFiltering:
    def test_below_threshold_dropped(self):
        svc, backend = _service(level=LogLevel.WARN)
        svc.info("ignored")
        svc.debug("ignored")
        svc.warn("kept")
        svc.error("kept")
        assert backend.messages() == ["kept", "kept"]

    def test_silent_drops_everything(self):
        svc, backend = _service(level=LogLevel.SILENT)
        svc.info("nope")
        svc.error("nope")
        svc.critical("nope")
        assert backend.messages() == []

    def test_is_enabled(self):
        svc, _ = _service(level=LogLevel.INFO)
        assert not svc.is_enabled(LogLevel.DEBUG)
        assert svc.is_enabled(LogLevel.INFO)
        assert svc.is_enabled(LogLevel.ERROR)


class TestTagMerging:
    def test_global_tags_present(self):
        svc, backend = _service(global_tags={"service": "api"})
        svc.info("hello", request_id="abc")
        rec = backend.records[0]
        assert rec.extra == {"service": "api", "request_id": "abc"}

    def test_per_call_overrides_global(self):
        svc, backend = _service(global_tags={"env": "dev"})
        svc.info("hi", env="prod")
        assert backend.records[0].extra["env"] == "prod"

    def test_bind_merges(self):
        svc, backend = _service(global_tags={"service": "api"})
        bound = svc.bind(request_id="abc")
        bound.info("hello", user_id=42)
        rec = backend.records[0]
        assert rec.extra == {
            "service": "api",
            "request_id": "abc",
            "user_id": 42,
        }

    def test_bind_chain_stacks(self):
        svc, backend = _service()
        l1 = svc.bind(a=1)
        l2 = l1.bind(b=2)
        l3 = l2.bind(c=3)
        l3.info("hi")
        assert backend.records[0].extra == {"a": 1, "b": 2, "c": 3}

    def test_per_call_overrides_bound(self):
        svc, backend = _service()
        bound = svc.bind(user_id="anonymous")
        bound.info("hi", user_id=42)
        assert backend.records[0].extra == {"user_id": 42}


class TestErrorPath:
    def test_exception_payload_attached(self):
        svc, backend = _service()
        try:
            raise ValueError("boom")
        except ValueError as e:
            svc.error("oops", exc=e, op="charge")
        rec = backend.records[0]
        assert rec.level is LogLevel.ERROR
        assert isinstance(rec.exc_info, ValueError)
        assert rec.extra == {"op": "charge"}


class TestBackendFailureContainment:
    class _BrokenBackend:
        def emit(self, record):
            raise RuntimeError("kaboom")

    def test_default_swallows_and_warns(self, capsys):
        cfg = LoggingConfig(backend=self._BrokenBackend())
        svc = LoggingService(cfg)
        svc.info("does not reach")  # must not raise
        captured = capsys.readouterr()
        assert "backend" in captured.err.lower()

    def test_propagate_when_disabled(self):
        cfg = LoggingConfig(
            backend=self._BrokenBackend(),
            propagate_uncaught=False,
        )
        svc = LoggingService(cfg)
        with pytest.raises(RuntimeError):
            svc.info("now it raises")


class TestAliases:
    def test_log_alias(self):
        svc, backend = _service()
        svc.log("nest-style")  # alias of info
        assert backend.messages(level=LogLevel.INFO) == ["nest-style"]

    def test_warning_alias(self):
        svc, backend = _service()
        svc.warning("classic")
        assert backend.messages(level=LogLevel.WARN) == ["classic"]
