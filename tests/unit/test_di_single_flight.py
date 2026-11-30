"""Single-flight construction: a singleton is built once however many callers race.

Without a lifespan (``httpx.ASGITransport``, servers that skip it) nothing
builds the singletons up front, so the first requests resolve them
concurrently. These tests drive ``DIContainer`` directly and make the factory
yield to the loop so every caller really overlaps.
"""

from __future__ import annotations

import asyncio
from typing import Any

import pytest

from lauren import Scope, injectable
from lauren._di import DIContainer
from lauren.exceptions import CircularDependencyError

CALLERS = 8


def _gate() -> asyncio.Event:
    return asyncio.Event()


class TestSingletonSingleFlight:
    async def test_async_factory_runs_once_under_concurrent_first_resolution(self) -> None:
        # Arrange: an async function provider whose construction yields to the loop.
        built: list[int] = []

        class Pool:
            pass

        @injectable()
        async def make_pool() -> Pool:
            built.append(1)
            await asyncio.sleep(0)
            await asyncio.sleep(0)
            return Pool()

        c = DIContainer()
        c.register(make_pool)
        c.compile()

        # Act
        results = await asyncio.gather(*(c.resolve(make_pool) for _ in range(CALLERS)))

        # Assert: constructed once, and every caller got that one object.
        assert len(built) == 1
        assert all(r is results[0] for r in results)

    async def test_class_provider_with_async_dependency_is_built_once(self) -> None:
        built: list[str] = []

        class Conn:
            pass

        @injectable(provides=[Conn])
        async def make_conn() -> Conn:
            built.append("conn")
            await asyncio.sleep(0)
            return Conn()

        @injectable()
        class Repo:
            def __init__(self, conn: Conn) -> None:
                built.append("repo")
                self.conn = conn

        c = DIContainer()
        c.register(make_conn)
        c.register(Repo)
        c.compile()

        repos = await asyncio.gather(*(c.resolve(Repo) for _ in range(CALLERS)))

        assert built.count("repo") == 1
        assert built.count("conn") == 1
        assert all(r is repos[0] for r in repos)

    async def test_failure_reaches_every_waiter_and_a_later_attempt_retries(self) -> None:
        attempts: list[int] = []
        fail = True

        @injectable()
        class Flaky:
            pass

        @injectable()
        async def make_flaky() -> Flaky:
            attempts.append(1)
            await asyncio.sleep(0)
            if fail:
                raise RuntimeError("boom")
            return Flaky()

        c = DIContainer()
        c.register(make_flaky)
        c.compile()

        outcomes = await asyncio.gather(
            *(c.resolve(make_flaky) for _ in range(CALLERS)), return_exceptions=True
        )

        assert len(attempts) == 1
        assert all(isinstance(o, RuntimeError) and str(o) == "boom" for o in outcomes)

        fail = False
        recovered = await c.resolve(make_flaky)

        assert isinstance(recovered, Flaky)
        assert len(attempts) == 2

    async def test_cancelled_leader_hands_construction_to_a_waiter(self) -> None:
        started = asyncio.Event()
        release = asyncio.Event()
        built: list[int] = []

        @injectable()
        class Slow:
            pass

        @injectable()
        async def make_slow() -> Slow:
            built.append(1)
            started.set()
            await release.wait()
            return Slow()

        c = DIContainer()
        c.register(make_slow)
        c.compile()

        leader = asyncio.ensure_future(c.resolve(make_slow))
        await started.wait()
        waiter = asyncio.ensure_future(c.resolve(make_slow))
        await asyncio.sleep(0)
        leader.cancel()
        release.set()

        instance = await waiter

        assert isinstance(instance, Slow)
        assert leader.cancelled()
        # The cancelled leader built nothing durable: the waiter built the one instance.
        assert await c.resolve(make_slow) is instance

    async def test_cancelled_waiter_does_not_cancel_the_construction(self) -> None:
        started = asyncio.Event()
        release = asyncio.Event()

        @injectable()
        class Slow:
            pass

        @injectable()
        async def make_slow() -> Slow:
            started.set()
            await release.wait()
            return Slow()

        c = DIContainer()
        c.register(make_slow)
        c.compile()

        leader = asyncio.ensure_future(c.resolve(make_slow))
        await started.wait()
        waiter = asyncio.ensure_future(c.resolve(make_slow))
        await asyncio.sleep(0)
        waiter.cancel()
        release.set()

        instance = await leader

        assert isinstance(instance, Slow)
        assert waiter.cancelled()

    async def test_multi_bound_siblings_each_build_once(self) -> None:
        built: list[str] = []

        class Plugin:
            pass

        @injectable(provides=[Plugin], multi=True)
        class A(Plugin):
            def __init__(self) -> None:
                built.append("a")

        @injectable(provides=[Plugin], multi=True)
        class B(Plugin):
            def __init__(self) -> None:
                built.append("b")

        c = DIContainer()
        c.register(A)
        c.register(B)
        c.compile()

        lists = await asyncio.gather(*(c.resolve(list[Plugin]) for _ in range(CALLERS)))

        assert sorted(built) == ["a", "b"]
        assert all(len(items) == 2 for items in lists)

    async def test_reentrant_resolution_of_a_key_under_construction_raises(self) -> None:
        # A factory that resolves the very singleton it is building would wait on
        # itself forever; the container reports it instead of deadlocking.
        c = DIContainer()

        @injectable()
        class Selfish:
            pass

        @injectable()
        async def make_selfish() -> Selfish:
            await c.resolve(make_selfish)
            return Selfish()

        c.register(make_selfish)
        c.compile()

        with pytest.raises(CircularDependencyError) as excinfo:
            await asyncio.wait_for(c.resolve(make_selfish), timeout=5)

        assert excinfo.value.detail["reason"] == "reentrant_resolution"


class TestRequestScopeSingleFlight:
    async def test_request_scoped_provider_is_built_once_per_request_cache(self) -> None:
        built: list[int] = []

        @injectable(scope=Scope.REQUEST)
        class Session:
            pass

        @injectable(scope=Scope.REQUEST)
        async def make_session() -> Session:
            built.append(1)
            await asyncio.sleep(0)
            return Session()

        c = DIContainer()
        c.register(make_session)
        c.compile()
        cache: dict[Any, Any] = {}

        results = await asyncio.gather(
            *(c.resolve(make_session, request_cache=cache) for _ in range(CALLERS))
        )

        assert len(built) == 1
        assert all(r is results[0] for r in results)

    async def test_two_request_caches_do_not_share_an_in_flight_build(self) -> None:
        built: list[int] = []

        @injectable(scope=Scope.REQUEST)
        class Session:
            pass

        @injectable(scope=Scope.REQUEST)
        async def make_session() -> Session:
            built.append(1)
            await asyncio.sleep(0)
            return Session()

        c = DIContainer()
        c.register(make_session)
        c.compile()

        first, second = await asyncio.gather(
            c.resolve(make_session, request_cache={}),
            c.resolve(make_session, request_cache={}),
        )

        assert len(built) == 2
        assert first is not second

    async def test_transient_providers_are_never_shared(self) -> None:
        built: list[int] = []

        @injectable(scope=Scope.TRANSIENT)
        class Job:
            pass

        @injectable(scope=Scope.TRANSIENT)
        async def make_job() -> Job:
            built.append(1)
            await asyncio.sleep(0)
            return Job()

        c = DIContainer()
        c.register(make_job)
        c.compile()

        jobs = await asyncio.gather(*(c.resolve(make_job) for _ in range(CALLERS)))

        assert len(built) == CALLERS
        assert all(a is not b for i, a in enumerate(jobs) for b in jobs[i + 1 :])
