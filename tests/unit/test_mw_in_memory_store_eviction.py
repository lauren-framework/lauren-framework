"""The in-memory rate-limit store must not grow without bound."""

from __future__ import annotations

import asyncio
import sys
import threading
import types

import pytest

from lauren.middlewares import InMemoryRateLimitStore


@pytest.fixture
def clock(monkeypatch):
    """A monotonic clock the test moves by hand."""

    class Clock:
        now = 1000.0

    # Only the store's own `time`: the event loop needs the real clock. The module is looked
    # up here because the package attribute of that name is the factory function.
    module = sys.modules["lauren.middlewares.rate_limit"]
    monkeypatch.setattr(module, "time", types.SimpleNamespace(monotonic=lambda: Clock.now))
    return Clock


async def test_idle_full_buckets_are_dropped(clock):
    store = InMemoryRateLimitStore(ttl_seconds=60, eviction_interval_seconds=10)
    for i in range(10_000):
        await store.consume(f"ip-{i}", 10, 10.0)
    clock.now += 61
    await store.consume("new", 10, 10.0)
    assert [key for key, _, _ in store._buckets] == ["new"]


async def test_exhausted_bucket_outlives_the_ttl(clock):
    store = InMemoryRateLimitStore(ttl_seconds=60, eviction_interval_seconds=0)
    await store.consume("k", 1, 1 / 3600)
    clock.now += 600
    await store.consume("other", 1, 1.0)
    allowed, _, _ = await store.consume("k", 1, 1 / 3600)
    assert not allowed


async def test_eviction_waits_for_the_interval(clock):
    store = InMemoryRateLimitStore(ttl_seconds=1, eviction_interval_seconds=60)
    await store.consume("a", 1, 1.0)
    clock.now += 59
    await store.consume("b", 1, 1.0)
    assert len(store._buckets) == 2
    clock.now += 1
    await store.consume("c", 1, 1.0)
    assert "a" not in {key for key, _, _ in store._buckets}


async def test_max_entries_drops_the_least_recently_used(clock):
    store = InMemoryRateLimitStore(max_entries=2)
    for key in ("a", "b", "a", "c"):
        await store.consume(key, 5, 0.001)
    assert {key for key, _, _ in store._buckets} == {"a", "c"}


def test_one_store_serves_several_event_loops():
    store = InMemoryRateLimitStore()
    granted: list[bool] = []

    async def consume_many() -> None:
        results = await asyncio.gather(*(store.consume("k", 50, 1e-9) for _ in range(100)))
        granted.extend(allowed for allowed, _, _ in results)

    threads = [threading.Thread(target=lambda: asyncio.run(consume_many())) for _ in range(4)]
    for thread in threads:
        thread.start()
    for thread in threads:
        thread.join()
    assert (len(granted), sum(granted)) == (400, 50)
