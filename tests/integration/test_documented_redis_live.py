"""The Redis examples of the guides and skills, run as documented on a real server.

Runs when ``REDIS_URL`` is set, as it is in CI. ``test_redis_store_live.py`` has the store of the
redis-caching skill.
"""

from __future__ import annotations

import asyncio
import os
import uuid
from collections.abc import AsyncIterator
from typing import Any

import pytest

from lauren import (
    InMemorySessionStore,
    LaurenFactory,
    ScheduleModule,
    Session,
    SessionConfig,
    SessionStore,
    controller,
    get,
    module,
    post,
)
from lauren.testing import AsyncTestClient
from tests.fixtures.redis_store import documented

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


# The built-in store passes the same checks, so they ask for nothing the protocol does not promise.
@pytest.fixture(params=["built-in", *(pytest.param(page, marks=live) for page in SESSION_PAGES)])
async def sessions(request: pytest.FixtureRequest) -> AsyncIterator[SessionStore]:
    if request.param == "built-in":
        yield InMemorySessionStore()
        return
    store = session_example(request.param)["RedisSessionStore"]()
    await store.connect()
    yield store
    await store.close()


async def test_a_session_store_keeps_replaces_and_deletes(sessions: SessionStore) -> None:
    assert isinstance(sessions, SessionStore)
    one, two = sessions.new_id(), sessions.new_id()
    assert one != two and len(one) >= 32
    assert await sessions.load(one) is None
    await sessions.save(one, {"n": 1, "é": [None, {"x": 1.5}]}, max_age=60)
    await sessions.save(two, {}, max_age=60)
    assert await sessions.load(one) == {"n": 1, "é": [None, {"x": 1.5}]}
    assert await sessions.load(two) == {}
    await sessions.save(one, {"n": 2}, max_age=60)
    assert await sessions.load(one) == {"n": 2}
    await sessions.delete(one)
    await sessions.delete(one)
    assert await sessions.load(one) is None
    assert await sessions.load(two) == {}
    await sessions.delete(two)


async def test_a_session_expires_after_max_age(sessions: SessionStore) -> None:
    ids = [sessions.new_id() for _ in range(4)]
    short, renewed, forever, zero = ids
    await sessions.save(short, {"a": 1}, max_age=1)
    await sessions.save(renewed, {"a": 1}, max_age=1)
    await sessions.save(renewed, {"a": 2}, max_age=60)
    await sessions.save(forever, {"a": 1}, max_age=1)
    await sessions.save(forever, {"a": 3}, max_age=None)
    await sessions.save(zero, {"a": 4}, max_age=0)  # 0 is no limit, like None
    await asyncio.sleep(1.2)
    assert [await sessions.load(i) for i in ids] == [None, {"a": 2}, {"a": 3}, {"a": 4}]
    for i in ids:
        await sessions.delete(i)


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
@pytest.mark.parametrize("page", ["docs/guides/scheduling.md", "skills/building-lauren-scheduling/SKILL.md"])
async def test_the_scheduler_lock_gives_each_run_to_one_worker(page: str) -> None:
    here, there = (
        documented(page, "RedisSchedulerLock", url=REDIS_URL, ScheduleModule=ScheduleModule) for _ in "12"
    )
    one, two = here["lock"], there["lock"]
    keys = [f"test-{uuid.uuid4().hex}" for _ in range(AT_ONCE)]
    try:
        won = await asyncio.gather(*(lock.acquire(key, ttl=0.5) for key in keys for lock in (one, two)))
        assert [won[i : i + 2].count(True) for i in range(0, len(won), 2)] == [1] * AT_ONCE
        await one.release(keys[0])
        assert await two.acquire(keys[0], ttl=0.5)
        await asyncio.sleep(0.7)
        assert await two.acquire(keys[1], ttl=0.5)
    finally:
        await here["client"].aclose()
        await there["client"].aclose()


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
