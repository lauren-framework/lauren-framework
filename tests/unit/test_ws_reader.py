"""Reading frames under an idle timeout or a stop signal: nothing lost, nothing early, nothing left behind.

The loop's clock is moved by hand, so nothing here depends on how fast the machine is.
"""

from __future__ import annotations

import asyncio
from typing import Any

import pytest

from lauren._ws_runtime import _IDLE, _Reader
from lauren.websockets import WebSocketDisconnect

IDLE = 1000.0


class Socket:
    """``receive`` returns what ``arrive`` hands over, or what is already there."""

    def __init__(self) -> None:
        self.ready: list[Any] = []
        self.arrival: asyncio.Future[Any] | None = None
        self.cancelled = 0

    async def receive(self) -> Any:
        if self.ready:
            return self.ready.pop(0)
        self.arrival = asyncio.get_running_loop().create_future()
        try:
            return await self.arrival
        except asyncio.CancelledError:
            self.cancelled += 1
            raise

    def arrive(self, message: Any) -> None:
        assert self.arrival is not None
        self.arrival.set_result(message)


async def settle(turns: int = 10) -> None:
    for _ in range(turns):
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


@pytest.fixture(params=["default", "scheduled"], autouse=True)
async def task_start(request: pytest.FixtureRequest) -> Any:
    """Tasks start at once where Python can (3.12+); ``scheduled`` is Python 3.11, or an app's own factory."""
    loop = asyncio.get_running_loop()
    before = loop.get_task_factory()
    if request.param == "scheduled":
        loop.set_task_factory(lambda loop, coro, **options: asyncio.Task(coro, loop=loop, **options))
    yield
    loop.set_task_factory(before)


def _reader(ws: Socket, idle: float | None = IDLE) -> tuple[_Reader, asyncio.Event]:
    stop = asyncio.Event()
    return _Reader(ws, stop, idle), stop  # type: ignore[arg-type]


async def test_every_wait_gets_the_whole_idle_timeout(clock: Clock) -> None:
    ws = Socket()
    reader, _ = _reader(ws)
    for n in range(4):  # each wait is watched by the timer of an earlier one
        reading = asyncio.ensure_future(reader.next())
        await settle()
        await clock.advance(IDLE * 0.75)
        assert not reading.done()
        ws.arrive(n)
        assert await reading == n

    reading = asyncio.ensure_future(reader.next())
    await settle()
    await clock.advance(IDLE * 0.99)
    assert not reading.done()
    await clock.advance(IDLE * 0.02)
    assert await reading is _IDLE and ws.cancelled == 1
    reader.close()


async def test_the_time_a_handler_takes_is_not_idle_time(clock: Clock) -> None:
    ws = Socket()
    reader, _ = _reader(ws)
    reading = asyncio.ensure_future(reader.next())
    await settle()
    ws.arrive("one")
    assert await reading == "one"

    await clock.advance(IDLE * 3)  # the handler of "one"
    reading = asyncio.ensure_future(reader.next())
    await settle()
    await clock.advance(IDLE * 0.9)
    assert not reading.done()
    ws.arrive("two")
    assert await reading == "two"
    reader.close()


@pytest.mark.parametrize("arrives_first", [True, False])
async def test_a_message_that_races_the_timeout_is_not_lost(clock: Clock, arrives_first: bool) -> None:
    ws = Socket()
    reader, _ = _reader(ws)
    got: list[Any] = []

    async def frame_loop() -> None:
        while len(got) < 2:  # like the runtime: from one frame straight to the next wait
            got.append(await reader.next())

    reading = asyncio.ensure_future(frame_loop())
    await settle()
    clock.ahead += IDLE * 1.1  # the timer runs on the next turn of the loop
    if arrives_first:
        ws.arrive("late")
    else:  # right behind the timer, before the waiting task has had its turn
        loop = asyncio.get_running_loop()
        loop.call_at(loop.time(), ws.arrive, "late")
    await settle()

    # What is left of the first wait must not end the second one.
    assert got == ["late"]
    ws.arrive("next")
    await reading
    assert got == ["late", "next"]
    reader.close()


async def test_a_message_that_arrives_while_the_wait_is_given_up_is_kept(clock: Clock) -> None:
    class Late(Socket):
        async def receive(self) -> Any:
            try:
                return await super().receive()
            except asyncio.CancelledError:
                return "salvaged"

    reader, _ = _reader(Late())
    reading = asyncio.ensure_future(reader.next())
    await settle()
    await clock.advance(IDLE * 1.1)

    assert await reading == "salvaged"
    reader.close()


@pytest.mark.parametrize("idle", [None, IDLE])
async def test_a_stop_ends_the_wait_and_every_later_one(idle: float | None) -> None:
    ws = Socket()
    reader, stop = _reader(ws, idle)
    reading = asyncio.ensure_future(reader.next())
    await settle()
    stop.set()

    assert await reading is None and ws.cancelled == 1
    ws.ready.append("too late")
    assert await reader.next() is None and ws.ready == ["too late"]
    reader.close()


async def test_a_message_that_races_a_stop_is_returned() -> None:
    ws = Socket()
    reader, stop = _reader(ws)
    reading = asyncio.ensure_future(reader.next())
    await settle()
    ws.arrive("last")
    stop.set()

    assert await reading == "last"
    assert await reader.next() is None
    reader.close()


@pytest.mark.parametrize("waiting", [True, False])
async def test_a_disconnect_is_raised_whether_it_was_there_or_arrives(waiting: bool) -> None:
    class Gone(Socket):
        async def receive(self) -> Any:
            if waiting:
                await super().receive()
            raise WebSocketDisconnect("peer closed", close_code=1001)

    ws = Gone()
    reader, _ = _reader(ws)
    reading = asyncio.ensure_future(reader.next())
    await settle()
    if waiting:
        ws.arrive(None)
    with pytest.raises(WebSocketDisconnect):
        await reading
    reader.close()


async def test_cancelling_the_connection_cancels_the_receive_and_leaves_nothing(clock: Clock) -> None:
    others = asyncio.all_tasks()
    ws = Socket()
    reader, _ = _reader(ws)
    reading = asyncio.ensure_future(reader.next())
    await settle()
    reading.cancel()
    with pytest.raises(asyncio.CancelledError):
        await reading
    reader.close()
    await settle()

    assert ws.cancelled == 1 and asyncio.all_tasks() == others and reader._timer is None
