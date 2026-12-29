"""``SocketIOConnection.call``: the server awaits the client's acknowledgement."""

from __future__ import annotations

import asyncio
import tracemalloc
import json
import logging
from collections.abc import AsyncIterator, Awaitable, Callable
from contextlib import asynccontextmanager
from typing import Any

import pytest

from lauren import LaurenFactory, WsLimits, WsShutdown, module
from lauren.socketio import (
    SocketIOCallError,
    SocketIOCallTimeout,
    SocketIOConnection,
    on_socketio_event,
    socketio_controller,
)

from .test_ws_closed_event import Connection

Script = Callable[[SocketIOConnection], Awaitable[Any]]


async def settle() -> None:
    """Let every task run until it waits; no test needs near as many turns of the loop."""
    for _ in range(1000):
        await asyncio.sleep(0)


class Peer(Connection):
    """A client in one namespace of ``/sio/``."""

    prefix = ""

    def send(self, packet: str | bytes) -> None:
        kind = "bytes" if isinstance(packet, bytes) else "text"
        self.inbox.put_nowait({"type": "websocket.receive", kind: packet})

    def event(self, name: str, *args: Any) -> None:
        self.send(f"42{self.prefix}{json.dumps([name, *args])}")

    def ack(self, ack_id: int, *args: Any) -> None:
        self.send(f"43{self.prefix}{ack_id}{json.dumps(list(args))}")

    @property
    def frames(self) -> list[str]:
        """The text frames after the handshake."""
        texts = [m["text"] for m in self.sent if m["type"] == "websocket.send" and m.get("text")]
        return [text for text in texts if not text.startswith(("0", "40"))]

    @property
    def calls(self) -> list[int]:
        """The ack ids of the calls that arrived."""
        head = f"42{self.prefix}"
        return [int(t[len(head) :].split("[")[0]) for t in self.frames if t[len(head)].isdigit()]


class Harness:
    """An app whose handlers run scripts; the same tests run on both kinds of endpoint."""

    def __init__(self, shared: bool) -> None:
        self.shared = shared
        self.log: list[Any] = []
        self.scripts: dict[str, Script] = {}
        self.conn: Any = None
        self.app: Any = None

    async def _run(self, name: str, conn: SocketIOConnection) -> Any:
        self.conn = conn
        if name not in self.scripts:
            return None
        try:
            result = await self.scripts[name](conn)
        except BaseException as exc:
            self.log.append(getattr(exc, "reason", type(exc).__name__))
            raise
        self.log.append(result)
        return result

    @asynccontextmanager
    async def connected(self, *, settle_first: bool = True, **options: Any) -> AsyncIterator[Peer]:
        harness = self

        class Gateway:
            @on_socketio_event("connect")
            async def hello(self, conn: SocketIOConnection) -> None:
                await harness._run("connect", conn)

            @on_socketio_event("run")
            async def run(self, conn: SocketIOConnection) -> Any:
                return await harness._run("run", conn)

            @on_socketio_event("note")
            async def note(self, conn: SocketIOConnection, value: Any) -> None:
                harness.log.append(value)

            @on_socketio_event("disconnect")
            async def bye(self, conn: SocketIOConnection) -> None:
                await harness._run("disconnect", conn)

        class Other: ...

        namespace = "/chat" if self.shared else "/"
        controllers = [socketio_controller("/sio/", namespace=namespace, **options)(Gateway)]
        if self.shared:
            controllers.append(socketio_controller("/sio/", **options)(Other))

        @module(controllers=controllers)
        class AppModule: ...

        self.app = LaurenFactory.create(AppModule, ws_shutdown=WsShutdown(code=1012, grace=3))
        await self.app.startup()
        peer = Peer(self.app, "/sio/")
        self.task = asyncio.create_task(peer.run())
        if self.shared:
            peer.prefix = "/chat,"
        peer.send("40/chat," if self.shared else "40")
        await settle()
        try:
            yield peer
        finally:
            peer.disconnect(1001)
            await asyncio.wait({self.task}, timeout=5)
            assert self.task.done()
            if self.conn is not None and self.conn._calls is not None:
                assert self.conn._calls.waiting == {}
            leftover = asyncio.all_tasks() - {asyncio.current_task()}
            assert not [task for task in leftover if "socketio" in repr(task.get_coro())]


@pytest.fixture(params=[False, True], ids=["root-only", "namespaces"])
def harness(request: pytest.FixtureRequest) -> Harness:
    return Harness(request.param)


def ask(*args: Any, **kwargs: Any) -> Script:
    async def script(conn: SocketIOConnection) -> Any:
        return await conn.call("ask", *args, **kwargs)

    return script


@pytest.mark.parametrize(("args", "result"), [((), None), ((1,), 1), (([1],), [1]), ((1, "b"), (1, "b"))])
async def test_a_handler_gets_the_acknowledgement_it_waits_for(
    harness: Harness, args: tuple[Any, ...], result: Any
) -> None:
    harness.scripts["run"] = ask("sure?", {"n": 1})
    async with harness.connected() as peer:
        peer.event("run")
        await settle()
        assert peer.frames == [f'42{peer.prefix}1["ask","sure?",{{"n":1}}]']
        peer.ack(1, *args)
        await settle()
        assert harness.log == [result]


async def test_the_connect_handler_may_call(harness: Harness) -> None:
    harness.scripts["connect"] = ask()
    async with harness.connected() as peer:
        peer.ack(1, "yes")
        peer.event("note", "after")
        await settle()
        assert harness.log == ["yes", "after"]


async def test_events_that_arrive_meanwhile_are_handled_afterwards_in_order(harness: Harness) -> None:
    harness.scripts["run"] = ask()
    async with harness.connected() as peer:
        peer.event("run")
        for n in range(40):  # more than may wait for a busy handler otherwise
            peer.event("note", n)
        peer.ack(1, "yes")
        await settle()
        assert harness.log == ["yes", *range(40)]


async def test_a_reader_that_is_already_held_up_goes_on_for_a_call(harness: Harness) -> None:
    go = asyncio.Event()

    async def script(conn: SocketIOConnection) -> Any:
        first = await conn.call("ask")
        await go.wait()
        return first, await conn.call("ask")

    harness.scripts["run"] = script
    async with harness.connected() as peer:
        peer.event("run")
        await settle()
        peer.ack(1, "one")
        for n in range(30):
            peer.event("note", n)
        await settle()
        assert peer.inbox.qsize() > 0  # without a pending call the client is held up as before
        peer.ack(2, "two")
        go.set()
        await settle()
        assert harness.log == [("one", "two"), *range(30)]


async def test_a_flood_in_front_of_the_acknowledgement_fails_the_call_at_once(harness: Harness) -> None:
    harness.scripts["run"] = ask(timeout=60)
    async with harness.connected() as peer:
        peer.event("run")
        for n in range(100):
            peer.event("note", n)
        async with asyncio.timeout(3):
            while len(harness.log) < 101:
                await asyncio.sleep(0)
        assert harness.log == ["too_many_events", *range(100)]
        assert '"SocketIOCallError"' in peer.frames[1]


async def test_a_background_task_may_call_while_the_connection_is_idle_or_busy(harness: Harness) -> None:
    busy = asyncio.Event()

    async def script(_: SocketIOConnection) -> str:
        await busy.wait()
        return "handled"

    harness.scripts["run"] = script
    async with harness.connected() as peer:
        idle = asyncio.create_task(harness.conn.call("ask"))
        await settle()
        peer.ack(1, "idle")
        assert await asyncio.wait_for(idle, 3) == "idle"

        waiting = asyncio.create_task(harness.conn.call("ask"))
        await settle()
        peer.event("run")  # its handler outlasts the acknowledgement
        peer.ack(2, "busy")
        assert await asyncio.wait_for(waiting, 3) == "busy"
        assert harness.log == []
        busy.set()
        await settle()
        assert harness.log == ["handled"]


async def test_the_first_call_while_the_loop_waits_and_then_gets_busy(harness: Harness) -> None:
    busy = asyncio.Event()

    async def script(_: SocketIOConnection) -> None:
        await busy.wait()

    harness.scripts["run"] = script
    async with harness.connected() as peer:
        waiting = asyncio.create_task(harness.conn.call("ask"))
        await settle()
        peer.event("run")
        peer.ack(1, "read")
        assert await asyncio.wait_for(waiting, 3) == "read"
        busy.set()


async def test_calls_at_the_same_time_get_their_own_answers(harness: Harness) -> None:
    async def script(conn: SocketIOConnection) -> Any:
        return await asyncio.gather(*(conn.call("ask", n) for n in range(3)))

    harness.scripts["run"] = script
    async with harness.connected() as peer:
        peer.event("run")
        await settle()
        for ack_id in reversed(peer.calls):
            peer.ack(ack_id, f"answer {ack_id}")
        await settle()
        assert harness.log == [["answer 1", "answer 2", "answer 3"]]


async def test_a_binary_acknowledgement(harness: Harness) -> None:
    harness.scripts["run"] = ask(b"\x00")
    async with harness.connected() as peer:
        peer.event("run")
        await settle()
        assert peer.frames == [f'451-{peer.prefix}1["ask",{{"_placeholder":true,"num":0}}]']
        two = '[{"a":{"_placeholder":true,"num":0}},{"_placeholder":true,"num":1}]'
        peer.send(f"462-{peer.prefix}1{two}")
        peer.send(b"ab")
        peer.send("3")  # a heartbeat may come in between
        peer.send(b"cd")
        peer.event("note", "after")
        await settle()
        assert harness.log == [({"a": b"ab"}, b"cd"), "after"]


async def test_a_broken_binary_acknowledgement_closes_the_connection(harness: Harness) -> None:
    harness.scripts["run"] = ask()
    async with harness.connected() as peer:
        peer.event("run")
        await settle()
        peer.send(f'461-{peer.prefix}1[{{"_placeholder":true,"num":0}}]')
        peer.event("note", "in between")
        await asyncio.wait({harness.task}, timeout=3)
        assert [m["code"] for m in peer.sent if m["type"] == "websocket.close"] == [1003]
        assert harness.log == ["disconnected"]


async def test_late_repeated_and_unknown_acknowledgements_are_ignored(harness: Harness) -> None:
    async def script(conn: SocketIOConnection) -> Any:
        with pytest.raises(TimeoutError) as caught:
            await conn.call("ask", timeout=0.01)
        assert isinstance(caught.value, SocketIOCallTimeout)
        return await conn.call("ask")

    harness.scripts["run"] = script
    async with harness.connected() as peer:
        peer.event("run")
        async with asyncio.timeout(3):
            while len(peer.calls) < 2:
                await asyncio.sleep(0.005)
        peer.ack(1, "late")
        peer.ack(99, "unknown")
        peer.ack(2, "right")
        peer.ack(2, "again")
        peer.event("note", "after")
        await settle()
        assert harness.log == ["right", "after"]
        assert len(peer.frames) == 2  # and no error is sent


async def test_the_number_of_pending_calls_is_bounded(harness: Harness) -> None:
    async def script(conn: SocketIOConnection) -> Any:
        calls = [asyncio.create_task(conn.call("ask")) for _ in range(100)]
        await asyncio.sleep(0)
        with pytest.raises(SocketIOCallError) as caught:
            await conn.call("one too many")
        for call in calls:
            call.cancel()
        await asyncio.gather(*calls, return_exceptions=True)
        assert conn._calls is not None and conn._calls.waiting == {}
        return caught.value.reason

    harness.scripts["run"] = script
    async with harness.connected() as peer:
        peer.event("run")
        await settle()
        assert harness.log == ["too_many_calls"]


@pytest.mark.parametrize("how", ["transport", "packet", "engine"])
async def test_a_client_that_leaves_fails_the_call(
    harness: Harness, how: str, caplog: pytest.LogCaptureFixture
) -> None:
    harness.scripts["run"] = harness.scripts["disconnect"] = ask(timeout=60)
    async with harness.connected() as peer:
        peer.event("note", "before")
        peer.event("run")
        peer.event("note", "after")
        await settle()
        with caplog.at_level(logging.WARNING):
            if how == "transport":
                peer.disconnect(1001)
            else:
                peer.send(f"41{peer.prefix}" if how == "packet" else "1")
            await settle()
    # Every event that was read is handled, and a call in the disconnect handler fails at once.
    assert harness.log == ["before", "disconnected", "after", "disconnected"]
    assert "Unhandled error" not in caplog.text


@pytest.mark.parametrize("by", ["conn", "websocket"])
async def test_a_server_that_disconnects_the_client_fails_the_call(harness: Harness, by: str) -> None:
    harness.scripts["run"] = ask(timeout=60)
    async with harness.connected() as peer:
        peer.event("run")
        await settle()
        await (harness.conn.disconnect() if by == "conn" else harness.conn.websocket.close(4000))
        await settle()
        assert harness.log == ["disconnected"]
        with pytest.raises(SocketIOCallError):
            await harness.conn.call("ask")


async def test_a_shutdown_fails_the_call_at_once(harness: Harness) -> None:
    async def script(conn: SocketIOConnection) -> Any:
        with pytest.raises(SocketIOCallError) as first:
            await conn.call("ask", timeout=60)
        with pytest.raises(SocketIOCallError) as second:
            await conn.call("ask", timeout=60)
        await conn.emit("bye")  # the handler finishes as usual
        return first.value.reason, second.value.reason

    harness.scripts["run"] = script
    async with harness.connected() as peer:
        peer.event("run")
        await settle()
        await asyncio.wait_for(harness.app.shutdown(), 2)  # the grace is 3 s
        assert harness.log == [("shutdown", "shutdown")]
        assert peer.frames[-1] == f'42{peer.prefix}["bye"]'
        assert [m["code"] for m in peer.sent if m["type"] == "websocket.close"] == [1012]


@pytest.mark.parametrize("handler", ["run", "connect"])
async def test_a_cancelled_connection_leaves_nothing_behind(harness: Harness, handler: str) -> None:
    harness.scripts[handler] = ask(timeout=60)
    async with harness.connected() as peer:
        peer.event("run")
        await settle()
        assert peer.calls == [1]
        harness.task.cancel()
        await asyncio.wait({harness.task}, timeout=3)
        assert harness.task.cancelled()
        assert harness.log == ["CancelledError"]


async def test_a_client_that_leaves_during_connect(
    harness: Harness, caplog: pytest.LogCaptureFixture
) -> None:
    harness.scripts["connect"] = ask(timeout=60)
    async with harness.connected() as peer:
        with caplog.at_level(logging.ERROR):
            peer.disconnect(1001)
            await settle()
        assert harness.log == ["disconnected"]
    assert caplog.text == ""


async def test_heartbeats_are_acknowledged_while_a_handler_waits(harness: Harness) -> None:
    harness.scripts["run"] = ask(timeout=60)
    async with harness.connected(ping_interval_ms=10, ping_timeout_ms=60_000) as peer:
        peer.event("run")
        async with asyncio.timeout(10):  # the next PING needs the PONG of the one before
            for pings in range(1, 4):
                while peer.frames.count("2") < pings:
                    await asyncio.sleep(0.005)
                peer.send("3")
        peer.ack(1, "yes")
        await settle()
        assert harness.log == ["yes"]


@pytest.mark.parametrize("timeout", [0, -1, None, True, float("inf"), float("nan"), "1"])
async def test_the_timeout_must_be_a_positive_number(harness: Harness, timeout: Any) -> None:
    harness.scripts["run"] = ask(timeout=timeout)
    async with harness.connected() as peer:
        peer.event("run")
        await settle()
        assert harness.log == ["ValueError"]
        assert peer.calls == []


async def test_a_connect_packet_is_answered_once(harness: Harness) -> None:
    """The JS client fires ``connect`` for every answer; ``/`` alone is answered when the socket opens."""
    async with harness.connected() as peer:
        answers = [m["text"] for m in peer.sent if m.get("text", "").startswith("40")]
        assert len(answers) == 1
        peer.send(f"40{peer.prefix}")  # sent again, it is answered again, with the same sid
        await settle()
        assert [m["text"] for m in peer.sent if m.get("text", "").startswith("40")] == answers * 2


async def test_a_slow_namespace_does_not_hold_up_the_call_of_another() -> None:
    release = asyncio.Event()
    log: list[Any] = []

    @socketio_controller("/sio/")
    class Slow:
        @on_socketio_event("slow")
        async def slow(self, conn: SocketIOConnection) -> None:
            await release.wait()

    @socketio_controller("/sio/", namespace="/chat")
    class Chat:
        @on_socketio_event("run")
        async def run(self, conn: SocketIOConnection) -> None:
            log.append(await conn.call("ask"))

    @module(controllers=[Slow, Chat])
    class AppModule: ...

    app = LaurenFactory.create(AppModule)
    await app.startup()
    peer = Peer(app, "/sio/")
    task = asyncio.create_task(peer.run())
    peer.send("40")
    peer.send("40/chat,")
    await settle()
    peer.send('42/chat,["run"]')
    for _ in range(30):
        peer.send('42["slow"]')
    peer.send('431["the other namespace"]')
    peer.send('43/chat,1["mine"]')
    await settle()
    assert log == ["mine"]
    release.set()
    peer.disconnect(1000)
    await asyncio.wait_for(task, 5)


#: The memory of what may wait on one connection, however few messages it takes.
QUEUE_LIMIT = 32 * 1024 * 1024
MEGABYTE = "x" * (1024 * 1024 - 100)


def big_note(peer: Peer, binary: bool) -> None:
    """One event of almost 1 MB."""
    if binary:
        peer.send(f'451-{peer.prefix}["note",{{"_placeholder":true,"num":0}}]')
        peer.send(MEGABYTE.encode())
    else:
        peer.event("note", MEGABYTE)


@pytest.mark.parametrize("binary", [False, True], ids=["text", "binary"])
async def test_large_events_in_front_of_the_acknowledgement_fail_the_call(
    harness: Harness, binary: bool
) -> None:
    go = asyncio.Event()

    async def script(conn: SocketIOConnection) -> None:
        try:
            await conn.call("ask", timeout=60)
        except SocketIOCallError as exc:
            harness.log.append(exc.reason)
        await go.wait()

    harness.scripts["run"] = script
    async with harness.connected(max_payload_bytes=2_000_000) as peer:
        peer.event("run")
        for _ in range(50):
            big_note(peer, binary)
        await settle()
        assert harness.log == ["too_many_events"]
        frames = 2 if binary else 1
        assert peer.inbox.qsize() >= 15 * frames  # the rest stays with the client
        go.set()
        await settle()
        assert peer.inbox.qsize() == 0  # and is read once the handler is done
        assert len(harness.log) == 52


@pytest.mark.parametrize("binary", [False, True], ids=["text", "binary"])
async def test_large_events_wait_without_a_call(harness: Harness, binary: bool) -> None:
    go = asyncio.Event()

    async def script(conn: SocketIOConnection) -> None:
        await conn.call("ask")
        await go.wait()

    harness.scripts["run"] = script
    async with harness.connected(max_payload_bytes=9_000_000) as peer:
        peer.event("run")
        await settle()
        peer.ack(1)
        await settle()
        value = "x" * 8_000_000
        for _ in range(8):
            if binary:
                peer.send(f'451-{peer.prefix}["note",{{"_placeholder":true,"num":0}}]')
                peer.send(value.encode())
            else:
                peer.event("note", value)
        await settle()
        assert peer.inbox.qsize() >= 2
        go.set()
        await settle()
        assert peer.inbox.qsize() == 0
        assert len(harness.log) == 9


@pytest.mark.parametrize("sizes", [[len(MEGABYTE)] * 30, [QUEUE_LIMIT + 1000]], ids=["many", "one"])
async def test_an_acknowledgement_behind_events_within_the_limit_arrives(
    harness: Harness, sizes: list[int]
) -> None:
    harness.scripts["run"] = ask()
    async with harness.connected() as peer:
        peer.event("run")
        await settle()
        for size in sizes:
            peer.event("note", "x" * size)
        peer.ack(1, "yes")
        await settle()
        assert harness.log[0] == "yes"
        assert [len(value) for value in harness.log[1:]] == sizes


@pytest.mark.parametrize("busy", [True, False], ids=["busy", "idle"])
@pytest.mark.parametrize(
    "message",
    ['42["note","%s"]' % ("x" * 2000), '431["%s"]' % ("é" * 600), b"x" * 2000],
    ids=["event", "ack", "binary"],
)
async def test_a_message_above_the_limit_closes_the_connection_after_the_events_before_it(
    message: str | bytes, busy: bool
) -> None:
    log: list[Any] = []
    conns: list[SocketIOConnection] = []

    class Gateway:
        @on_socketio_event("connect")
        async def hello(self, conn: SocketIOConnection) -> None:
            conns.append(conn)

        @on_socketio_event("run")
        async def run(self, conn: SocketIOConnection) -> None:
            await self.ask(conn)

        async def ask(self, conn: SocketIOConnection) -> None:
            try:
                log.append(await conn.call("ask", timeout=60))
            except SocketIOCallError as exc:
                log.append(exc.reason)

        @on_socketio_event("note")
        async def note(self, conn: SocketIOConnection, value: Any) -> None:
            log.append(value)

    gateway = socketio_controller("/sio/")(Gateway)

    @module(controllers=[gateway])
    class AppModule: ...

    app = LaurenFactory.create(AppModule, ws_limits=WsLimits(max_message_bytes=1000))
    await app.startup()
    peer = Peer(app, "/sio/")
    task = asyncio.create_task(peer.run())
    await settle()
    if busy:
        peer.event("run")
        await settle()
    else:
        asking = asyncio.create_task(Gateway().ask(conns[0]))
        await settle()
        peer.event("note", "first")  # from here on the messages are read past the frame loop
        await settle()
        log.clear()
    peer.event("note", "one")
    peer.event("note", "two")
    peer.send(message)
    peer.event("note", "late")
    try:
        await asyncio.wait({task}, timeout=3)
        assert task.done()
        assert peer.close_frames == [1009]
        assert sorted(log) == ["disconnected", "one", "two"]
    finally:
        peer.disconnect()
        await asyncio.wait({task}, timeout=3)
        if not busy:
            await asking


@pytest.mark.parametrize("count", [40, 100], ids=["large", "many"])
async def test_events_a_free_loop_can_handle_do_not_fail_the_call_of_a_task(
    harness: Harness, count: int
) -> None:
    tasks = []

    async def script(conn: SocketIOConnection) -> None:
        tasks.append(asyncio.create_task(ask()(conn)))

    harness.scripts["run"] = script
    async with harness.connected(max_payload_bytes=2_000_000) as peer:
        peer.event("run")
        await settle()
        for _ in range(count):  # they arrive at once, before the loop gets a turn
            peer.event("note", MEGABYTE if count == 40 else "small")
        peer.ack(1, "yes")
        await settle()
        assert await asyncio.wait_for(tasks[0], 5) == "yes"
        assert len(harness.log) == count + 1  # and all of them were handled


VALUES = {
    "ascii": f'"{"x" * 1_000_000}"',
    "one wide character": f'"\U0001f600{"x" * 1_000_000}"',
    "lists": f"[{'[],' * 330_000}0]",
}


@pytest.mark.parametrize("namespaces", [1, 4])
@pytest.mark.parametrize("value", VALUES.values(), ids=VALUES.keys())
async def test_the_memory_of_what_waits_is_bounded_for_the_connection(
    monkeypatch: pytest.MonkeyPatch, value: str, namespaces: int
) -> None:
    limit = 4 * 1024 * 1024
    monkeypatch.setattr("lauren.socketio._MAX_QUEUED_BYTES", limit)
    go = asyncio.Event()
    handled = []

    def gateway(namespace: str) -> Any:
        class Gateway:
            @on_socketio_event("block")
            async def block(self, conn: SocketIOConnection) -> None:
                if conn.namespace == "/":
                    await conn.call("ask")
                await go.wait()

            @on_socketio_event("note")
            async def note(self, conn: SocketIOConnection, value: Any) -> None:
                handled.append(len(value))

        return socketio_controller("/sio/", namespace=namespace, max_payload_bytes=2_000_000)(Gateway)

    names = [f"/n{i}" for i in range(namespaces)] if namespaces > 1 else ["/"]

    @module(controllers=[gateway(name) for name in names])
    class AppModule: ...

    app = LaurenFactory.create(AppModule)
    await app.startup()
    peer = Peer(app, "/sio/")
    task = asyncio.create_task(peer.run())
    prefixes = ["" if name == "/" else f"{name}," for name in names]
    try:
        for prefix in prefixes:
            peer.send(f"40{prefix}")
            await settle()
            peer.send(f'42{prefix}["block"]')
        await settle()
        if namespaces == 1:
            peer.ack(1)
            await settle()
        tracemalloc.start()
        try:
            sent = 0
            while peer.inbox.empty() and sent < 12:
                peer.send(f'42{prefixes[sent % namespaces]}["note",{value}]')
                sent += 1
                await settle()
            held = tracemalloc.get_traced_memory()[0]
        finally:
            tracemalloc.stop()
        assert held < limit + 25_000_000
        assert 2 <= sent < 10
        go.set()
        async with asyncio.timeout(20):
            while len(handled) < sent:
                await settle()
    finally:
        go.set()
        peer.disconnect()
        await asyncio.wait({task}, timeout=5)


async def test_what_a_closed_namespace_did_not_take_no_longer_counts() -> None:
    go = asyncio.Event()
    handled = []

    class Leaving:
        @on_socketio_event("block")
        async def block(self, conn: SocketIOConnection) -> None:
            await go.wait()
            await conn.disconnect()

    class Staying:
        @on_socketio_event("note")
        async def note(self, conn: SocketIOConnection, value: Any) -> None:
            handled.append(value)

    @module(
        controllers=[
            socketio_controller("/sio/", namespace="/a", max_payload_bytes=9_000_000)(Leaving),
            socketio_controller("/sio/", namespace="/b", max_payload_bytes=9_000_000)(Staying),
        ]
    )
    class AppModule: ...

    app = LaurenFactory.create(AppModule)
    await app.startup()
    peer = Peer(app, "/sio/")
    task = asyncio.create_task(peer.run())
    try:
        for text in ("40/a,", "40/b,", '42/a,["block"]'):
            peer.send(text)
            await settle()
        for _ in range(5):
            peer.send('42/a,["note","%s"]' % ("x" * 8_000_000))
        for number in range(3):
            peer.send(f'42/b,["note",{number}]')
        await settle()
        go.set()
        await settle()
        assert handled == [0, 1, 2]
        for number in (3, 4):
            peer.send(f'42/b,["note",{number}]')
        await settle()
        assert handled == [0, 1, 2, 3, 4]
    finally:
        go.set()
        peer.disconnect()
        await asyncio.wait({task}, timeout=5)


async def outcome(call: Any) -> Any:
    try:
        return await call
    except (SocketIOCallError, SocketIOCallTimeout) as exc:
        return exc.reason


async def test_the_call_of_a_task_survives_that_of_the_handler_in_front_of_it(harness: Harness) -> None:
    conns: list[SocketIOConnection] = []

    async def connected(conn: SocketIOConnection) -> None:
        conns.append(conn)

    harness.scripts["connect"] = connected
    harness.scripts["run"] = ask(timeout=60)
    async with harness.connected() as peer:
        call = asyncio.create_task(outcome(conns[0].call("ask", timeout=60)))
        await settle()
        peer.event("run")
        await settle()
        for number in range(80):
            peer.event("note", number)
        peer.ack(1, "yes")
        assert await asyncio.wait_for(call, 5) == "yes"
        assert "too_many_events" in harness.log  # the handler's own call


@pytest.mark.parametrize("count", [1, 80], ids=["free", "full"])
async def test_a_shutdown_fails_the_call_of_a_task_while_a_handler_is_busy(
    harness: Harness, count: int
) -> None:
    go = asyncio.Event()
    conns: list[SocketIOConnection] = []

    async def connected(conn: SocketIOConnection) -> None:
        conns.append(conn)

    async def slow(conn: SocketIOConnection) -> None:
        await go.wait()

    harness.scripts["connect"], harness.scripts["run"] = connected, slow
    async with harness.connected() as peer:
        call = asyncio.create_task(outcome(conns[0].call("ask", timeout=60)))
        await settle()
        peer.event("run")
        for number in range(count):
            peer.event("note", number)
        await settle()
        ending = asyncio.create_task(harness.app.shutdown())
        await settle()
        assert call.done() and call.result() == "shutdown"
        go.set()
        await asyncio.wait_for(ending, 10)


def auth_app(seen: list[Any], names: list[str], **options: Any) -> Any:
    def gateway(namespace: str) -> Any:
        class Gateway:
            @on_socketio_event("show")
            async def show(self, conn: SocketIOConnection) -> None:
                seen.append(conn.auth)

        return socketio_controller("/sio/", namespace=namespace, **options)(Gateway)

    @module(controllers=[gateway(name) for name in names])
    class AppModule: ...

    return LaurenFactory.create(AppModule)


@pytest.mark.parametrize("options", [{}, {"max_auth_bytes": 1000}], ids=["default", "own"])
@pytest.mark.parametrize("shared", [False, True], ids=["root-only", "namespaces"])
async def test_the_auth_of_a_client_is_limited(shared: bool, options: dict[str, Any]) -> None:
    limit = options.get("max_auth_bytes", 64 * 1024)
    prefix = "/a," if shared else ""
    small = '{"a":"%s"}' % ("x" * (limit - 8))
    assert len(small) == limit
    for auth, accepted in (
        (small, True),
        (small.replace("x", "xx", 1), False),
        (small.replace("x", "é", 1), False),
    ):
        seen: list[Any] = []
        app = auth_app(seen, ["/", "/a"] if shared else ["/"], **options)
        await app.startup()
        peer = Peer(app, "/sio/")
        task = asyncio.create_task(peer.run())
        await settle()
        peer.send(f"40{prefix}{auth}")
        await settle()
        peer.send(f'42{prefix}["show"]')
        await settle()
        assert bool(seen) is accepted
        errors = [m["text"] for m in peer.sent if m.get("text", "").startswith("44")]
        assert errors == (
            [] if accepted else [f'44{prefix}{{"message":"auth is too large","data":{{"code":1009}}}}']
        )
        if not accepted:
            assert peer.close_frames == ([] if shared else [1009])
        peer.disconnect()
        await asyncio.wait({task}, timeout=5)


async def test_a_handler_that_calls_again_after_too_many_events_does_not_hang(harness: Harness) -> None:
    async def twice(conn: SocketIOConnection) -> Any:
        return [await outcome(conn.call("ask", timeout=60)) for _ in range(3)]

    harness.scripts["run"] = twice
    async with harness.connected() as peer:
        peer.event("run")
        await settle()
        for number in range(80):
            peer.event("note", number)
        await settle()
        assert harness.log[0] == ["too_many_events"] * 3
        assert harness.log[-1] == 79
