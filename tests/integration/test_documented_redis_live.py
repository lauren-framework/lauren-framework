"""The Redis examples of the guides and skills, run as documented on a real server.

Runs when ``REDIS_URL`` is set, as it is in CI. ``test_redis_store_live.py`` has the store of the
redis-caching skill.
"""

from __future__ import annotations

import asyncio
import os
import uuid
from typing import Any

import pytest

from lauren import (
    LaurenFactory,
    Session,
    SessionConfig,
    SessionStore,
    controller,
    get,
    module,
    post,
)
from lauren.scheduling import StoreSchedulerLock
from lauren.stores import StoreRevocationStore, StoreSessionStore
from lauren.testing import AsyncTestClient
from lauren.testing.sessions_contract import (
    SESSION_STORE_CONTRACT_CHECKS,
    run_revocation_store_contract,
    run_session_store_contract,
)
from tests.fixtures.redis_store import documented, redis_store_class

REDIS_URL = os.environ.get("REDIS_URL", "")
SECRET = "s" * 32
#: More than the 100 connections of redis-py 8's default pool.
AT_ONCE = 300

live = pytest.mark.skipif(not REDIS_URL, reason="REDIS_URL is not set")


@controller("/visits")
class Visits:
    @post("/{name}")
    async def enter(self, session: Session, name: str) -> dict[str, Any]:
        session["name"] = name
        return {"name": name}

    @get("/")
    async def who(self, session: Session) -> dict[str, Any]:
        return {"name": session.get("name"), "id": session.id}


@module(controllers=[Visits])
class AppModule: ...


def session_example(page: str) -> dict[str, Any]:
    return documented(
        page,
        "RedisSessionStore",
        url=REDIS_URL,
        AppModule=AppModule,
        LaurenFactory=LaurenFactory,
        SECRET=SECRET,
        SessionConfig=SessionConfig,
    )


SESSION_PAGES = ["docs/guides/sessions.md", "skills/building-lauren-sessions/SKILL.md"]


@live
@pytest.mark.parametrize("check", SESSION_STORE_CONTRACT_CHECKS)
@pytest.mark.parametrize("page", SESSION_PAGES)
async def test_the_documented_session_store_fulfils_the_contract(page: str, check: str) -> None:
    store = session_example(page)["RedisSessionStore"]()
    await store.connect()
    try:
        await run_session_store_contract(lambda: store, advance=asyncio.sleep, checks=[check])
    finally:
        await store.close()


@live
async def test_sessions_and_revocations_on_the_store_of_the_skill() -> None:
    store = redis_store_class()(REDIS_URL)
    await store.startup()
    keys = store.namespace(f"test-{uuid.uuid4().hex}")
    try:
        await run_session_store_contract(lambda: StoreSessionStore(keys), advance=asyncio.sleep)
        await run_revocation_store_contract(lambda: StoreRevocationStore(keys), advance=asyncio.sleep)
    finally:
        await store.aclose()


@live
@pytest.mark.parametrize("page", SESSION_PAGES)
async def test_many_requests_with_sessions_at_the_same_time(page: str) -> None:
    example = session_example(page)
    async with AsyncTestClient(example["app"]) as client:
        visitors = [client.new_session() for _ in range(AT_ONCE)]
        entered = await asyncio.gather(*(v.post(f"/visits/{i}") for i, v in enumerate(visitors)))
        assert {r.status_code for r in entered} == {200}
        seen = await asyncio.gather(*(v.get("/visits/") for v in visitors))
        assert [r.json()["name"] for r in seen] == [str(i) for i in range(AT_ONCE)]
        store = await example["app"].container.resolve(SessionStore)
        await asyncio.gather(*(store.delete(r.json()["id"]) for r in seen))


@live
async def test_a_scheduler_lock_on_the_store_of_the_skill_gives_each_run_to_one_worker() -> None:
    stores = [redis_store_class()(REDIS_URL) for _ in "12"]
    app = f"test-{uuid.uuid4().hex}"
    one, two = (StoreSchedulerLock(store.namespace(app)) for store in stores)
    keys = [str(i) for i in range(AT_ONCE)]
    for store in stores:
        await store.startup()
    try:
        won = await asyncio.gather(*(lock.acquire(key, ttl=30) for key in keys for lock in (one, two)))
        assert [won[i : i + 2].count(True) for i in range(0, len(won), 2)] == [1] * AT_ONCE
        winner, loser = (one, two) if won[0] else (two, one)
        await winner.release(keys[0])
        assert await loser.acquire(keys[0], ttl=0.5)
        await asyncio.sleep(0.7)
        assert await winner.acquire(keys[0], ttl=0.5)
        # A run that takes longer than the TTL keeps its lock.
        held = await one.hold_running("job", ttl=0.6)
        await asyncio.sleep(1.2)
        assert await two.hold_running("job", ttl=0.6) is None
        assert not held.lost
        await held.release()
        taken = await two.hold_running("job", ttl=0.6)
        assert taken is not None
        await taken.release()
        await asyncio.gather(*(lock.release(key) for key in keys for lock in (one, two)))
    finally:
        for store in stores:
            await store.aclose()


@live
async def test_the_short_store_of_the_caching_guide() -> None:
    store = documented("docs/guides/caching.md", "RedisStore", url=REDIS_URL)["RedisStore"](REDIS_URL)
    await store.startup()
    keys = store.namespace(f"test-{uuid.uuid4().hex}")
    try:
        claims = await asyncio.gather(*(keys.set_if_absent("k", b"v", ttl=5) for _ in range(AT_ONCE)))
        assert claims.count(True) == 1
        assert await keys.get("k") == b"v"
    finally:
        await store.aclose()
