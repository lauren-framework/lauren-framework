"""The writer of one connection: every frame gets the full ``send_timeout``, whichever timer watches it.

The loop's clock is moved by hand, so nothing here depends on how fast the machine is.
"""

from __future__ import annotations

import asyncio
import contextvars
import sys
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
        error = self.error
        if error is not None:
            raise error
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


# -- When the writer runs ----------------------------------------------------------------------------


def _plain_factory(loop: Any, coro: Any, **options: Any) -> Any:
    return asyncio.Task(coro, loop=loop, **options)


@pytest.fixture(
    params=[
        "default",
        "plain factory",
        pytest.param(
            "eager factory",
            marks=pytest.mark.skipif(sys.version_info < (3, 12), reason="eager tasks need Python 3.12"),
        ),
    ]
)
async def task_factory(request: pytest.FixtureRequest) -> Any:
    """Every way a task can start: at once where Python can, on the loop's next turn, and an app's own."""
    loop = asyncio.get_running_loop()
    before = loop.get_task_factory()
    if request.param != "default":
        plain = request.param == "plain factory"
        loop.set_task_factory(_plain_factory if plain else asyncio.eager_task_factory)
    yield request.param
    loop.set_task_factory(before)


async def test_every_burst_is_delivered_in_order_and_leaves_no_task(task_factory: str) -> None:
    ws = Socket()
    outbox = _outbox(ws)
    for burst in range(3):
        for n in range(4):
            assert outbox.put(f"{burst}.{n}") is True
        await settle()
        assert outbox._task is None and len(outbox) == 0

    assert ws.sent == [f"{burst}.{n}" for burst in range(3) for n in range(4)]


@pytest.mark.skipif(sys.version_info < (3, 12), reason="eager tasks need Python 3.12")
async def test_a_frame_the_server_takes_at_once_is_sent_before_put_returns() -> None:
    ws = Socket()
    outbox = _outbox(ws)
    tasks = asyncio.all_tasks()

    outbox.put("one")

    assert ws.sent == ["one"] and outbox._task is None and asyncio.all_tasks() == tasks


async def test_a_frame_put_while_another_is_being_sent_waits_its_turn(task_factory: str) -> None:
    class Echoing(Socket):
        writing = 0

        async def send_frame(self, frame: Any) -> None:
            assert self.writing == 0, "two writers at once"
            self.writing += 1
            if frame in ("a", "b"):
                outbox.put(frame * 2)
            await super().send_frame(frame)
            self.writing -= 1

    ws = Echoing()
    outbox = _outbox(ws)
    outbox.put("a")
    outbox.put("b")
    await settle()

    assert sorted(ws.sent) == ["a", "aa", "b", "bb"]
    assert ws.sent.index("a") < ws.sent.index("b") and ws.sent.index("a") < ws.sent.index("aa")
    assert outbox._task is None


async def test_an_overflow_while_a_frame_is_being_sent_closes_the_connection(task_factory: str) -> None:
    class Flooding(Socket):
        async def send_frame(self, frame: Any) -> None:
            assert [outbox.put(n) for n in range(3)] == [True, False, False]
            await super().send_frame(frame)

    ws = Flooding(stuck=True)
    outbox = _outbox(ws, size=1, policy="close")
    outbox.put("first")
    await settle()

    assert ws.aborted == [1013] and ws.sent == []


async def test_a_frame_that_must_wait_holds_up_nobody_and_survives_its_publisher(task_factory: str) -> None:
    slow, fast = Socket(stuck=True), Socket()
    outboxes = [_outbox(slow), _outbox(fast)]

    async def publish() -> None:
        for outbox in outboxes:
            outbox.put("news")
        await asyncio.Event().wait()

    publisher = asyncio.create_task(publish())
    await settle()
    assert fast.sent == ["news"] and slow.sent == []

    publisher.cancel()
    await settle()
    slow.taken.set()
    await settle()

    assert publisher.cancelled() and slow.sent == ["news"] and slow.aborted == []


async def test_a_socket_that_fails_at_once_takes_no_more_frames(task_factory: str) -> None:
    ws = Socket()
    ws.error = ConnectionError("gone")
    outbox = _outbox(ws)

    outbox.put("one")  # never raises into the publisher
    await settle()

    assert outbox.put("two") is False and outbox._task is None and ws.aborted == []


async def test_a_writer_does_not_see_its_publishers_context(task_factory: str) -> None:
    var: contextvars.ContextVar[str] = contextvars.ContextVar("var", default="none")
    seen: list[str] = []

    class Looking(Socket):
        async def send_frame(self, frame: Any) -> None:
            seen.append(var.get())
            var.set("writer")

    var.set("publisher")
    outbox = _outbox(Looking())
    outbox.put("one")
    await settle()

    assert seen == ["none"] and var.get() == "publisher"


async def test_frames_that_waited_for_the_handshake_follow_the_next_sends_of_the_caller() -> None:
    ws = Socket()
    ws.connected = False
    outbox = _outbox(ws)
    outbox.put("early")
    ws.connected = True

    outbox.kick()  # what ``accept()`` calls
    await ws.send_frame("welcome")
    await settle()

    assert ws.sent == ["welcome", "early"]
