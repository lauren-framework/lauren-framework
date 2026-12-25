"""The ``RedisStore`` of the redis-caching skill on a real server.

Runs when ``REDIS_URL`` is set, as it is in CI. Keys use a random prefix and are deleted.
"""

from __future__ import annotations

import asyncio
import os
import uuid

import pytest

from lauren.testing.store_contract import STORE_CONTRACT_CHECKS, run_store_contract
from tests.fixtures.redis_store import redis_store_class

REDIS_URL = os.environ.get("REDIS_URL", "")

pytestmark = pytest.mark.skipif(not REDIS_URL, reason="REDIS_URL is not set")


@pytest.mark.parametrize("check", STORE_CONTRACT_CHECKS)
async def test_the_store_of_the_skill_fulfils_the_contract(check: str) -> None:
    store = redis_store_class()(REDIS_URL)
    await store.startup()
    prefix = f"test-{uuid.uuid4().hex}"
    try:
        await run_store_contract(
            lambda: store.namespace(f"{prefix}:{uuid.uuid4().hex}"), advance=asyncio.sleep, checks=[check]
        )
    finally:
        await store.delete(*[key async for key in store._r.scan_iter(f"{prefix}*")])
        await store.aclose()
