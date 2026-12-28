"""``Lock(renew=True)``: the lease lasts as long as its holder works, and a lost lock is noticed."""

from __future__ import annotations

import asyncio
import time
from collections import Counter
from typing import Any

import pytest

from lauren.stores import Lock, MemoryStore, PrefixedStore
from lauren.testing.store_contract import run_store_contract


class CountingStore(MemoryStore):
    """A backend with the atomic ``expire_if_equal``; counts its calls and fails on demand."""

    def __init__(self) -> None:
        super().__init__(max_entries=100)
        self.calls: Counter[str] = Counter()
        self.failures = 0
        self.hang = False

    async def _call(self, name: str) -> None:
        self.calls[name] += 1
        if name in ("get", "expire", "expire_if_equal"):
            if self.hang:
                await asyncio.sleep(60)
            if self.failures:
                self.failures -= 1
                raise ConnectionError("store is down")

    async def get(self, key: str) -> bytes | None:
        await self._call("get")
        return await super().get(key)

    async def expire(self, key: str, ttl: float) -> bool:
        await self._call("expire")
        return await super().expire(key, ttl)

    async def set_if_absent(self, key: str, value: bytes, *, ttl: float | None = None) -> bool:
        await self._call("set_if_absent")
        return await super().set_if_absent(key, value, ttl=ttl)

    async def expire_if_equal(self, key: str, expected: bytes, ttl: float) -> bool:
        await self._call("expire_if_equal")
        return await super().expire_if_equal(key, expected, ttl)

    async def delete_if_equal(self, key: str, expected: bytes) -> bool:
        await self._call("delete_if_equal")
        return await super().delete_if_equal(key, expected)


class ProtocolOnlyStore:
    """A backend written before ``expire_if_equal`` existed: only the required methods."""

    def __init__(self) -> None:
        self.inner = CountingStore()

    @property
    def calls(self) -> Counter[str]:
        return self.inner.calls

    def __getattr__(self, name: str) -> Any:
        if name == "expire_if_equal":
            raise AttributeError(name)
        return getattr(self.inner, name)

    def namespace(self, prefix: str) -> PrefixedStore:
        return PrefixedStore(self, prefix)  # type: ignore[arg-type]


@pytest.mark.parametrize("namespaced", [False, True])
@pytest.mark.parametrize("backend", [CountingStore, ProtocolOnlyStore])
async def test_a_renewed_lock_outlives_its_ttl_while_the_holder_works(backend: Any, namespaced: bool) -> None:
    store = backend()
    view = store.namespace("jobs") if namespaced else store
    # The event loop may stall for two thirds of the ttl (a busy CI machine) without losing the lock.
    lock = Lock(view, "report", ttl=1.5, renew=True)
    async with lock:
        await asyncio.sleep(1.8)
        assert not await Lock(view, "report", ttl=5).acquire()
        assert not lock.lost
    assert not lock.lost
    renewals = store.calls.copy()
    await asyncio.sleep(0.7)
    assert store.calls == renewals  # renewal ends with the block
    assert await Lock(view, "report", ttl=5).acquire()


async def test_a_lock_is_not_renewed_unless_asked() -> None:
    store = CountingStore()
    async with Lock(store, "report", ttl=0.6) as lock:
        assert not lock.lost
        await asyncio.sleep(0.8)
        assert lock.lost
        assert await Lock(store, "report", ttl=5).acquire()
    assert store.calls["expire_if_equal"] == 0


async def test_a_block_shorter_than_a_third_of_the_ttl_makes_no_extra_store_calls() -> None:
    store = CountingStore()
    async with Lock(store, "report", ttl=30, renew=True):
        await asyncio.sleep(0.05)
    assert store.calls == {"set_if_absent": 1, "delete_if_equal": 1}


async def test_renewal_ends_when_the_holder_fails_or_is_cancelled() -> None:
    store = CountingStore()

    async def work(error: Exception | None) -> None:
        async with Lock(store, "report", ttl=0.3, renew=True):
            if error is not None:
                raise error
            await asyncio.sleep(60)

    with pytest.raises(LookupError):
        await work(LookupError())
    task = asyncio.ensure_future(work(None))
    await asyncio.sleep(0.05)
    task.cancel()
    with pytest.raises(asyncio.CancelledError):
        await task
    before = store.calls.copy()
    await asyncio.sleep(0.3)
    assert store.calls == before
    assert await Lock(store, "report", ttl=5).acquire()


@pytest.mark.parametrize("backend", [CountingStore, ProtocolOnlyStore])
async def test_a_lock_taken_by_another_worker_is_lost_and_left_alone(
    backend: Any, caplog: pytest.LogCaptureFixture
) -> None:
    store = backend()
    async with Lock(store, "report", ttl=0.6, renew=True) as lock:
        await store.set("lock:report", b"other", ttl=50)
        await asyncio.sleep(0.4)
        assert lock.lost
        assert await store.get("lock:report") == b"other"
        remaining = await store.ttl("lock:report")
        assert remaining is not None and remaining > 40
    assert lock.lost
    assert await store.get("lock:report") == b"other"
    assert "'report'" in caplog.text and "lost" in caplog.text


async def test_a_lock_that_vanished_is_lost_after_the_block_without_a_renewal() -> None:
    store = CountingStore()
    async with Lock(store, "report", ttl=30, renew=True) as lock:
        await store.delete("lock:report")
    assert lock.lost
    assert await lock.acquire()
    assert not lock.lost


async def test_one_failed_renewal_does_not_lose_the_lock(caplog: pytest.LogCaptureFixture) -> None:
    store = CountingStore()
    store.failures = 1
    async with Lock(store, "report", ttl=2.4, renew=True) as lock:
        await asyncio.sleep(2.6)
        assert not lock.lost
        assert not await Lock(store, "report", ttl=5).acquire()
    assert "could not renew" in caplog.text


@pytest.mark.parametrize("hang", [False, True])
async def test_a_lock_that_cannot_be_renewed_is_lost_after_its_ttl(hang: bool) -> None:
    store = CountingStore()
    store.failures, store.hang = 0 if hang else 1000, hang
    async with Lock(store, "report", ttl=0.6, renew=True) as lock:
        assert not lock.lost
        await asyncio.sleep(0.8)
        assert lock.lost
        attempts = store.calls["expire_if_equal"]
        await asyncio.sleep(0.4)
        assert store.calls["expire_if_equal"] == attempts  # a lost lock is not taken back


async def test_a_blocked_event_loop_does_not_hide_a_lost_lock() -> None:
    async with Lock(CountingStore(), "report", ttl=0.2, renew=True) as lock:
        time.sleep(0.3)
        assert lock.lost


@pytest.mark.parametrize("check", ["expire_if_equal", "expiry", "lock_renewal"])
async def test_a_store_without_expire_if_equal_passes_the_contract(check: str) -> None:
    now = [0.0]

    def make() -> Any:
        store = ProtocolOnlyStore()
        store.inner._map.clock = lambda: now[0]
        return store

    await run_store_contract(make, advance=lambda s: now.__setitem__(0, now[0] + s), checks=[check])


async def test_the_renewal_check_passes_on_a_store_that_runs_on_real_time() -> None:
    await run_store_contract(CountingStore, advance=asyncio.sleep, checks=["lock_renewal"])


class TenantStore(MemoryStore):
    """A subclass written before ``expire_if_equal`` existed, which keeps its keys under other names."""

    def __init__(self) -> None:
        super().__init__(max_entries=100)

    async def get(self, key: str) -> bytes | None:
        return await super().get(f"tenant/{key}")

    async def expire(self, key: str, ttl: float) -> bool:
        return await super().expire(f"tenant/{key}", ttl)

    async def set_if_absent(self, key: str, value: bytes, *, ttl: float | None = None) -> bool:
        return await super().set_if_absent(f"tenant/{key}", value, ttl=ttl)

    async def delete_if_equal(self, key: str, expected: bytes) -> bool:
        return await super().delete_if_equal(f"tenant/{key}", expected)


@pytest.mark.parametrize("namespaced", [False, True])
async def test_a_subclass_that_does_not_know_expire_if_equal_renews_with_its_own_methods(
    namespaced: bool,
) -> None:
    backend = TenantStore()
    store = backend.namespace("app") if namespaced else backend
    lock = Lock(store, "job", ttl=0.3, renew=True)
    async with lock:
        await asyncio.sleep(0.5)
        assert not await Lock(store, "job", ttl=0.3).acquire()
    assert not lock.lost


class Proxy:
    """Passes everything on to another store, for example to count or to log."""

    def __init__(self, inner: Any) -> None:
        self._inner = inner

    def __getattr__(self, name: str) -> Any:
        return getattr(self._inner, name)


async def test_a_proxy_uses_the_atomic_renewal_of_the_store_behind_it() -> None:
    store = CountingStore()
    async with Lock(Proxy(store), "job", ttl=0.3, renew=True) as lock:  # type: ignore[arg-type]
        await asyncio.sleep(0.2)
    assert not lock.lost
    assert store.calls["expire_if_equal"] >= 1 and store.calls["get"] == store.calls["expire"] == 0


async def test_a_renewal_that_is_on_its_way_ends_with_the_block() -> None:
    """It must neither delay the release nor extend the lease of the next holder."""
    store = CountingStore()
    store.hang = True
    lock = Lock(store, "job", ttl=30, renew=True)
    assert await lock.acquire()
    lock._start_renewal()
    renewal = lock._renewal
    async with asyncio.timeout(5):
        while not store.calls["expire_if_equal"]:
            await asyncio.sleep(0)
        assert await lock.release()
    assert renewal is not None and renewal.cancelled() and not lock.lost
    assert await Lock(store, "job", ttl=5).acquire()


def test_renew_must_be_a_bool() -> None:
    with pytest.raises(TypeError, match="renew"):
        Lock(MemoryStore(max_entries=1), "x", ttl=1, renew=5)  # type: ignore[arg-type]
