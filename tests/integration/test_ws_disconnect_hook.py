"""``@on_disconnect`` runs exactly once for every connection whose ``@on_connect`` completed.

Then the connection's scope is torn down, and ``WebSocketClosed`` follows when
``WebSocketConnected`` was emitted.
"""

from __future__ import annotations

import asyncio
from typing import Any

import pytest

from lauren import (
    LaurenFactory,
    Scope,
    WebSocketClosed,
    WebSocketConnected,
    WebSocketDisconnect,
    injectable,
    interceptor,
    module,
    on_connect,
    on_disconnect,
    use_interceptors,
    ws_controller,
)

COMPLETE = ["on_connect", "connected", "on_disconnect", "teardown", "closed"]


@injectable(scope=Scope.SINGLETON)
class Log(list): ...


@injectable(scope=Scope.REQUEST)
class PerConnection:
    def __init__(self, log: Log) -> None:
        self._log = log

    async def aclose(self) -> None:
        self._log.append("teardown")


class Base:
    def __init__(self, log: Log, per_connection: PerConnection) -> None:
        self._log = log


@ws_controller("/plain")
class Plain(Base):
    @on_connect
    async def hello(self) -> None:
        self._log.append("on_connect")

    @on_disconnect
    async def goodbye(self) -> None:
        self._log.append("on_disconnect")


@ws_controller("/slow-hello")
class SlowHello(Base):
    @on_connect
    async def hello(self) -> None:
        await asyncio.sleep(60)

    @on_disconnect
    async def goodbye(self) -> None:
        self._log.append("on_disconnect")


@ws_controller("/refuses")
class Refuses(Base):
    @on_connect
    async def hello(self) -> None:
        raise WebSocketDisconnect("no", close_code=4003)

    @on_disconnect
    async def goodbye(self) -> None:
        self._log.append("on_disconnect")


@interceptor()
class FailsAfterwards:
    async def intercept(self, ctx: Any, call_handler: Any) -> Any:
        await call_handler.handle()
        raise RuntimeError("interceptor")


@use_interceptors(FailsAfterwards)
@ws_controller("/intercepted")
class Intercepted(Base):
    @on_connect
    async def hello(self) -> None:
        self._log.append("on_connect")

    @on_disconnect
    async def goodbye(self) -> None:
        self._log.append("on_disconnect")


@module(controllers=[Plain, SlowHello, Refuses, Intercepted], providers=[Log, PerConnection])
class AppModule: ...


async def settle() -> None:
    for _ in range(50):
        await asyncio.sleep(0)


class Driver:
    def __init__(self) -> None:
        self.app = LaurenFactory.create(AppModule)
        self.sent: list[dict[str, Any]] = []
        self.inbox: asyncio.Queue[dict[str, Any]] = asyncio.Queue()
        self.inbox.put_nowait({"type": "websocket.connect"})
        self.block_accept = False

    async def start(self, path: str) -> list[str]:
        log = await self.app.container.resolve(Log)
        self.app.signals.on(WebSocketConnected)(lambda _: log.append("connected"))
        self.app.signals.on(WebSocketClosed)(lambda _: log.append("closed"))
        self.task = asyncio.create_task(self._run(path))
        return log

    async def _run(self, path: str) -> None:
        async def send(message: dict[str, Any]) -> None:
            self.sent.append(message)
            if self.block_accept and message["type"] == "websocket.accept":
                await asyncio.sleep(60)

        scope = {
            "type": "websocket",
            "asgi": {"version": "3.0"},
            "http_version": "1.1",
            "scheme": "ws",
            "path": path,
            "raw_path": path.encode(),
            "query_string": b"",
            "root_path": "",
            "headers": [],
            "client": ("127.0.0.1", 1),
            "server": ("127.0.0.1", 80),
            "subprotocols": [],
        }
        await self.app(scope, self.inbox.get, send)

    async def ended(self) -> bool:
        done, _ = await asyncio.wait([self.task], timeout=5)
        assert done, "the connection's task did not end"
        return self.task.cancelled()


async def test_a_connection_that_ends_normally() -> None:
    driver = Driver()
    log = await driver.start("/plain")
    driver.inbox.put_nowait({"type": "websocket.disconnect", "code": 1000})

    assert not await driver.ended()
    assert log == COMPLETE


async def test_cancelled_while_a_listener_handles_the_connected_event() -> None:
    driver = Driver()

    @driver.app.signals.on(WebSocketConnected)
    async def slow(event: WebSocketConnected) -> None:
        await asyncio.sleep(60)

    log = await driver.start("/plain")
    await settle()
    driver.task.cancel()

    assert await driver.ended()
    # The later listener learns of the connection when the slow one is interrupted.
    assert log == COMPLETE
    assert [m["code"] for m in driver.sent if m["type"] == "websocket.close"] == [1001]


async def test_cancelled_while_the_connection_is_being_accepted() -> None:
    driver = Driver()
    driver.block_accept = True
    log = await driver.start("/plain")
    await settle()
    driver.task.cancel()

    assert await driver.ended()
    assert log == ["on_connect", "on_disconnect", "teardown"]


async def test_an_interceptor_that_fails_after_on_connect() -> None:
    driver = Driver()
    log = await driver.start("/intercepted")

    assert not await driver.ended()
    assert log == ["on_connect", "on_disconnect", "teardown"]


@pytest.mark.parametrize("path", ["/slow-hello", "/refuses"])
async def test_no_disconnect_hook_when_on_connect_did_not_complete(path: str) -> None:
    driver = Driver()
    log = await driver.start(path)
    await settle()
    driver.task.cancel()

    await driver.ended()
    assert log == ["teardown"]
