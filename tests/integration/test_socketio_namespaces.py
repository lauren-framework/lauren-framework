"""Several Socket.IO namespaces over one connection, checked with raw packets."""

from __future__ import annotations

import asyncio
import json
from typing import Any

import pytest

from lauren import (
    BroadcastGroup,
    LaurenFactory,
    current_context,
    Scope,
    WsLimits,
    injectable,
    module,
    pre_destruct,
    use_guards,
)
from lauren import socketio as adapter
from lauren import use_interceptors, ws_controller
from lauren.exceptions import DecoratorUsageError, RouterConflictError, StartupError
from lauren.reflect import get_all_ws_gateways
from lauren.signals import WebSocketClosed, WebSocketConnected
from lauren.socketio import (
    SocketIOAuth,
    SocketIOConnection,
    SocketIOProtocol,
    on_socketio_event,
    socketio_controller,
)
from lauren.testing import WsTestClient


def _app(*gateways: type, providers: list[Any] | None = None, **kwargs: Any) -> Any:
    @module(controllers=list(gateways), providers=providers or [])
    class AppModule: ...

    return LaurenFactory.create(AppModule, **kwargs)


def _client(*gateways: type, **kwargs: Any) -> WsTestClient:
    return WsTestClient(_app(*gateways, **kwargs))


async def _text(ws: Any) -> str:
    return await asyncio.wait_for(ws.receive_text(), timeout=5)


async def _closed(ws: Any) -> int:
    message = await asyncio.wait_for(ws.receive(), timeout=5)
    assert message["type"] == "websocket.close", message
    return message["code"]


async def _join(ws: Any, namespace: str = "/", auth: str = "") -> str:
    """Send CONNECT and return the sid of the answer."""
    prefix = "" if namespace == "/" else namespace + ","
    await ws.send_text(f"40{prefix}{auth}")
    answer = await _text(ws)
    assert answer.startswith(f"40{prefix}{{"), answer
    return json.loads(answer[len(prefix) + 2 :])["sid"]


async def _pong(ws: Any) -> None:
    """Everything the transport sent before this answer has been received."""
    await ws.send_text("2")
    assert await _text(ws) == "3"


def _gateway(namespace: str, log: list[Any], *guards: type, **options: Any) -> type:
    """A controller that logs its lifecycle and answers a few events."""

    class Gateway:
        @on_socketio_event("connect")
        async def hello(self, conn: SocketIOConnection) -> None:
            log.append((namespace, "connect", conn.sid, conn.auth))

        @on_socketio_event("who")
        async def who(self, conn: SocketIOConnection) -> tuple:
            return conn.namespace, conn.sid

        @on_socketio_event("push")
        async def push(self, conn: SocketIOConnection, body: Any) -> None:
            await conn.emit("pushed", body)

        @on_socketio_event("boom")
        async def boom(self, conn: SocketIOConnection) -> None:
            raise ValueError("broken")

        @on_socketio_event("kick")
        async def kick(self, conn: SocketIOConnection) -> None:
            await conn.disconnect()
            log.append((namespace, "connected", conn.connected))

        @on_socketio_event("disconnect")
        async def bye(self, conn: SocketIOConnection) -> None:
            log.append((namespace, "disconnect", conn.sid))

    Gateway.__name__ = "Root" if namespace == "/" else namespace.strip("/").title()
    if guards:
        use_guards(*guards)(Gateway)
    return socketio_controller("/sio/", namespace=namespace, **options)(Gateway)


# ---------------------------------------------------------------------------
# CONNECT, events and acks
# ---------------------------------------------------------------------------


async def test_each_namespace_has_its_own_connect_sid_and_auth() -> None:
    log: list[Any] = []
    async with _client(_gateway("/", log), _gateway("/admin", log)).connect("/sio/") as ws:
        opened = json.loads((await _text(ws))[1:])
        await _pong(ws)  # the server waits for the client's CONNECT
        assert log == []

        admin = await _join(ws, "/admin", '{"token":"a"}')
        root = await _join(ws)
        assert len({opened["sid"], admin, root}) == 3

    assert log[:2] == [("/admin", "connect", admin, {"token": "a"}), ("/", "connect", root, {})]
    assert sorted(log[2:]) == [("/", "disconnect", root), ("/admin", "disconnect", admin)]


async def test_events_and_acks_stay_in_their_namespace() -> None:
    async with _client(_gateway("/", []), _gateway("/admin", [])).connect("/sio/") as ws:
        await _text(ws)
        admin, root = await _join(ws, "/admin"), await _join(ws)

        await ws.send_text('42/admin,7["who"]')
        assert await _text(ws) == f'43/admin,7["/admin","{admin}"]'
        await ws.send_text('427["who"]')  # the same ack id in another namespace
        assert await _text(ws) == f'437["/","{root}"]'
        await ws.send_text('42/admin,["push",{"n":1}]')
        assert await _text(ws) == '42/admin,["pushed",{"n":1}]'


async def test_binary_events_and_acks_in_a_namespace() -> None:
    @socketio_controller("/sio/", namespace="/files")
    class Files:
        @on_socketio_event("put")
        async def put(self, conn: SocketIOConnection, data: bytes) -> bytes:
            await conn.emit("seen", data)
            return data + b"!"

    async with _client(_gateway("/", []), Files).connect("/sio/") as ws:
        await _text(ws)
        await _join(ws, "/files")
        await ws.send_text('451-/files,3["put",{"_placeholder":true,"num":0}]')
        await ws.send_bytes(b"\x00\xff")

        assert await _text(ws) == '451-/files,["seen",{"_placeholder":true,"num":0}]'
        assert await ws.receive_bytes() == b"\x00\xff"
        assert await _text(ws) == '461-/files,3[{"_placeholder":true,"num":0}]'
        assert await ws.receive_bytes() == b"\x00\xff!"


async def test_events_before_the_connect_of_their_namespace_are_dropped() -> None:
    log: list[Any] = []
    release = asyncio.Event()

    class Slow:
        async def can_activate(self, ctx: Any) -> bool:
            await release.wait()
            return True

    async with _client(_gateway("/", log), _gateway("/admin", log, Slow)).connect("/sio/") as ws:
        await _text(ws)
        await _join(ws)
        await ws.send_text('42/admin,1["who"]')  # never joined
        await ws.send_text("40/admin,")
        await ws.send_text('42/admin,2["who"]')  # the guard has not answered yet
        await _pong(ws)
        release.set()
        assert (await _text(ws)).startswith("40/admin,")
        await ws.send_text('42/admin,3["who"]')
        assert (await _text(ws)).startswith("43/admin,3[")


async def test_joining_twice_keeps_the_first_connection() -> None:
    log: list[Any] = []
    async with _client(_gateway("/", log), _gateway("/admin", log)).connect("/sio/") as ws:
        await _text(ws)
        first = await _join(ws, "/admin", '{"n":1}')
        assert await _join(ws, "/admin", '{"n":2}') == first
    assert log == [("/admin", "connect", first, {"n": 1}), ("/admin", "disconnect", first)]


async def test_a_second_connect_while_the_first_is_pending_is_ignored() -> None:
    calls: list[int] = []
    release = asyncio.Event()

    class Slow:
        async def can_activate(self, ctx: Any) -> bool:
            calls.append(1)
            await release.wait()
            return True

    async with _client(_gateway("/", []), _gateway("/admin", [], Slow)).connect("/sio/") as ws:
        await _text(ws)
        await ws.send_text("40/admin,")
        await ws.send_text("40/admin,")
        await _pong(ws)
        release.set()
        assert (await _text(ws)).startswith("40/admin,")
        await _pong(ws)
    assert calls == [1]


async def test_a_namespace_can_be_the_only_one_of_its_path() -> None:
    log: list[Any] = []
    async with _client(_gateway("/admin", log)).connect("/sio/") as ws:
        await _text(ws)
        await ws.send_text("40")
        assert await _text(ws) == '44{"message":"Invalid namespace"}'
        await _join(ws, "/admin")
    assert [entry[1] for entry in log] == ["connect", "disconnect"]


# ---------------------------------------------------------------------------
# Refusals and errors
# ---------------------------------------------------------------------------


async def test_an_unknown_namespace_is_refused_and_the_others_stay_up() -> None:
    async with _client(_gateway("/", []), _gateway("/admin", [])).connect("/sio/") as ws:
        await _text(ws)
        await _join(ws)
        await ws.send_text('40/nope,{"token":"x"}')
        assert await _text(ws) == '44/nope,{"message":"Invalid namespace"}'
        await ws.send_text('421["who"]')
        assert (await _text(ws)).startswith('431["/"')


async def test_a_root_only_endpoint_refuses_other_namespaces() -> None:
    log: list[Any] = []
    async with _client(_gateway("/", log)).connect("/sio/") as ws:
        await _text(ws)
        await _text(ws)  # CONNECT, sent at once as before
        await ws.send_text("40/admin,")
        assert await _text(ws) == '44/admin,{"message":"Invalid namespace"}'
        await ws.send_text('42/admin,1["who"]')
        await ws.send_text("41/admin,")
        await ws.send_text('422["who"]')
        assert (await _text(ws)).startswith('432["/"')
        assert [entry[1] for entry in log] == ["connect"]


async def test_a_guard_refuses_only_its_own_namespace() -> None:
    log: list[Any] = []

    class HasToken:
        async def can_activate(self, ctx: Any) -> bool:
            log.append(ctx.handler_class.__name__)
            if ctx.request.state[SocketIOAuth].get("token") == "banned":
                await ctx.connection.close(4403, "banned")
                return False
            return ctx.request.state[SocketIOAuth].get("token") == "ok"

    async with _client(_gateway("/", log), _gateway("/admin", log, HasToken)).connect("/sio/") as ws:
        await _text(ws)
        await _join(ws)
        await ws.send_text("40/admin,")
        assert await _text(ws) == '44/admin,{"message":"forbidden","data":{"code":1008}}'
        await ws.send_text('40/admin,{"token":"banned"}')
        assert await _text(ws) == '44/admin,{"message":"banned","data":{"code":4403}}'
        await ws.send_text('421["who"]')
        assert (await _text(ws)).startswith("431")
        await _join(ws, "/admin", '{"token":"ok"}')
    assert [entry if isinstance(entry, str) else entry[:2] for entry in log[:5]] == [
        ("/", "connect"),
        "Admin",
        "Admin",
        "Admin",
        ("/admin", "connect"),
    ]


async def test_a_connect_handler_that_raises_refuses_only_its_namespace() -> None:
    log: list[Any] = []

    @socketio_controller("/sio/", namespace="/admin")
    class Admin:
        @on_socketio_event("connect")
        async def hello(self, conn: SocketIOConnection) -> None:
            raise PermissionError("not today")

        @on_socketio_event("disconnect")
        async def bye(self, conn: SocketIOConnection) -> None:
            log.append("admin disconnect")

    async with _client(_gateway("/", []), Admin).connect("/sio/") as ws:
        await _text(ws)
        await _join(ws)
        await _join(ws, "/admin")
        assert await _text(ws) == '44/admin,{"message":"not today"}'
        await ws.send_text('421["who"]')
        assert (await _text(ws)).startswith("431")
        await ws.send_text('42/admin,1["who"]')
        await _pong(ws)
    assert log == []


async def test_a_controller_that_cannot_be_built_refuses_its_namespace() -> None:
    @injectable(scope=Scope.REQUEST)
    class Broken:
        def __init__(self) -> None:
            raise RuntimeError("no database")

    @socketio_controller("/sio/", namespace="/admin")
    class Admin:
        def __init__(self, broken: Broken) -> None: ...

    async with _client(_gateway("/", []), Admin, providers=[Broken]).connect("/sio/") as ws:
        await _text(ws)
        await ws.send_text("40/admin,")
        assert await _text(ws) == '44/admin,{"message":"internal error","data":{"code":1011}}'
        await _join(ws)


async def test_a_handler_error_is_reported_in_its_namespace() -> None:
    async with _client(_gateway("/", []), _gateway("/admin", [])).connect("/sio/") as ws:
        await _text(ws)
        await _join(ws)
        await _join(ws, "/admin")
        await ws.send_text('42/admin,5["boom"]')
        assert await _text(ws) == '43/admin,5[{"error":"broken"}]'
        assert (await _text(ws)).startswith('42/admin,["error",')
        for request, answer in (("421", "431"), ("42/admin,6", "43/admin,6")):
            await ws.send_text(f'{request}["who"]')
            assert (await _text(ws)).startswith(answer)


async def test_a_malformed_packet_ends_no_namespace() -> None:
    async with _client(_gateway("/", []), _gateway("/admin", [])).connect("/sio/") as ws:
        await _text(ws)
        await _join(ws, "/admin")
        await ws.send_text("42/admin,[oops")
        assert (await _text(ws)).startswith('42/admin,["error",{"code":"socketio_error"')
        await ws.send_text("42/admin," + "[" * 100_000)  # deeper than the JSON parser goes
        assert (await _text(ws)).startswith('42/admin,["error",')
        await ws.send_text('42/admin,1["who"]')
        assert (await _text(ws)).startswith("43/admin,1")


async def test_a_broken_binary_packet_closes_the_transport_and_every_namespace() -> None:
    log: list[Any] = []
    async with _client(_gateway("/", log), _gateway("/admin", log)).connect("/sio/") as ws:
        await _text(ws)
        await _join(ws)
        await _join(ws, "/admin")
        await ws.send_bytes(b"stray")
        assert await _closed(ws) == 1003
    assert sorted(entry[0] for entry in log if entry[1] == "disconnect") == ["/", "/admin"]


# ---------------------------------------------------------------------------
# Leaving
# ---------------------------------------------------------------------------


async def test_a_client_leaves_one_namespace_and_can_come_back() -> None:
    log: list[Any] = []
    async with _client(_gateway("/", log), _gateway("/admin", log)).connect("/sio/") as ws:
        await _text(ws)
        root, first = await _join(ws), await _join(ws, "/admin")
        await ws.send_text("41/admin,")
        await ws.send_text("41/admin,")
        second = await _join(ws, "/admin", '{"n":2}')  # answered once the first stay has ended
        await ws.send_text('421["who"]')
        assert (await _text(ws)).startswith("431")
    assert first != second
    assert log[:4] == [
        ("/", "connect", root, {}),
        ("/admin", "connect", first, {}),
        ("/admin", "disconnect", first),
        ("/admin", "connect", second, {"n": 2}),
    ]
    assert sorted(log[4:]) == [("/", "disconnect", root), ("/admin", "disconnect", second)]


async def test_leaving_after_a_queued_rejoin_cancels_the_rejoin() -> None:
    log: list[Any] = []
    release = asyncio.Event()

    @socketio_controller("/sio/", namespace="/admin")
    class Admin:
        @on_socketio_event("connect")
        async def hello(self, conn: SocketIOConnection) -> None:
            log.append("connect")

        @on_socketio_event("wait")
        async def wait(self, conn: SocketIOConnection) -> None:
            await release.wait()

    async with _client(_gateway("/", []), Admin).connect("/sio/") as ws:
        await _text(ws)
        await _join(ws, "/admin")
        for packet in ('42/admin,["wait"]', "41/admin,", "40/admin,", '42/admin,["wait"]', "41/admin,"):
            await ws.send_text(packet)
        await _pong(ws)
        release.set()
        await _join(ws)
    assert log == ["connect"]


async def test_the_client_leaves_while_its_guard_is_still_running() -> None:
    log: list[Any] = []
    release = asyncio.Event()

    class Slow:
        async def can_activate(self, ctx: Any) -> bool:
            await release.wait()
            return True

    async with _client(_gateway("/", []), _gateway("/admin", log, Slow)).connect("/sio/") as ws:
        await _text(ws)
        await ws.send_text("40/admin,")
        await ws.send_text("41/admin,")
        await _pong(ws)
        release.set()
        await _join(ws)
    assert log == []


async def test_the_server_disconnects_one_namespace() -> None:
    log: list[Any] = []
    async with _client(_gateway("/", []), _gateway("/admin", log)).connect("/sio/") as ws:
        await _text(ws)
        await _join(ws)
        sid = await _join(ws, "/admin")
        await ws.send_text('42/admin,["kick"]')
        assert await _text(ws) == "41/admin,"
        await ws.send_text('421["who"]')
        assert (await _text(ws)).startswith("431")
    assert log[1:] == [("/admin", "connected", False), ("/admin", "disconnect", sid)]


async def test_disconnecting_from_another_task_ends_the_waiting_namespace() -> None:
    log: list[Any] = []
    kept: list[SocketIOConnection] = []

    @socketio_controller("/sio/", namespace="/admin")
    class Admin:
        @on_socketio_event("connect")
        async def hello(self, conn: SocketIOConnection) -> None:
            kept.append(conn)

        @on_socketio_event("disconnect")
        async def bye(self, conn: SocketIOConnection) -> None:
            log.append("disconnect")

    async with _client(_gateway("/", []), Admin).connect("/sio/") as ws:
        await _text(ws)
        await _join(ws, "/admin")
        await kept[0].disconnect()
        assert await _text(ws) == "41/admin,"
        await _join(ws)
        assert log == ["disconnect"]
        with pytest.raises(adapter.SocketIOError):
            await kept[0].emit("late")


async def test_an_engineio_close_disconnects_every_namespace_once() -> None:
    log: list[Any] = []
    async with _client(_gateway("/", log), _gateway("/admin", log)).connect("/sio/") as ws:
        await _text(ws)
        await _join(ws)
        await _join(ws, "/admin")
        await ws.send_text("41/admin,")
        await ws.send_text("1")
        assert await _closed(ws) == 1000
    assert sorted(entry[0] for entry in log if entry[1] == "disconnect") == ["/", "/admin"]


async def test_events_sent_before_the_transport_closed_are_still_handled() -> None:
    seen: list[int] = []
    kept: list[SocketIOConnection] = []
    release = asyncio.Event()

    @socketio_controller("/sio/", namespace="/admin")
    class Admin:
        @on_socketio_event("save")
        async def save(self, conn: SocketIOConnection, n: int) -> None:
            kept.append(conn)
            await release.wait()
            seen.append(n)

        @on_socketio_event("disconnect")
        async def bye(self, conn: SocketIOConnection) -> None:
            seen.append(-1)

    async with _client(_gateway("/", []), Admin).connect("/sio/") as ws:
        await _text(ws)
        await _join(ws, "/admin")
        for n in range(3):
            await ws.send_text(f'42/admin,["save",{n}]')
        await ws.send_text("1")
        assert await _closed(ws) == 1000
        assert not kept[0].connected
        release.set()
    assert seen == [0, 1, 2, -1]


async def test_a_cancelled_server_task_ends_every_namespace() -> None:
    log: list[Any] = []
    session = _client(_gateway("/", log), _gateway("/admin", log)).connect("/sio/")
    async with session as ws:
        await _text(ws)
        await _join(ws)
        await _join(ws, "/admin")
        session._server_task.cancel()
        assert await _closed(ws) == 1001
        with pytest.raises(asyncio.CancelledError):
            await session._server_task
        session._server_task = None
    assert sorted(entry[0] for entry in log if entry[1] == "disconnect") == ["/", "/admin"]


# ---------------------------------------------------------------------------
# What belongs to one namespace, and what to the transport
# ---------------------------------------------------------------------------


async def test_di_scope_and_interceptors_belong_to_the_namespace() -> None:
    log: list[Any] = []

    @injectable(scope=Scope.REQUEST)
    class Session:
        @pre_destruct
        async def close(self) -> None:
            log.append(("closed", id(self)))

    class Around:
        async def intercept(self, ctx: Any, handler: Any) -> Any:
            log.append(("intercepted", ctx.handler_class.__name__))
            return await handler.handle()

    def make(namespace: str) -> type:
        class Gateway:
            def __init__(self, session: Session) -> None:
                self._session = session

            @on_socketio_event("scope")
            async def scope(self, conn: SocketIOConnection) -> int:
                return id(self._session)

        return socketio_controller("/sio/", namespace=namespace)(Gateway)

    root, admin = make("/"), use_interceptors(Around)(make("/admin"))
    async with _client(root, admin, providers=[Session]).connect("/sio/") as ws:
        await _text(ws)
        await _join(ws)
        await _join(ws, "/admin")
        await ws.send_text('421["scope"]')
        first = json.loads((await _text(ws))[3:])[0]
        await ws.send_text('42/admin,1["scope"]')
        second = json.loads((await _text(ws)).split(",1", 1)[1])[0]
        assert first != second
        await ws.send_text("41/admin,")
        await _join(ws, "/admin")
        assert log == [("intercepted", "Gateway"), ("closed", second), ("intercepted", "Gateway")]
    assert ("closed", first) in log


async def test_rooms_and_emit_of_the_websocket_use_the_namespace() -> None:
    @socketio_controller("/sio/", namespace="/admin")
    class Admin:
        def __init__(self, rooms: BroadcastGroup) -> None:
            self._rooms = rooms

        @on_socketio_event("connect")
        async def hello(self, conn: SocketIOConnection) -> None:
            await self._rooms.subscribe("staff", conn.websocket)

        @on_socketio_event("count")
        async def count(self, conn: SocketIOConnection) -> int:
            await conn.websocket.emit("news", 1)
            return self._rooms.member_count("staff")

    async with _client(_gateway("/", []), Admin).connect("/sio/") as ws:
        await _text(ws)
        await _join(ws)
        for _ in range(2):  # the membership ends with the stay in the namespace
            await _join(ws, "/admin")
            await ws.send_text('42/admin,1["count"]')
            assert await _text(ws) == '42/admin,["news",1]'
            assert await _text(ws) == "43/admin,1[1]"
            await ws.send_text("41/admin,")


async def test_a_busy_namespace_does_not_hold_up_another_until_it_is_far_behind() -> None:
    release = asyncio.Event()
    seen: list[int] = []

    @socketio_controller("/sio/", namespace="/slow")
    class Slow:
        @on_socketio_event("work")
        async def work(self, conn: SocketIOConnection, n: int) -> None:
            await release.wait()
            seen.append(n)

    async with _client(_gateway("/", []), Slow).connect("/sio/") as ws:
        await _text(ws)
        await _join(ws)
        await _join(ws, "/slow")
        await ws.send_text('42/slow,["work",0]')
        await ws.send_text('421["who"]')
        assert (await _text(ws)).startswith("431")

        backlog = adapter._MAX_QUEUED_EVENTS + 5
        for n in range(1, backlog):
            await ws.send_text(f'42/slow,["work",{n}]')
        await ws.send_text('422["who"]')
        for _ in range(50):
            await asyncio.sleep(0)
        assert ws._to_client.empty()  # the transport is not read any further
        release.set()
        assert (await _text(ws)).startswith("432")
        await _join(ws, "/slow")
    assert seen == list(range(backlog))


async def test_a_reader_waiting_for_room_continues_when_the_namespace_ends() -> None:
    release = asyncio.Event()

    @socketio_controller("/sio/", namespace="/slow")
    class Slow:
        @on_socketio_event("work")
        async def work(self, conn: SocketIOConnection) -> None:
            await release.wait()
            await conn.disconnect()

    async with _client(_gateway("/", []), Slow).connect("/sio/") as ws:
        await _text(ws)
        await _join(ws)
        await _join(ws, "/slow")
        for _ in range(adapter._MAX_QUEUED_EVENTS * 3):
            await ws.send_text('42/slow,["work"]')
        await ws.send_text('421["who"]')
        for _ in range(50):
            await asyncio.sleep(0)
        release.set()
        assert await _text(ws) == "41/slow,"
        assert (await _text(ws)).startswith("431")


async def test_a_client_in_no_namespace_is_closed_after_a_while(monkeypatch: pytest.MonkeyPatch) -> None:
    monkeypatch.setattr(adapter, "_CONNECT_TIMEOUT", 0.01)
    async with _client(_gateway("/", []), _gateway("/admin", [])).connect("/sio/") as ws:
        await _text(ws)
        assert await _closed(ws) == 1008
        assert ws.close_reason == "no_namespace"


async def test_the_timeout_counts_only_while_no_namespace_is_joined(monkeypatch: pytest.MonkeyPatch) -> None:
    monkeypatch.setattr(adapter, "_CONNECT_TIMEOUT", 60.0)
    armed: list[bool] = []
    original = adapter._NamespaceSession._expect_namespace

    def spy(self: Any) -> None:
        original(self)
        armed.append(self._timer is not None)

    monkeypatch.setattr(adapter._NamespaceSession, "_expect_namespace", spy)
    async with _client(_gateway("/", []), _gateway("/admin", [])).connect("/sio/") as ws:
        await _text(ws)
        await _join(ws)
        await _join(ws, "/admin")
        await ws.send_text('42/admin,["kick"]')
        await _text(ws)
        await _pong(ws)
        await ws.send_text('42["kick"]')
        assert await _text(ws) == "41"
        await _join(ws)
    assert armed == [True, False, True]


async def test_limits_apply_to_the_transport() -> None:
    log: list[Any] = []
    limits = WsLimits(messages_per_second=0.001, burst=3, max_message_bytes=100)
    client = _client(_gateway("/", log), _gateway("/admin", log), ws_limits=limits)
    async with client.connect("/sio/") as ws:
        await _text(ws)
        await _join(ws)
        await _join(ws, "/admin")
        await ws.send_text('421["who"]')
        assert (await _text(ws)).startswith("431")
        await ws.send_text('42/admin,1["who"]')
        assert "rate_limited" in await _text(ws)
        await ws.send_text("42/admin," + "x" * 200)
        assert await _closed(ws) == 1009
    assert sorted(entry[0] for entry in log if entry[1] == "disconnect") == ["/", "/admin"]


async def test_an_idle_transport_closes() -> None:
    client = _client(_gateway("/", []), _gateway("/admin", []), ws_limits=WsLimits(idle_timeout=0.02))
    async with client.connect("/sio/") as ws:
        await _text(ws)
        assert await _closed(ws) == 1001


async def test_a_missing_pong_ends_every_namespace() -> None:
    log: list[Any] = []
    options = {"ping_interval_ms": 20, "ping_timeout_ms": 20}
    client = _client(_gateway("/", log, **options), _gateway("/admin", log, **options))
    async with client.connect("/sio/") as ws:
        await _text(ws)
        await ws.send_text("40/admin,")
        while (message := await asyncio.wait_for(ws.receive(), 5))["type"] != "websocket.close":
            assert message["text"] == "2" or message["text"].startswith("40/admin,")
        assert message["code"] == 1001
    assert [entry[1] for entry in log] == ["connect", "disconnect"]


async def test_a_client_that_does_not_read_loses_the_transport() -> None:
    """A namespace that gives up on a stuck client cannot tell it, so the connection ends."""
    kept: list[SocketIOConnection] = []
    stuck = False

    @socketio_controller("/sio/", namespace="/admin")
    class Admin:
        @on_socketio_event("connect")
        async def hello(self, conn: SocketIOConnection) -> None:
            kept.append(conn)

    inbox: asyncio.Queue[dict[str, Any]] = asyncio.Queue()
    outbox: asyncio.Queue[dict[str, Any]] = asyncio.Queue()

    async def send(message: dict[str, Any]) -> None:
        if stuck and message["type"] == "websocket.send":
            await asyncio.Event().wait()
        await outbox.put(message)

    scope = {"type": "websocket", "path": "/sio/", "query_string": b"", "headers": []}
    app = _app(_gateway("/", []), Admin)
    await app.startup()
    serving = asyncio.create_task(app(scope, inbox.get, send))
    for message in ({"type": "websocket.connect"}, {"type": "websocket.receive", "text": "40/admin,"}):
        await inbox.put(message)
    for _ in range(3):  # accept, OPEN, CONNECT
        await asyncio.wait_for(outbox.get(), 5)
    while not kept:
        await asyncio.sleep(0)
    stuck = True
    await kept[0].websocket._abort(1013, "slow_consumer")
    assert (await asyncio.wait_for(outbox.get(), 5))["type"] == "websocket.close"
    await asyncio.wait_for(serving, 5)


async def test_a_transport_whose_sends_fail_still_ends_every_namespace_once() -> None:
    log: list[Any] = []
    kept: list[SocketIOConnection] = []

    @socketio_controller("/sio/", namespace="/late")
    class Late:
        @on_socketio_event("connect")
        async def hello(self, conn: SocketIOConnection) -> None:
            kept.append(conn)

        @on_socketio_event("disconnect")
        async def bye(self, conn: SocketIOConnection) -> None:
            with pytest.raises(adapter.SocketIOError):
                await conn.emit("bye")
            log.append(("/late", "disconnect", conn.sid))

    for last_words in ({"text": "1"}, {"text": "42/admin,oops"}, None):
        inbox: asyncio.Queue[dict[str, Any]] = asyncio.Queue()
        broken = False

        async def send(message: dict[str, Any]) -> None:
            if broken:
                raise OSError("the peer is gone")

        scope = {"type": "websocket", "path": "/sio/", "query_string": b"", "headers": []}
        app = _app(_gateway("/", log), _gateway("/admin", log), Late)
        await app.startup()
        serving = asyncio.create_task(app(scope, inbox.get, send))
        await inbox.put({"type": "websocket.connect"})
        for packet in ("40/admin,", "40/late,"):
            await inbox.put({"type": "websocket.receive", "text": packet})
        kept.clear()
        while not kept:
            await asyncio.sleep(0)
        broken = True
        if last_words is None:
            await kept[0].disconnect()
        else:
            await inbox.put({"type": "websocket.receive", **last_words})
        await inbox.put({"type": "websocket.disconnect", "code": 1006})
        await asyncio.wait_for(serving, 5)
        ended = sorted(entry[0] for entry in log if entry[1] == "disconnect")
        assert ended == ["/admin", "/late"]
        log.clear()


async def test_auth_on_a_root_only_endpoint_arrives_after_the_connect_handler() -> None:
    log: list[Any] = []

    @socketio_controller("/sio/")
    class Root:
        @on_socketio_event("connect")
        async def hello(self, conn: SocketIOConnection) -> None:
            log.append(conn.auth)

        @on_socketio_event("auth")
        async def auth(self, conn: SocketIOConnection) -> dict:
            return conn.auth

    async with _client(Root).connect("/sio/") as ws:
        await _text(ws)
        assert (await _text(ws)).startswith("40{")
        await ws.send_text('40{"token":"t"}')  # answered already
        await ws.send_text('421["auth"]')
        assert await _text(ws) == '431[{"token":"t"}]'
    assert log == [{}]


async def test_signals_and_context_describe_the_namespace() -> None:
    seen: list[Any] = []

    @socketio_controller("/sio/", namespace="/ctx")
    class Contextual:
        @on_socketio_event("ctx")
        async def ctx(self, conn: SocketIOConnection) -> tuple:
            context = current_context()
            return context.controller, context.route, context.module

    app = _app(_gateway("/", []), Contextual)

    @app.signals.on(WebSocketConnected)
    async def opened(event: WebSocketConnected) -> None:
        seen.append(("open", event.context.controller))

    @app.signals.on(WebSocketClosed)
    async def closed(event: WebSocketClosed) -> None:
        seen.append(("closed", event.context.controller))

    async with WsTestClient(app).connect("/sio/") as ws:
        await _text(ws)
        await _join(ws, "/ctx")
        await ws.send_text('42/ctx,1["ctx"]')
        assert await _text(ws) == '43/ctx,1["Contextual","/sio","AppModule"]'
        await ws.send_text("41/ctx,")
        await _join(ws, "/ctx")
        await ws.send_text("41/ctx,")
        await _join(ws)
    expected = ["Contextual", "Contextual", "Root"]
    assert [name for kind, name in seen if kind == "open"] == expected
    assert [name for kind, name in seen if kind == "closed"] == expected


# ---------------------------------------------------------------------------
# Declaration
# ---------------------------------------------------------------------------


def test_the_same_path_and_namespace_twice_fails_at_startup() -> None:
    first, second = _gateway("/admin", []), _gateway("/admin", [])
    second.__name__ = "Other"
    with pytest.raises(
        RouterConflictError, match="Admin and Other both serve '/admin' on WEBSOCKET /sio"
    ) as info:
        _app(_gateway("/", []), first, second)
    assert info.value.detail["namespace"] == "/admin"
    assert info.value.detail["modules"] == ["AppModule", "AppModule"]


def test_a_plain_gateway_cannot_share_the_path() -> None:
    @ws_controller("/sio/")
    class Plain: ...

    for order in ((_gateway("/admin", []), Plain), (Plain, _gateway("/admin", []))):
        with pytest.raises(RouterConflictError):
            _app(*order)


async def test_paths_are_compared_as_the_router_sees_them() -> None:
    def at(path: str, namespace: str, host: str | None = None) -> type:
        protocol = SocketIOProtocol(namespace=namespace)
        return ws_controller(path, protocol=protocol, host=host)(type("Raw" + namespace[1:].title(), (), {}))

    app = _app(at("/sio", "/a"), at("/sio/", "/b"), at("/sio", "/a", "x.test"), at("/sio", "/b", "X.test"))
    for headers in ({}, {"host": "x.test"}):
        async with WsTestClient(app).connect("/sio", headers=headers) as ws:
            await _text(ws)
            assert await _join(ws, "/a") != await _join(ws, "/b")


def test_connection_options_must_agree() -> None:
    with pytest.raises(StartupError, match="different max_attachments") as info:
        _app(_gateway("/", []), _gateway("/admin", [], max_attachments=3))
    assert info.value.detail["reason"] == "ws_shared_path_options"

    @ws_controller("/sio/", protocol=SocketIOProtocol(namespace="/raw"), limits=WsLimits(idle_timeout=5))
    class Raw: ...

    with pytest.raises(StartupError, match="Root .* and Raw .* different limits="):
        _app(_gateway("/", []), Raw)


@pytest.mark.parametrize("namespace", ["admin", "", "/a,b", "/a?x=1", None])
def test_an_invalid_namespace_is_rejected(namespace: Any) -> None:
    with pytest.raises(DecoratorUsageError, match="namespace"):
        socketio_controller("/sio/", namespace=namespace)(type("Gateway", (), {}))


def test_the_namespace_is_metadata_only() -> None:
    class Gateway:
        @on_socketio_event("x")
        async def x(self, conn: SocketIOConnection) -> None: ...

    before = {name for name in vars(Gateway) if not name.startswith("__")}
    assert socketio_controller("/sio/", namespace="/admin")(Gateway) is Gateway
    assert {name for name in vars(Gateway) if not name.startswith("__")} == before
    assert vars(Gateway)[adapter.SOCKETIO_CONTROLLER_META].namespace == "/admin"
    assert "namespace='/admin'" in repr(vars(Gateway)["__lauren_ws_controller__"].protocol)


async def test_every_controller_is_reported() -> None:
    from lauren.asyncapi import AsyncAPIConfig

    app = _app(_gateway("/", []), _gateway("/admin", []), asyncapi=AsyncAPIConfig())
    await app.startup()
    gateways = get_all_ws_gateways(app)
    assert [(gw.cls.__name__, gw.path_template) for gw in gateways] == [("Root", "/sio"), ("Admin", "/sio")]
    channels = app.asyncapi()["channels"]
    assert {name: channel["x-lauren-protocol"]["namespace"] for name, channel in channels.items()} == {
        "Root": "/",
        "Admin": "/admin",
    }
