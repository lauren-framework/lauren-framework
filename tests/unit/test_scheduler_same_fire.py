"""One fire of an ``exclusive=True`` job runs on one worker, however late the others get to it."""

from __future__ import annotations

import asyncio
from datetime import datetime, timedelta, timezone
from typing import Any
from zoneinfo import ZoneInfo, ZoneInfoNotFoundError

import pytest

from lauren.scheduling import InMemorySchedulerLock, ManualClock
from lauren.signals import JobSkipped, JobStarted
from lauren.stores import MemoryStore

from .test_scheduler_policies import Harness


class StoreLock:
    """A custom lock with the two methods of the protocol, over a store that all workers share."""

    def __init__(self, store: MemoryStore) -> None:
        self.store = store
        self.ttls: list[float] = []

    async def acquire(self, key: str, *, ttl: float) -> bool:
        self.ttls.append(ttl)
        return await self.store.set_if_absent(key, b"1", ttl=ttl)

    async def release(self, key: str) -> None:
        await self.store.delete(key)


class Cluster:
    """Workers with a clock each (``behind`` seconds slow) and one store that keeps the real time."""

    def __init__(self, *behind: float) -> None:
        self.real = ManualClock()
        self.lock = StoreLock(MemoryStore(max_entries=100_000, clock=self.real.monotonic))
        self.workers = [self.worker(seconds) for seconds in behind]

    def worker(self, behind: float = 0) -> Harness:
        now = self.real.now() - timedelta(seconds=behind)
        return Harness(lock=self.lock, clock=ManualClock(start=now))

    async def cron(self, expression: str, fn: Any = lambda: None, **options: Any) -> None:
        for worker in self.workers:
            worker.registry.add_cron("job", fn, expression, exclusive=True, **options)
            await worker.start()

    async def advance(self, seconds: float, *workers: Harness) -> None:
        """Real time passes; a worker that is not named does not notice."""
        for _ in range(int(seconds)):
            await self.real.advance(1)
            for worker in workers:
                await worker.clock.advance(1)

    def runs(self, *more: Harness) -> list[float]:
        return sorted(at for worker in (*self.workers, *more) for at in worker.offsets(JobStarted))


async def test_a_jitter_longer_than_the_timeout_does_not_repeat_a_fire() -> None:
    c = Cluster(0, 0)
    early, late = c.workers
    early.scheduler._rng.uniform = lambda low, high: low  # type: ignore[method-assign]
    late.scheduler._rng.uniform = lambda low, high: high  # type: ignore[method-assign]
    await c.cron("* * * * *", timeout=10, jitter=30)
    await c.advance(100, early, late)
    assert c.runs() == [60.0]


@pytest.mark.parametrize("asleep", [20, 45, 3 * 3600])
@pytest.mark.parametrize("misfire", ["coalesce", "skip"])
async def test_a_worker_that_wakes_up_late_does_not_repeat_a_fire(asleep: int, misfire: str) -> None:
    c = Cluster(0, 0)
    awake, sleeper = c.workers
    await c.cron("0 */4 * * *", timeout=10, misfire=misfire)
    await c.real.jump(4 * 3600)
    await awake.clock.advance(4 * 3600)
    await c.real.jump(asleep)
    await awake.clock.advance(asleep)
    await sleeper.clock.jump(4 * 3600 + asleep)
    assert c.runs() == [4 * 3600.0]
    assert [skip.reason for skip in sleeper.of(JobSkipped)] == [
        "misfire" if misfire == "skip" and asleep > 60 else "locked"
    ]


async def test_an_irregular_schedule_keeps_its_claims_until_the_next_fire() -> None:
    c = Cluster(0, 0)
    awake, sleeper = c.workers
    await c.cron("0 9 * * 1-5", timeout=10)  # EPOCH is a Saturday; Friday to Monday is the longest gap
    friday, sunday = timedelta(days=6, hours=9), timedelta(days=8, hours=20)
    await c.real.jump(friday.total_seconds())
    await awake.clock.advance(friday.total_seconds())
    ran = c.runs()
    assert ran[-1] == friday.total_seconds()
    rest = (sunday - friday).total_seconds()
    await c.real.jump(rest)
    await awake.clock.advance(rest)
    await sleeper.clock.jump(sunday.total_seconds())
    assert c.runs() == ran


@pytest.mark.parametrize("behind", [5, 200])
async def test_clocks_apart_do_not_repeat_a_fire(behind: float) -> None:
    c = Cluster(0, behind)
    await c.cron("* * * * *", timeout=2)
    await c.advance(300, *c.workers)
    runs = c.runs()  # the slow clock also passes a minute or more before the first one starts
    assert runs[-5:] == [60.0, 120.0, 180.0, 240.0, 300.0]
    assert len(runs) == len(set(runs))


async def test_a_restarted_worker_does_not_repeat_a_fire() -> None:
    c = Cluster(0)
    await c.cron("* * * * *", timeout=2)
    await c.advance(65, *c.workers)
    restarted = c.worker(behind=10)  # its clock says 55 s: the fire at 60 s is still to come
    restarted.registry.add_cron("job", lambda: None, "* * * * *", exclusive=True, timeout=2)
    await restarted.start()
    await c.advance(20, *c.workers, restarted)
    assert c.runs(restarted) == [60.0]


async def test_a_queued_fire_that_another_worker_ran_is_not_repeated() -> None:
    c = Cluster(0, 0)
    busy, free = c.workers
    finish = asyncio.Event()
    busy.registry.add_cron("job", finish.wait, "* * * * *", exclusive=True, overlap="queue")
    await busy.start()
    await c.advance(61, busy, free)
    free.registry.add_cron("job", lambda: None, "* * * * *", exclusive=True, overlap="queue")
    await free.start()
    await c.advance(240, busy, free)
    finish.set()
    await busy.clock.advance()
    assert c.runs() == [60.0, 120.0, 180.0, 240.0, 300.0]


async def test_a_fire_that_waited_longer_than_its_claim_is_skipped() -> None:
    """Nobody can tell any more whether another worker ran it."""
    c = Cluster(0)
    (worker,) = c.workers
    finish = asyncio.Event()
    await c.cron("* * * * *", finish.wait, overlap="queue")
    await worker.clock.advance(minutes=2)
    await worker.clock.jump(2 * 3600)
    finish.set()
    await worker.clock.advance()
    assert c.runs() == [60.0]
    assert "misfire" in [skip.reason for skip in worker.of(JobSkipped)]


@pytest.mark.parametrize(
    ("add", "ttl"),
    [
        (lambda r: r.add_interval("job", lambda: None, seconds=60, exclusive=True, timeout=5), 3900),
        (lambda r: r.add_interval("job", lambda: None, seconds=7200, exclusive=True, timeout=5), 7560),
        (lambda r: r.add_interval("job", lambda: None, seconds=1, exclusive=True), 1300),
        (lambda r: r.add_interval("job", lambda: None, seconds=0.5, exclusive=True, timeout=0.2), 800),
    ],
)
async def test_the_length_of_a_claim(add: Any, ttl: float) -> None:
    c = Cluster(0)
    add(c.workers[0].registry)
    await c.workers[0].start()
    assert c.lock.ttls == [ttl]


def _zone(name: str) -> ZoneInfo:
    try:
        return ZoneInfo(name)
    except ZoneInfoNotFoundError:  # pragma: no cover - Windows without tzdata
        pytest.skip(f"time-zone data for {name} is not installed")


async def test_a_claim_lasts_an_hour_longer_when_the_clocks_go_back() -> None:
    paris = _zone("Europe/Paris")
    clock = ManualClock(start=datetime(2025, 10, 25, 12, tzinfo=timezone.utc))
    lock = StoreLock(MemoryStore(max_entries=100, clock=clock.monotonic))
    h = Harness(lock=lock, clock=clock)
    h.registry.add_cron("job", lambda: None, "0 0 * * *", tz=paris, exclusive=True)
    await h.start()
    await clock.advance(hours=12)  # the 26th has 25 hours in Paris
    assert lock.ttls == [25 * 3600 + 60 + 300]


async def test_fires_less_than_a_second_apart_all_run() -> None:
    clock = ManualClock()
    h = Harness(clock=clock)
    h.registry.add_interval("job", lambda: None, seconds=0.5, exclusive=True)
    await h.start()
    for _ in range(6):
        await clock.advance(0.5)
    assert len(h.of(JobStarted)) == 7


async def test_a_job_triggered_by_hand_runs_each_time() -> None:
    clock = ManualClock()
    h = Harness(clock=clock)
    h.registry.add_cron("job", lambda: None, "0 0 1 1 *", exclusive=True)
    await h.start()
    for _ in range(3):
        assert (await h.registry.trigger("job")).status == "completed"
        await clock.advance(1)


async def test_the_in_memory_lock_forgets_claims_that_ran_out() -> None:
    clock = ManualClock()
    lock = InMemorySchedulerLock(clock=clock)
    for number in range(100):
        assert await lock.acquire(f"fire {number}", ttl=10)
        await clock.jump(1)
    assert len(lock._held) <= 11
    assert await lock.acquire("again", ttl=100)
    await lock.release("again")
    assert await lock.acquire("again", ttl=5)
    await clock.jump(6)
    assert await lock.acquire("again", ttl=5)
    await clock.jump(200)
    assert await lock.acquire("last", ttl=5)
    assert len(lock._held) == len(lock._expiry) == 1
