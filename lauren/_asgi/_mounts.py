"""The lifecycle of mounted sub-applications.

``LaurenApp.mount()`` routes requests to a sub-application; this module makes the
parent own the sub-application's *lifetime* too (F25). During
:meth:`LaurenApp.startup` the parent starts every mounted Lauren application
(``LaurenApp`` or the imperative ``Lauren``) and relays the ASGI lifespan
protocol to every foreign ASGI application; :meth:`LaurenApp.shutdown` stops
them in reverse order, before the parent's own ``@pre_destruct`` hooks.

Nothing here runs on the request path.
"""

from __future__ import annotations

import asyncio
import functools
from dataclasses import dataclass
from typing import Any, Awaitable, Callable, Sequence

from ..exceptions import StartupError
from ..logging import Logger
from ..signals import AppLifecycleState

_ASGISend = Callable[[dict[str, Any]], Awaitable[None]]


class ForeignLifespan:
    """Drive the ASGI lifespan protocol of one foreign application in a background task.

    :meth:`start` answers ``False`` for an application that does not speak
    lifespan (it raised, or returned, before reporting ``startup.complete`` — the
    way ASGI servers detect it), raises :class:`_LifespanFailed` when the
    application reports ``startup.failed`` and ``True`` once it is running.
    """

    def __init__(self, app: Callable[..., Awaitable[None]]) -> None:
        self._app = app
        self._inbox: asyncio.Queue[dict[str, Any]] = asyncio.Queue()
        self._started = asyncio.Event()
        self._stopped = asyncio.Event()
        self._failure: str | None = None
        self._task: asyncio.Task[None] | None = None
        #: Why the application is considered not to support lifespan, for the log.
        self.unsupported_reason: str = ""

    async def start(self) -> bool:
        scope = {"type": "lifespan", "asgi": {"version": "3.0", "spec_version": "2.0"}, "state": {}}
        self._inbox.put_nowait({"type": "lifespan.startup"})

        async def run() -> None:
            await self._app(scope, self._inbox.get, self._send)

        self._task = asyncio.get_running_loop().create_task(run(), name="lauren mount lifespan")
        started = asyncio.ensure_future(self._started.wait())
        try:
            await asyncio.wait({started, self._task}, return_when=asyncio.FIRST_COMPLETED)
        finally:
            started.cancel()
        if self._failure is not None:
            await self._reap(self._task)
            raise _LifespanFailed(self._failure)
        if self._started.is_set():
            return True
        error = None if self._task.cancelled() else self._task.exception()
        self.unsupported_reason = (
            f"it raised {type(error).__name__}: {error}" if error is not None else "it returned immediately"
        )
        return False

    async def stop(self, *, timeout: float) -> None:
        """Send ``lifespan.shutdown`` and wait (at most ``timeout`` seconds) for the application."""
        task = self._task
        if task is None or task.done():
            return
        self._inbox.put_nowait({"type": "lifespan.shutdown"})
        stopped = asyncio.ensure_future(self._stopped.wait())
        try:
            await asyncio.wait({stopped, task}, timeout=timeout, return_when=asyncio.FIRST_COMPLETED)
        finally:
            stopped.cancel()
        await self._reap(task, timeout=timeout)
        if self._failure is not None:
            raise _LifespanFailed(self._failure)

    @staticmethod
    async def _reap(task: asyncio.Task[None], *, timeout: float = 1.0) -> None:
        done, _ = await asyncio.wait({task}, timeout=timeout)
        if not done:
            task.cancel()
            await asyncio.wait({task})
        if not task.cancelled():
            task.exception()  # retrieved: a failing sub-app must not log "never retrieved"

    async def _send(self, message: dict[str, Any]) -> None:
        kind = message.get("type")
        if kind == "lifespan.startup.complete":
            self._started.set()
        elif kind == "lifespan.shutdown.complete":
            self._stopped.set()
        elif kind in ("lifespan.startup.failed", "lifespan.shutdown.failed"):
            self._failure = str(message.get("message", "")) or str(kind)
            self._started.set()
            self._stopped.set()
        else:
            raise RuntimeError(f"unexpected ASGI message {kind!r} on a lifespan scope")


class _LifespanFailed(Exception):
    """A foreign application reported ``lifespan.startup.failed`` / ``shutdown.failed``."""


@dataclass(slots=True)
class _Started:
    """One mounted application this parent started (and therefore stops)."""

    prefix: str
    #: ``await stop(drain_timeout)`` shuts the application down again.
    stop: Callable[[float], Awaitable[None]]


def lauren_app_of(app: Any) -> Any | None:
    """The compiled ``LaurenApp`` behind a mounted object, or ``None`` for a foreign ASGI app.

    An imperative :class:`~lauren.Lauren` compiles here (building never awaits).
    """
    from . import LaurenApp

    if isinstance(app, LaurenApp):
        return app
    from .._app import Lauren

    if isinstance(app, Lauren):
        compiled: Any = app._compile_now()
        return compiled
    return None


class MountLifecycle:
    """The mounted applications a parent started, in start order."""

    def __init__(self) -> None:
        self._started: list[_Started] = []

    @property
    def active(self) -> bool:
        """``True`` while this parent owns at least one running mounted application."""
        return bool(self._started)

    async def start(self, owner: Any, mounts: Sequence[tuple[str, Any, bool]], *, logger: Logger) -> None:
        """Start every mount in registration order; on a failure stop the ones already started."""
        try:
            for prefix, app, relay_lifespan in mounts:
                await self._start_one(owner, prefix, app, relay_lifespan, logger=logger)
        except BaseException:
            await self.stop(drain_timeout=1.0, logger=logger)
            raise

    async def _start_one(
        self, owner: Any, prefix: str, app: Any, relay_lifespan: bool, *, logger: Logger
    ) -> None:
        try:
            sub = lauren_app_of(app)
        except Exception as exc:
            raise _mount_error(prefix, exc) from exc
        if sub is not None:
            state = sub.lifecycle_state
            # A sub-app that is already running (or stopped) is not ours to start; one whose
            # own startup failed is retried, like ``LaurenApp.startup`` itself allows.
            startable = state is AppLifecycleState.CREATED or (
                state is AppLifecycleState.FAILED and not sub._shutdown_running
            )
            if sub is owner or not startable:
                logger.verbose(
                    f"mounted application at {prefix!r} is already {state.value}; leaving it alone",
                    context="Mount",
                    prefix=prefix,
                )
                return
            try:
                await sub.startup()
            except Exception as exc:
                raise _mount_error(prefix, exc) from exc
            self._started.append(_Started(prefix, functools.partial(_shutdown_lauren, sub)))
            logger.log(f"Started mounted application at {prefix!r}", context="Mount", prefix=prefix)
            return
        if not relay_lifespan:
            return
        relay = ForeignLifespan(app)
        try:
            supported = await relay.start()
        except _LifespanFailed as exc:
            raise _mount_error(prefix, exc) from exc
        if not supported:
            logger.verbose(
                f"mounted ASGI application at {prefix!r} does not support lifespan ({relay.unsupported_reason})",
                context="Mount",
                prefix=prefix,
            )
            return
        self._started.append(_Started(prefix, functools.partial(_stop_relay, relay)))
        logger.log(
            f"Started mounted ASGI application at {prefix!r} (lifespan)", context="Mount", prefix=prefix
        )

    async def stop(self, *, drain_timeout: float, logger: Logger) -> None:
        """Stop what this parent started, newest first; a failing sub-application is logged, not raised."""
        started, self._started = self._started, []
        for entry in reversed(started):
            try:
                await entry.stop(drain_timeout)
            except Exception as exc:
                logger.error(
                    f"mounted application at {entry.prefix!r} failed to stop: {type(exc).__name__}: {exc}",
                    context="Mount",
                    prefix=entry.prefix,
                    error=type(exc).__name__,
                )
            else:
                logger.log(
                    f"Stopped mounted application at {entry.prefix!r}", context="Mount", prefix=entry.prefix
                )


async def _shutdown_lauren(sub: Any, drain_timeout: float) -> None:
    await sub.shutdown(drain_timeout=drain_timeout)


async def _stop_relay(relay: ForeignLifespan, drain_timeout: float) -> None:
    await relay.stop(timeout=drain_timeout)


def _mount_error(prefix: str, exc: BaseException) -> StartupError:
    return StartupError(
        f"mounted application at {prefix!r} failed to start: {exc}",
        detail={"mount": prefix, "reason": "mount_startup_failed", "error": type(exc).__name__},
    )


__all__ = ["ForeignLifespan", "MountLifecycle", "lauren_app_of"]
