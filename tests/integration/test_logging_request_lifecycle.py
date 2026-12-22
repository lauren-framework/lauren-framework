"""The request middleware and context bindings over a whole request lifecycle."""

from __future__ import annotations

import asyncio
from collections.abc import AsyncIterator
from typing import Any, ClassVar

import pytest
from lauren import (
    BackgroundTasks,
    LaurenFactory,
    Path,
    Request,
    Response,
    controller,
    get,
    module,
)
from lauren.exceptions import HTTPError
from lauren.testing import TestClient

from lauren.logging import (
    ContextvarsProcessor,
    InMemoryBackend,
    LoggingConfig,
    LoggingModule,
    LoggingService,
    LogLevel,
    LogEvent,
    bind_context,
    clear_context,
    get_context,
)
from lauren.logging.middleware import request_logging




class Teapot(HTTPError):
    status_code = 418
    code = "teapot"


@pytest.fixture(autouse=True)
def _clean_context():
    clear_context()
    yield
    clear_context()


def _app(*middlewares: type, **create: Any) -> tuple[Any, InMemoryBackend]:
    backend = InMemoryBackend()
    log_module = LoggingModule.for_root(
        LoggingConfig(backend=backend, level="DEBUG", processors=[ContextvarsProcessor()])
    )

    @controller("")
    class Api:
        def __init__(self, log: LoggingService) -> None:
            self.log = log

        @get("/tasks")
        async def tasks(self, tasks: BackgroundTasks) -> dict[str, bool]:
            bind_context(user_id=42)
            tasks.add_task(self.log.info, "sync task")
            tasks.add_task(self._async_task)
            return {"ok": True}

        async def _async_task(self) -> None:
            self.log.info("async task")

        @get("/stream")
        async def stream(self) -> Response:
            async def body() -> AsyncIterator[bytes]:
                self.log.info("first chunk")
                yield b"a"
                await asyncio.sleep(0.05)
                yield b"b"

            return Response(stream=body(), media_type="text/plain")

        @get("/broken-stream")
        async def broken_stream(self) -> Response:
            async def body() -> AsyncIterator[bytes]:
                yield b"a"
                raise RuntimeError("producer failed")

            return Response(stream=body(), media_type="text/plain")

        @get("/teapot")
        async def teapot(self) -> dict[str, bool]:
            raise Teapot("short and stout")

        @get("/plain")
        async def plain(self) -> dict[str, bool]:
            self.log.info("plain")
            return {"ok": True}

        @get("/users/{id}")
        async def user(self, id: Path[int]) -> dict[str, int]:
            return {"id": id}

        @get("/state")
        async def state(self, request: Request) -> dict[str, Any]:
            return {"rid": request.state.get("request_id")}

    @module(imports=[log_module], controllers=[Api])
    class App:
        pass

    app = LaurenFactory.create(App, global_middlewares=list(middlewares), **create)
    return app, backend


def _named(backend: InMemoryBackend, message: str) -> Any:
    [record] = [r for r in backend.records if r.message == message]
    return record


def test_background_tasks_keep_the_request_context():
    app, backend = _app(request_logging())
    client = TestClient(app)
    assert client.get("/tasks", headers={"x-request-id": "r-1"}).status_code == 200
    for message in ("sync task", "async task"):
        extra = _named(backend, message).extra
        assert extra["request_id"] == "r-1"
        assert extra["user_id"] == 42
    assert get_context() == {}


def test_bindings_do_not_reach_the_next_request():
    app, backend = _app(request_logging())
    client = TestClient(app)
    client.get("/tasks", headers={"x-request-id": "r-1"})
    client.get("/plain", headers={"x-request-id": "r-2"})
    extra = _named(backend, "plain").extra
    assert extra["request_id"] == "r-2"
    assert "user_id" not in extra


def test_streamed_body_is_correlated_and_timed_to_the_end():
    app, backend = _app(request_logging())
    response = TestClient(app).get("/stream", headers={"x-request-id": "r-1"})
    assert response.content == b"ab"
    assert response.header("x-request-id") == "r-1"
    assert _named(backend, "first chunk").extra["request_id"] == "r-1"
    summary = _named(backend, "request")
    assert summary.extra["status"] == 200
    assert summary.extra["streamed"] is True
    assert summary.extra["completed"] is True
    assert summary.extra["duration_ms"] >= 40
    assert summary.extra["request_id"] == "r-1"
    assert [r.message for r in backend.records] == ["first chunk", "request"]


def test_a_stream_that_fails_is_reported_as_an_error():
    app, backend = _app(request_logging())
    TestClient(app).get("/broken-stream")
    summary = _named(backend, "request")
    assert summary.level is LogLevel.ERROR
    assert summary.extra["error"] == "RuntimeError"
    assert summary.extra["completed"] is False


def test_an_http_error_is_logged_with_its_own_status():
    app, backend = _app(request_logging())
    assert TestClient(app).get("/teapot").status_code == 418
    summary = _named(backend, "request")
    assert summary.extra["status"] == 418
    assert summary.level is LogLevel.WARN


@pytest.mark.parametrize("bad", ["a b", "x" * 129, "id\tERROR", "<script>", "caf\u00e9"])
def test_an_unsafe_inbound_id_is_replaced(bad: str):
    app, backend = _app(request_logging())
    response = TestClient(app).get("/state", headers={"x-request-id": bad})
    rid = response.json()["rid"]
    assert rid != bad
    assert len(rid) == 32
    assert response.header("x-request-id") == rid
    assert _named(backend, "request").extra["request_id"] == rid


def test_the_middleware_and_the_framework_agree_on_the_id():
    from lauren.context import current_context

    seen: list[str] = []

    def extractor(request: Any, response: Any, duration: float) -> dict[str, Any]:
        context = current_context()
        assert context is not None
        seen.append(context.request_id)
        return {}

    app, _ = _app(request_logging(extra_extractor=extractor))
    client = TestClient(app)
    minted = client.get("/state").json()["rid"]
    inbound = client.get("/state", headers={"x-request-id": "r-9"}).json()["rid"]
    assert seen == [minted, inbound]


def test_an_untrusted_inbound_id_is_never_used():
    app, _ = _app(request_logging(trust_inbound=False))
    client = TestClient(app)
    rid = client.get("/state", headers={"x-request-id": "client-id"}).json()["rid"]
    assert rid != "client-id"


def test_summary_has_the_route_template():
    app, backend = _app(request_logging())
    TestClient(app).get("/users/7")
    summary = _named(backend, "request")
    assert summary.extra["route"] == "/users/{id}"
    assert summary.extra["path"] == "/users/7"


def test_context_processor_works_without_the_middleware():
    app, backend = _app()
    trace_id = "4bf92f3577b34da6a3ce929d0e0e4736"
    TestClient(app).get(
        "/plain",
        headers={
            "x-request-id": "r-1",
            "traceparent": f"00-{trace_id}-00f067aa0ba902b7-01",
        },
    )
    record = _named(backend, "plain")
    assert record.extra["request_id"] == "r-1"
    assert record.extra["route"] == "/plain"
    assert record.extra["trace_id"] == trace_id
    assert record.trace_id == trace_id


def test_request_context_can_be_left_out():
    seen: list[LogEvent] = []

    def extractor(*_: Any) -> dict[str, Any]:
        record = LogEvent(level=LogLevel.INFO, message="m", logger_name="t")
        clear_context()
        seen.append(ContextvarsProcessor(request_context=False)(record))
        seen.append(ContextvarsProcessor()(record))
        return {}

    app, _ = _app(request_logging(extra_extractor=extractor))
    TestClient(app).get("/plain")
    assert seen[0].extra == {}
    assert set(seen[1].extra) == {"request_id", "route"}


def test_extractor_keys_cannot_break_the_request():
    app, backend = _app(
        request_logging(extra_extractor=lambda *_: {"message": "m", "exc": "e", "self": "s", 1: 2})
    )
    assert TestClient(app).get("/plain").status_code == 200
    extra = _named(backend, "request").extra
    assert extra["extra_message"] == "m"
    assert extra["extra_exc"] == "e"
    assert extra["extra_self"] == "s"
    assert extra["1"] == 2


async def test_a_cancelled_request_is_logged_and_leaves_no_binding():
    middleware = request_logging()
    config, backend = LoggingConfig.for_testing(processors=[ContextvarsProcessor()])
    instance = middleware(LoggingService(config))
    app, _ = _app()
    del app

    class FakeRequest:
        method = "GET"
        path = "/slow"
        headers: ClassVar[dict[str, str]] = {}

        class state:
            @staticmethod
            def set(key: str, value: str) -> None:
                return None

    async def never(_: Any) -> Any:
        await asyncio.sleep(30)

    inner: list[dict[str, Any]] = []

    async def run() -> None:
        try:
            await instance.dispatch(FakeRequest(), never)
        finally:
            inner.append(get_context())

    task = asyncio.create_task(run())
    await asyncio.sleep(0.01)
    task.cancel()
    with pytest.raises(asyncio.CancelledError):
        await task
    summary = _named(backend, "request")
    assert summary.extra["status"] == 499
    assert summary.extra["cancelled"] is True
    assert inner == [{}]


async def test_the_middleware_restores_bindings_made_before_it():
    instance = request_logging()(LoggingService(LoggingConfig.for_testing()[0]))
    bind_context(worker="w-1")

    class FakeRequest:
        method, path, headers = "GET", "/", {}
        state = type("S", (), {"set": staticmethod(lambda *_: None)})

    async def ok(_: Any) -> Response:
        return Response("ok")

    await instance.dispatch(FakeRequest(), ok)
    assert get_context() == {"worker": "w-1"}


def test_the_queue_is_flushed_when_the_app_shuts_down():
    import time

    from lauren.logging import QueueBackend

    class Slow(InMemoryBackend):
        def emit(self, record: Any) -> None:
            time.sleep(0.02)
            super().emit(record)

    sink = Slow()
    queue = QueueBackend(sink)
    log_module = LoggingModule.for_root(LoggingConfig(backend=queue))

    @controller("")
    class Api:
        def __init__(self, log: LoggingService) -> None:
            self.log = log

        @get("/")
        async def index(self) -> dict[str, bool]:
            for i in range(10):
                self.log.info(f"line {i}")
            return {"ok": True}

    @module(imports=[log_module], controllers=[Api])
    class App:
        pass

    app = LaurenFactory.create(App)
    waiting: list[int] = []

    async def serve() -> None:
        # The ASGI lifespan protocol, as a server speaks it: ``TestClient`` only
        # learned to run it after lauren 1.0.
        inbox: asyncio.Queue[dict[str, str]] = asyncio.Queue()
        outbox: asyncio.Queue[dict[str, Any]] = asyncio.Queue()
        scope = {"type": "lifespan", "asgi": {"version": "3.0"}, "state": {}}
        server = asyncio.create_task(app(scope, inbox.get, outbox.put))
        await inbox.put({"type": "lifespan.startup"})
        assert (await outbox.get())["type"] == "lifespan.startup.complete"
        await asyncio.to_thread(TestClient(app).get, "/")
        waiting.append(queue.qsize)
        await inbox.put({"type": "lifespan.shutdown"})
        assert (await outbox.get())["type"] == "lifespan.shutdown.complete"
        await server

    try:
        asyncio.run(serve())
        assert waiting[0] > 0, "nothing was left for the shutdown to flush"
        assert len(sink.records) == 10
    finally:
        queue.close()
