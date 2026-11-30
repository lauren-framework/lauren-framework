"""Edge paths of the observability runtime: pathsend accounting, sync handlers with timings, helpers (F18)."""

from __future__ import annotations

import asyncio
from pathlib import Path
from typing import Any

import pytest

from lauren import (
    LaurenFactory,
    ObservabilityConfig,
    RequestContext,
    RequestFinished,
    Response,
    controller,
    get,
    module,
)
from lauren.testing import TestClient, WsTestClient
from lauren.types import Headers

from .observability_helpers import of

CONTENT = b"0123456789" * 50


def _scope(path: str, *, pathsend: bool) -> dict[str, Any]:
    return {
        "type": "http",
        "method": "GET",
        "path": path,
        "raw_path": path.encode(),
        "query_string": b"",
        "headers": [],
        "server": ("test", 80),
        "client": ("127.0.0.1", 5000),
        "scheme": "http",
        "root_path": "",
        "extensions": {"http.response.pathsend": {}} if pathsend else {},
    }


def test_a_pathsend_response_reports_its_declared_length_as_bytes_sent(tmp_path: Path) -> None:
    target = tmp_path / "data.bin"
    target.write_bytes(CONTENT)

    @controller("/z")
    class Z:
        @get("/")
        async def read(self) -> Response:
            return await Response.file(target)

    @module(controllers=[Z])
    class App:
        pass

    app = LaurenFactory.create(App)
    sent: list[dict[str, Any]] = []

    async def receive() -> dict[str, Any]:
        return {"type": "http.request", "body": b"", "more_body": False}

    async def send(message: dict[str, Any]) -> None:
        sent.append(message)

    with TestClient(app) as client, client.capture(RequestFinished) as events:
        asyncio.run(app(_scope("/z", pathsend=True), receive, send))
    seen = of(events, RequestFinished)

    assert [m["type"] for m in sent] == ["http.response.start", "http.response.pathsend"]
    (finished,) = seen
    assert finished.status == 200
    assert finished.bytes_sent == len(CONTENT)


def test_a_sync_handler_with_phase_timings_runs_in_a_thread_and_is_timed() -> None:
    seen: dict[str, Any] = {}

    @controller("/s")
    class S:
        @get("/sync", timeout=5)
        def sync(self, ctx: RequestContext) -> dict:
            seen["deadline"] = ctx.deadline
            return {"ok": True}

        @get("/plain")
        def plain(self, ctx: RequestContext) -> dict:
            seen["timings"] = ctx.timings
            return {"ok": True}

    @module(controllers=[S])
    class App:
        pass

    app = LaurenFactory.create(App, observability=ObservabilityConfig(phase_timings=True))
    with TestClient(app) as client, client.capture(RequestFinished) as events:
        assert client.get("/s/sync").status_code == 200
        assert client.get("/s/plain").status_code == 200

    assert seen["deadline"] is not None
    assert seen["timings"] is not None
    finished = of(events, RequestFinished)
    assert len(finished) == 2, finished
    first, second = finished
    assert "handler" in first.context.timings
    assert "handler" in second.context.timings


def test_finishing_a_context_twice_reports_once() -> None:
    from lauren._asgi._observe import finish_http

    ctx = RequestContext("http", "GET", "/x")
    ctx._finished = True
    asyncio.run(finish_http(ctx, None, None))  # type: ignore[arg-type]
    assert ctx._finished is True


def test_the_declared_length_of_a_response_tolerates_garbage() -> None:
    from lauren._asgi._observe import _declared_length

    assert _declared_length(Response(b"", headers=Headers([("content-length", "12")]))) == 12
    assert _declared_length(Response(b"", headers=Headers([("content-length", "twelve")]))) == 0
    assert _declared_length(Response(b"")) == 0


def test_ws_capture_needs_a_lauren_app() -> None:
    client = WsTestClient(object())
    with pytest.raises(TypeError, match="LaurenApp"), client.capture():
        pass
