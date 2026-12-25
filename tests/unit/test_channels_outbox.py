"""The writer of one connection: every frame gets the full ``send_timeout``, whichever timer watches it.

The loop's clock is moved by hand, so nothing here depends on how fast the machine is.
"""

from __future__ import annotations

import asyncio
from typing import Any

import pytest

from lauren._channels._outbox import Outbox

TIMEOUT = 1000.0


class Socket:
    """The part of ``WebSocket`` an outbox uses; while ``stuck`` the peer takes a frame per ``take()``."""

    connection_id = "c1"
    connection_state = "open"
    connected = True

    def __init__(self, *, stuck: bool = False) -> None:
        self.stuck = stuck
        self.taken = asyncio.Event()
        self.sent: list[Any] = []
        self.aborted: list[int] = []
        self.error: Exception | None = None

    async def send_frame(self, frame: Any) -> None:
        if self.error is not None:
            raise self.error
        if self.stuck:
            await self.taken.wait()
            self.taken.clear()
        self.sent.append(frame)

    async def _abort(self, code: int, reason: str) -> None:
        self.aborted.append(code)
        self.connected = False


async def settle() -> None:
    for _ in range(10):
        await asyncio.sleep(0)


class Clock:
    def __init__(self, monkeypatch: pytest.MonkeyPatch) -> None:
        self.ahead = 0.0
        loop = asyncio.get_running_loop()
        real = loop.time
        monkeypatch.setattr(loop, "time", lambda: real() + self.ahead)

    async def advance(self, seconds: float) -> None:
        self.ahead += seconds
        await settle()


@pytest.fixture
async def clock(monkeypatch: pytest.MonkeyPatch) -> Clock:
    return Clock(monkeypatch)


def _outbox(ws: Any, *, size: int = 100, policy: str = "drop_oldest") -> Outbox:
    return Outbox(ws, size=size, policy=policy, send_timeout=TIMEOUT, lagged=lambda count: f"lagged {count}")


async def test_the_deadline_is_per_frame_not_per_burst(clock: Clock) -> None:
    ws = Socket(stuck=True)
    outbox = _outbox(ws)
    for number in range(6):
        outbox.put(str(number))
    await settle()

    for _ in range(6):  # 2.4 timeouts in total, each frame well within its own
        await clock.advance(TIMEOUT * 0.4)
        ws.taken.set()
        await settle()

    assert ws.sent == [str(number) for number in range(6)] and ws.aborted == []


async def test_a_frame_started_under_an_older_timer_still_gets_its_whole_timeout(clock: Clock) -> None:
    ws = Socket()
    outbox = _outbox(ws)
    outbox.put("first")
    await settle()
    await clock.advance(TIMEOUT * 0.7)
    ws.stuck = True
    outbox.put("stuck")
    await settle()

    await clock.advance(TIMEOUT * 0.9)  # the first frame's timer is due, the second frame is not
    assert ws.aborted == []
    await clock.advance(TIMEOUT * 0.2)

    assert ws.sent == ["first"] and ws.aborted == [1013]
    assert outbox.put("late") is False


async def test_an_idle_or_closed_outbox_keeps_no_timer(clock: Clock) -> None:
    ws = Socket()
    outbox = _outbox(ws)
    outbox.put("one")
    await settle()
    await clock.advance(TIMEOUT * 1.5)
    assert outbox._watchdog is None and ws.aborted == []

    outbox.put("two")
    await settle()
    assert outbox._watchdog is not None
    await outbox.aclose()

    assert outbox._watchdog is None and ws.sent == ["one", "two"]


async def test_closing_while_a_frame_is_stuck_is_a_cancellation_not_a_timeout() -> None:
    ws = Socket(stuck=True)
    outbox = _outbox(ws)
    outbox.put("stuck")
    await settle()
    writer = outbox._task
    assert writer is not None

    await outbox.aclose()

    assert writer.cancelled() and ws.aborted == []


async def test_a_close_that_races_the_deadline_wins() -> None:
    ws = Socket(stuck=True)
    outbox = _outbox(ws)
    outbox.put("stuck")
    await settle()
    writer = outbox._task
    assert writer is not None

    outbox._deadline = 0.0  # overdue
    outbox._check_deadline()
    await outbox.aclose()

    assert writer.cancelled() and ws.aborted == []


async def test_an_overflow_under_the_close_policy_ends_the_stuck_writer_once(clock: Clock) -> None:
    ws = Socket(stuck=True)
    outbox = _outbox(ws, size=1, policy="close")
    outbox.put("stuck")
    await settle()
    assert outbox.put("queued") is True
    assert outbox.put("overflow") is False

    await clock.advance(TIMEOUT * 1.5)

    assert ws.aborted == [1013] and ws.sent == []


async def test_a_send_that_fails_stops_delivery_without_closing_and_one_that_times_out_closes() -> None:
    for error, aborted in ((ConnectionError("gone"), []), (TimeoutError(), [1013])):
        ws = Socket()
        ws.error = error
        outbox = _outbox(ws)
        outbox.put("one")
        await settle()
        assert ws.aborted == aborted and outbox.put("two") is False
        assert outbox._watchdog is None
