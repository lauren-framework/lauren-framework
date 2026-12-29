"""``Lock`` — a mutual-exclusion lease over any :class:`Store`.

Acquisition is ``set_if_absent(key, token, ttl=...)`` with a random token;
release is ``delete_if_equal(key, token)``, so a holder whose lease already
expired can never delete a lock another worker acquired since. The TTL is
the lease: a crashed holder blocks others for at most ``ttl`` seconds. With
``renew=True`` a timer of the holder's event loop extends it every ``ttl / 3``.
"""

from __future__ import annotations

import asyncio
import logging
import secrets
import time
from types import TracebackType

from ._protocol import Store, check_ttl, expire_if_equal

_log = logging.getLogger(__name__)

_UNSET: object = object()


class Lock:
    """Async context manager holding the store key ``"lock:<name>"`` for at most ``ttl`` seconds.

    ``wait`` (seconds) is how long :meth:`acquire` keeps retrying, with
    capped exponential backoff starting at ``poll_interval``; ``None`` or
    ``0`` tries once. ``async with`` raises :class:`TimeoutError` when the
    lock could not be acquired.

    ``renew=False``: the lease ends after ``ttl``, also while the holder still
    works, so pick a ``ttl`` longer than the critical section. ``renew=True``
    extends it every ``ttl / 3`` until :meth:`release` or the end of the
    block; a holder that hangs then keeps the lock for as long as it hangs.
    The lock can still be lost, for example when the store is unreachable or
    the event loop is blocked for longer than ``ttl``. The holder keeps
    running: check :attr:`lost` before a step that must not run twice.
    """

    __slots__ = (
        "_deadline",
        "_key",
        "_lost",
        "_name",
        "_poll",
        "_renew",
        "_renewal",
        "_store",
        "_timer",
        "_token",
        "_ttl",
        "_wait",
    )

    def __init__(
        self,
        store: Store,
        name: str,
        *,
        ttl: float,
        wait: float | None = None,
        poll_interval: float = 0.05,
        renew: bool = False,
    ) -> None:
        if not isinstance(name, str) or not name:
            raise ValueError(f"Lock name must be a non-empty string; got {name!r}")
        self._ttl: float = check_ttl(ttl, allow_none=False)  # type: ignore[assignment]
        self._wait = self._check_wait(wait)
        if (
            isinstance(poll_interval, bool)
            or not isinstance(poll_interval, (int, float))
            or poll_interval <= 0
        ):
            raise ValueError(f"poll_interval must be a positive number of seconds; got {poll_interval!r}")
        if not isinstance(renew, bool):
            raise TypeError(f"renew must be a bool; got {renew!r}")
        self._store = store
        self._name = name
        self._key = f"lock:{name}"
        self._poll = float(poll_interval)
        self._token: bytes | None = None
        self._renew = renew
        self._timer: asyncio.TimerHandle | None = None
        self._renewal: asyncio.Task[None] | None = None
        #: ``time.monotonic()`` until which the store has promised the lease.
        self._deadline = 0.0
        self._lost = False

    @staticmethod
    def _check_wait(wait: float | None) -> float | None:
        if wait is None:
            return None
        if isinstance(wait, bool) or not isinstance(wait, (int, float)) or wait < 0:
            raise ValueError(f"wait must be None or a number of seconds >= 0; got {wait!r}")
        return float(wait)

    @property
    def name(self) -> str:
        return self._name

    @property
    def key(self) -> str:
        """The store key holding the lease."""
        return self._key

    @property
    def locked(self) -> bool:
        """``True`` while this object holds the lock (it may still have expired in the store)."""
        return self._token is not None

    @property
    def lost(self) -> bool:
        """``True`` once the lease ended before the holder released it, so another worker may hold it.

        Costs no store call: it is what the last renewal found, and the time since then.
        After :meth:`release` it tells whether the lock was held to the end.
        """
        return self._lost or (self._token is not None and time.monotonic() >= self._deadline)

    async def acquire(self, *, wait: float | None | object = _UNSET) -> bool:
        """Try to take the lock; return ``True`` on success.

        ``wait`` overrides the constructor's value for this call.
        """
        if self._token is not None:
            raise RuntimeError(f"Lock {self._name!r} is already held by this object")
        seconds = self._wait if wait is _UNSET else self._check_wait(wait)  # type: ignore[arg-type]
        token = secrets.token_hex(16).encode("ascii")
        loop = asyncio.get_running_loop()
        deadline = loop.time() + seconds if seconds else None
        delay = self._poll
        while True:
            started = time.monotonic()
            if await self._store.set_if_absent(self._key, token, ttl=self._ttl):
                self._token = token
                self._deadline = started + self._ttl
                self._lost = False
                if self._renew:
                    self._schedule_renewal(started)
                return True
            if deadline is None:
                return False
            remaining = deadline - loop.time()
            if remaining <= 0:
                return False
            await asyncio.sleep(min(delay, remaining))
            delay = min(delay * 2, 1.0)

    async def release(self) -> bool:
        """Release the lock; ``False`` when it was not held or its lease had expired."""
        self._lost = self.lost
        token, self._token = self._token, None
        if token is None:
            return False
        await self._stop_renewal()
        released = await self._store.delete_if_equal(self._key, token)
        self._lost = self._lost or not released
        return released

    def _schedule_renewal(self, last: float) -> None:
        delay = max(0.0, last + self._ttl / 3 - time.monotonic())
        self._timer = asyncio.get_running_loop().call_later(delay, self._start_renewal)

    def _start_renewal(self) -> None:
        self._renewal = asyncio.get_running_loop().create_task(self._renew_lease())

    async def _renew_lease(self) -> None:
        token = self._token
        started = time.monotonic()
        assert token is not None  # ``release()`` cancels this before it can start
        # Past the deadline another worker may have had the lock, even if the key looks free.
        if started < self._deadline:
            try:
                async with asyncio.timeout(self._ttl / 3):
                    kept = await expire_if_equal(self._store, self._key, token, self._ttl)
            except Exception:
                _log.exception("could not renew the lock %r", self._name)
                self._schedule_renewal(started)
                return
            if kept:
                self._deadline = started + self._ttl
                self._schedule_renewal(started)
                return
        self._lost = True
        _log.warning("lost the lock %r while its holder was working; another worker may hold it", self._name)

    async def _stop_renewal(self) -> None:
        """Extend the lease no more; it ends by itself unless it is released."""
        timer, self._timer = self._timer, None
        renewal, self._renewal = self._renewal, None
        if timer is not None:
            timer.cancel()
        if renewal is not None and not renewal.done():
            renewal.cancel()
            await asyncio.wait((renewal,))

    async def __aenter__(self) -> Lock:
        if not await self.acquire():
            raise TimeoutError(f"could not acquire lock {self._name!r} (wait={self._wait!r}s)")
        return self

    async def __aexit__(
        self,
        exc_type: type[BaseException] | None,
        exc: BaseException | None,
        tb: TracebackType | None,
    ) -> None:
        await self.release()

    def __repr__(self) -> str:
        return f"Lock({self._name!r}, ttl={self._ttl}, locked={self.locked})"


__all__ = ["Lock"]
