"""RedisRateLimitStore against fakeredis, which runs the real Lua script."""

from __future__ import annotations

import asyncio
import sys

import pytest

from lauren.middlewares import InMemoryRateLimitStore, RateLimitStore, RedisRateLimitStore

fakeredis = pytest.importorskip("fakeredis")
pytest.importorskip("lupa")  # fakeredis runs the Lua script with it


@pytest.fixture(params=[False, True], ids=["bytes", "decoded"])
async def client(request):
    async with fakeredis.FakeAsyncRedis(decode_responses=request.param) as client:
        yield client


@pytest.fixture(params=["memory", "redis"])
async def store(request):
    if request.param == "memory":
        yield InMemoryRateLimitStore()
        return
    async with fakeredis.FakeAsyncRedis() as client:
        yield RedisRateLimitStore(client)


async def test_every_store_follows_the_protocol(store):
    assert isinstance(store, RateLimitStore)
    assert await store.consume("k", 2, 0.5) == (True, 1.0, 2.0)
    allowed, remaining, reset = await store.consume("k", 2, 0.5)
    assert allowed
    assert remaining == pytest.approx(0, abs=0.1)
    assert reset == pytest.approx(4, abs=0.2)
    allowed, _, reset = await store.consume("k", 2, 0.5)
    assert not allowed
    assert reset == pytest.approx(2, abs=0.2)
    assert (await store.consume("other", 2, 0.5))[0]


async def test_every_store_refills(store):
    await store.consume("k", 1, 50.0)
    assert not (await store.consume("k", 1, 50.0))[0]
    await asyncio.sleep(0.05)
    assert (await store.consume("k", 1, 50.0))[0]


async def test_two_workers_share_the_buckets(client):
    workers = [RedisRateLimitStore(client), RedisRateLimitStore(client)]
    results = await asyncio.gather(*(workers[i % 2].consume("k", 5, 0.001) for i in range(20)))
    assert sum(allowed for allowed, _, _ in results) == 5


async def test_keys_expire_once_the_bucket_is_full_again(client):
    store = RedisRateLimitStore(client, key_prefix="app:")
    await store.consume("ip", 60, 1.0)
    (key,) = await client.keys("app:*")
    assert 0 < await client.pttl(key) <= 2000


async def test_different_limits_do_not_mix(client):
    store = RedisRateLimitStore(client)
    assert (await store.consume("ip", 1, 0.001))[1] == 0
    assert (await store.consume("ip", 5, 0.001))[1] == 4


@pytest.mark.parametrize("refill", [0, -1, float("nan"), float("inf")])
async def test_refill_rate_is_checked(client, refill):
    with pytest.raises(ValueError, match="refill_per_second"):
        await RedisRateLimitStore(client).consume("k", 1, refill)


async def test_from_url_owns_a_client():
    store = RedisRateLimitStore.from_url("redis://localhost:1/0", socket_timeout=1)
    await store.aclose()


def test_from_url_without_the_extra_says_what_to_install(monkeypatch):
    monkeypatch.setitem(sys.modules, "redis.asyncio", None)
    with pytest.raises(ImportError, match=r"\[redis\] extra"):
        RedisRateLimitStore.from_url("redis://localhost")
