"""How an app's WebSocket connections end when it stops: :class:`WsShutdown` and the per-app registry.

``LaurenApp.close_websockets()`` (called by ``shutdown()``) drives
:meth:`OpenConnections.close_all`; the frame loop in ``_ws_runtime.py`` does the
closing itself, so handlers, ``@on_disconnect`` and teardown run as for any other close.
"""

from __future__ import annotations

import asyncio
import math
from collections.abc import AsyncIterator, Callable, Iterator, Sequence
from contextlib import contextmanager
from dataclasses import dataclass
from time import monotonic
from typing import Any, Protocol, TypeVar

from .exceptions import DecoratorUsageError

T = TypeVar("T")

#: Codes a server may close with to announce that it goes away; 3000-4999 are the application's.
_CODES = frozenset({1000, 1001, 1012, 1013})
#: A close frame's payload holds 125 bytes, two of them the code (RFC 6455 §5.5).
_MAX_REASON_BYTES = 123
#: Seconds a cancelled connection may take to clean up before nobody waits for it any longer.
CANCEL_WAIT = 1.0


@dataclass(frozen=True)
class WsShutdown:
    """How WebSocket connections end when the app shuts down (``ws_shutdown=``).

    * ``code`` / ``reason`` — what the close frame says: ``1001`` (going away),
      ``1012`` (service restart), ``1013`` (try again later), ``1000`` or an
      application code (``3000``-``4999``); the reason is at most 123 bytes.
    * ``grace`` — seconds each connection has, from the moment it is told to
      close, for its running handler, ``@on_disconnect`` and teardown. Its task is
      cancelled afterwards.
    * ``spread`` — tell the connections one after the other over this many seconds
      instead of all at once, so that the clients do not all reconnect together.
    """

    code: int = 1001
    reason: str = "server shutting down"
    grace: float = 5.0
    spread: float = 0.0

    def __post_init__(self) -> None:
        code = self.code
        if type(code) is not int or not (code in _CODES or 3000 <= code <= 4999):
            raise _invalid("code", f"must be 1000, 1001, 1012, 1013 or 3000-4999, got {code!r}")
        if not isinstance(self.reason, str) or len(self.reason.encode()) > _MAX_REASON_BYTES:
            raise _invalid("reason", f"must be a string of at most {_MAX_REASON_BYTES} bytes in UTF-8")
        for name in ("grace", "spread"):
            check_seconds("WsShutdown", name, getattr(self, name))


def check_seconds(config: str, field: str, value: Any) -> None:
    """Refuse a ``field`` of ``config`` that is not a finite number of seconds >= 0."""
    if (
        isinstance(value, bool)
        or not isinstance(value, (int, float))
        or not math.isfinite(value)
        or value < 0
    ):
        raise DecoratorUsageError(
            f"{config}.{field} must be a number of seconds >= 0, got {value!r}",
            detail={"decorator": config, "field": field},
        )


def fit(grace: float, spread: float, timeout: float | None) -> tuple[float, float]:
    """``(grace, spread)`` within ``timeout`` seconds in all: the spread is shortened first."""
    if timeout is None:
        return grace, spread
    grace = min(grace, timeout)
    return grace, min(spread, timeout - grace)


async def paced(items: Sequence[T], spread: float) -> AsyncIterator[T]:
    """Yield ``items`` one after the other, evenly over ``spread`` seconds."""
    start = monotonic()
    for index, item in enumerate(items):
        delay = start + index * spread / len(items) - monotonic()
        if delay > 0:
            await asyncio.sleep(delay)
        yield item


class _Endable(Protocol):
    """What this module needs of a ``WebSocket`` (importing it, even for typing, would be a cycle)."""

    def _end(self, code: int, reason: str) -> None: ...


def _invalid(field: str, message: str) -> DecoratorUsageError:
    return DecoratorUsageError(
        f"WsShutdown.{field} {message}", detail={"decorator": "WsShutdown", "field": field}
    )


class OpenConnections:
    """The WebSocket connections one app serves, by the task that serves them."""

    def __init__(self) -> None:
        self.policy = WsShutdown()
        #: Set from the start of :meth:`close_all` until the app has stopped: upgrades are refused.
        self.closing = False
        self._sockets: dict[asyncio.Task[Any], _Endable] = {}
        #: A task that serves one gateway of a shared connection -> the connection's own task.
        self._carriers: dict[asyncio.Task[Any], asyncio.Task[Any]] = {}
        #: Forget what is kept for clients that lost their connection.
        self._forget: set[Callable[[], None]] = set()

    def __len__(self) -> int:
        return len(self._sockets)

    def add(self, ws: _Endable) -> None:
        task = asyncio.current_task()
        if task is not None:
            self._sockets[task] = ws
        if self.closing:  # the upgrade was already under way
            ws._end(self.policy.code, self.policy.reason)

    @contextmanager
    def carried_by(self, transport: asyncio.Task[Any] | None) -> Iterator[None]:
        """The current task serves a part of the connection that ``transport`` serves."""
        task = asyncio.current_task()
        if task is None or transport is None:
            yield
            return
        self._carriers[task] = transport
        try:
            yield
        finally:
            del self._carriers[task]

    def forget_at_shutdown(self, forget: Callable[[], None]) -> None:
        """Call ``forget`` when the app shuts down: nobody can come back to it."""
        self._forget.add(forget)

    def forget_clients(self) -> None:
        for forget in self._forget:
            forget()

    def discard(self, task: asyncio.Task[Any] | None) -> None:
        if task is not None:
            self._sockets.pop(task, None)

    async def close_all(
        self, *, timeout: float | None = None, caller: asyncio.Task[Any] | None = None
    ) -> None:
        """Tell every connection to close and wait for them, at most ``timeout`` seconds in all.

        A ``timeout`` too short for the policy shortens the spread first, then the grace.
        The connection whose handler runs in the task ``caller`` is left out: it would
        have to wait for itself.
        """
        self.closing = True
        policy = self.policy
        grace, spread = fit(policy.grace, policy.spread, timeout)
        me = self._carriers.get(caller, caller) if caller is not None else None
        targets = [(task, ws) for task, ws in self._sockets.items() if task is not me]
        waits = []
        async for task, ws in paced(targets, spread):
            if not task.done():
                ws._end(policy.code, policy.reason)
                waits.append(asyncio.ensure_future(_finish(task, grace)))
        if waits:
            await asyncio.gather(*waits)


async def _finish(task: asyncio.Task[Any], grace: float) -> None:
    done, _ = await asyncio.wait({task}, timeout=grace)
    if not done:
        task.cancel()
        await asyncio.wait({task}, timeout=CANCEL_WAIT)


__all__ = ["OpenConnections", "WsShutdown"]
