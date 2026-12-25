"""A cache store that fails costs speed, not the request."""

from __future__ import annotations

import asyncio
import logging
from typing import Any

import pytest

from lauren import CacheModule, LaurenFactory, cache_response, controller, get, module
from lauren.cache import Cache
from lauren.stores import MemoryStore, StoresModule
from lauren.testing import TestClient

OPERATIONS = ["get", "set", "set_if_absent", "delete_if_equal", "incr", "delete"]


class Outage(ConnectionError):
    pass


class FailingStore(MemoryStore):
    """Raises for the operations named in ``down``, and records all calls."""

    def __init__(self) -> None:
        super().__init__(max_entries=100)
        self.down: set[str] = set()
        self.calls: list[str] = []
        self.tags_down = False

    def namespace(self, prefix: str) -> FailingStore:
        return self


def _failing(name: str) -> Any:
    async def call(self: FailingStore, key: str, *args: Any, **kwargs: Any) -> Any:
        self.calls.append(name)
        if name in self.down or (self.tags_down and key.startswith("tag:")):
            raise Outage(name)
        return await getattr(MemoryStore, name)(self, key, *args, **kwargs)

    return call


for _name in OPERATIONS:
    setattr(FailingStore, _name, _failing(_name))


@pytest.fixture
def store() -> FailingStore:
    return FailingStore()


failures = pytest.mark.parametrize("down", [[name] for name in OPERATIONS] + [OPERATIONS], ids=" ".join)


@pytest.mark.parametrize("lock", [False, True])
@pytest.mark.parametrize("tags", [(), ("t",)])
@failures
async def test_get_or_set_answers_whatever_fails(
    store: FailingStore, down: list[str], tags: tuple[str, ...], lock: bool
) -> None:
    cache = Cache(store)
    store.down = set(down)
    assert await cache.get_or_set("k", lambda: {"n": 1}, tags=tags, lock=lock) == {"n": 1}
    store.down = set()
    assert await cache.get_or_set("k", lambda: {"n": 1}, tags=tags) == {"n": 1}


async def test_get_is_a_miss_while_the_store_fails(store: FailingStore) -> None:
    cache = Cache(store)
    await cache.set("k", 1)
    store.down = {"get"}
    assert await cache.get("k") is None
    assert await cache.typed(int).get("k") is None
    store.down = set()
    assert await cache.get("k") == 1


async def test_after_a_failed_read_the_store_is_left_alone(store: FailingStore) -> None:
    store.down = set(OPERATIONS)
    await Cache(store).get_or_set("k", lambda: 1, tags=["t"], lock=True)
    assert store.calls == ["get"]


async def test_concurrent_misses_share_one_call_during_an_outage(store: FailingStore) -> None:
    store.down = set(OPERATIONS)
    cache = Cache(store)
    calls: list[int] = []

    async def factory() -> int:
        calls.append(1)
        await asyncio.sleep(0.02)
        return 7

    assert await asyncio.gather(*(cache.get_or_set("k", factory) for _ in range(5))) == [7] * 5
    assert len(calls) == 1


async def test_a_value_is_not_kept_when_its_tags_could_not_be_read(store: FailingStore) -> None:
    store.tags_down = True
    assert await Cache(store).get_or_set("k", lambda: 1, tags=["t"]) == 1
    assert "set" not in store.calls


async def test_an_entry_whose_tags_cannot_be_checked_is_not_served(store: FailingStore) -> None:
    cache = Cache(store)
    assert await cache.get_or_set("k", lambda: "old", tags=["t"]) == "old"
    store.tags_down = True
    assert await cache.get_or_set("k", lambda: "new", tags=["t"]) == "new"
    assert await cache.get("k") is None


async def test_what_the_caller_must_know_still_raises(store: FailingStore) -> None:
    cache = Cache(store)
    await cache.set("k", "old", tags=["t"])
    store.down = set(OPERATIONS)
    for call in (cache.set("k", "new"), cache.delete("k"), cache.invalidate_tags("t")):
        with pytest.raises(Outage):
            await call


async def test_errors_of_the_application_are_not_swallowed(store: FailingStore) -> None:
    cache = Cache(store)

    def broken() -> Any:
        raise Outage("the database, not the cache")

    with pytest.raises(Outage, match="the database"):
        await cache.get_or_set("k", broken)
    with pytest.raises(TypeError):
        await cache.get_or_set("k", object)


async def test_an_outage_is_logged_without_flooding(
    store: FailingStore, caplog: pytest.LogCaptureFixture
) -> None:
    store.down = set(OPERATIONS)
    cache = Cache(store)
    with caplog.at_level(logging.ERROR, logger="lauren"):
        for _ in range(20):
            await cache.get_or_set("k", lambda: 1)
    assert len(caplog.records) == 1
    assert "cache store failed" in caplog.records[0].message
    assert caplog.records[0].exc_info is not None


def _app(store: FailingStore, runs: list[str]) -> Any:
    @controller("/items")
    class Items:
        @get("/")
        @cache_response(ttl=60, tags=("items",), debug_header=True)
        async def all(self) -> dict[str, int]:
            runs.append("run")
            await asyncio.sleep(0.02)
            return {"n": len(runs)}

    @module(
        controllers=[Items], imports=[StoresModule.for_root(default=lambda: store), CacheModule.for_root()]
    )
    class AppModule: ...

    return LaurenFactory.create(AppModule)


@pytest.mark.parametrize("method", ["GET", "HEAD"])
@failures
def test_a_cached_route_answers_whatever_fails(store: FailingStore, down: list[str], method: str) -> None:
    runs: list[str] = []
    with TestClient(_app(store, runs)) as client:
        store.down = set(down)
        assert client.request(method, "/items/").status_code == 200
        assert runs == ["run"]
        store.down = set()
        assert client.get("/items/").status_code == 200
        assert client.get("/items/").header("x-cache") == "HIT"


def test_concurrent_requests_share_a_response_that_could_not_be_stored(store: FailingStore) -> None:
    runs: list[str] = []
    app = _app(store, runs)
    store.down = set(OPERATIONS)
    with TestClient(app) as client:

        async def burst() -> list[Any]:
            return await asyncio.gather(*(client.arequest("GET", "/items/") for _ in range(5)))

        assert [r.json() for r in asyncio.run(burst())] == [{"n": 1}] * 5
    assert runs == ["run"]
