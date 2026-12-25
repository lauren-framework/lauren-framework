"""RedisRateLimitStore through a whole application, on a real server.

Runs when ``REDIS_URL`` is set, as it is in CI. Keys use a random prefix and expire.
"""

from __future__ import annotations

import asyncio
import os
import uuid

import pytest
from redis.exceptions import ConnectionError
from lauren import LaurenFactory, controller, get, module
from lauren.testing import AsyncTestClient

from lauren.middlewares import RedisRateLimitStore, rate_limit

REDIS_URL = os.environ.get("REDIS_URL")

pytestmark = pytest.mark.skipif(not REDIS_URL, reason="REDIS_URL is not set")


@controller("")
class Api:
    @get("/ping")
    async def ping(self) -> dict:
        return {"ok": True}


async def test_two_applications_share_one_limit():
    @module(controllers=[Api])
    class App:
        pass

    prefix = f"test-{uuid.uuid4().hex}:"
    stores = [RedisRateLimitStore.from_url(str(REDIS_URL), key_prefix=prefix) for _ in range(2)]
    clients = [
        AsyncTestClient(
            LaurenFactory.create(
                App, global_middlewares=[rate_limit(per_second=0.01, capacity=5, store=store)]
            )
        )
        for store in stores
    ]
    try:
        responses = await asyncio.gather(*(clients[i % 2].get("/ping") for i in range(20)))
    finally:
        for store in stores:
            await store.aclose()
    assert sorted(r.status_code for r in responses) == [200] * 5 + [429] * 15


async def test_more_requests_at_once_than_connections():
    """redis-py 8 has 100 connections by default and raises an error when all are in use."""
    store = RedisRateLimitStore.from_url(str(REDIS_URL), key_prefix=f"test-{uuid.uuid4().hex}:")
    try:
        results = await asyncio.gather(*(store.consume("k", 50, 0.01) for _ in range(500)))
    finally:
        await store.aclose()
    assert [allowed for allowed, _, _ in results].count(True) == 50


async def test_waiting_for_a_connection_takes_no_longer_than_the_socket_timeout():
    store = RedisRateLimitStore.from_url(str(REDIS_URL), socket_timeout=0.2, max_connections=1)
    pool = store._client.connection_pool
    connection = await pool.get_connection("_")
    try:
        started = asyncio.get_running_loop().time()
        with pytest.raises(ConnectionError):
            await store.consume("k", 5, 1.0)
        assert 0.1 < asyncio.get_running_loop().time() - started < 5
    finally:
        await pool.release(connection)
        await store.aclose()
