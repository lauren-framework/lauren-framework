"""Options of concurrency_limit, and its slots and queue without an application."""

from __future__ import annotations

import asyncio
from typing import Any

import pytest

from lauren import MiddlewareOptionError, Response
from lauren.middlewares import ConcurrencyLimitMiddleware, concurrency_limit
from tests.middleware_helpers import build_request, passthrough


@pytest.mark.parametrize(
    "options",
    [
        {"max_in_flight": 0},
        {"max_in_flight": True},
        {"max_in_flight": 1.5},
        {"max_queue": -1},
        {"max_queue": "3"},
        {"queue_timeout": 0},
        {"queue_timeout": float("inf")},
        {"queue_timeout": float("nan")},
        {"queue_timeout": "1"},
        {"retry_after": 0},
        {"retry_after": 0.5},
    ],
)
def test_bad_options_fail_at_configuration_time(options: dict[str, Any]) -> None:
    with pytest.raises(MiddlewareOptionError, match=f"concurrency_limit.{[*options][0]}"):
        concurrency_limit(**{"max_in_flight": 1, **options})


def test_defaults() -> None:
    assert ConcurrencyLimitMiddleware._concurrency_limit_config == {
        "max_in_flight": 100,
        "max_queue": 100,
        "queue_timeout": 1.0,
    }


async def ticks(count: int = 10) -> None:
    for _ in range(count):
        await asyncio.sleep(0)


class Gate:
    """A ``call_next`` that records who runs and waits until it is opened."""

    def __init__(self) -> None:
        self.running: list[str] = []
        self.peak = 0
        self.order: list[str] = []
        self.gates: dict[str, asyncio.Event] = {}

    async def __call__(self, request: Any) -> Response:
        name = request.path
        self.order.append(name)
        self.running.append(name)
        self.peak = max(self.peak, len(self.running))
        try:
            await self.gates.setdefault(name, asyncio.Event()).wait()
        finally:
            self.running.remove(name)
        return Response.json({"path": name})

    def open(self, name: str) -> None:
        self.gates.setdefault(name, asyncio.Event()).set()


def start(mw: Any, gate: Gate, name: str) -> asyncio.Task[Response]:
    return asyncio.create_task(mw.dispatch(build_request("GET", name), gate))


async def test_requests_run_in_the_order_they_arrived() -> None:
    mw = concurrency_limit(max_in_flight=2, max_queue=10, queue_timeout=30)()
    gate = Gate()
    names = [f"/{n}" for n in range(8)]
    tasks = []
    for name in names:
        tasks.append(start(mw, gate, name))
        await ticks(2)
    assert gate.order == ["/0", "/1"]

    for name in names:
        gate.open(name)
        await ticks()
    assert [response.status for response in await asyncio.gather(*tasks)] == [200] * 8
    assert gate.order == names
    assert (gate.peak, mw._shared.active, len(mw._shared._waiters)) == (2, 0, 0)


async def test_a_newcomer_does_not_overtake_the_queue() -> None:
    mw = concurrency_limit(max_in_flight=1, max_queue=5, queue_timeout=30)()
    gate = Gate()
    first, second = start(mw, gate, "/1"), start(mw, gate, "/2")
    await ticks()
    gate.open("/1")
    await first
    # The slot belongs to /2 now, although it has not run yet.
    third = start(mw, gate, "/3")
    await ticks()
    assert gate.order == ["/1", "/2"]
    gate.open("/2")
    gate.open("/3")
    await asyncio.gather(second, third)
    assert gate.order == ["/1", "/2", "/3"]


async def test_a_full_queue_and_a_timeout_are_refused() -> None:
    mw = concurrency_limit(max_in_flight=1, max_queue=1, queue_timeout=0.02, retry_after=7)()
    gate = Gate()
    running, waiting = start(mw, gate, "/run"), start(mw, gate, "/wait")
    await ticks()

    full = await start(mw, gate, "/full")
    late = await waiting

    assert (full.status, full.headers.get("retry-after")) == (503, "7")
    assert b'"queue_full"' in full.body
    assert late.status == 503 and b'"queue_timeout"' in late.body
    assert len(mw._shared._waiters) == 0
    gate.open("/run")
    assert (await running).status == 200
    assert gate.order == ["/run"] and mw._shared.active == 0


async def test_without_a_queue_a_busy_app_refuses_at_once() -> None:
    mw = concurrency_limit(max_in_flight=1, max_queue=0)()
    gate = Gate()
    running = start(mw, gate, "/run")
    await ticks()
    assert (await start(mw, gate, "/x")).status == 503
    gate.open("/run")
    await running
    assert (await mw.dispatch(build_request("GET", "/y"), passthrough)).status == 200


async def test_an_error_releases_the_slot() -> None:
    mw = concurrency_limit(max_in_flight=1, max_queue=0)()

    async def boom(request: Any) -> Response:
        raise ValueError("no")

    for _ in range(3):
        with pytest.raises(ValueError):
            await mw.dispatch(build_request(), boom)
    assert mw._shared.active == 0


async def test_cancelled_while_waiting() -> None:
    mw = concurrency_limit(max_in_flight=1, max_queue=1, queue_timeout=30)()
    gate = Gate()
    running, waiting = start(mw, gate, "/run"), start(mw, gate, "/wait")
    await ticks()
    waiting.cancel()
    await asyncio.wait({waiting})
    assert waiting.cancelled() and len(mw._shared._waiters) == 0

    gate.open("/run")
    await running
    assert mw._shared.active == 0


@pytest.mark.parametrize("cancel_first", [True, False])
async def test_cancelled_in_the_moment_the_slot_is_handed_over(cancel_first: bool) -> None:
    mw = concurrency_limit(max_in_flight=1, max_queue=5, queue_timeout=30)()
    gate = Gate()
    running, waiting = start(mw, gate, "/run"), start(mw, gate, "/wait")
    behind = start(mw, gate, "/behind")
    await ticks()
    if cancel_first:
        waiting.cancel()
        mw._shared.release()
    else:
        mw._shared.release()
        waiting.cancel()
    await ticks()

    assert waiting.cancelled()
    assert gate.order == ["/run", "/behind"]  # the slot was passed on, not lost
    assert mw._shared.active == 1
    mw._shared.active += 1  # /run still holds the slot this test released for it
    gate.open("/run")
    gate.open("/behind")
    await asyncio.gather(running, behind)
    assert mw._shared.active == 0


async def test_a_key_has_its_own_slots_and_leaves_nothing_behind() -> None:
    async def tenant(request: Any) -> str:
        return request.headers.get("x-tenant") or "none"

    mw = concurrency_limit(max_in_flight=1, max_queue=1, queue_timeout=30, key=tenant)()
    gate = Gate()

    def call(name: str, who: str) -> asyncio.Task[Response]:
        return asyncio.create_task(mw.dispatch(build_request("GET", name, {"x-tenant": who}), gate))

    tasks = [call("/a1", "a"), call("/a2", "a"), call("/b1", "b")]
    await ticks()
    assert gate.order == ["/a1", "/b1"]
    assert (await call("/a3", "a")).status == 503
    assert set(mw._by_key) == {"a", "b"}

    for name in ("/a1", "/a2", "/b1"):
        gate.open(name)
    await asyncio.gather(*tasks)
    assert mw._by_key == {}


async def test_exemptions() -> None:
    async def is_admin(request: Any) -> bool:
        return request.headers.get("x-admin") == "1"

    mw = concurrency_limit(max_in_flight=1, max_queue=0, exempt_paths="/health", exempt=is_admin)()
    gate = Gate()
    running = start(mw, gate, "/run")
    await ticks()

    assert (await mw.dispatch(build_request("GET", "/health/live"), passthrough)).status == 200
    assert (await mw.dispatch(build_request("GET", "/x", {"x-admin": "1"}), passthrough)).status == 200
    assert (await mw.dispatch(build_request("GET", "/x"), passthrough)).status == 503
    assert mw._shared.active == 1
    gate.open("/run")
    await running


async def test_random_load_never_exceeds_the_limit_or_leaks() -> None:
    import random

    rng = random.Random(7)
    mw = concurrency_limit(max_in_flight=3, max_queue=6, queue_timeout=0.004)()
    running = peak = 0

    async def work(request: Any) -> Response:
        nonlocal running, peak
        running += 1
        peak = max(peak, running)
        try:
            await asyncio.sleep(rng.random() * 0.003)
            if rng.random() < 0.2:
                raise ValueError
            return Response.json({})
        finally:
            running -= 1

    tasks = []
    for _ in range(600):
        tasks.append(asyncio.create_task(mw.dispatch(build_request(), work)))
        if rng.random() < 0.3:
            rng.choice(tasks).cancel()
        if rng.random() < 0.5:
            await asyncio.sleep(rng.random() * 0.001)
    results = await asyncio.gather(*tasks, return_exceptions=True)

    assert peak == 3
    assert {type(result) for result in results} == {Response, ValueError, asyncio.CancelledError}
    assert {result.status for result in results if isinstance(result, Response)} == {200, 503}
    assert (mw._shared.active, len(mw._shared._waiters)) == (0, 0)
