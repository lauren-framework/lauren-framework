"""How connections with several Socket.IO namespaces end when the app shuts down or is cancelled."""

from __future__ import annotations

import asyncio
from collections.abc import AsyncIterator, Callable
from contextlib import asynccontextmanager
from typing import Any

import pytest

from lauren import LaurenFactory, Scope, WsConcurrency, WsShutdown, injectable, module, on_disconnect
from lauren import on_message, pre_destruct, use_guards, ws_controller
from lauren.metrics import MetricsModule, MetricsRegistry
from lauren.signals import WebSocketClosed, WebSocketConnected
from lauren.socketio import SocketIOConnection, SocketIOProtocol, on_socketio_event, socketio_controller
from lauren.websockets import WebSocket

from .test_ws_closed_event import Connection, settle

DEPLOY = WsShutdown(code=1012, reason="deploy")


@injectable(scope=Scope.REQUEST)
class Resource:
    closed: Callable[[], None]

    @pre_destruct
    async def close(self) -> None:
        self.closed()


class Harness:
    """One client of an app whose controllers report to ``log``."""

    def __init__(self) -> None:
        self.log: list[Any] = []
        self.release = asyncio.Event()
        self.app: Any = None

    def gateway(self, namespace: str, *guards: type) -> type:
        log, harness = self.log, self

        class Gateway:
            def __init__(self, resource: Resource) -> None:
                resource.closed = lambda: log.append((namespace, "teardown"))

            @on_socketio_event("connect")
            async def hello(self, conn: SocketIOConnection) -> None:
                log.append((namespace, "connect"))
                if conn.auth.get("slow"):
                    await harness.release.wait()
                    log.append((namespace, "connected"))

            @on_socketio_event("work")
            async def work(self, conn: SocketIOConnection, n: int) -> int:
                await harness.release.wait()
                return n

            @on_socketio_event("leave")
            async def leave(self, conn: SocketIOConnection) -> None:
                await harness.release.wait()
                await conn.disconnect()

            @on_socketio_event("stop")
            async def stop(self, conn: SocketIOConnection, trigger: str) -> None:
                await getattr(harness.app, trigger)()
                log.append((namespace, "stopped the others"))

            @on_socketio_event("disconnect")
            async def bye(self, conn: SocketIOConnection) -> None:
                log.append((namespace, "disconnect", conn.websocket.close_code, conn.websocket.close_reason))

        if guards:
            use_guards(*guards)(Gateway)
        return socketio_controller("/sio/", namespace=namespace)(Gateway)

    def create(self, *gateways: type, imports: list[Any] | None = None, **kwargs: Any) -> Any:
        @module(controllers=list(gateways), providers=[Resource], imports=imports or [])
        class AppModule: ...

        kwargs.setdefault("ws_shutdown", DEPLOY)
        self.app = LaurenFactory.create(AppModule, **kwargs)
        return self.app

    @asynccontextmanager
    async def connected(self, *packets: str) -> AsyncIterator[Connection]:
        """Started app and a client that sent ``packets``; the server task has ended on exit."""
        if self.app.lifecycle_state.name != "READY":
            await self.app.startup()
        connection = Connection(self.app, "/sio/")
        self.task = asyncio.create_task(connection.run())
        for packet in packets:
            send(connection, packet)
            if packet.startswith("40"):
                await settle()  # a client waits for the answer
        await settle()
        yield connection
        await asyncio.wait({self.task}, timeout=5)
        assert self.task.done()

    def of(self, *kinds: str) -> list[Any]:
        return sorted(entry for entry in self.log if entry[1] in kinds)


def send(connection: Connection, packet: str) -> None:
    connection.inbox.put_nowait({"type": "websocket.receive", "text": packet})


def texts(connection: Connection) -> list[str]:
    """What the client got after the Engine.IO handshake and the CONNECT answers."""
    sent = [message["text"] for message in connection.sent if message["type"] == "websocket.send"]
    return [text for text in sent if not text.startswith(("0", "40"))]


def closes(connection: Connection) -> list[tuple[int, str]]:
    return [(m["code"], m["reason"]) for m in connection.sent if m["type"] == "websocket.close"]


async def test_the_transport_closes_with_the_policy_and_without_disconnect_packets() -> None:
    h = Harness()
    h.create(h.gateway("/"), h.gateway("/admin"))
    async with h.connected("40", "40/admin,") as connection:
        assert len(h.app._ws_open) == 1
        await asyncio.wait_for(h.app.shutdown(), 3)

    assert texts(connection) == []  # a 41 packet would keep official clients from reconnecting
    assert closes(connection) == [(1012, "deploy")]
    assert h.of("disconnect") == [
        ("/", "disconnect", 1012, "deploy"),
        ("/admin", "disconnect", 1012, "deploy"),
    ]
    assert h.of("teardown") == [("/", "teardown"), ("/admin", "teardown")]


async def test_running_handlers_and_events_already_read_finish_first() -> None:
    h = Harness()
    h.create(h.gateway("/"), h.gateway("/admin"))
    async with h.connected("40", "40/admin,", '42/admin,1["work",1]', '42/admin,2["work",2]') as connection:
        stopping = asyncio.create_task(h.app.shutdown())
        await settle()
        send(connection, '42/admin,3["work",3]')  # not read any more
        await settle()
        assert closes(connection) == []
        h.release.set()
        await asyncio.wait_for(stopping, 3)

    assert texts(connection) == ["43/admin,1[1]", "43/admin,2[2]"]
    assert closes(connection) == [(1012, "deploy")]
    assert connection.sent[-1]["type"] == "websocket.close"
    assert len(h.of("disconnect")) == 2


async def test_frames_a_concurrent_namespace_has_read_finish_first() -> None:
    release = asyncio.Event()
    log: list[Any] = []

    @ws_controller(
        "/sio/", protocol=SocketIOProtocol(namespace="/raw"), concurrency=WsConcurrency(max_in_flight=2)
    )
    class Raw:
        @on_message("*")
        async def any(self, ws: WebSocket) -> None:
            await release.wait()
            await ws.emit("done")

        @on_disconnect
        async def bye(self, ws: WebSocket) -> None:
            log.append((ws.close_code, ws.close_reason))

    h = Harness()
    h.create(h.gateway("/"), Raw)
    async with h.connected("40/raw,", *['42/raw,["x"]'] * 3) as connection:
        stopping = asyncio.create_task(h.app.shutdown())
        await settle()
        release.set()
        await asyncio.wait_for(stopping, 3)

    assert texts(connection) == ['42/raw,["done"]'] * 3
    assert closes(connection) == [(1012, "deploy")]
    assert log == [(1012, "deploy")]


async def test_a_full_namespace_is_read_to_the_end() -> None:
    """The reader waits for room when the shutdown starts; the event it holds was read, so it runs."""
    h = Harness()
    h.create(h.gateway("/"), h.gateway("/admin"))
    async with h.connected("40/admin,", *[f'42/admin,{n}["work",{n}]' for n in range(30)]) as connection:
        for _ in range(10):  # Python 3.11 has no eager tasks: every frame takes a few turns to read
            await settle()
        stopping = asyncio.create_task(h.app.shutdown())
        await settle()
        h.release.set()
        await asyncio.wait_for(stopping, 3)

    assert texts(connection) == [f"43/admin,{n}[{n}]" for n in range(18)]  # one runs, 16 wait, one is held
    assert closes(connection) == [(1012, "deploy")]


async def test_a_client_whose_connect_handler_still_runs() -> None:
    h = Harness()
    h.create(h.gateway("/"), h.gateway("/admin"))
    async with h.connected("40", '40/admin,{"slow":true}') as connection:
        stopping = asyncio.create_task(h.app.shutdown())
        await settle()
        assert closes(connection) == []
        h.release.set()
        await asyncio.wait_for(stopping, 3)

    assert texts(connection) == []
    assert closes(connection) == [(1012, "deploy")]
    assert [entry[1] for entry in h.log if entry[0] == "/admin"] == [
        "connect",
        "connected",
        "disconnect",
        "teardown",
    ]


async def test_a_client_a_guard_still_decides_on_is_not_let_in() -> None:
    h = Harness()

    class Slow:
        async def can_activate(self, ctx: Any) -> bool:
            await h.release.wait()
            return True

    h.create(h.gateway("/"), h.gateway("/admin", Slow))
    async with h.connected("40", "40/admin,") as connection:
        stopping = asyncio.create_task(h.app.shutdown())
        await settle()
        assert closes(connection) == [(1012, "deploy")]  # nothing it could still be answered
        h.release.set()
        await asyncio.wait_for(stopping, 3)

    assert texts(connection) == []  # no CONNECT_ERROR either: the client tries again
    assert [entry[:2] for entry in h.log if entry[0] == "/admin"] == [("/admin", "teardown")]


async def test_a_connect_during_the_shutdown_joins_nothing() -> None:
    h = Harness()
    h.create(h.gateway("/"), h.gateway("/admin"))
    # The CONNECT after 41 waits for the first stay to end, which is during the shutdown.
    packets = ("40/admin,", '42/admin,1["work",1]', "41/admin,", "40/admin,")
    async with h.connected(*packets) as connection:
        stopping = asyncio.create_task(h.app.shutdown())
        await settle()
        send(connection, "40")
        h.release.set()
        await asyncio.wait_for(stopping, 3)

    assert closes(connection) == [(1012, "deploy")]
    assert [entry[1] for entry in h.log] == ["connect", "disconnect", "teardown"]


async def test_a_handler_that_disconnects_its_client_during_the_shutdown_says_so() -> None:
    h = Harness()
    h.create(h.gateway("/"), h.gateway("/admin"))
    async with h.connected("40", "40/admin,", '42/admin,["leave"]') as connection:
        stopping = asyncio.create_task(h.app.shutdown())
        await settle()
        h.release.set()
        await asyncio.wait_for(stopping, 3)

    assert texts(connection) == ["41/admin,"]
    assert closes(connection) == [(1012, "deploy")]
    assert len(h.of("disconnect")) == 2


async def test_a_handler_that_outlives_the_grace_is_cancelled() -> None:
    h = Harness()
    h.create(
        h.gateway("/"), h.gateway("/admin"), ws_shutdown=WsShutdown(code=1012, reason="deploy", grace=0.05)
    )
    async with h.connected("40", "40/admin,", '42/admin,1["work",1]') as connection:
        await asyncio.wait_for(h.app.shutdown(), 3)

    assert texts(connection) == []
    assert closes(connection) == [(1012, "deploy")]
    assert [entry[0] for entry in h.of("disconnect")] == ["/", "/admin"]
    assert h.of("teardown") == [("/", "teardown"), ("/admin", "teardown")]


@pytest.mark.parametrize("trigger", ["close_websockets", "close_connections"])
async def test_a_handler_may_close_the_other_connections(trigger: str) -> None:
    """As for any gateway, the connection whose handler asks is not waited for."""
    h = Harness()
    h.create(h.gateway("/"), h.gateway("/admin"))
    async with h.connected("40") as other:
        other_task = h.task
        async with h.connected("40/admin,", f'42/admin,["stop","{trigger}"]') as own:
            async with asyncio.timeout(3):  # the default grace is longer
                while ("/admin", "stopped the others") not in h.log:
                    await asyncio.sleep(0)
            assert (closes(other), closes(own)) == ([(1012, "deploy")], [])
            await asyncio.wait_for(h.app.shutdown(), 3)
        h.task = other_task
    assert closes(own) == [(1012, "deploy")]


@pytest.mark.parametrize("trigger", ["shutdown", "client", "cancel"])
async def test_signals_and_metrics_count_every_namespace(trigger: str) -> None:
    h = Harness()
    h.create(h.gateway("/"), h.gateway("/admin"), imports=[MetricsModule.for_root()])
    seen: list[Any] = []
    h.app.signals.on(WebSocketConnected)(lambda event: seen.append(("open", event.context.controller)))
    h.app.signals.on(WebSocketClosed)(lambda event: seen.append(("closed", event.close_code)))

    async def series(name: str) -> list[int]:
        registry = await h.app.container.resolve(MetricsRegistry)
        return [
            int(float(line.split()[-1]))
            for line in registry.render().splitlines()
            if line.startswith(name + "{")
        ]

    async with h.connected() as connection:
        assert await series("websocket_connections_open") == []  # in no namespace yet
        for packet in ("40", "40/admin,"):
            send(connection, packet)
        await settle()
        assert await series("websocket_connections_open") == [2]
        assert await series("websocket_connections_total") == [2]
        send(connection, "41/admin,")
        await settle()
        assert await series("websocket_connections_open") == [1]
        if trigger == "shutdown":
            await asyncio.wait_for(h.app.shutdown(), 3)
        elif trigger == "client":
            connection.disconnect(1001)
        else:
            h.task.cancel()

    code = 1012 if trigger == "shutdown" else 1001
    assert [entry[0] for entry in seen] == ["open", "open", "closed", "closed"]
    assert seen[2:] == [("closed", 1000), ("closed", code)]
    assert await series("websocket_connections_open") in ([], [0])


async def test_cancelled_while_a_connect_handler_runs() -> None:
    """``disconnect`` follows a completed ``connect``, and only that one."""
    h = Harness()
    h.create(h.gateway("/"), h.gateway("/admin"))
    async with h.connected("40", '40/admin,{"slow":true}') as connection:
        h.task.cancel()

    assert h.task.cancelled()
    assert closes(connection) == [(1001, "")]
    assert [entry[0] for entry in h.of("disconnect")] == ["/"]
    assert h.of("teardown") == [("/", "teardown"), ("/admin", "teardown")]
