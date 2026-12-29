"""``exclusive=True`` across workers when a job runs longer than ``lock_ttl``."""

from __future__ import annotations

import asyncio
from typing import Any

import pytest

from lauren import LaurenFactory, injectable, module
from lauren.exceptions import DecoratorUsageError
from lauren.scheduling import (
    InMemorySchedulerLock,
    ManualClock,
    ScheduleModule,
    StoreSchedulerLock,
    cron,
)
from lauren.signals import JobCompleted, JobSkipped, JobStarted
from lauren.stores import MemoryStore, StoresModule

from .test_scheduler_policies import Harness


class PlainStoreLock:
    """A custom lock written against the two-method protocol (the guide's example)."""

    def __init__(self, store: MemoryStore) -> None:
        self.store = store

    async def acquire(self, key: str, *, ttl: float) -> bool:
        return await self.store.set_if_absent(key, b"1", ttl=ttl)

    async def release(self, key: str) -> None:
        await self.store.delete(key)


class Cluster:
    """Two workers on one clock; every run of the job lasts until ``finish`` is set."""

    def __init__(
        self, kind: str, *, clock: ManualClock | None = None, store: MemoryStore | None = None, **options: Any
    ) -> None:
        self.clock = clock or ManualClock()
        # Real time by default: that is when a ``StoreSchedulerLock`` renews its lock.
        self.store = MemoryStore(max_entries=100) if store is None else store
        shared = InMemorySchedulerLock(clock=self.clock)
        self.workers = [
            Harness(lock=shared if kind == "memory" else self.make(kind), clock=self.clock) for _ in range(2)
        ]
        self.finish = asyncio.Event()
        self.error: Exception | None = None
        self.active = self.most_active = 0
        for worker in self.workers:
            worker.registry.add_cron("job", self.job, "* * * * *", exclusive=True, **options)

    def make(self, kind: str) -> Any:
        return {"plain": PlainStoreLock, "store": StoreSchedulerLock}[kind](self.store)

    async def job(self) -> None:
        self.active += 1
        self.most_active = max(self.most_active, self.active)
        try:
            await self.finish.wait()
            if self.error is not None:
                raise self.error
        finally:
            self.active -= 1

    async def start(self) -> None:
        for worker in self.workers:
            await worker.start()

    def offsets(self, kind: Any) -> list[float]:
        return sorted(offset for worker in self.workers for offset in worker.offsets(kind))

    def reasons(self) -> list[str]:
        return [event.reason for worker in self.workers for event in worker.of(JobSkipped)]


@pytest.mark.parametrize("kind", ["memory", "store"])
async def test_a_job_that_outlives_its_ttl_is_not_started_by_another_worker(kind: str) -> None:
    c = Cluster(kind)
    await c.start()
    await c.clock.advance(minutes=3)
    assert c.offsets(JobStarted) == [60.0]
    assert sorted(c.reasons()) == ["locked"] + ["overlap"] * 4
    c.finish.set()
    await c.clock.advance(minutes=1)
    assert c.offsets(JobStarted) == [60.0, 240.0]
    assert c.most_active == 1


async def test_a_custom_lock_with_two_methods_works_as_before() -> None:
    c = Cluster("plain")
    await c.start()
    await c.clock.advance(minutes=2)
    # It claims fires only, so the next one starts on the worker that is free.
    assert c.offsets(JobStarted) == [60.0, 120.0]
    c.finish.set()
    await c.clock.advance(minutes=1)
    assert c.offsets(JobStarted) == [60.0, 120.0, 180.0]


@pytest.mark.parametrize("kind", ["memory", "store"])
async def test_a_queued_fire_runs_on_the_worker_that_is_busy(kind: str) -> None:
    c = Cluster(kind, overlap="queue")
    await c.start()
    await c.clock.advance(minutes=2)
    assert c.offsets(JobStarted) == [60.0]
    c.finish.set()
    await c.clock.advance()
    assert c.offsets(JobStarted) == c.offsets(JobCompleted) == [60.0, 120.0]
    assert c.most_active == 1


@pytest.mark.parametrize("kind", ["memory", "store"])
async def test_concurrent_runs_stay_possible_when_the_job_allows_them(kind: str) -> None:
    c = Cluster(kind, overlap="allow", max_instances=3)
    await c.start()
    await c.clock.advance(minutes=3)
    assert c.offsets(JobStarted) == [60.0, 120.0, 180.0]
    c.finish.set()
    await c.clock.advance()


@pytest.mark.parametrize("ending", ["fails", "times out", "is cancelled"])
async def test_the_next_fire_runs_however_the_last_run_ended(ending: str) -> None:
    c = Cluster("store", timeout=20 if ending == "times out" else None)
    await c.start()
    await c.clock.advance(minutes=1)
    if ending == "fails":
        c.error = LookupError("no")
        c.finish.set()
    elif ending == "is cancelled":
        (run,) = [run for worker in c.workers for run in worker.scheduler._runs]
        run.cancel()
    await c.clock.advance(minutes=1)
    assert c.offsets(JobStarted) == [60.0, 120.0]
    c.finish.set()
    await c.clock.advance()


async def test_the_lock_of_a_worker_that_died_is_free_after_lock_ttl() -> None:
    clock = ManualClock()
    c = Cluster("store", clock=clock, store=MemoryStore(max_entries=100, clock=clock.monotonic))
    # What a killed worker leaves behind: a run that nobody renews any more.
    await c.store.set("lock:lauren:job:job:running", b"dead", ttl=90)
    c.finish.set()
    await c.start()
    await c.clock.advance(minutes=1)
    assert c.offsets(JobStarted) == []
    await c.clock.advance(minutes=1)
    assert c.offsets(JobStarted) == [120.0]


async def test_a_run_that_lost_its_lock_finishes_and_leaves_the_new_lock_alone() -> None:
    c = Cluster("store")
    await c.start()
    await c.clock.advance(minutes=1)
    key = "lock:lauren:job:job:running"
    await c.store.set(key, b"other worker", ttl=600)
    c.finish.set()
    await c.clock.advance()
    assert c.offsets(JobCompleted) == [60.0]
    assert await c.store.get(key) == b"other worker"
    warnings = [message for worker in c.workers for message in worker.logger.messages()]
    assert any("lost its lock" in message for message in warnings)


async def test_a_running_job_is_held_by_renewal_for_longer_than_the_ttl() -> None:
    store = MemoryStore(max_entries=100)
    first, second = StoreSchedulerLock(store), StoreSchedulerLock(store)
    held = await first.hold_running("job", ttl=1.5)
    await asyncio.sleep(1.8)
    assert await second.hold_running("job", ttl=1.5) is None
    assert not held.lost
    await held.release()
    assert await second.hold_running("job", ttl=1.5) is not None


async def test_a_store_lock_releases_only_its_own_claim() -> None:
    clock = ManualClock()
    store = MemoryStore(max_entries=100, clock=clock.monotonic)
    first, second = StoreSchedulerLock(store), StoreSchedulerLock(store)
    assert await first.acquire("fire", ttl=10)
    assert not await second.acquire("fire", ttl=10)
    await clock.advance(11)
    assert await second.acquire("fire", ttl=10)
    await first.release("fire")
    assert not await first.acquire("fire", ttl=10)


async def test_a_claim_that_ran_out_is_not_handed_back() -> None:
    """A two-method lock cannot tell whose claim it deletes, so the scheduler must not ask it to."""
    clock = ManualClock()
    store = MemoryStore(max_entries=100, clock=clock.monotonic)

    answer = asyncio.Event()

    class SlowLock(PlainStoreLock):
        async def acquire(self, key: str, *, ttl: float) -> bool:
            won = await super().acquire(key, ttl=ttl)
            await answer.wait()
            return won

    h = Harness(lock=SlowLock(store), clock=clock)
    h.registry.add_interval("job", lambda: None, seconds=60, exclusive=True)
    await h.start()
    await clock.jump(3901)  # the answer takes longer than the claim lasts ...
    key = "lauren:job:job:2000-01-01T00:00:00+00:00"
    assert await store.set_if_absent(key, b"other worker", ttl=600)  # ... and somebody else takes it
    h.scheduler.stop_firing()
    answer.set()
    await clock.advance()
    assert not h.of(JobStarted)
    assert await store.get(key) == b"other worker"


async def test_shutdown_gives_the_running_lock_back_although_the_store_hangs() -> None:
    """Else its renewal goes on for as long as the process lives, and no worker can start the job."""
    held, go_on = asyncio.Event(), asyncio.Event()
    released: list[str] = []

    class Held:
        lost = False

        async def release(self) -> None:
            released.append("running")

    class HangingLock(InMemorySchedulerLock):
        async def hold_running(self, key: str, *, ttl: float) -> Any:
            held.set()
            await go_on.wait()
            return Held()

        async def release(self, key: str) -> None:
            await asyncio.Event().wait()

    h = Harness(lock=HangingLock())
    h.registry.add_interval("job", lambda: None, seconds=60, exclusive=True)
    await h.start()
    await asyncio.wait_for(held.wait(), 5)
    h.scheduler.stop_firing()
    go_on.set()
    await h.scheduler.drain(0.05)
    assert released == ["running"]
    assert not h.of(JobStarted)


@pytest.mark.parametrize("broken", ["hold_running", "release"])
async def test_a_store_that_fails_is_logged(broken: str) -> None:
    class Held:
        lost = False

        async def release(self) -> None:
            raise ConnectionError("store is down")

    class BrokenLock(InMemorySchedulerLock):
        async def hold_running(self, key: str, *, ttl: float) -> Any:
            if broken == "hold_running":
                raise ConnectionError("store is down")
            return Held()

    h = Harness(lock=BrokenLock())
    h.registry.add_interval("job", lambda: None, seconds=60, exclusive=True)
    await h.start()
    assert len(h.of(JobCompleted)) == (broken == "release")
    assert any("store is down" in message for message in h.logger.messages())


def test_a_store_lock_needs_a_store() -> None:
    with pytest.raises(DecoratorUsageError, match="Store"):
        StoreSchedulerLock(object())  # type: ignore[arg-type]


async def test_a_job_in_an_app_runs_once_on_a_shared_store() -> None:
    clock = ManualClock()
    store = MemoryStore(max_entries=100, clock=clock.monotonic)
    ran: list[int] = []

    def build(worker: int) -> Any:
        @injectable()
        class Jobs:
            @cron("* * * * *", exclusive=True, name="report")
            async def report(self) -> None:
                ran.append(worker)

        schedule = ScheduleModule.for_root(clock=clock, lock=StoreSchedulerLock(store))

        @module(imports=[StoresModule.for_root(default=store), schedule], providers=[Jobs])
        class App: ...

        return LaurenFactory.create(App)

    apps = [build(1), build(2)]
    for app in apps:
        await app.startup()
    await clock.advance(minutes=2)
    for app in apps:
        await app.shutdown()
    assert len(ran) == 2
