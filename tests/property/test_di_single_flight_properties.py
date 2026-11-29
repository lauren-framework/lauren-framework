"""Property tests for single-flight construction.

For any number of concurrent first resolutions and any pattern of ``await``
yields inside the factory, a singleton is built exactly once, every resolver
sees that one object, and a request-scoped provider is built once per
request cache.
"""

from __future__ import annotations

import asyncio
from typing import Any

import pytest

hypothesis = pytest.importorskip("hypothesis")
from hypothesis import given, settings  # noqa: E402
from hypothesis import strategies as st  # noqa: E402

from lauren import Scope, injectable  # noqa: E402
from lauren._di import DIContainer  # noqa: E402


class Pool:
    pass


def _singleton_container(yields: int, built: list[int]) -> tuple[DIContainer, Any]:
    @injectable(provides=[Pool])
    async def make_pool() -> Pool:
        built.append(1)
        for _ in range(yields):
            await asyncio.sleep(0)
        return Pool()

    c = DIContainer()
    c.register(make_pool)
    c.compile()
    return c, make_pool


async def _delayed(c: DIContainer, token: Any, delay_yields: int, **kwargs: Any) -> Any:
    for _ in range(delay_yields):
        await asyncio.sleep(0)
    return await c.resolve(token, **kwargs)


@settings(max_examples=60, deadline=None)
@given(
    callers=st.integers(min_value=1, max_value=24),
    factory_yields=st.integers(min_value=0, max_value=5),
    arrival_yields=st.lists(st.integers(min_value=0, max_value=6), min_size=24, max_size=24),
)
def test_a_singleton_is_built_once_and_shared(
    callers: int, factory_yields: int, arrival_yields: list[int]
) -> None:
    built: list[int] = []

    async def scenario() -> list[Any]:
        c, token = _singleton_container(factory_yields, built)
        return await asyncio.gather(*(_delayed(c, token, arrival_yields[i]) for i in range(callers)))

    results = asyncio.run(scenario())

    assert len(built) == 1
    assert all(r is results[0] for r in results)


@settings(max_examples=40, deadline=None)
@given(
    callers=st.integers(min_value=2, max_value=16),
    factory_yields=st.integers(min_value=0, max_value=4),
    cancel_index=st.integers(min_value=0, max_value=15),
)
def test_cancelling_one_caller_never_loses_the_singleton(
    callers: int, factory_yields: int, cancel_index: int
) -> None:
    built: list[int] = []
    victim = cancel_index % callers

    async def scenario() -> tuple[list[Any], list[bool]]:
        c, token = _singleton_container(factory_yields, built)
        tasks = [asyncio.ensure_future(c.resolve(token)) for _ in range(callers)]
        await asyncio.sleep(0)
        tasks[victim].cancel()
        outcomes = await asyncio.gather(*tasks, return_exceptions=True)
        survivors = [o for o in outcomes if not isinstance(o, BaseException)]
        again = await c.resolve(token)
        return [*survivors, again], [t.cancelled() for t in tasks]

    results, _ = asyncio.run(scenario())

    assert all(r is results[0] for r in results)
    assert 1 <= len(built) <= 2  # a cancelled leader is rebuilt by exactly one waiter


@settings(max_examples=40, deadline=None)
@given(
    requests=st.integers(min_value=1, max_value=6),
    callers=st.integers(min_value=1, max_value=8),
    factory_yields=st.integers(min_value=0, max_value=4),
)
def test_a_request_scoped_provider_is_built_once_per_request(
    requests: int, callers: int, factory_yields: int
) -> None:
    built: list[int] = []

    @injectable(scope=Scope.REQUEST)
    class Session:
        pass

    @injectable(scope=Scope.REQUEST, provides=[Session])
    async def make_session() -> Session:
        built.append(1)
        for _ in range(factory_yields):
            await asyncio.sleep(0)
        return Session()

    async def scenario() -> list[list[Any]]:
        c = DIContainer()
        c.register(make_session)
        c.compile()
        caches: list[dict[Any, Any]] = [{} for _ in range(requests)]
        grouped = await asyncio.gather(
            *(
                asyncio.gather(*(c.resolve(make_session, request_cache=cache) for _ in range(callers)))
                for cache in caches
            )
        )
        return [list(g) for g in grouped]

    per_request = asyncio.run(scenario())

    assert len(built) == requests
    for instances in per_request:
        assert all(i is instances[0] for i in instances)
    firsts = [instances[0] for instances in per_request]
    assert all(a is not b for i, a in enumerate(firsts) for b in firsts[i + 1 :])
