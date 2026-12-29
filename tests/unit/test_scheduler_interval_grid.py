"""Exclusive ``@interval`` jobs on a shared lock: all workers fire on one grid, not on their own."""

from __future__ import annotations

from datetime import datetime, timedelta, timezone
from typing import Any

import pytest

from lauren.scheduling import InMemorySchedulerLock, ManualClock, StoreSchedulerLock
from lauren.signals import JobCompleted, JobSkipped, JobStarted
from lauren.stores import MemoryStore

from .test_scheduler_policies import Harness

HALF_PAST = datetime(2025, 3, 1, 10, 30, 17, 250_000, tzinfo=timezone.utc)


def noop() -> None:
    return None


class Workers:
    """Schedulers on one clock that starts off every grid, with one store behind their locks."""

    def __init__(self, start: datetime = HALF_PAST) -> None:
        self.clock = ManualClock(start=start)
        self.store = MemoryStore(max_entries=100_000, clock=self.clock.monotonic)
        self.all: list[Harness] = []

    async def start(self, seconds: float, *, lock: Any = None, **options: Any) -> Harness:
        worker = Harness(lock=lock or StoreSchedulerLock(self.store), clock=self.clock)
        worker.registry.add_interval("job", noop, seconds=seconds, **{"exclusive": True, **options})
        await worker.start()
        self.all.append(worker)
        return worker

    def runs(self, kind: Any = JobStarted) -> list[datetime]:
        return sorted(event.scheduled_at for worker in self.all for event in worker.of(kind))


def at(text: str) -> datetime:
    return datetime.fromisoformat(f"2025-03-01T{text}+00:00")


async def test_workers_started_at_different_times_run_each_fire_once() -> None:
    w = Workers()
    await w.start(60)
    await w.clock.advance(20)
    await w.start(60)
    await w.clock.advance(minutes=3)
    assert w.runs() == [at("10:31:00"), at("10:32:00"), at("10:33:00")]
    assert w.runs(JobCompleted) == w.runs()
    assert [skip.reason for worker in w.all for skip in worker.of(JobSkipped)] == ["locked"] * 3


async def test_a_restart_does_not_run_the_job_again() -> None:
    w = Workers()
    for _ in range(5):
        worker = await w.start(3600)
        await w.clock.advance(minutes=10)
        worker.scheduler.stop_firing()
    assert w.runs() == [at("11:00:00")]


async def test_the_first_fire_waits_for_the_initial_delay() -> None:
    w = Workers()
    await w.start(60, initial_delay=90)
    await w.clock.advance(minutes=3)
    assert w.runs() == [at("10:32:00"), at("10:33:00")]


async def test_a_start_on_the_grid_fires_at_once() -> None:
    """``ManualClock()`` starts at midnight, so tests that expect a run at the start keep it."""
    clock = ManualClock()
    h = Harness(lock=StoreSchedulerLock(MemoryStore(max_entries=100)), clock=clock)
    h.registry.add_interval("job", noop, seconds=45, exclusive=True)
    await h.start()
    await clock.advance(45)
    assert h.offsets(JobStarted) == [0.0, 45.0]


async def test_an_interval_that_does_not_divide_a_day_keeps_its_length_at_midnight() -> None:
    w = Workers()
    await w.start(7 * 3600)
    await w.clock.advance(hours=5)
    await w.start(7 * 3600)
    await w.clock.advance(days=3)
    runs = w.runs()
    assert len(runs) in (10, 11)
    assert {b - a for a, b in zip(runs, runs[1:])} == {timedelta(hours=7)}


@pytest.mark.parametrize("seconds", [0.25, 0.1, 1, 1.5, 0.3])
async def test_short_intervals_share_the_grid_too(seconds: float) -> None:
    w = Workers()
    await w.start(seconds)
    await w.clock.advance(0.07)
    await w.start(seconds)
    for _ in range(30):
        await w.clock.advance(seconds)
    runs = w.runs()
    assert len(runs) in (30, 31)
    assert {b - a for a, b in zip(runs, runs[1:])} == {timedelta(seconds=seconds)}


async def test_jitter_delays_a_fire_but_does_not_repeat_it() -> None:
    w = Workers()
    for _ in range(3):
        await w.start(60, jitter=30, timeout=5)
        await w.clock.advance(7)
    await w.clock.advance(minutes=5)
    runs = w.runs()
    assert runs == [at(f"10:3{minute}:00") for minute in range(1, 1 + len(runs))]
    assert len(runs) in (4, 5)


async def test_a_changed_interval_shares_the_fires_both_grids_have() -> None:
    w = Workers()
    await w.start(60)
    await w.start(90)
    await w.clock.advance(minutes=6)
    runs = w.runs()
    assert len(runs) == len(set(runs)) == 6 + 4 - 2  # 10:33:00 and 10:36:00 are on both


async def test_a_clock_that_was_set_forward_or_back_returns_to_the_grid() -> None:
    class SetClock(ManualClock):
        offset = timedelta(0)

        def now(self) -> datetime:
            return super().now() + self.offset

    clocks = [SetClock(start=HALF_PAST), SetClock(start=HALF_PAST)]
    store = MemoryStore(max_entries=100)
    workers = [Harness(lock=StoreSchedulerLock(store), clock=clock) for clock in clocks]
    for worker in workers:
        worker.registry.add_interval("job", noop, seconds=60, exclusive=True)
        await worker.start()
    clocks[1].offset = timedelta(seconds=100)
    for clock in clocks:
        await clock.advance(minutes=5)
    clocks[1].offset = timedelta(seconds=-100)
    for clock in clocks:
        await clock.advance(minutes=5)
    runs = sorted(event.scheduled_at for worker in workers for event in worker.of(JobStarted))
    assert len(runs) == len(set(runs)) >= 10
    assert all(run.second == run.microsecond == 0 for run in runs)


async def test_a_worker_that_wakes_up_late_runs_the_latest_fire_once() -> None:
    w = Workers()
    await w.start(60)
    await w.clock.jump(3600)
    assert w.runs() == [at("11:30:00")]
    await w.clock.advance(60)
    assert w.runs() == [at("11:30:00"), at("11:31:00")]


async def test_a_paused_job_resumes_on_the_grid() -> None:
    w = Workers()
    worker = await w.start(60)
    worker.registry.pause("job")
    await w.clock.advance(minutes=2)
    worker.registry.resume("job")
    await w.clock.advance(minutes=1)
    assert w.runs() == [at("10:33:00")]


@pytest.mark.parametrize("case", ["not exclusive", "in-memory lock", "fixed_delay"])
async def test_other_intervals_count_from_the_start_of_the_worker(case: str) -> None:
    w = Workers()
    options: dict[str, Any] = {
        "not exclusive": {"exclusive": False},
        "in-memory lock": {"lock": InMemorySchedulerLock(clock=w.clock)},
        "fixed_delay": {"mode": "fixed_delay"},
    }[case]
    await w.start(60, **options)
    await w.clock.advance(60)
    assert w.runs() == [HALF_PAST, HALF_PAST + timedelta(seconds=60)]


async def test_next_run_at_tells_the_fire_on_the_grid() -> None:
    w = Workers()
    worker = await w.start(60)
    assert worker.registry.job("job").next_run_at == at("10:31:00")
