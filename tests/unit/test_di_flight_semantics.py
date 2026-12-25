"""What concurrent resolutions of one instance do to each other.

``Reference`` keeps the implementation that made a future for every instance. The tests at the
top describe its behaviour, and run on both; the stress test compares the two step by step.
"""

from __future__ import annotations

import asyncio
import contextvars
import gc
import random
import threading
from typing import Any

import pytest

from lauren import Scope, injectable, post_construct
from lauren._di import MISS, DIContainer
from lauren.exceptions import CircularDependencyError

_REFERENCE_BUILDING: contextvars.ContextVar[frozenset[Any]] = contextvars.ContextVar(
    "reference_building", default=frozenset()
)


class Reference(DIContainer):
    async def _single_flight(self, provider: Any, key: Any, request_cache: Any, framework_values: Any) -> Any:
        shared = provider.scope == Scope.SINGLETON
        cache = self._singletons if shared else request_cache
        flight_key = key if shared else (id(request_cache), key)
        table, retry = self._flights, "retry"
        while True:
            hit = self._cached(cache, key)
            if hit is not MISS:
                return hit
            pending: Any = table.get(flight_key)
            if pending is None:
                break
            if flight_key in _REFERENCE_BUILDING.get():
                raise CircularDependencyError("cycle", detail={"reason": "reentrant_resolution"})
            outcome = await asyncio.shield(pending)
            if outcome is not retry:
                return outcome
        flight = asyncio.get_running_loop().create_future()
        table[flight_key] = flight
        marker = _REFERENCE_BUILDING.set(_REFERENCE_BUILDING.get() | {flight_key})
        try:
            result = await self._construct(provider, key, request_cache, framework_values)
        except asyncio.CancelledError:
            flight.set_result(retry)
            raise
        except BaseException as exc:
            flight.set_exception(exc)
            flight.exception()
            raise
        else:
            flight.set_result(result)
            return result
        finally:
            _REFERENCE_BUILDING.reset(marker)
            del table[flight_key]


both = pytest.mark.parametrize("container_type", [Reference, DIContainer])


class Gate:
    """A request-scoped factory that waits where the test tells it to."""

    def __init__(self, container: DIContainer) -> None:
        self.started, self.release = asyncio.Event(), asyncio.Event()
        self.built = 0
        self.fail: BaseException | None = None
        gate = self

        class Thing: ...

        @injectable(scope=Scope.REQUEST)
        async def make() -> Thing:
            gate.built += 1
            gate.started.set()
            await gate.release.wait()
            if gate.fail is not None:
                raise gate.fail
            return Thing()

        container.register(make)
        container.compile()
        self.container, self.make = container, make
        self.cache: dict[Any, Any] = {}

    def ask(self) -> asyncio.Task[Any]:
        return asyncio.ensure_future(self.container.resolve(self.make, request_cache=self.cache))

    async def leader_and_waiters(self, waiters: int) -> list[asyncio.Task[Any]]:
        tasks = [self.ask()]
        await self.started.wait()
        tasks += [self.ask() for _ in range(waiters)]
        await asyncio.sleep(0)
        return tasks


@both
async def test_everybody_gets_the_one_instance(container_type):
    gate = Gate(container_type())
    tasks = await gate.leader_and_waiters(3)
    gate.release.set()
    results = await asyncio.gather(*tasks)
    assert gate.built == 1 and len(set(map(id, results))) == 1
    assert gate.container._flights == {}


@both
async def test_an_error_reaches_every_waiter_as_the_same_object(container_type):
    gate = Gate(container_type())
    tasks = await gate.leader_and_waiters(3)
    gate.fail = RuntimeError("no")
    gate.release.set()
    results = await asyncio.gather(*tasks, return_exceptions=True)
    assert all(result is gate.fail for result in results)
    assert gate.built == 1 and gate.container._flights == {} == gate.cache
    gate.fail = None
    await gate.ask()
    assert gate.built == 2


@both
async def test_when_the_first_task_is_cancelled_one_waiter_builds_for_all_others(container_type):
    gate = Gate(container_type())
    leader, *waiters = await gate.leader_and_waiters(3)
    leader.cancel()
    await asyncio.sleep(0)
    gate.release.set()
    results = await asyncio.gather(*waiters)
    assert leader.cancelled()
    assert gate.built == 2 and len(set(map(id, results))) == 1


@both
async def test_a_cancelled_waiter_disturbs_nobody(container_type):
    gate = Gate(container_type())
    leader, first, second = await gate.leader_and_waiters(2)
    first.cancel()
    await asyncio.sleep(0)
    gate.release.set()
    assert await leader is await second
    assert first.cancelled() and gate.built == 1


@both
async def test_an_error_nobody_waits_for_any_more_is_not_reported_as_lost(container_type):
    logged: list[Any] = []
    asyncio.get_running_loop().set_exception_handler(lambda loop, context: logged.append(context["message"]))
    gate = Gate(container_type())
    leader, waiter = await gate.leader_and_waiters(1)
    waiter.cancel()
    await asyncio.sleep(0)
    gate.fail = RuntimeError("no")
    gate.release.set()
    with pytest.raises(RuntimeError):
        await leader
    del gate, leader, waiter
    gc.collect()
    await asyncio.sleep(0)
    # From Python 3.14, ``shield`` itself reports an error after its caller was cancelled.
    assert not any("never retrieved" in message for message in logged)


@both
@pytest.mark.parametrize("in_a_task", [False, True])
async def test_an_instance_that_needs_itself_is_reported(container_type, in_a_task):
    container = container_type()

    class Thing: ...

    @injectable(scope=Scope.REQUEST)
    async def make() -> Thing:
        again = container.resolve(make, request_cache=cache)
        await (asyncio.ensure_future(again) if in_a_task else again)
        return Thing()

    container.register(make)
    container.compile()
    cache: dict[Any, Any] = {}
    with pytest.raises(CircularDependencyError) as caught:
        await asyncio.wait_for(container.resolve(make, request_cache=cache), 5)
    assert caught.value.detail["reason"] == "reentrant_resolution"
    assert container._flights == {}


@both
async def test_context_variables_set_while_building_stay_set_for_the_first_task_only(container_type):
    variable: contextvars.ContextVar[str] = contextvars.ContextVar("variable", default="unset")
    container = container_type()
    release = asyncio.Event()

    class Thing: ...

    @injectable(scope=Scope.REQUEST)
    async def make() -> Thing:
        variable.set(f"built by {variable.get()}")
        await release.wait()
        return Thing()

    container.register(make)
    container.compile()
    cache: dict[Any, Any] = {}

    async def ask(name: str) -> str:
        variable.set(name)
        await container.resolve(make, request_cache=cache)
        return variable.get()

    tasks = [asyncio.ensure_future(ask(name)) for name in ("a", "b")]
    await asyncio.sleep(0)
    release.set()
    assert await asyncio.gather(*tasks) == ["built by a", "b"]


@both
def test_a_waiter_on_another_event_loop_gets_an_error(container_type):
    """Not supported, but it must not hang."""
    started, finish = threading.Event(), threading.Event()
    container = container_type()

    class Thing: ...

    @injectable()
    async def make() -> Thing:
        started.set()
        await asyncio.get_running_loop().run_in_executor(None, finish.wait)
        return Thing()

    container.register(make)
    container.compile()
    built: list[Any] = []
    first = threading.Thread(target=lambda: built.append(asyncio.run(container.resolve(make))))
    first.start()
    assert started.wait(10)
    try:
        with pytest.raises(RuntimeError, match="different loop"):
            asyncio.run(asyncio.wait_for(container.resolve(make), 10))
    finally:
        finish.set()
        first.join(10)
    assert len(built) == 1


async def test_a_future_exists_only_when_somebody_waits(monkeypatch):
    loop = asyncio.get_running_loop()
    futures: list[Any] = []
    create = loop.create_future

    def counted() -> Any:
        futures.append(1)
        return create()

    @injectable(scope=Scope.REQUEST)
    class Handler: ...

    container = DIContainer()
    container.register(Handler)
    gate = Gate(container)
    monkeypatch.setattr(loop, "create_future", counted)
    await container.resolve(Handler, request_cache={})
    assert futures == []
    tasks = await gate.leader_and_waiters(0)
    before = len(futures)  # the event the factory waits for has one
    tasks += [gate.ask(), gate.ask()]
    await asyncio.sleep(0)
    # One for the flight; each ``shield`` adds its own.
    assert len(futures) == before + 3
    gate.release.set()
    await asyncio.gather(*tasks)


class Boom(Exception):
    pass


def _scenario(container_type: type[DIContainer], seed: int) -> tuple[list[str], list[str]]:
    """Run one random scenario; the log of what happened, in order, and what the loop complained about.

    Delays are counted in turns of the event loop, so both implementations see the same schedule.
    """
    choose = random.Random(seed)
    log: list[str] = []
    complaints: list[str] = []
    numbers: dict[int, int] = {}
    keep: list[Any] = []

    def number(value: Any) -> int:
        keep.append(value)  # an id must not be used twice
        return numbers.setdefault(id(value), len(numbers))

    async def turns(name: str, risk: float) -> None:
        log.append(f"{name} starts")
        try:
            for _ in range(choose.randrange(4)):
                await asyncio.sleep(0)
        except asyncio.CancelledError:
            log.append(f"{name} cancelled")
            raise
        if choose.random() < risk:
            log.append(f"{name} fails")
            raise Boom(name)
        log.append(f"{name} done")

    container = container_type()

    class Shared: ...

    class Leaf: ...

    class Stream: ...

    @injectable(provides=[Shared])
    async def shared() -> Shared:
        await turns("shared", 0.2)
        return Shared()

    @injectable(scope=Scope.REQUEST, provides=[Leaf])
    async def leaf(shared: Shared) -> Leaf:
        await turns("leaf", 0.2)
        return Leaf()

    @injectable(scope=Scope.REQUEST, provides=[Stream])
    async def stream(leaf: Leaf) -> Any:
        await turns("stream", 0.1)
        yield Stream()
        log.append("stream torn down")

    @injectable(scope=Scope.REQUEST)
    class Root:
        def __init__(self, leaf: Leaf, stream: Stream, shared: Shared) -> None:
            log.append(f"root of {number(leaf)} {number(stream)} {number(shared)}")

        @post_construct
        async def ready(self) -> None:
            await turns("ready", 0.1)

    for provider in (shared, leaf, stream, Root):
        container.register(provider)
    container.compile()
    caches: list[dict[Any, Any]] = [{}, {}]
    wanted = (Shared, Leaf, Stream, Root, Root)

    async def ask(name: int, delay: int, token: Any, cache: dict[Any, Any]) -> None:
        for _ in range(delay):
            await asyncio.sleep(0)
        try:
            value = await container.resolve(token, request_cache=cache)
        except asyncio.CancelledError:
            log.append(f"task {name} cancelled")
            raise
        except Boom as exc:
            log.append(f"task {name} got error {number(exc)}")
        else:
            log.append(f"task {name} got {type(value).__name__} {number(value)}")

    async def main() -> None:
        loop = asyncio.get_running_loop()
        loop.set_exception_handler(lambda loop, context: complaints.append(str(context["message"])))
        tasks = [
            asyncio.ensure_future(ask(i, choose.randrange(6), choose.choice(wanted), choose.choice(caches)))
            for i in range(choose.randint(2, 9))
        ]
        for _ in range(choose.randrange(4)):
            for _ in range(choose.randrange(6)):
                await asyncio.sleep(0)
            choose.choice(tasks).cancel()
        done, waiting = await asyncio.wait(tasks, timeout=20)
        assert not waiting, "deadlock"
        assert container._flights == {}
        for cache in caches:
            for value in cache.values():
                if hasattr(value, "aclose"):
                    await value.aclose()

    asyncio.run(main())
    return log, complaints


def test_random_schedules_do_the_same_as_before():
    seen = ""
    for seed in range(600):
        expected = _scenario(Reference, seed)
        assert _scenario(DIContainer, seed) == expected, f"seed {seed}"
        assert not any("never retrieved" in message for message in expected[1])
        seen += " ".join(expected[0])
    # The schedules do contain what they are for.
    for event in ("task 1 cancelled", "leaf cancelled", "got error", "ready fails", "stream torn down"):
        assert event in seen
