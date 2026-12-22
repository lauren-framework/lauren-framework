"""Integration tests for the request-logging middleware.

These tests drive a real Lauren application through ``TestClient`` so
we can verify the contextvars-binding, request_id propagation, and
summary-line emission as they actually behave end-to-end. The
existing module-integration tests already cover the DI path; here we
focus on the new pieces that depend on the framework's middleware
machinery.
"""

from __future__ import annotations

import re

from lauren import (
    LaurenFactory,
    Request,
    controller,
    get,
    module,
)
from lauren.testing import TestClient

from lauren.logging import (
    ContextvarsProcessor,
    InMemoryBackend,
    LoggingConfig,
    LoggingModule,
    LoggingService,
    LogLevel,
    clear_context,
    get_context,
)
from lauren.logging.middleware import request_logging


def _build_app(
    backend: InMemoryBackend,
    *,
    middleware_kwargs: dict | None = None,
):
    LogModule = LoggingModule.for_root(
        LoggingConfig(
            backend=backend,
            level="DEBUG",
            processors=[ContextvarsProcessor()],
        )
    )

    @controller("")
    class Api:
        def __init__(self, log: LoggingService) -> None:
            self.log = log

        @get("/ping")
        async def ping(self) -> dict:
            self.log.info("ping_handler_running")
            return {"ok": True}

        @get("/boom")
        async def boom(self) -> dict:
            raise ValueError("explode")

        @get("/whoami")
        async def whoami(self, request: Request) -> dict:
            # Read the value the middleware stamped on state.
            return {"rid": request.state.get("request_id")}

    @module(imports=[LogModule], controllers=[Api])
    class App:
        pass

    middleware = request_logging(**(middleware_kwargs or {}))
    return TestClient(LaurenFactory.create(App, global_middlewares=[middleware]))


_HEX = re.compile(r"^[0-9a-f]{32}$")


# ---------------------------------------------------------------------------
# Request-ID propagation
# ---------------------------------------------------------------------------


class TestRequestIdPropagation:
    def setup_method(self):
        clear_context()

    def teardown_method(self):
        clear_context()

    def test_inbound_id_is_propagated(self):
        backend = InMemoryBackend()
        client = _build_app(backend)
        r = client.get("/whoami", headers={"x-request-id": "abc123"})
        assert r.status_code == 200
        assert r.json()["rid"] == "abc123"
        assert r.header("x-request-id") == "abc123"

    def test_id_minted_when_missing(self):
        backend = InMemoryBackend()
        client = _build_app(backend)
        r = client.get("/whoami")
        rid = r.json()["rid"]
        assert _HEX.match(rid)
        # The same id is echoed in the response header.
        assert r.header("x-request-id") == rid

    def test_trust_inbound_false_always_mints(self):
        backend = InMemoryBackend()
        client = _build_app(backend, middleware_kwargs={"trust_inbound": False})
        r = client.get("/whoami", headers={"x-request-id": "client-supplied"})
        assert r.json()["rid"] != "client-supplied"
        assert _HEX.match(r.json()["rid"])


# ---------------------------------------------------------------------------
# Contextvars integration
# ---------------------------------------------------------------------------


class TestContextvarsIntegration:
    def setup_method(self):
        clear_context()

    def teardown_method(self):
        clear_context()

    def test_handler_logs_carry_request_id(self):
        backend = InMemoryBackend()
        client = _build_app(backend)
        client.get("/ping", headers={"x-request-id": "rid-xyz"})
        # The handler emitted ``ping_handler_running`` *and* the
        # middleware emitted a summary. Both should carry the id.
        for rec in backend.records:
            assert rec.extra.get("request_id") == "rid-xyz"

    def test_context_cleared_after_request(self):
        backend = InMemoryBackend()
        client = _build_app(backend)
        client.get("/ping")
        # The middleware must clear the context on the way out so the
        # next request on this worker isn't polluted. We check by
        # inspecting the contextvars after the request returned.
        assert get_context() == {}


# ---------------------------------------------------------------------------
# Summary log line
# ---------------------------------------------------------------------------


class TestSummaryLogLine:
    def setup_method(self):
        clear_context()

    def teardown_method(self):
        clear_context()

    def _summary(self, backend: InMemoryBackend):
        # The summary is emitted by the middleware with message="request".
        return [r for r in backend.records if r.message == "request"]

    def test_summary_emitted_with_method_path_status_duration(self):
        backend = InMemoryBackend()
        client = _build_app(backend)
        client.get("/ping")
        summaries = self._summary(backend)
        assert len(summaries) == 1
        s = summaries[0]
        assert s.extra["method"] == "GET"
        assert s.extra["path"] == "/ping"
        assert s.extra["status"] == 200
        assert isinstance(s.extra["duration_ms"], float)
        assert s.extra["duration_ms"] >= 0

    def test_summary_level_is_info_for_2xx(self):
        backend = InMemoryBackend()
        client = _build_app(backend)
        client.get("/ping")
        s = self._summary(backend)[0]
        assert s.level is LogLevel.INFO

    def test_summary_level_is_error_for_5xx(self):
        backend = InMemoryBackend()
        client = _build_app(backend)
        # The handler raises, framework turns it into a 500.
        client.get("/boom")
        # The middleware sees the exception bubble up; it logs at ERROR
        # with status=500 then re-raises so the framework can serialise.
        summaries = [r for r in backend.records if r.message == "request"]
        assert summaries, "summary line missing"
        s = summaries[0]
        assert s.level is LogLevel.ERROR
        assert s.extra["status"] == 500

    def test_log_summary_disabled(self):
        backend = InMemoryBackend()
        client = _build_app(backend, middleware_kwargs={"log_summary": False})
        client.get("/ping")
        # The handler's own ``info("ping_handler_running")`` is still
        # there; the summary line is not.
        assert all(r.message != "request" for r in backend.records)

    def test_extra_extractor_merged_into_summary(self):
        backend = InMemoryBackend()
        client = _build_app(
            backend,
            middleware_kwargs={
                "extra_extractor": lambda req, resp, dur: {
                    "tenant": req.headers.get("x-tenant", "default"),
                },
            },
        )
        client.get("/ping", headers={"x-tenant": "acme"})
        s = next(r for r in backend.records if r.message == "request")
        assert s.extra["tenant"] == "acme"


# ---------------------------------------------------------------------------
# Custom header / state attribute
# ---------------------------------------------------------------------------


class TestCustomNames:
    def setup_method(self):
        clear_context()

    def teardown_method(self):
        clear_context()

    def test_custom_header_name(self):
        backend = InMemoryBackend()
        client = _build_app(
            backend,
            middleware_kwargs={
                "header_name": "X-Trace-Id",
                "state_attr": "trace_id",
            },
        )
        r = client.get("/ping", headers={"x-trace-id": "tid-1"})
        assert r.header("x-trace-id") == "tid-1"
        # And the contextvars binding uses the custom attribute name.
        for rec in backend.records:
            assert rec.extra.get("trace_id") == "tid-1"
