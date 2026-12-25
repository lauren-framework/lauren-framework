"""The single-runner seam for ``exclusive=True`` jobs (private module).

``SchedulerLock`` is a two-method protocol, so any shared backend can plug in;
``StoreSchedulerLock`` is one over any ``Store``, ``InMemorySchedulerLock`` the
per-process default.
"""

from __future__ import annotations

import heapq
import secrets
from typing import Any, Protocol, runtime_checkable

from .._stores._lock import Lock
from .._stores._protocol import Store
from ..exceptions import DecoratorUsageError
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
    started (the scheduler was stopping, or see below), and only within ``ttl``.

    The claim on a fire does not keep the *next* fire from starting on another
    worker while a long run is still going. A lock prevents that when it also has
    ``async hold_running(key, *, ttl)``. The scheduler calls it with
    ``f"lauren:job:{name}:running"`` before a run of a job with
    ``max_instances=1``. It returns ``None`` when somebody else holds the key,
    and otherwise an object with ``async release()`` and a ``lost`` attribute;
    the lock keeps ``key`` until ``release()`` and lets it expire ``ttl`` seconds
    after a crash. Locks without the method work as before.
    """

    async def acquire(self, key: str, *, ttl: float) -> bool:
        """Claim ``key`` for ``ttl`` seconds; ``False`` when someone else holds it."""
        ...

    async def release(self, key: str) -> None:
        """Drop the claim on ``key`` (no-op when it is not held)."""
        ...


class _RunningHere:
    """A run in this process: held until it is released, so it cannot get lost."""

    __slots__ = ("_key", "_running")

    lost = False

    def __init__(self, running: set[str], key: str) -> None:
        self._running = running
        self._key = key
        running.add(key)

    async def release(self) -> None:
        self._running.discard(self._key)


class InMemorySchedulerLock:
    """A :class:`SchedulerLock` held in this process only (the default).

    Exclusivity is per process: with several workers, each runs every
    exclusive job. Share a store-backed lock across workers, or run
    scheduled work in one dedicated process. ``clock`` measures the TTL
    (the app's scheduler clock when the lock is created by ``ScheduleModule``).
    """

    __slots__ = ("_clock", "_expiry", "_held", "_running")

    def __init__(self, *, clock: Clock | None = None) -> None:
        self._clock: Clock = clock or SystemClock()
        self._held: dict[str, float] = {}
        #: ``(expires, key)`` of every claim, the next to run out first.
        self._expiry: list[tuple[float, str]] = []
        self._running: set[str] = set()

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

    async def hold_running(self, key: str, *, ttl: float) -> Any:
        """Hold ``key`` until its ``release()``; ``None`` when a run holds it already."""
        return None if key in self._running else _RunningHere(self._running, key)

    def __repr__(self) -> str:
        return f"<InMemorySchedulerLock {len(self._held)} claim(s)>"


class StoreSchedulerLock:
    """A :class:`SchedulerLock` over any ``Store``: with a shared one, one worker runs each fire.

    ``ScheduleModule.for_root(lock=StoreSchedulerLock(store))``. A run holds a
    :class:`~lauren.stores.Lock` that is renewed until the run ends, so no other
    worker starts the job meanwhile. Pass the store that ``StoresModule`` also
    gets, which starts and closes it, or ``store.namespace(...)`` when several
    apps share it. Expiry and renewal follow the store's time, not a ``ManualClock``.
    """

    __slots__ = ("_store", "_token")

    def __init__(self, store: Store) -> None:
        if not isinstance(store, Store):
            raise DecoratorUsageError(
                f"StoreSchedulerLock: store must implement Store, got {store!r}",
                detail={"helper": "StoreSchedulerLock", "reason": "invalid_store"},
            )
        self._store = store
        self._token = secrets.token_hex(16).encode("ascii")

    async def acquire(self, key: str, *, ttl: float) -> bool:
        return await self._store.set_if_absent(key, self._token, ttl=ttl)

    async def release(self, key: str) -> None:
        await self._store.delete_if_equal(key, self._token)

    async def hold_running(self, key: str, *, ttl: float) -> Any:
        """Hold ``key`` until its ``release()``, renewed; ``None`` when another run holds it."""
        lock = Lock(self._store, key, ttl=ttl, renew=True)
        return lock if await lock.acquire() else None

    def __repr__(self) -> str:
        return f"StoreSchedulerLock({self._store!r})"


__all__ = ["InMemorySchedulerLock", "SchedulerLock", "StoreSchedulerLock"]
