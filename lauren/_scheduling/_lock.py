"""The single-runner seam for ``exclusive=True`` jobs (private module).

``SchedulerLock`` is a two-method protocol so a shared backend (a Redis or
database ``Store`` lock) can plug in later; ``InMemorySchedulerLock`` is the
per-process default.
"""

from __future__ import annotations

import heapq
from typing import Protocol, runtime_checkable

from ._clock import Clock, SystemClock


@runtime_checkable
class SchedulerLock(Protocol):
    """Claims one fire of an ``exclusive=True`` job, cluster-wide when the backend is shared.

    The scheduler calls ``acquire(f"lauren:job:{name}:{fire_time_iso}", ttl=...)``
    before an exclusive run and skips the run (``JobSkipped(reason="locked")``)
    when it returns ``False``. The key names one fire time, so the claim is
    held until ``ttl`` runs out rather than released after the run: a worker
    that gets to a fire late must not run it again. ``ttl`` is therefore longer than
    the time to the next fire, and at least an hour (for intervals under two
    seconds: the ``timeout``, else the period). A claim blocks no other fire, also
    when its holder crashed. ``release`` is called only when a claimed run never
    started (the scheduler was stopping).
    """

    async def acquire(self, key: str, *, ttl: float) -> bool:
        """Claim ``key`` for ``ttl`` seconds; ``False`` when someone else holds it."""
        ...

    async def release(self, key: str) -> None:
        """Drop the claim on ``key`` (no-op when it is not held)."""
        ...


class InMemorySchedulerLock:
    """A :class:`SchedulerLock` held in this process only (the default).

    Exclusivity is per process: with several workers, each runs every
    exclusive job. Share a store-backed lock across workers, or run
    scheduled work in one dedicated process. ``clock`` measures the TTL
    (the app's scheduler clock when the lock is created by ``ScheduleModule``).
    """

    __slots__ = ("_clock", "_expiry", "_held")

    def __init__(self, *, clock: Clock | None = None) -> None:
        self._clock: Clock = clock or SystemClock()
        self._held: dict[str, float] = {}
        #: ``(expires, key)`` of every claim, the next to run out first.
        self._expiry: list[tuple[float, str]] = []

    async def acquire(self, key: str, *, ttl: float) -> bool:
        now = self._clock.monotonic()
        while self._expiry and self._expiry[0][0] <= now:
            expires, stale = heapq.heappop(self._expiry)
            if self._held.get(stale) == expires:  # else released, and perhaps claimed again
                del self._held[stale]
        if key in self._held:
            return False
        self._held[key] = expires = now + max(0.0, ttl)
        heapq.heappush(self._expiry, (expires, key))
        return True

    async def release(self, key: str) -> None:
        self._held.pop(key, None)

    def __repr__(self) -> str:
        return f"<InMemorySchedulerLock {len(self._held)} claim(s)>"


__all__ = ["InMemorySchedulerLock", "SchedulerLock"]
