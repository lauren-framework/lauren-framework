"""RedisRateLimitStore through a whole application, on a real server.

Runs when ``REDIS_URL`` is set, as it is in CI. Keys use a random prefix and expire.
"""

from __future__ import annotations

import asyncio
import os
import uuid

import pytest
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
