"""``ctx.stopping`` and ``ctx.wait_stopping()``: work that winds down by itself when the app stops."""

from __future__ import annotations

import asyncio
import threading
from collections.abc import AsyncIterator
from typing import Any

import pytest

from lauren import (
    BackgroundTasks,
    EventStream,
    LaurenFactory,
    RequestContext,
    WebSocket,
    controller,
    current_context,
    get,
    module,
    on_message,
    ws_controller,
)
from lauren.testing import AsyncTestClient, TestClient

log: list[Any] = []
#: Set by work that has begun, so that a test stops the app only then.
running = threading.Event()


@pytest.fixture(autouse=True)
def _reset() -> None:
    log.clear()
    running.clear()


@ws_controller("/room")
class Room:
    @on_message("work")
    async def work(self, ws: WebSocket, ctx: RequestContext) -> None:
        running.set()
        await ctx.wait_stopping()
        await ws.send_json({"stopping": ctx.stopping})


async def follow_up() -> None:
    ctx = current_context()
    assert ctx is not None
    running.set()
    await ctx.wait_stopping()
    log.append((ctx.kind, ctx.stopping))


@controller("/")
class Work:
    @get("/answer")
    async def answer(self, ctx: RequestContext) -> EventStream:
        async def words() -> AsyncIterator[str]:
            yield f"stopping={ctx.stopping}"
            await ctx.wait_stopping()
            yield f"stopping={ctx.stopping}"
            yield "done"

        return EventStream(words())

    @get("/thread")
    def thread(self, ctx: RequestContext) -> dict[str, bool]:
        running.set()
        pause = threading.Event()
        while not ctx.stopping:
            pause.wait(0.01)
        return {"stopping": True}

    @get("/tasks")
    async def tasks(self, tasks: BackgroundTasks) -> str:
        tasks.add_task(follow_up)
        return "queued"

    @get("/now")
    async def now(self, ctx: RequestContext) -> dict[str, bool]:
        return {"stopping": ctx.stopping}


@module(controllers=[Room, Work])
class AppModule: ...


async def until_running() -> None:
    while not running.is_set():
        await asyncio.sleep(0.01)


def test_a_stream_writes_its_own_end() -> None:
    with TestClient(LaurenFactory.create(AppModule)) as client:
        with client.stream("GET", "/answer") as response:
            events = response.iter_sse()
            assert next(events).data == "stopping=False"
            client.shutdown(drain_timeout=30)
            assert [event.data for event in events] == ["stopping=True", "done"]
            assert response.aborted is False


def test_a_websocket_handler_answers_before_the_connection_closes() -> None:
    with TestClient(LaurenFactory.create(AppModule)) as client:
        with client.websocket_connect("/room") as ws:
            ws.send_json({"event": "work", "data": None})
            assert running.wait(30)
            client.shutdown(drain_timeout=30)
            assert ws.receive_json() == {"stopping": True}
            assert ws.wait_closed() == 1001


@pytest.mark.asyncio
async def test_a_sync_handler_reads_the_flag_in_its_thread() -> None:
    async with AsyncTestClient(LaurenFactory.create(AppModule)) as client:
        response = asyncio.create_task(client.get("/thread"))
        await until_running()
        await client.shutdown(drain_timeout=30)
        assert (await response).json() == {"stopping": True}


@pytest.mark.asyncio
async def test_a_background_task_is_told() -> None:
    async with AsyncTestClient(LaurenFactory.create(AppModule)) as client:
        response = asyncio.create_task(client.get("/tasks"))
        await until_running()
        await client.shutdown(drain_timeout=30)
        assert (await response).status_code == 200
        assert log == [("background", True)]


def test_draining_is_enough_and_requests_are_still_served() -> None:
    app = LaurenFactory.create(AppModule)
    with TestClient(app) as client:
        assert client.get("/now").json() == {"stopping": False}
        app.begin_draining()  # from another thread than the app's
        assert client.get("/now").json() == {"stopping": True}


def test_draining_from_another_thread_wakes_a_waiting_stream() -> None:
    app = LaurenFactory.create(AppModule)
    with TestClient(app) as client, client.stream("GET", "/answer") as response:
        events = response.iter_sse()
        next(events)
        app.begin_draining()
        assert [event.data for event in events] == ["stopping=True", "done"]


def test_uvicorn_tells_the_app_too_late() -> None:
    with TestClient(LaurenFactory.create(AppModule)) as client:
        with client.stream("GET", "/answer") as response:
            events = response.iter_sse()
            next(events)
            client.shutdown(server="uvicorn", drain_timeout=0.05)
            assert list(events) == []
            assert response.aborted is True


@pytest.mark.parametrize("stop", ["begin_draining", "shutdown"])
def test_a_mounted_app_stops_with_its_parent(stop: str) -> None:
    inner = LaurenFactory.create(AppModule)

    @module()
    class Outer: ...

    outer = LaurenFactory.create(Outer)
    outer.mount("/inner", inner)
    with TestClient(outer) as client, client.stream("GET", "/inner/answer") as response:
        events = response.iter_sse()
        assert next(events).data == "stopping=False"
        if stop == "shutdown":
            client.shutdown(drain_timeout=30)
        else:
            outer.begin_draining()
        assert [event.data for event in events] == ["stopping=True", "done"]


@pytest.mark.asyncio
async def test_jobs_are_told_also_by_an_app_that_never_started() -> None:
    app = LaurenFactory.create(AppModule)
    async with app.context_scope("job") as ctx:
        waiting = asyncio.create_task(ctx.wait_stopping())
        await asyncio.sleep(0)
        assert not waiting.done()
        await app.shutdown()
        await asyncio.wait_for(waiting, 30)
        assert ctx.stopping
        await ctx.wait_stopping()  # returns at once from now on


@pytest.mark.asyncio
async def test_a_cancelled_wait_leaves_nothing_behind() -> None:
    app = LaurenFactory.create(AppModule)
    ctx = app.context_scope("job").context
    waiting = asyncio.create_task(ctx.wait_stopping())
    await asyncio.sleep(0)
    assert len(app._observability.stop.waiting) == 1
    waiting.cancel()
    await asyncio.gather(waiting, return_exceptions=True)
    assert not app._observability.stop.waiting


def test_a_waiter_whose_loop_is_gone_does_not_break_the_shutdown() -> None:
    app = LaurenFactory.create(AppModule)
    ctx = app.context_scope("job").context
    loop = asyncio.new_event_loop()
    task = loop.create_task(ctx.wait_stopping())
    loop.run_until_complete(asyncio.sleep(0))
    loop.close()
    asyncio.run(app.shutdown())
    assert ctx.stopping
    task._log_destroy_pending = False  # type: ignore[attr-defined]


def test_a_context_without_an_app_is_never_stopping() -> None:
    assert RequestContext("job").stopping is False
