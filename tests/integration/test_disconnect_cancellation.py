"""Client-disconnect detection, handler cancellation and stream cancellation (F32).

Every test drives a real ``LaurenApp`` through :class:`Harness`, a raw ASGI
driver that behaves like uvicorn under HTTP spec 2.3: ``receive()`` blocks after
the request body until the test fires ``disconnect()``, the app is never
cancelled by the "server", and ``send()`` after the disconnect silently drops
the message. Nothing relies on wall-clock time.
"""

from __future__ import annotations

import asyncio
from dataclasses import dataclass
from pathlib import Path
from typing import Any, AsyncIterator

import pytest

from lauren import (
    BackgroundTasks,
    Bytes,
    ByteStream,
    EventStream,
    Json,
    LaurenFactory,
    Request,
    RequestComplete,
    Response,
    StreamingResponse,
    controller,
    get,
    middleware,
    module,
    post,
)
from lauren.exceptions import DecoratorUsageError, StartupError
from lauren.logging import InMemoryLogger, LogLevel

from .disconnect_harness import Harness


def build(*controllers: type, **options: Any) -> Any:
    @module(controllers=list(controllers))
    class AppModule:
        pass

    return LaurenFactory.create(AppModule, **options)


@dataclass
class Probe:
    """What a handler / producer observed."""

    started: asyncio.Event
    release: asyncio.Event
    finished: bool = False
    cancelled: bool = False
    cleaned_up: bool = False
    produced: int = 0

    @classmethod
    def new(cls) -> "Probe":
        return cls(asyncio.Event(), asyncio.Event())


async def until(event: asyncio.Event) -> None:
    await asyncio.wait_for(event.wait(), timeout=10)


def completions(app: Any) -> list[RequestComplete]:
    seen: list[RequestComplete] = []

    @app.signals.on(RequestComplete)
    def _record(event: RequestComplete) -> None:
        seen.append(event)

    return seen


def slow_controller(probe: Probe, **route_options: Any) -> type:
    @controller("/p")
    class Slow:
        @get("/slow", **route_options)
        async def slow(self, request: Request) -> dict:
            probe.started.set()
            try:
                await probe.release.wait()
            except asyncio.CancelledError:
                probe.cancelled = True
                raise
            finally:
                probe.cleaned_up = True
            probe.finished = True
            return {"ok": True}

    return Slow


# ---------------------------------------------------------------------------
# The PRD's probe 1: a plain handler keeps running after the client left
# ---------------------------------------------------------------------------


async def test_default_policy_keeps_running_after_the_client_leaves() -> None:
    probe = Probe.new()
    app = build(slow_controller(probe))
    harness = Harness(app, "GET", "/p/slow").start()
    await until(probe.started)

    harness.disconnect()
    await harness.ticks()
    assert (probe.finished, probe.cancelled) == (False, False)  # nobody told it to stop

    probe.release.set()
    await asyncio.wait_for(harness.task, 10)
    assert probe.finished is True
    assert harness.sent == []  # the response went nowhere...
    assert harness.dropped  # ...but the app did try to send it


async def test_cancel_policy_cancels_the_handler_and_sends_nothing() -> None:
    probe = Probe.new()
    app = build(slow_controller(probe, on_disconnect="cancel"))
    seen = completions(app)
    harness = Harness(app, "GET", "/p/slow").start()
    await until(probe.started)

    harness.disconnect()
    await asyncio.wait_for(harness.task, 10)

    assert probe.cancelled is True and probe.cleaned_up is True and probe.finished is False
    assert harness.sent == [] and harness.dropped == []  # not even an attempt
    (event,) = seen
    assert (event.status, event.client_disconnected) == (499, True)
    assert event.error is None


async def test_cancelled_request_is_logged_at_info_not_as_an_error() -> None:
    probe = Probe.new()
    logger = InMemoryLogger()
    app = build(slow_controller(probe, on_disconnect="cancel"), logger=logger)
    harness = Harness(app, "GET", "/p/slow").start()
    await until(probe.started)
    harness.disconnect()
    await asyncio.wait_for(harness.task, 10)

    lines = [r for r in logger.records if r.context == "Request" and r.extra.get("status") == 499]
    assert len(lines) == 1
    assert lines[0].level == LogLevel.INFO


async def test_continue_policy_finishes_and_exposes_the_flag() -> None:
    probe = Probe.new()
    seen_flags: dict[str, Any] = {}

    @controller("/p")
    class Continue:
        @get("/slow", on_disconnect="continue")
        async def slow(self, request: Request) -> dict:
            probe.started.set()
            await probe.release.wait()
            seen_flags["is_disconnected"] = await request.is_disconnected()
            seen_flags["flag"] = request.disconnected
            probe.finished = True
            return {"ok": True}

    app = build(Continue, on_disconnect="cancel")  # the route's "continue" wins over the app
    seen = completions(app)
    harness = Harness(app, "GET", "/p/slow").start()
    await until(probe.started)
    harness.disconnect()
    await harness.ticks()
    probe.release.set()
    await asyncio.wait_for(harness.task, 10)

    assert probe.finished is True
    assert seen_flags == {"is_disconnected": True, "flag": True}
    assert harness.dropped  # a send was attempted
    (event,) = seen
    assert (event.status, event.client_disconnected) == (200, True)


# ---------------------------------------------------------------------------
# Precedence: route > controller > app
# ---------------------------------------------------------------------------


@pytest.mark.parametrize(
    ("app_level", "controller_level", "route_level", "expected"),
    [
        (None, None, None, "continue"),
        ("cancel", None, None, "cancel"),
        ("cancel", "continue", None, "continue"),
        ("continue", "cancel", None, "cancel"),
        ("cancel", "continue", "cancel", "cancel"),
        ("continue", "cancel", "continue", "continue"),
    ],
)
def test_disconnect_policy_precedence(
    app_level: str | None, controller_level: str | None, route_level: str | None, expected: str
) -> None:
    route_options: dict[str, Any] = {} if route_level is None else {"on_disconnect": route_level}
    controller_options: dict[str, Any] = (
        {} if controller_level is None else {"on_disconnect": controller_level}
    )

    @controller("/p", **controller_options)
    class Ctl:
        @get("/x", **route_options)
        async def x(self) -> dict:
            return {}

    app = build(Ctl, **({} if app_level is None else {"on_disconnect": app_level}))
    (compiled,) = (c for c in app._handlers.values() if c.controller_cls is Ctl)
    assert compiled.disconnect_policy == expected
    assert (compiled.lifetime is not None) is (expected == "cancel")


@pytest.mark.parametrize(
    ("app_level", "controller_level", "route_level", "expected"),
    [
        (None, None, None, None),
        (5.0, None, None, 5.0),
        (5.0, 2.0, None, 2.0),
        (5.0, 2.0, 1.0, 1.0),
        (5.0, None, None, 5.0),
        (5.0, 2.0, "none", None),  # route opts out
        (5.0, "none", None, None),  # controller opts out
        (5.0, "none", 1.0, 1.0),  # the route's own budget wins over the controller's opt-out
    ],
)
def test_timeout_precedence(
    app_level: float | None, controller_level: Any, route_level: Any, expected: float | None
) -> None:
    def option(value: Any) -> dict[str, Any]:
        if value is None:
            return {}
        return {"timeout": None if value == "none" else value}

    @controller("/p", **option(controller_level))
    class Ctl:
        @get("/x", **option(route_level))
        async def x(self) -> dict:
            return {}

    app = build(Ctl, **({} if app_level is None else {"default_timeout": app_level}))
    (compiled,) = (c for c in app._handlers.values() if c.controller_cls is Ctl)
    assert compiled.timeout == expected
    assert (compiled.lifetime is not None) is (expected is not None)


# ---------------------------------------------------------------------------
# The request API
# ---------------------------------------------------------------------------


async def test_wait_disconnected_resolves_when_the_client_leaves() -> None:
    probe = Probe.new()

    @controller("/p")
    class Waiter:
        @get("/wait")
        async def wait(self, request: Request) -> dict:
            probe.started.set()
            await request.wait_disconnected()
            probe.finished = True
            return {"disconnected": request.disconnected}

    app = build(Waiter)
    harness = Harness(app, "GET", "/p/wait").start()
    await until(probe.started)
    await harness.ticks()
    assert probe.finished is False

    harness.disconnect()
    await asyncio.wait_for(harness.task, 10)
    assert probe.finished is True
    assert b'"disconnected":true' in b"".join(m.get("body", b"") for m in harness.dropped)


async def test_is_disconnected_does_not_start_a_task_and_never_blocks() -> None:
    answers: list[bool] = []
    probe = Probe.new()

    @controller("/p")
    class Polling:
        @get("/poll")
        async def poll(self, request: Request) -> dict:
            answers.append(await request.is_disconnected())
            probe.started.set()
            await probe.release.wait()
            answers.append(await request.is_disconnected())
            answers.append(request._life is None)  # no watcher, no per-request state
            return {}

    app = build(Polling)
    harness = Harness(app, "GET", "/p/poll").start()
    await until(probe.started)
    harness.disconnect()
    probe.release.set()
    await asyncio.wait_for(harness.task, 10)
    assert answers == [False, True, True]


async def test_is_disconnected_never_reads_a_body_that_is_still_arriving() -> None:
    observed: dict[str, Any] = {}

    @controller("/p")
    class Upload:
        @post("/up")
        async def up(self, request: Request) -> dict:
            observed["before"] = await request.is_disconnected()  # body not read yet
            observed["receive_calls_before"] = harness.receive_calls
            observed["body"] = await request.body()
            observed["after"] = await request.is_disconnected()  # body complete: may peek
            return {"n": len(observed["body"])}

    app = build(Upload)
    harness = Harness(app, "POST", "/p/up", body=[b"abc", b"def"])
    await harness.run()
    assert observed["before"] is False
    assert observed["receive_calls_before"] == 0  # not a single receive() before the body was read
    assert observed["body"] == b"abcdef"
    assert observed["after"] is False


async def test_a_get_handler_can_still_read_the_empty_body_after_a_peek() -> None:
    """The watcher / peek reads the final empty message ahead of a reader; the reader still gets it."""
    seen: dict[str, Any] = {}

    @controller("/p")
    class Peeker:
        @get("/peek")
        async def peek(self, request: Request) -> dict:
            seen["disconnected"] = await request.is_disconnected()
            seen["body"] = await asyncio.wait_for(request.body(), 5)
            return {}

    app = build(Peeker)
    harness = Harness(app, "GET", "/p/peek")
    await harness.run()
    assert seen == {"disconnected": False, "body": b""}


async def test_cancel_policy_does_not_starve_a_get_handler_that_reads_the_body() -> None:
    seen: dict[str, Any] = {}

    @controller("/p")
    class Reader:
        @get("/read", on_disconnect="cancel")
        async def read(self, request: Request) -> dict:
            await asyncio.sleep(0)  # let the watcher run first
            await asyncio.sleep(0)
            seen["body"] = await asyncio.wait_for(request.body(), 5)
            return {}

    app = build(Reader)
    harness = Harness(app, "GET", "/p/read")
    await harness.run()
    assert seen["body"] == b""
    assert harness.status == 200


# ---------------------------------------------------------------------------
# Truncated request bodies
# ---------------------------------------------------------------------------


async def test_a_truncated_body_is_an_error_not_a_short_body() -> None:
    seen: dict[str, Any] = {}

    @controller("/p")
    class Upload:
        @post("/up")
        async def up(self, request: Request) -> dict:
            try:
                seen["body"] = await request.body()
            except ConnectionResetError as exc:
                seen["error"] = exc
                seen["flag"] = request.disconnected
                raise
            return {}

    app = build(Upload)
    completed = completions(app)
    harness = Harness(app, "POST", "/p/up", body=[b"abc", b"def", b"ghi"], truncate_body_after=1)
    await harness.run()

    assert "body" not in seen
    assert str(seen["error"]) == "client disconnected before the request body was complete"
    assert seen["flag"] is True
    assert harness.sent == [] and harness.dropped == []  # no 4xx / 5xx envelope either
    (event,) = completed
    assert (event.status, event.client_disconnected) == (499, True)
    assert isinstance(event.error, ConnectionResetError)


async def test_a_connection_error_in_global_middleware_is_the_client_gone_outcome() -> None:
    """A global middleware reads the body before routing: its failure is outside any route boundary."""

    @middleware()
    class ReadsBody:
        async def dispatch(self, request: Request, call_next: Any) -> Response:
            await request.body()
            return await call_next(request)

    @controller("/p")
    class Upload:
        @post("/up")
        async def up(self) -> dict:  # pragma: no cover - never reached
            return {}

    app = build(Upload, global_middlewares=[ReadsBody])
    completed = completions(app)
    harness = Harness(app, "POST", "/p/up", body=[b"abc", b"def"], truncate_body_after=1)
    await harness.run()
    assert harness.sent == [] and harness.dropped == []
    (event,) = completed
    assert (event.status, event.client_disconnected) == (499, True)


async def test_a_truncated_json_body_does_not_become_a_422() -> None:
    @dataclass
    class Item:
        name: str

    @controller("/p")
    class Create:
        @post("/items")
        async def create(self, body: Json[Item]) -> dict:  # pragma: no cover - never reached
            return {}

    app = build(Create)
    harness = Harness(app, "POST", "/p/items", body=[b'{"name": "wi', b'dget"}'], truncate_body_after=1)
    await harness.run()
    assert harness.sent == [] and harness.dropped == []


async def test_a_truncated_bytestream_upload_is_never_reported_as_complete() -> None:
    stored: list[bytes] = []
    outcome: dict[str, Any] = {}

    @controller("/p")
    class Upload:
        @post("/blob")
        async def blob(self, stream: ByteStream) -> dict:
            async for chunk in stream:
                stored.append(chunk)
            outcome["completed"] = True  # a truncated upload must never get here
            return {}

    app = build(Upload)
    harness = Harness(app, "POST", "/p/blob", body=[b"aa", b"bb", b"cc"], truncate_body_after=2)
    await harness.run()
    assert stored == [b"aa", b"bb"]
    assert "completed" not in outcome
    assert harness.sent == []


async def test_a_complete_body_followed_by_a_disconnect_is_not_truncated() -> None:
    probe = Probe.new()

    @controller("/p")
    class Upload:
        @post("/up", on_disconnect="cancel")
        async def up(self, body: Bytes) -> dict:
            probe.started.set()
            await probe.release.wait()
            probe.finished = True
            return {}

    app = build(Upload)
    harness = Harness(app, "POST", "/p/up", body=[b"abc", b"def"]).start()
    await until(probe.started)
    harness.disconnect()
    await asyncio.wait_for(harness.task, 10)
    assert probe.finished is False  # cancelled after the body: the policy applies
    assert harness.sent == []


# ---------------------------------------------------------------------------
# Streaming responses always stop when the client leaves
# ---------------------------------------------------------------------------


def producer(probe: Probe, total: int = 40) -> Any:
    async def produce() -> AsyncIterator[Any]:
        try:
            for index in range(total):
                probe.produced += 1
                yield {"data": {"n": index}}
                await asyncio.sleep(0)
        finally:
            probe.cleaned_up = True

    return produce


@dataclass
class Tick:
    n: int


def stream_app(probe: Probe, kind: str, directory: Path) -> Any:
    async def ticks() -> AsyncIterator[Tick]:
        try:
            for index in range(40):
                probe.produced += 1
                yield Tick(index)
                await asyncio.sleep(0)
        finally:
            probe.cleaned_up = True

    async def raw_bytes() -> AsyncIterator[bytes]:
        try:
            for _ in range(40):
                probe.produced += 1
                yield b"x" * 8
                await asyncio.sleep(0)
        finally:
            probe.cleaned_up = True

    big_file = directory / "big.bin"
    big_file.write_bytes(b"y" * 4000)

    @controller("/s")
    class Streams:
        @get("/sse")
        async def sse(self) -> EventStream:
            return EventStream(producer(probe)())

        @get("/sse-keepalive")
        async def sse_keepalive(self) -> EventStream:
            return EventStream(producer(probe)(), keep_alive=60)

        @get("/typed")
        async def typed(self) -> StreamingResponse[Tick]:
            return ticks()

        @get("/raw")
        async def raw(self) -> Response:
            return Response.stream(raw_bytes())

        @get("/file")
        async def file(self) -> Response:
            return await Response.file(str(big_file), chunk_size=1)

    return build(Streams)


@pytest.mark.parametrize("kind", ["sse", "sse-keepalive", "typed", "raw"])
async def test_stream_producers_stop_and_clean_up_when_the_client_leaves(kind: str, tmp_path: Path) -> None:
    probe = Probe.new()
    app = stream_app(probe, kind, tmp_path)
    harness = Harness(app, "GET", f"/s/{kind}", disconnect_after_chunks=3)
    await harness.run()

    assert probe.cleaned_up is True  # the producer's finally ran
    assert probe.produced < 40  # it did not run to completion into the void
    assert harness.dropped == [] or len(harness.dropped) <= 2  # at most a chunk or two in flight
    assert not any(not m.get("more_body", True) for m in harness.sent[1:])  # the stream was never "completed"


async def test_a_file_stream_stops_reading_when_the_client_leaves(tmp_path: Path) -> None:
    app = stream_app(Probe.new(), "file", tmp_path)
    harness = Harness(app, "GET", "/s/file", disconnect_after_chunks=5)
    await harness.run()
    delivered = len([m for m in harness.sent if m["type"] == "http.response.body"])
    assert delivered == 5
    assert len(harness.dropped) <= 2  # 4000 one-byte chunks would otherwise have been read and dropped


async def test_cancel_stream_regardless_of_the_handler_policy(tmp_path: Path) -> None:
    probe = Probe.new()
    app = stream_app(probe, "sse", tmp_path)  # policy "continue" (the default)
    harness = Harness(app, "GET", "/s/sse", disconnect_after_chunks=2)
    await harness.run()
    assert probe.cleaned_up and probe.produced < 40


async def test_a_text_chunk_from_a_raw_stream_is_encoded_as_utf8() -> None:
    @controller("/s")
    class Raw:
        @get("/text")
        async def text(self) -> Response:
            async def chunks() -> AsyncIterator[Any]:
                yield "h\u00e9llo "
                yield b"w\xc3\xb6rld"

            return Response.stream(chunks(), media_type="text/plain")

    app = build(Raw)
    harness = Harness(app, "GET", "/s/text")
    await harness.run()
    assert harness.body == "h\u00e9llo w\u00f6rld".encode()
    assert harness.response_complete is True


async def test_stream_that_finishes_normally_is_untouched() -> None:
    probe = Probe.new()

    @controller("/s")
    class Finite:
        @get("/sse")
        async def sse(self) -> EventStream:
            return EventStream(producer(probe, total=5)())

    app = build(Finite)
    harness = Harness(app, "GET", "/s/sse")
    await harness.run()
    assert harness.response_complete is True
    assert probe.produced == 5 and probe.cleaned_up
    assert harness.dropped == []


async def test_stream_watcher_does_not_mistake_response_completion_for_a_disconnect() -> None:
    seen: dict[str, Any] = {}

    @controller("/s")
    class Finite:
        @get("/sse")
        async def sse(self, request: Request) -> EventStream:
            seen["request"] = request

            async def events() -> AsyncIterator[Any]:
                yield {"data": 1}

            return EventStream(events())

    app = build(Finite)
    harness = Harness(app, "GET", "/s/sse")
    await harness.run()
    assert harness.response_complete is True
    assert seen["request"].disconnected is False


async def test_send_failure_on_a_2_4_server_closes_the_stream() -> None:
    """ASGI >= 2.4 servers raise ``OSError`` from ``send`` once the connection is closed."""
    probe = Probe.new()

    @controller("/s")
    class Streams:
        @get("/sse")
        async def sse(self) -> EventStream:
            return EventStream(producer(probe)())

    app = build(Streams)
    harness = Harness(app, "GET", "/s/sse", spec_version="2.4")
    original_send = harness.send

    async def failing_send(message: dict[str, Any]) -> None:
        if message["type"] == "http.response.body" and harness.body_chunks_sent >= 2:
            raise OSError("connection closed")
        await original_send(message)

    harness.send = failing_send  # type: ignore[method-assign]
    await harness.run()
    assert probe.cleaned_up is True
    assert probe.produced < 40


async def test_a_producer_that_raises_mid_stream_ends_the_body_without_a_traceback() -> None:
    probe = Probe.new()

    @controller("/s")
    class Streams:
        @get("/sse")
        async def sse(self) -> EventStream:
            async def failing() -> AsyncIterator[Any]:
                try:
                    yield {"data": 1}
                    raise ValueError("producer bug")
                finally:
                    probe.cleaned_up = True

            return EventStream(failing())

    app = build(Streams)
    harness = Harness(app, "GET", "/s/sse")
    await harness.run()
    assert probe.cleaned_up is True
    assert harness.response_complete is False  # the connection is left to close: the stream was cut short


async def test_an_oserror_from_the_producer_is_not_mistaken_for_a_disconnect() -> None:
    seen: dict[str, Any] = {}

    @controller("/s")
    class Streams:
        @get("/sse")
        async def sse(self, request: Request) -> EventStream:
            seen["request"] = request

            async def reads_a_file() -> AsyncIterator[Any]:
                yield {"data": 1}
                raise FileNotFoundError("the producer's own bug")

            return EventStream(reads_a_file())

    app = build(Streams)
    harness = Harness(app, "GET", "/s/sse")
    await harness.run()
    assert harness.response_complete is False
    assert seen["request"].disconnected is False  # the client never left


async def test_an_oserror_from_send_of_a_plain_response_is_the_client_gone_not_a_500(
    caplog: pytest.LogCaptureFixture,
) -> None:
    ran: list[str] = []

    def audit() -> None:
        ran.append("audit")  # pragma: no cover - must not run

    @controller("/p")
    class Plain:
        @post("/p")
        async def p(self, tasks: BackgroundTasks) -> dict:
            tasks.add_task(audit)
            return {"ok": True}

    logger = InMemoryLogger()
    app = build(Plain, logger=logger)
    harness = Harness(app, "POST", "/p/p", spec_version="2.4")

    async def closed_connection(message: dict[str, Any]) -> None:
        raise OSError("connection closed")

    harness.send = closed_connection  # type: ignore[method-assign]
    with caplog.at_level("ERROR", logger="lauren"):
        await harness.run()
    assert ran == []
    assert not [record for record in caplog.records if "Unhandled error escaped" in record.getMessage()]
    assert any("disconnected before the response" in message for message in logger.messages())


async def test_head_request_to_a_stream_route_closes_the_producer_without_a_watcher() -> None:
    probe = Probe.new()

    @controller("/s")
    class Streams:
        @get("/sse")
        async def sse(self) -> EventStream:
            return EventStream(producer(probe)())

    app = build(Streams)
    harness = Harness(app, "HEAD", "/s/sse")
    await harness.run()
    assert harness.status == 200 and probe.produced == 0


# ---------------------------------------------------------------------------
# Shielding
# ---------------------------------------------------------------------------


async def test_shield_lets_a_critical_section_finish_under_the_cancel_policy() -> None:
    probe = Probe.new()
    committed: list[str] = []

    @controller("/p")
    class Payments:
        @post("/charge", on_disconnect="cancel")
        async def charge(self, request: Request) -> dict:
            probe.started.set()
            async with request.shield():
                await probe.release.wait()  # the client leaves while we wait here
                committed.append("captured")
            committed.append("after the shield")  # the first await after it is cancelled
            await asyncio.sleep(0)
            committed.append("unreachable")
            return {}

    app = build(Payments)
    seen = completions(app)
    harness = Harness(app, "POST", "/p/charge").start()
    await until(probe.started)
    harness.disconnect()
    await harness.ticks()
    assert committed == []  # still inside the shield
    probe.release.set()
    await asyncio.wait_for(harness.task, 10)

    assert committed == ["captured", "after the shield"]
    assert harness.sent == [] and harness.dropped == []
    assert seen[0].status == 499


async def test_a_handler_that_finishes_inside_the_shield_keeps_its_real_response() -> None:
    probe = Probe.new()

    @controller("/p")
    class Payments:
        @post("/charge", on_disconnect="cancel")
        async def charge(self, request: Request) -> dict:
            probe.started.set()
            with request.shield():  # the sync form works as well
                await probe.release.wait()
            return {"receipt": 1}

    app = build(Payments)
    seen = completions(app)
    harness = Harness(app, "POST", "/p/charge").start()
    await until(probe.started)
    harness.disconnect()
    await harness.ticks()
    probe.release.set()
    await asyncio.wait_for(harness.task, 10)

    assert harness.dropped  # the response was produced and sent into the void
    assert (seen[0].status, seen[0].client_disconnected) == (200, True)


# ---------------------------------------------------------------------------
# BackgroundTasks follow a sent response only
# ---------------------------------------------------------------------------


async def test_background_tasks_are_discarded_when_the_request_is_cancelled() -> None:
    probe = Probe.new()
    ran: list[str] = []
    handles: list[Any] = []

    def audit() -> None:
        ran.append("audit")

    @controller("/p")
    class Jobs:
        @post("/job", on_disconnect="cancel")
        async def job(self, tasks: BackgroundTasks) -> dict:
            handles.append(tasks.add_task(audit))
            probe.started.set()
            await probe.release.wait()
            return {}

    app = build(Jobs)
    harness = Harness(app, "POST", "/p/job").start()
    await until(probe.started)
    harness.disconnect()
    await asyncio.wait_for(harness.task, 10)

    assert ran == []
    assert handles[0].status == "cancelled"


async def test_background_tasks_still_run_after_a_response_whose_client_left() -> None:
    ran: list[str] = []
    probe = Probe.new()

    def audit() -> None:
        ran.append("audit")

    @controller("/p")
    class Jobs:
        @post("/job")
        async def job(self, tasks: BackgroundTasks) -> dict:
            tasks.add_task(audit)
            probe.started.set()
            await probe.release.wait()
            return {}

    app = build(Jobs)
    harness = Harness(app, "POST", "/p/job").start()
    await until(probe.started)
    harness.disconnect()
    probe.release.set()
    await asyncio.wait_for(harness.task, 10)
    assert ran == ["audit"]  # policy "continue": the handler finished, so did its follow-up


# ---------------------------------------------------------------------------
# Zero cost when unused
# ---------------------------------------------------------------------------


async def test_a_plain_route_creates_no_watcher_and_no_per_request_state() -> None:
    seen: dict[str, Any] = {}

    @controller("/p")
    class Plain:
        @get("/plain")
        async def plain(self, request: Request) -> dict:
            seen["life"] = request._life
            seen["tasks"] = len(asyncio.all_tasks())
            return {}

    app = build(Plain)
    (compiled,) = (c for c in app._handlers.values() if c.controller_cls is Plain)
    assert compiled.lifetime is None
    harness = Harness(app, "GET", "/p/plain")
    before = len(asyncio.all_tasks())
    await harness.run()
    assert seen["life"] is None
    assert seen["tasks"] == before + 1  # the request task itself, nothing else


async def test_no_task_leak_after_many_disconnected_streams() -> None:
    probe = Probe.new()

    @controller("/s")
    class Streams:
        @get("/sse")
        async def sse(self) -> EventStream:
            return EventStream(producer(probe)())

        @get("/slow", on_disconnect="cancel")
        async def slow(self, request: Request) -> dict:
            await asyncio.Event().wait()
            return {}

    app = build(Streams)
    await app.startup()
    baseline = len(asyncio.all_tasks())
    for index in range(1000):
        path, trigger = ("/s/sse", 2) if index % 2 else ("/s/slow", None)
        harness = Harness(app, "GET", path, disconnect_after_chunks=trigger)
        harness.start()
        if trigger is None:
            await harness.ticks(5)
            harness.disconnect()
        await asyncio.wait_for(harness.task, 10)
    await asyncio.sleep(0)
    assert len(asyncio.all_tasks()) == baseline
    await app.shutdown()


# ---------------------------------------------------------------------------
# Sync handlers cannot be interrupted: the response is abandoned, not the work
# ---------------------------------------------------------------------------


async def test_sync_handler_with_cancel_policy_is_abandoned_not_interrupted() -> None:
    import threading

    started = threading.Event()
    release = threading.Event()
    finished: list[str] = []

    @controller("/p")
    class Blocking:
        @get("/block", on_disconnect="cancel")
        def block(self, request: Request) -> dict:
            started.set()
            release.wait(10)
            finished.append("thread done")
            return {}

    logger = InMemoryLogger()
    app = build(Blocking, logger=logger)
    assert any("sync handler" in m for m in logger.messages(level=LogLevel.WARN))
    await app.startup()
    harness = Harness(app, "GET", "/p/block").start()
    await asyncio.get_running_loop().run_in_executor(None, started.wait, 10)
    harness.disconnect()
    await asyncio.wait_for(harness.task, 10)  # returns while the thread is still blocked
    assert finished == []
    assert harness.sent == [] and harness.dropped == []
    release.set()
    await app.shutdown()


# ---------------------------------------------------------------------------
# Option validation
# ---------------------------------------------------------------------------


@pytest.mark.parametrize("value", ["abort", "CANCEL", 1, True, ""])
def test_on_disconnect_rejects_unknown_values_at_decoration(value: Any) -> None:
    with pytest.raises(DecoratorUsageError) as caught:

        @controller("/p")
        class Ctl:
            @get("/x", on_disconnect=value)
            async def x(self) -> dict:
                return {}

    assert caught.value.detail["option"] == "on_disconnect"
    assert caught.value.detail["reason"] == "invalid_on_disconnect"


@pytest.mark.parametrize("value", [0, -1, float("inf"), float("nan"), True, "5", [1]])
def test_timeout_rejects_non_positive_and_non_finite_values_at_decoration(value: Any) -> None:
    with pytest.raises(DecoratorUsageError) as caught:

        @controller("/p", timeout=value)
        class Ctl:
            @get("/x")
            async def x(self) -> dict:
                return {}

    assert caught.value.detail["reason"] == "invalid_timeout"


def test_on_disconnect_and_timeout_are_validated_on_controllers_too() -> None:
    with pytest.raises(DecoratorUsageError):

        @controller("/p", on_disconnect="nope")
        class Ctl:
            pass


@pytest.mark.parametrize(
    ("options", "reason"),
    [
        ({"on_disconnect": "nope"}, "invalid_on_disconnect"),
        ({"default_timeout": 0}, "invalid_timeout"),
        ({"default_timeout": "1"}, "invalid_timeout"),
        ({"trust_deadline_header": "yes"}, "invalid_trust_deadline_header"),
    ],
)
def test_app_options_are_validated_at_startup(options: dict[str, Any], reason: str) -> None:
    @controller("/p")
    class Ctl:
        @get("/x")
        async def x(self) -> dict:
            return {}

    with pytest.raises(StartupError) as caught:
        build(Ctl, **options)
    assert caught.value.detail["reason"] == reason
