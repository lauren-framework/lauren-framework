"""concurrency_limit in a served application: when a slot is taken, and every way it is given back."""

from __future__ import annotations

import asyncio
from collections.abc import AsyncIterator
from typing import Any

import pytest

from lauren import (
    EventStream,
    LaurenFactory,
    Request,
    Response,
    controller,
    get,
    middleware,
    module,
    post,
    use_middlewares,
)
from lauren.background import BackgroundTasks
from lauren.middlewares import concurrency_limit, cors, timeout
from tests.integration.disconnect_harness import Harness


class Probe:
    def __init__(self) -> None:
        self.started = asyncio.Event()
        self.release = asyncio.Event()
        self.calls: list[str] = []


async def until(event: asyncio.Event) -> None:
    await asyncio.wait_for(event.wait(), timeout=10)


def build(limit: type, probe: Probe, *outer: type, **create: Any) -> Any:
    @controller("/p")
    class Api:
        @get("/quick")
        async def quick(self) -> dict:
            probe.calls.append("quick")
            return {"ok": True}

        @get("/slow")
        async def slow(self) -> dict:
            probe.calls.append("slow")
            probe.started.set()
            await probe.release.wait()
            return {"ok": True}

        @get("/cancel", on_disconnect="cancel")
        async def cancel(self) -> dict:
            return await self.slow()

        @get("/deadline", timeout=0.02)
        async def deadline(self) -> dict:
            return await self.slow()

        @get("/boom")
        async def boom(self) -> dict:
            raise RuntimeError("no")

        @post("/upload")
        async def upload(self, request: Request) -> dict:
            probe.calls.append("upload")
            return {"size": len(await request.body())}

        @get("/stream")
        async def stream(self) -> Response:
            return Response.stream(self._chunks())

        @get("/broken-stream")
        async def broken_stream(self) -> Response:
            return Response.stream(self._chunks(fail=True))

        @get("/sse")
        async def sse(self) -> EventStream:
            return EventStream(self._chunks(), keep_alive=None)

        async def _chunks(self, fail: bool = False) -> AsyncIterator[str]:
            yield "first"
            probe.started.set()
            await probe.release.wait()
            if fail:
                raise RuntimeError("no")
            yield "last"

        @get("/background")
        async def background(self, tasks: BackgroundTasks) -> dict:
            async def later() -> None:
                probe.started.set()
                await probe.release.wait()

            tasks.add_task(later)
            return {"ok": True}

    @module(controllers=[Api])
    class AppModule: ...

    return LaurenFactory.create(AppModule, global_middlewares=[*outer, limit], **create)


def one_slot(**options: Any) -> type:
    return concurrency_limit(**{"max_in_flight": 1, "max_queue": 0, **options})


async def status(app: Any, path: str = "/p/quick") -> int | None:
    return (await Harness(app, "GET", path).run()).status


async def finish(harness: Harness) -> None:
    assert harness.task is not None
    await asyncio.wait_for(asyncio.wait({harness.task}), 10)


# ---------------------------------------------------------------------------
# A slot is held until the response is over
# ---------------------------------------------------------------------------


@pytest.mark.parametrize("path", ["/p/slow", "/p/stream", "/p/sse", "/p/broken-stream"])
async def test_the_slot_is_held_until_the_last_byte(path: str) -> None:
    probe = Probe()
    app = build(one_slot(), probe)
    busy = Harness(app, "GET", path).start()
    await until(probe.started)
    await busy.ticks()

    assert await status(app) == 503

    probe.release.set()
    await finish(busy)
    assert await status(app) == 200


async def test_the_slot_is_held_while_a_slow_client_reads_a_plain_response() -> None:
    app = build(one_slot(), Probe())
    reading, read = asyncio.Event(), asyncio.Event()
    slow = Harness(app, "GET", "/p/quick")
    send = slow.send

    async def slow_send(message: dict[str, Any]) -> None:
        if message["type"] == "http.response.body":
            reading.set()
            await read.wait()
        await send(message)

    slow.send = slow_send  # type: ignore[method-assign]
    slow.start()
    await until(reading)
    assert await status(app) == 503
    read.set()
    await finish(slow)
    assert await status(app) == 200


@pytest.mark.parametrize("path", ["/p/stream", "/p/sse", "/p/cancel"])
async def test_a_client_that_leaves_frees_the_slot(path: str) -> None:
    probe = Probe()
    app = build(one_slot(), probe)
    busy = Harness(app, "GET", path).start()
    await until(probe.started)
    assert await status(app) == 503

    busy.disconnect()
    await finish(busy)
    assert await status(app) == 200


async def test_a_handler_that_ignores_the_disconnect_keeps_its_slot() -> None:
    probe = Probe()
    app = build(one_slot(), probe)
    busy = Harness(app, "GET", "/p/slow").start()
    await until(probe.started)
    busy.disconnect()
    await busy.ticks()
    assert await status(app) == 503  # it is still working

    probe.release.set()
    await finish(busy)
    assert await status(app) == 200


@pytest.mark.parametrize("path", ["/p/slow", "/p/stream"])
async def test_a_cancelled_request_frees_the_slot(path: str) -> None:
    probe = Probe()
    app = build(one_slot(), probe)
    busy = Harness(app, "GET", path).start()
    await until(probe.started)
    assert busy.task is not None
    busy.task.cancel()
    await finish(busy)
    assert busy.task.cancelled()
    assert await status(app) == 200


@pytest.mark.parametrize("failing", ["http.response.start", "http.response.body"])
@pytest.mark.parametrize("path", ["/p/quick", "/p/stream"])
async def test_a_failing_send_frees_the_slot(path: str, failing: str) -> None:
    probe = Probe()
    probe.release.set()
    app = build(one_slot(), probe)
    lost = Harness(app, "GET", path)

    async def broken_send(message: dict[str, Any]) -> None:
        if message["type"] == failing:
            raise OSError("connection lost")

    lost.send = broken_send  # type: ignore[method-assign]
    lost.start()
    await finish(lost)
    assert await status(app) == 200


@pytest.mark.parametrize(
    ("path", "expected"), [("/p/quick", 200), ("/p/boom", 500), ("/p/none", 404), ("/p/deadline", 504)]
)
async def test_every_outcome_frees_the_slot(path: str, expected: int) -> None:
    app = build(one_slot(), Probe())
    assert [await status(app, path) for _ in range(3)] == [expected] * 3


async def test_a_middleware_that_drops_the_response_does_not_leak() -> None:
    probe = Probe()

    @middleware()
    class Replaces:
        async def dispatch(self, request: Request, call_next: Any) -> Response:
            await call_next(request)
            return Response.json({"replaced": True})

    app = build(one_slot(), probe, Replaces)
    assert [await status(app, "/p/stream") for _ in range(3)] == [200] * 3


async def test_an_outer_timeout_frees_a_running_and_a_waiting_request() -> None:
    probe = Probe()
    app = build(one_slot(max_queue=1, queue_timeout=30), probe, timeout(seconds=0.05))
    both = [Harness(app, "GET", "/p/slow").start() for _ in range(2)]
    for harness in both:
        await finish(harness)
    assert [harness.status for harness in both] == [504, 504]
    assert await status(app) == 200


async def test_head_and_unread_streams_free_the_slot() -> None:
    app = build(one_slot(), Probe())
    for _ in range(3):
        assert (await Harness(app, "HEAD", "/p/stream").run()).status == 200


async def test_background_tasks_hold_no_slot() -> None:
    probe = Probe()
    app = build(one_slot(), probe)
    busy = Harness(app, "GET", "/p/background").start()
    await until(probe.started)
    assert await status(app) == 200
    probe.release.set()
    await finish(busy)


# ---------------------------------------------------------------------------
# The queue
# ---------------------------------------------------------------------------


async def test_a_waiting_request_runs_when_the_stream_before_it_ends() -> None:
    probe = Probe()
    app = build(one_slot(max_queue=1, queue_timeout=30), probe)
    busy = Harness(app, "GET", "/p/stream").start()
    await until(probe.started)
    waiting = Harness(app, "POST", "/p/upload", body=[b"ab", b"cd"]).start()
    await waiting.ticks()
    assert probe.calls == [] and waiting.sent == []
    assert await status(app) == 503

    probe.release.set()
    await finish(waiting)
    assert waiting.body == b'{"size":4}'
    await finish(busy)
    assert await status(app) == 200


async def test_a_client_that_leaves_the_queue_never_reaches_the_handler() -> None:
    probe = Probe()
    app = build(one_slot(max_queue=1, queue_timeout=30), probe)
    busy = Harness(app, "GET", "/p/slow").start()
    await until(probe.started)
    gone = Harness(app, "GET", "/p/quick").start()
    await gone.ticks()
    gone.disconnect()
    await finish(gone)
    assert gone.sent == [] and gone.dropped == []

    following = Harness(app, "GET", "/p/quick").start()  # its place in the queue is free again
    await following.ticks()
    probe.release.set()
    await finish(following)
    assert following.status == 200
    assert probe.calls == ["slow", "quick"]
    await finish(busy)


# ---------------------------------------------------------------------------
# Scope of a limit, and the refusal
# ---------------------------------------------------------------------------


async def test_one_class_is_one_limit_across_controllers_of_an_app_only() -> None:
    limit = one_slot()

    def make(probe: Probe) -> Any:
        @use_middlewares(limit)
        @controller("/a")
        class A:
            @get("/slow")
            async def slow(self) -> dict:
                probe.started.set()
                await probe.release.wait()
                return {}

        @use_middlewares(limit)
        @controller("/b")
        class B:
            @get("/")
            async def quick(self) -> dict:
                return {}

        @module(controllers=[A, B])
        class AppModule: ...

        return LaurenFactory.create(AppModule)

    probe = Probe()
    app, other = make(probe), make(Probe())
    busy = Harness(app, "GET", "/a/slow").start()
    await until(probe.started)
    assert await status(app, "/b") == 503
    assert await status(other, "/b") == 200
    probe.release.set()
    await finish(busy)
    assert await status(app, "/b") == 200


async def test_a_context_the_application_opened_does_not_hide_the_end_of_the_request() -> None:
    probe = Probe()

    @middleware()
    class OpensAScope:
        async def dispatch(self, request: Request, call_next: Any) -> Response:
            async with holder[0].context_scope(kind="job"):
                return await call_next(request)

    app = build(one_slot(), probe, OpensAScope)
    holder = [app]
    busy = Harness(app, "GET", "/p/stream").start()
    await until(probe.started)
    assert await status(app) == 503
    probe.release.set()
    await finish(busy)
    assert await status(app) == 200


@pytest.mark.parametrize(
    ("error_format", "content_type"),
    [("default", "application/json"), ("rfc9457", "application/problem+json")],
)
async def test_the_refusal_follows_error_format(error_format: str, content_type: str) -> None:
    probe = Probe()
    app = build(one_slot(retry_after=3), probe, cors(), error_format=error_format)
    busy = Harness(app, "GET", "/p/slow").start()
    await until(probe.started)
    refused = await Harness(app, "GET", "/p/quick", headers=[(b"origin", b"https://a.example")]).run()

    headers = dict(refused.sent[0]["headers"])
    assert refused.status == 503
    assert headers[b"retry-after"] == b"3"
    assert headers[b"content-type"].decode().startswith(content_type)
    assert headers[b"access-control-allow-origin"] == b"*"
    assert b'"overloaded"' in refused.body and b'"queue_full"' in refused.body
    probe.release.set()
    await finish(busy)
