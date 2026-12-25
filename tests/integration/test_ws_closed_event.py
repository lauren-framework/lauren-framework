"""Exactly one ``WebSocketClosed`` per ``WebSocketConnected``, however the connection ends."""

from __future__ import annotations

import asyncio
import contextlib
from typing import Any

import anyio
import pytest

from lauren import (
    LaurenFactory,
    WebSocket,
    WebSocketClosed,
    WebSocketConnected,
    module,
    on_connect,
    on_disconnect,
    on_message,
    ws_controller,
)

from .observability_helpers import names, of


@ws_controller("/room")
class Room:
    @on_message("leave")
    async def leave(self, ws: WebSocket) -> None:
        await ws.close(4001)

    @on_message("fail")
    async def fail(self) -> None:
        raise RuntimeError("boom")

    @on_message("work")
    async def work(self) -> None:
        await asyncio.sleep(60)


@ws_controller("/slow-goodbye")
class SlowGoodbye:
    @on_disconnect
    async def goodbye(self) -> None:
        await asyncio.sleep(60)


@ws_controller("/slow-hello")
class SlowHello:
    @on_connect
    async def hello(self, ws: WebSocket) -> None:
        await ws.accept()
        await asyncio.sleep(60)


@ws_controller("/refused")
class Refused:
    @on_connect
    async def hello(self, ws: WebSocket) -> None:
        await ws.accept()
        await ws.close(4000)


@module(controllers=[Room, SlowGoodbye, SlowHello, Refused])
class AppModule: ...


class Connection:
    """One connection driven at the ASGI level, so that its task can be cancelled."""

    def __init__(self, app: Any, path: str) -> None:
        self.inbox: asyncio.Queue[dict[str, Any]] = asyncio.Queue()
        self.sent: list[dict[str, Any]] = []
        self.inbox.put_nowait({"type": "websocket.connect"})
        self._app = app
        self._scope = {
            "type": "websocket",
            "asgi": {"version": "3.0", "spec_version": "2.3"},
            "http_version": "1.1",
            "scheme": "ws",
            "path": path,
            "raw_path": path.encode(),
            "query_string": b"",
            "root_path": "",
            "headers": [(b"host", b"test")],
            "client": ("127.0.0.1", 1),
            "server": ("127.0.0.1", 80),
            "subprotocols": [],
        }

    async def run(self) -> None:
        async def send(message: dict[str, Any]) -> None:
            self.sent.append(message)

        await self._app(self._scope, self.inbox.get, send)

    def event(self, name: str) -> None:
        self.inbox.put_nowait({"type": "websocket.receive", "text": f'{{"event": "{name}"}}'})

    def disconnect(self, code: int = 1000) -> None:
        self.inbox.put_nowait({"type": "websocket.disconnect", "code": code})

    @property
    def close_frames(self) -> list[int]:
        return [message["code"] for message in self.sent if message["type"] == "websocket.close"]


async def settle() -> None:
    """Let every task run until it waits for something that does not come by itself."""
    for _ in range(50):
        await asyncio.sleep(0)


def build() -> tuple[Any, list[Any]]:
    """An app and the connection events it emitted."""
    app = LaurenFactory.create(AppModule)
    events: list[Any] = []
    app.signals.on(WebSocketConnected)(events.append)
    app.signals.on(WebSocketClosed)(events.append)
    return app, events


async def finish(task: asyncio.Task[None]) -> bool:
    """Wait for ``task``; whether it ended cancelled. A hanging one fails the test."""
    done, _ = await asyncio.wait([task], timeout=5)
    assert done, "the connection's task did not end"
    return task.cancelled()


def assert_pair(events: list[Any], close_code: int) -> None:
    assert names(events) == ["WebSocketConnected", "WebSocketClosed"]
    assert events[1].context is events[0].context
    assert events[1].close_code == close_code


@pytest.mark.parametrize(
    ("messages", "code"),
    [([], 1000), (["fail"], 1000), (["leave"], 4001)],
    ids=["client-closes", "handler-error", "server-closes"],
)
async def test_a_connection_that_ends_by_itself(messages: list[str], code: int) -> None:
    app, events = build()
    connection = Connection(app, "/room")
    for message in messages:
        connection.event(message)
    connection.disconnect()

    await asyncio.wait_for(connection.run(), 5)

    assert_pair(events, code)


@pytest.mark.parametrize("message", [None, "work"], ids=["waiting-for-a-frame", "in-a-handler"])
async def test_a_cancelled_connection(message: str | None) -> None:
    app, events = build()
    connection = Connection(app, "/room")
    if message:
        connection.event(message)
    task = asyncio.create_task(connection.run())
    await settle()

    task.cancel()

    assert await finish(task)
    assert_pair(events, 1001)
    assert connection.close_frames == [1001]


async def test_a_connection_cancelled_after_it_was_closed_keeps_its_code() -> None:
    app, events = build()
    connection = Connection(app, "/slow-goodbye")
    connection.disconnect(4005)
    task = asyncio.create_task(connection.run())
    await settle()

    task.cancel()

    assert await finish(task)
    assert_pair(events, 4005)
    assert connection.close_frames == []


async def test_a_connection_cancelled_again_during_its_cleanup() -> None:
    app, events = build()
    task = asyncio.create_task(Connection(app, "/slow-goodbye").run())
    await settle()
    task.cancel()
    await settle()

    task.cancel()

    assert await finish(task)
    assert_pair(events, 1001)


async def test_a_connection_in_a_cancelled_task_group() -> None:
    """An anyio scope cancels every ``await`` of the cleanup, not just the first."""
    app, events = build()

    with anyio.fail_after(5):
        async with anyio.create_task_group() as group:
            group.start_soon(Connection(app, "/slow-goodbye").run)
            await settle()
            group.cancel_scope.cancel()

    assert_pair(events, 1001)


async def test_server_shutdown_cancels_what_does_not_drain() -> None:
    app, events = build()
    await app.startup()
    connection = Connection(app, "/room")
    task = asyncio.create_task(connection.run())
    connection.event("work")
    await settle()

    await app.shutdown(drain_timeout=0.05)
    task.cancel()  # what a server does with connections that outlive the drain

    assert await finish(task)
    assert_pair(events, 1001)


async def test_cancelled_while_a_listener_handles_the_connected_event() -> None:
    app, events = build()
    late: list[Any] = []

    @app.signals.on(WebSocketConnected)
    async def slow(event: WebSocketConnected) -> None:
        await asyncio.sleep(60)

    app.signals.on(WebSocketConnected)(late.append)
    app.signals.on(WebSocketClosed)(late.append)
    task = asyncio.create_task(Connection(app, "/room").run())
    await settle()

    task.cancel()

    assert await finish(task)
    assert_pair(events, 1001)
    assert_pair(late, 1001)  # also registered after the listener that was interrupted


async def test_cancelled_while_a_listener_handles_the_closed_event() -> None:
    app, events = build()
    late: list[Any] = []

    @app.signals.on(WebSocketClosed)
    async def slow(event: WebSocketClosed) -> None:
        await asyncio.sleep(60)

    app.signals.on(WebSocketClosed)(late.append)
    connection = Connection(app, "/room")
    connection.disconnect()
    task = asyncio.create_task(connection.run())
    await settle()
    assert late == []

    task.cancel()

    assert await finish(task)
    assert_pair(events, 1000)
    assert names(late) == ["WebSocketClosed"]


async def test_listeners_neither_delay_nor_swallow_the_cancellation() -> None:
    app, events = build()
    release = asyncio.Event()
    finished: list[Any] = []

    @app.signals.on(WebSocketClosed)
    async def slow(event: WebSocketClosed) -> None:
        with contextlib.suppress(asyncio.CancelledError):
            await release.wait()
        finished.append(event)

    @app.signals.on(WebSocketClosed)
    def failing(event: WebSocketClosed) -> None:
        raise RuntimeError("listener")

    task = asyncio.create_task(Connection(app, "/room").run())
    await settle()

    task.cancel()

    assert await finish(task)
    assert_pair(events, 1001)
    assert finished == []  # still running, on its own
    release.set()
    await settle()
    assert names(finished) == ["WebSocketClosed"]


@pytest.mark.parametrize("cancel", [True, False], ids=["cancelled", "closed"])
async def test_a_connection_that_ends_during_on_connect_emits_neither_event(cancel: bool) -> None:
    app, events = build()
    task = asyncio.create_task(Connection(app, "/slow-hello" if cancel else "/refused").run())
    await settle()

    if cancel:
        task.cancel()

    assert await finish(task) is cancel
    assert of(events, WebSocketConnected, WebSocketClosed) == []
