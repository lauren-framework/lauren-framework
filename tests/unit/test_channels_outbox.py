"""The writer of one connection: every frame gets the full ``send_timeout``, whichever timer watches it."""

from __future__ import annotations

import asyncio
from typing import Any

from lauren._channels._outbox import Outbox

TIMEOUT = 0.05


class Socket:
    """The part of ``WebSocket`` an outbox uses; ``delay`` is how long the peer takes per frame."""

    connection_id = "c1"
    connection_state = "open"
    connected = True

    def __init__(self, delay: float = 0.0) -> None:
        self.delay = delay
        self.sent: list[Any] = []
        self.aborted: list[int] = []
        self.error: Exception | None = None

    async def send_frame(self, frame: Any) -> None:
        if self.error is not None:
            raise self.error
        await asyncio.sleep(self.delay)
        self.sent.append(frame)

    async def _abort(self, code: int, reason: str) -> None:
        self.aborted.append(code)
        self.connected = False


def _outbox(ws: Any, *, size: int = 100, policy: str = "drop_oldest") -> Outbox:
    return Outbox(ws, size=size, policy=policy, send_timeout=TIMEOUT, lagged=lambda count: f"lagged {count}")


async def _idle(outbox: Outbox) -> None:
    while outbox._task is not None:
        await asyncio.sleep(0.001)


async def test_the_deadline_is_per_frame_not_per_burst() -> None:
    ws = Socket(delay=TIMEOUT * 0.4)
    outbox = _outbox(ws)
    for number in range(6):  # 2.4 timeouts in total, each frame well within its own
        outbox.put(str(number))

    await asyncio.wait_for(_idle(outbox), 2)

    assert ws.sent == [str(number) for number in range(6)] and ws.aborted == []


async def test_a_frame_started_under_an_older_timer_still_gets_its_whole_timeout() -> None:
    ws = Socket()
    outbox = _outbox(ws)
    outbox.put("first")
    await _idle(outbox)
    await asyncio.sleep(TIMEOUT * 0.7)
    ws.delay = 60
    loop = asyncio.get_running_loop()
    started = loop.time()
    outbox.put("stuck")

    while not ws.aborted:
        await asyncio.sleep(0.001)

    assert loop.time() - started >= TIMEOUT * 0.95
    assert ws.sent == ["first"] and ws.aborted == [1013]
    assert outbox.put("late") is False


async def test_an_idle_or_closed_outbox_keeps_no_timer() -> None:
    ws = Socket()
    outbox = _outbox(ws)
    outbox.put("one")
    await _idle(outbox)
    await asyncio.sleep(TIMEOUT * 1.5)
    assert outbox._watchdog is None and ws.aborted == []

    outbox.put("two")
    await _idle(outbox)
    await outbox.aclose()

    assert outbox._watchdog is None and ws.sent == ["one", "two"]


async def test_closing_while_a_frame_is_stuck_is_a_cancellation_not_a_timeout() -> None:
    ws = Socket(delay=60)
    outbox = _outbox(ws)
    outbox.put("stuck")
    await asyncio.sleep(0)
    writer = outbox._task
    assert writer is not None

    await outbox.aclose()

    assert writer.cancelled() and ws.aborted == []


async def test_a_close_that_races_the_deadline_wins() -> None:
    ws = Socket(delay=60)
    outbox = _outbox(ws)
    outbox.put("stuck")
    await asyncio.sleep(0)
    writer = outbox._task
    assert writer is not None

    outbox._deadline = 0.0  # overdue
    outbox._check_deadline()
    await outbox.aclose()

    assert writer.cancelled() and ws.aborted == []


async def test_an_overflow_under_the_close_policy_ends_the_stuck_writer_once() -> None:
    ws = Socket(delay=60)
    outbox = _outbox(ws, size=1, policy="close")
    outbox.put("stuck")
    await asyncio.sleep(0)
    assert outbox.put("queued") is True
    assert outbox.put("overflow") is False

    await asyncio.sleep(TIMEOUT * 1.5)

    assert ws.aborted == [1013] and ws.sent == []


async def test_a_send_that_fails_stops_delivery_without_closing_and_one_that_times_out_closes() -> None:
    for error, aborted in ((ConnectionError("gone"), []), (TimeoutError(), [1013])):
        ws = Socket()
        ws.error = error
        outbox = _outbox(ws)
        outbox.put("one")
        await _idle(outbox)
        assert ws.aborted == aborted and outbox.put("two") is False
        assert outbox._watchdog is None
