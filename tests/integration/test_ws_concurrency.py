"""Concurrent frame handling: bounded in-flight work, ``$cancel``, FIFO lanes, drain on disconnect."""

from __future__ import annotations

import asyncio
import json
import logging
from collections import deque
from dataclasses import dataclass
from typing import Any

import pytest

from lauren import (
    Json,
    LaurenFactory,
    WebSocket,
    WsConcurrency,
    module,
    on_disconnect,
    on_message,
    ws_controller,
)
import lauren._ws_runtime as runtime
from lauren.testing import WsReplyError, WsTestClient


def _app(gateway: type, **kwargs: Any) -> Any:
    @module(controllers=[gateway])
    class AppModule: ...

    return LaurenFactory.create(AppModule, **kwargs)


async def _settle(turns: int = 25) -> None:
    """Let every ready task run; no wall-clock involved."""
    for _ in range(turns):
        await asyncio.sleep(0)


async def _frame(ws: Any) -> dict[str, Any]:
    return await asyncio.wait_for(ws.receive_json(), timeout=5)


@dataclass
class Named:
    name: str


class Probe:
    """What the gateway's handlers did, in order; gates are opened by the test."""

    def __init__(self) -> None:
        self.log: list[str] = []
        self.gates: dict[str, asyncio.Event] = {}
        self.running = 0
        self.peak = 0

    def gate(self, name: str) -> asyncio.Event:
        return self.gates.setdefault(name, asyncio.Event())


def _make(probe: Probe, concurrency: WsConcurrency | None, **options: Any) -> type:
    @ws_controller("/c", concurrency=concurrency, **options)
    class Gateway:
        @on_message("block")
        async def block(self, body: Json[Named]) -> dict:
            name = body.name
            probe.log.append(f"start:{name}")
            probe.running += 1
            probe.peak = max(probe.peak, probe.running)
            try:
                await probe.gate(name).wait()
            except asyncio.CancelledError:
                probe.log.append(f"cancelled:{name}")
                raise
            finally:
                probe.running -= 1
            probe.log.append(f"end:{name}")
            return {"name": name}

        @on_message("quick")
        async def quick(self) -> str:
            probe.log.append("quick")
            return "done"

        @on_message("silent", reply="never")
        async def silent(self, body: Json[Named]) -> None:
            probe.log.append(f"start:{body.name}")
            await probe.gate(body.name).wait()

        @on_message("fail")
        async def fail(self) -> None:
            raise RuntimeError("nope")

        @on_message("__binary__")
        async def blob(self, data: bytes) -> int:
            return len(data)

        @on_disconnect
        async def gone(self) -> None:
            probe.log.append("disconnect")

    return Gateway


async def _replies(ws: Any, count: int) -> dict[Any, dict[str, Any]]:
    out: dict[Any, dict[str, Any]] = {}
    for _ in range(count):
        frame = await _frame(ws)
        out[frame["ref"]] = frame
    return out


# ---------------------------------------------------------------------------
# Sequential by default
# ---------------------------------------------------------------------------


async def test_without_concurrency_a_slow_frame_blocks_the_next_one() -> None:
    probe = Probe()
    async with WsTestClient(_app(_make(probe, None))).connect("/c") as ws:
        await ws.send_event("block", {"name": "a"}, ref="a")
        await ws.send_event("quick", ref="q")
        await _settle()

        assert probe.log == ["start:a"]  # ``quick`` is not even read yet
        probe.gate("a").set()
        replies = await _replies(ws, 2)

    assert probe.log == ["start:a", "end:a", "quick", "disconnect"]
    assert set(replies) == {"a", "q"}


async def test_max_in_flight_one_keeps_the_sequential_loop() -> None:
    probe = Probe()
    gateway = _make(probe, WsConcurrency(max_in_flight=1))
    async with WsTestClient(_app(gateway)).connect("/c") as ws:
        await ws.send_event("block", {"name": "a"}, ref="a")
        await ws.send_event("quick", ref="q")
        await _settle()

        assert probe.log == ["start:a"]
        probe.gate("a").set()
        await _replies(ws, 2)


# ---------------------------------------------------------------------------
# Concurrent frames
# ---------------------------------------------------------------------------


async def test_frames_run_concurrently_and_replies_follow_completion_not_arrival() -> None:
    probe = Probe()
    async with WsTestClient(_app(_make(probe, WsConcurrency(max_in_flight=4)))).connect("/c") as ws:
        await ws.send_event("block", {"name": "slow"}, ref="slow")
        await ws.send_event("quick", ref="q")

        first = await _frame(ws)  # the quick frame overtakes the blocked one
        probe.gate("slow").set()
        second = await _frame(ws)

    assert (first["ref"], first["data"]) == ("q", "done")
    assert (second["ref"], second["data"]) == ("slow", {"name": "slow"})


async def test_no_more_than_max_in_flight_frames_run_at_once() -> None:
    probe = Probe()
    async with WsTestClient(_app(_make(probe, WsConcurrency(max_in_flight=2)))).connect("/c") as ws:
        for name in "abc":
            await ws.send_event("block", {"name": name}, ref=name)
        await _settle()

        assert (probe.running, sorted(probe.log)) == (2, ["start:a", "start:b"])
        probe.gate("a").set()
        await _settle()
        assert sorted(probe.log) == ["end:a", "start:a", "start:b", "start:c"]
        probe.gate("b").set()
        probe.gate("c").set()
        await _replies(ws, 3)

    assert probe.peak == 2


async def test_the_reader_stops_reading_when_the_limit_is_reached() -> None:
    probe = Probe()
    names = "abcdefgh"
    async with WsTestClient(_app(_make(probe, WsConcurrency(max_in_flight=2)))).connect("/c") as ws:
        for name in names:
            await ws.send_event("block", {"name": name}, ref=name)
        await _settle(100)

        # a, b run; c waits for a slot; d, e fill the lookahead queue; f is held by the blocked
        # reader. g and h are still in the transport: nothing is buffered without bound.
        assert probe.running == 2
        assert ws._to_server.qsize() == 2

        for name in names:
            probe.gate(name).set()
        replies = await _replies(ws, len(names))

    assert set(replies) == set(names)


async def test_concurrent_errors_are_reported_per_frame() -> None:
    probe = Probe()
    async with WsTestClient(_app(_make(probe, WsConcurrency(max_in_flight=3)))).connect("/c") as ws:
        await ws.send_event("block", {"name": "a"}, ref="a")
        await ws.send_event("fail", ref="f")

        failed = await _frame(ws)
        probe.gate("a").set()
        ok = await _frame(ws)

    assert (failed["ref"], failed["ok"], failed["error"]["code"]) == ("f", False, "internal_error")
    assert (ok["ref"], ok["ok"]) == ("a", True)


async def test_decode_errors_and_binary_frames_work_under_concurrency() -> None:
    probe = Probe()
    async with WsTestClient(_app(_make(probe, WsConcurrency(max_in_flight=2)))).connect("/c") as ws:
        await ws.send_text("{not json")
        malformed = await _frame(ws)
        await ws.send_bytes(b"12345")
        await ws.send_text("{}")  # a frame without an event: also an uncorrelated error
        missing = await _frame(ws)

    assert malformed["error"]["code"] == "websocket_validation_error"
    assert missing["error"]["code"] == "websocket_validation_error"


async def test_binary_frames_are_handled_concurrently_too() -> None:
    probe = Probe()
    async with WsTestClient(_app(_make(probe, WsConcurrency(max_in_flight=2)))).connect("/c") as ws:
        await ws.send_bytes(b"12345")
        await ws.send_event("quick", ref="q")

        reply = await _frame(ws)

    assert reply["ref"] == "q"  # ``__binary__`` replies only when asked to


async def test_sends_are_serialised_only_when_frames_run_concurrently() -> None:
    seen: dict[str, Any] = {}

    def gateway(path: str, concurrency: WsConcurrency | None) -> type:
        @ws_controller(path, concurrency=concurrency)
        class Gateway:
            @on_message("peek")
            async def peek(self, ws: WebSocket) -> None:
                seen[path] = ws._send_lock

        return Gateway

    @module(controllers=[gateway("/seq", None), gateway("/par", WsConcurrency(max_in_flight=2))])
    class AppModule: ...

    app = LaurenFactory.create(AppModule)
    for path in ("/seq", "/par"):
        async with WsTestClient(app).connect(path) as ws:
            await ws.request("peek")

    assert seen["/seq"] is None
    assert isinstance(seen["/par"], asyncio.Lock)


# ---------------------------------------------------------------------------
# $cancel
# ---------------------------------------------------------------------------


async def test_cancel_reaches_the_in_flight_handler_and_answers_cancelled() -> None:
    probe = Probe()
    async with WsTestClient(_app(_make(probe, WsConcurrency(max_in_flight=2)))).connect("/c") as ws:
        await ws.send_event("block", {"name": "gen"}, ref="17")
        await _settle()
        await ws.cancel("17")

        reply = await _frame(ws)

    assert probe.log[:2] == ["start:gen", "cancelled:gen"]
    assert reply == {
        "event": "block",
        "ref": "17",
        "ok": False,
        "error": {"code": "cancelled", "message": "the frame was cancelled", "detail": {"event": "block"}},
    }


async def test_request_raises_for_a_cancelled_frame() -> None:
    probe = Probe()
    async with WsTestClient(_app(_make(probe, WsConcurrency(max_in_flight=2)))).connect("/c") as ws:
        pending = asyncio.ensure_future(ws.request("block", {"name": "x"}, ref="9"))
        await _settle()
        await ws.cancel("9")

        with pytest.raises(WsReplyError) as caught:
            await pending

    assert caught.value.code == "cancelled"


async def test_a_cancel_frees_its_slot_for_the_next_frame() -> None:
    probe = Probe()
    async with WsTestClient(_app(_make(probe, WsConcurrency(max_in_flight=2)))).connect("/c") as ws:
        await ws.send_event("block", {"name": "a"}, ref="a")
        await ws.send_event("block", {"name": "b"}, ref="b")
        await ws.send_event("block", {"name": "c"}, ref="c")
        await _settle()
        assert probe.running == 2
        await ws.cancel("a")
        await _settle()

        assert "start:c" in probe.log
        probe.gate("b").set()
        probe.gate("c").set()
        replies = await _replies(ws, 3)

    assert replies["a"]["error"]["code"] == "cancelled"
    assert replies["b"]["ok"] and replies["c"]["ok"]


async def test_cancelling_an_unknown_ref_is_ignored() -> None:
    probe = Probe()
    async with WsTestClient(_app(_make(probe, WsConcurrency(max_in_flight=2)))).connect("/c") as ws:
        await ws.cancel("nobody")
        await ws.cancel(12345)

        assert await ws.request("quick") == "done"


async def test_a_queued_frame_can_be_cancelled_before_it_starts() -> None:
    probe = Probe()
    async with WsTestClient(_app(_make(probe, WsConcurrency(max_in_flight=2)))).connect("/c") as ws:
        for name in ("a", "b", "c"):
            await ws.send_event("block", {"name": name}, ref=name)
        await _settle()
        await ws.cancel("c")  # waiting for a slot, never started
        await _settle()
        probe.gate("a").set()
        probe.gate("b").set()

        replies = await _replies(ws, 3)

    assert replies["c"]["error"]["code"] == "cancelled"
    assert "start:c" not in probe.log
    assert replies["a"]["ok"] and replies["b"]["ok"]


async def test_a_cancelled_reply_never_frame_sends_nothing() -> None:
    probe = Probe()
    async with WsTestClient(_app(_make(probe, WsConcurrency(max_in_flight=2)))).connect("/c") as ws:
        await ws.send_event("silent", {"name": "s"}, ref="s")
        await _settle()
        await ws.cancel("s")
        await _settle()

        assert await ws.request("quick") == "done"  # the next frame the client sees is its own reply


async def test_cancel_without_concurrency_is_ignored() -> None:
    probe = Probe()
    async with WsTestClient(_app(_make(probe, None))).connect("/c") as ws:
        await ws.cancel("1")

        assert await ws.request("quick") == "done"


# ---------------------------------------------------------------------------
# Ordered lanes
# ---------------------------------------------------------------------------


async def test_ordered_events_run_one_at_a_time_in_arrival_order() -> None:
    probe = Probe()
    concurrency = WsConcurrency(max_in_flight=4, ordered=("block",))
    async with WsTestClient(_app(_make(probe, concurrency))).connect("/c") as ws:
        await ws.send_event("block", {"name": "1"}, ref="1")
        await ws.send_event("block", {"name": "2"}, ref="2")
        await ws.send_event("block", {"name": "3"}, ref="3")
        await ws.send_event("quick", ref="q")
        await _settle()

        assert probe.log == ["start:1", "quick"]  # 2 and 3 wait for their lane; ``quick`` is free
        probe.gate("1").set()
        await _settle()
        assert probe.log[-2:] == ["end:1", "start:2"]
        probe.gate("2").set()
        probe.gate("3").set()
        await _replies(ws, 4)

    assert [entry for entry in probe.log if entry.startswith("start:")] == ["start:1", "start:2", "start:3"]
    assert probe.peak == 1


async def test_an_ordering_key_makes_one_lane_per_key() -> None:
    probe = Probe()

    def room(event: str, data: Any) -> Any:
        return data["name"][0] if event == "block" else None  # "a1", "a2" share room "a"

    concurrency = WsConcurrency(max_in_flight=4, ordering_key=room)
    async with WsTestClient(_app(_make(probe, concurrency))).connect("/c") as ws:
        for name in ("a1", "a2", "b1"):
            await ws.send_event("block", {"name": name}, ref=name)
        await _settle()

        assert sorted(probe.log) == ["start:a1", "start:b1"]  # a2 waits for a1, b1 does not
        probe.gate("a1").set()
        probe.gate("a2").set()
        probe.gate("b1").set()
        await _replies(ws, 3)


async def test_a_failing_ordering_key_answers_that_frame_with_an_error() -> None:
    probe = Probe()

    def broken(event: str, data: Any) -> Any:
        raise KeyError("no lane")

    concurrency = WsConcurrency(max_in_flight=2, ordering_key=broken)
    async with WsTestClient(_app(_make(probe, concurrency))).connect("/c") as ws:
        await ws.send_event("quick", ref="q")

        frame = await _frame(ws)

    assert set(frame) == {"error"}  # reported like any frame failure, never silently dropped


# ---------------------------------------------------------------------------
# Disconnect
# ---------------------------------------------------------------------------


async def test_disconnect_cancels_in_flight_frames_before_on_disconnect_runs() -> None:
    probe = Probe()
    async with WsTestClient(_app(_make(probe, WsConcurrency(max_in_flight=3)))).connect("/c") as ws:
        await ws.send_event("block", {"name": "a"}, ref="a")
        await ws.send_event("block", {"name": "b"}, ref="b")
        await _settle()

    assert probe.log[:2] == ["start:a", "start:b"]
    assert sorted(probe.log[2:4]) == ["cancelled:a", "cancelled:b"]
    assert probe.log[-1] == "disconnect"


async def test_a_handler_that_ignores_cancellation_is_abandoned_after_the_drain_timeout(
    caplog: pytest.LogCaptureFixture,
) -> None:
    release = asyncio.Event()
    log: list[str] = []

    @ws_controller("/stubborn", concurrency=WsConcurrency(max_in_flight=2, drain_timeout=0.05))
    class Gateway:
        @on_message("stuck")
        async def stuck(self) -> None:
            while not release.is_set():
                try:
                    await release.wait()
                except asyncio.CancelledError:
                    log.append("ignored")

        @on_disconnect
        async def gone(self) -> None:
            log.append("disconnect")

    with caplog.at_level(logging.WARNING, logger="lauren"):
        async with WsTestClient(_app(Gateway)).connect("/stubborn") as ws:
            await ws.send_event("stuck", ref="1")
            await _settle()
        release.set()
        await _settle()

    assert log == ["ignored", "disconnect"]
    assert any("ignored cancellation" in record.getMessage() for record in caplog.records)


# ---------------------------------------------------------------------------
# Frames that arrive together, and every way the connection can end around them
# ---------------------------------------------------------------------------


@pytest.fixture(params=["default", "scheduled"])
async def task_start(request: pytest.FixtureRequest) -> Any:
    """Tasks start at once where Python can (3.12+); ``scheduled`` is Python 3.11, or an app's own factory."""
    loop = asyncio.get_running_loop()
    before = loop.get_task_factory()
    if request.param == "scheduled":
        loop.set_task_factory(lambda loop, coro, **options: asyncio.Task(coro, loop=loop, **options))
    yield request.param
    loop.set_task_factory(before)


class Peer:
    """An ASGI peer whose frames are all there already: ``receive`` never waits until they are read."""

    def __init__(self, frames: list[dict[str, Any]]) -> None:
        self.incoming: list[dict[str, Any]] = [
            {"type": "websocket.connect"},
            *({"type": "websocket.receive", "text": json.dumps(frame)} for frame in frames),
        ]
        self.read = 0
        self.leave = asyncio.Event()
        self.sent: list[dict[str, Any]] = []
        self.broken: Exception | None = None

    async def receive(self) -> dict[str, Any]:
        if self.read < len(self.incoming):
            self.read += 1
            return self.incoming[self.read - 1]
        await self.leave.wait()
        return {"type": "websocket.disconnect", "code": 1001}

    async def send(self, message: dict[str, Any]) -> None:
        if self.broken is not None and message["type"] == "websocket.send":
            raise self.broken
        self.sent.append(message)

    @property
    def replies(self) -> list[dict[str, Any]]:
        return [json.loads(m["text"]) for m in self.sent if m["type"] == "websocket.send"]

    def connect(self, app: Any, path: str = "/c") -> asyncio.Task[None]:
        scope = {
            "type": "websocket",
            "path": path,
            "raw_path": path.encode(),
            "query_string": b"",
            "headers": [],
            "subprotocols": [],
        }
        return asyncio.ensure_future(app(scope, self.receive, self.send))


def _block(name: str) -> dict[str, Any]:
    return {"event": "block", "ref": name, "data": {"name": name}}


async def _end(peer: Peer, connection: asyncio.Task[None]) -> None:
    peer.leave.set()
    await asyncio.wait_for(connection, timeout=5)


async def test_a_burst_of_quick_frames_is_answered_once_each_in_order(task_start: str) -> None:
    probe = Probe()
    peer = Peer([{"event": "quick", "ref": n} for n in range(200)])
    connection = peer.connect(_app(_make(probe, WsConcurrency(max_in_flight=3, ordered=("quick",)))))
    await _settle(2000)
    await _end(peer, connection)

    assert [reply["ref"] for reply in peer.replies] == list(range(200))


async def test_quick_frames_behind_blocked_ones_keep_their_order(task_start: str) -> None:
    probe = Probe()
    quick = [{"event": "quick", "ref": n} for n in range(20)]
    peer = Peer([_block("a"), _block("b"), *quick])
    connection = peer.connect(_app(_make(probe, WsConcurrency(max_in_flight=2))))
    await _settle()
    # Two run, three wait, and the reader holds one more: it reads no further.
    assert probe.log == ["start:a", "start:b"] and peer.read == 1 + 6

    probe.gate("a").set()  # one slot is enough for all the others
    await _settle(500)
    assert [reply["ref"] for reply in peer.replies] == ["a", *range(20)] and probe.peak == 2
    probe.gate("b").set()
    await _settle()
    await _end(peer, connection)

    assert peer.replies[-1]["ref"] == "b" and peer.replies[-1]["ok"]


async def test_a_cancel_right_behind_its_frame_gets_exactly_one_answer(task_start: str) -> None:
    probe = Probe()
    peer = Peer([_block("a"), {"event": "$cancel", "ref": "a"}, _block("b")])
    connection = peer.connect(_app(_make(probe, WsConcurrency(max_in_flight=2))))
    await _settle()
    assert [(r["ref"], r["error"]["code"]) for r in peer.replies] == [("a", "cancelled")]
    probe.gate("b").set()
    await _settle()
    await _end(peer, connection)

    assert [r["ref"] for r in peer.replies] == ["a", "b"] and "end:a" not in probe.log


async def test_a_ref_can_be_used_again_after_its_frame_was_cancelled(task_start: str) -> None:
    probe = Probe()
    async with WsTestClient(_app(_make(probe, WsConcurrency(max_in_flight=2)))).connect("/c") as ws:
        for _ in range(2):
            await ws.send_event("block", {"name": "a"}, ref="a")
            await _settle()
            await ws.cancel("a")
            assert (await _frame(ws))["error"]["code"] == "cancelled"
        probe.gate("a").set()
        await ws.send_event("block", {"name": "a"}, ref="a")
        assert (await _frame(ws))["ok"]


@pytest.mark.parametrize("ending", ["peer leaves", "server task is cancelled", "socket breaks"])
async def test_however_a_connection_ends_running_frames_are_cancelled_and_waiting_ones_dropped(
    task_start: str, ending: str
) -> None:
    probe = Probe()
    names = ["a", "b", "c", "d", "e", "f"]
    peer = Peer([_block(name) for name in names])
    others = asyncio.all_tasks()
    connection = peer.connect(_app(_make(probe, WsConcurrency(max_in_flight=2))))
    await _settle()
    assert probe.log == ["start:a", "start:b"]

    if ending == "socket breaks":
        peer.broken = ConnectionError("gone")
        for name in names:
            probe.gate(name).set()
        await _settle(100)
        assert peer.replies == []
        await _end(peer, connection)
    else:
        if ending == "server task is cancelled":
            connection.cancel()
        else:
            peer.incoming = peer.incoming[: peer.read]
            probe.gate("a").set()  # room for the reader, which then sees the disconnect
            peer.leave.set()
        await asyncio.wait({connection}, timeout=5)
        assert connection.done()
        started = [entry for entry in probe.log if entry.startswith("start:")]
        ended = [entry for entry in probe.log if entry.startswith(("cancelled:", "end:"))]
        assert len(started) == len(ended) <= 3

    assert probe.log[-1] == "disconnect" and probe.log.count("disconnect") == 1 and probe.running == 0
    await _settle()
    assert asyncio.all_tasks() <= others | {connection}


async def test_a_handler_that_closes_the_connection_ends_the_others(task_start: str) -> None:
    log: list[str] = []

    @ws_controller("/bye", concurrency=WsConcurrency(max_in_flight=2))
    class Gateway:
        @on_message("wait")
        async def wait(self) -> None:
            try:
                await asyncio.Event().wait()
            except asyncio.CancelledError:
                log.append("cancelled")
                raise

        @on_message("bye")
        async def bye(self, ws: WebSocket) -> None:
            await ws.close(code=4000, reason="bye")

        @on_disconnect
        async def gone(self) -> None:
            log.append("disconnect")

    peer = Peer([{"event": "wait"}, {"event": "bye"}, {"event": "wait"}, {"event": "wait"}])
    connection = peer.connect(_app(Gateway), "/bye")
    await _settle()
    await _end(peer, connection)

    assert [m["code"] for m in peer.sent if m["type"] == "websocket.close"] == [4000]
    assert log[-1] == "disconnect" and set(log[:-1]) == {"cancelled"}


# ---------------------------------------------------------------------------
# What a client can make the runner remember
# ---------------------------------------------------------------------------


@pytest.fixture
def runners(monkeypatch: pytest.MonkeyPatch) -> list[Any]:
    """The frame runners of the connections opened by the test."""
    made: list[Any] = []

    class Recorded(runtime._FrameRunner):
        def __init__(self, *args: Any) -> None:
            super().__init__(*args)
            made.append(self)

    monkeypatch.setattr(runtime, "_FrameRunner", Recorded)
    return made


def _by_name(limit: int) -> WsConcurrency:
    return WsConcurrency(max_in_flight=limit, ordering_key=lambda event, data: data["name"][0])


def _held(runner: Any) -> dict[str, int]:
    return {
        name: len(value)
        for name, value in vars(runner).items()
        if isinstance(value, (dict, set, deque)) and value
    }


async def test_a_lane_is_forgotten_once_no_frame_uses_it(task_start: str, runners: list[Any]) -> None:
    probe = Probe()
    concurrency = WsConcurrency(max_in_flight=4, ordering_key=lambda event, data: data["n"])
    frames = [{"event": "quick", "ref": n, "data": {"n": n}} for n in range(300)]
    # A cancel of a ref nobody uses must not be remembered either.
    frames += [{"event": "$cancel", "ref": f"unknown-{n}"} for n in range(300)]
    peer = Peer(frames)
    connection = peer.connect(_app(_make(probe, concurrency)))
    await _settle(3000)
    held = _held(runners[0])
    await _end(peer, connection)

    assert len(peer.replies) == 300 and held == {}


async def test_frames_that_fail_or_are_cancelled_while_waiting_leave_no_lane(
    task_start: str, runners: list[Any]
) -> None:
    probe = Probe()
    waiting = [f"a{n}" for n in range(1, 4)]
    peer = Peer(
        [_block("a0"), *map(_block, waiting), *({"event": "$cancel", "ref": name} for name in waiting)]
    )
    connection = peer.connect(_app(_make(probe, _by_name(5))))
    await _settle()
    assert [reply["error"]["code"] for reply in peer.replies] == ["cancelled"] * 3
    assert probe.log == ["start:a0"] and len(runners[0]._lanes) == 1  # still held

    peer.incoming.append(
        {"type": "websocket.receive", "text": json.dumps({"event": "fail", "data": {"name": "b"}})}
    )
    probe.gate("a0").set()
    peer.leave.set()
    await asyncio.wait_for(connection, timeout=5)

    assert runners[0]._lanes == {}


async def test_a_frame_that_arrives_as_its_lane_empties_still_runs_after_the_last_one(
    task_start: str, runners: list[Any]
) -> None:
    for turns in range(12):  # the next frame arrives a little later each time
        probe = Probe()
        async with WsTestClient(_app(_make(probe, _by_name(4)))).connect("/c") as ws:
            await ws.send_event("block", {"name": "a0"}, ref="a0")
            await ws.send_event("block", {"name": "a1"}, ref="a1")
            await _settle()
            probe.gate("a0").set()
            probe.gate("a1").set()
            await _settle(turns)
            await ws.send_event("block", {"name": "a2"}, ref="a2")
            await ws.send_event("block", {"name": "a3"}, ref="a3")
            await _settle()
            probe.gate("a2").set()
            probe.gate("a3").set()
            await _replies(ws, 4)
            await _settle()
            assert _held(runners[-1]) == {}

        assert probe.peak == 1
        assert probe.log[:-1] == [f"{what}:a{n}" for n in range(4) for what in ("start", "end")]


async def test_cancelling_a_reused_ref_reaches_one_frame_and_every_frame_is_answered(
    task_start: str, runners: list[Any]
) -> None:
    release = asyncio.Event()
    log: list[str] = []

    @ws_controller("/reuse", concurrency=WsConcurrency(max_in_flight=2))
    class Gateway:
        @on_message("slow")
        async def slow(self) -> None:
            try:
                await asyncio.Event().wait()
            except asyncio.CancelledError:
                await release.wait()  # cleaning up takes a while
                raise

        @on_message("other")
        async def other(self) -> None:
            await other_done.wait()

        @on_message("fast")
        async def fast(self) -> str:
            log.append("fast")
            return "done"

    other_done = asyncio.Event()
    async with WsTestClient(_app(Gateway)).connect("/reuse") as ws:
        await ws.send_event("slow", ref="x")
        await ws.send_event("other", ref="o")
        await ws.send_event("fast", ref="x")  # the same ref, waiting for a slot
        await _settle()
        await ws.cancel("x")
        await _settle()
        other_done.set()  # its slot goes to the waiting frame while the first ``x`` still cleans up
        await _settle()
        release.set()
        replies = [await _frame(ws) for _ in range(3)]
        await _settle()
        held = _held(runners[0])

    assert [(r["event"], r["ref"], r["ok"]) for r in replies] == [
        ("other", "o", True),
        ("fast", "x", True),
        ("slow", "x", False),
    ]
    assert log == ["fast"] and held == {}


# ---------------------------------------------------------------------------
# Configuration
# ---------------------------------------------------------------------------


def test_the_effective_concurrency_is_part_of_the_compiled_gateway() -> None:
    policy = WsConcurrency(max_in_flight=3, ordered=("a", "b"))

    app = _app(_make(Probe(), policy))

    assert next(iter(app._ws_gateways.values())).concurrency is policy
