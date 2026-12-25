"""Run a Lauren app under a server that has no graceful shutdown of its own (``serve_hypercorn``).

Nothing here is imported by ``lauren`` itself, and the server only when it is asked for.
"""

from __future__ import annotations

import asyncio
import contextlib
import signal
from collections.abc import Awaitable, Iterable, Iterator
from typing import TYPE_CHECKING, Any

from ._ws_shutdown import CANCEL_WAIT, check_seconds
from .signals import DEFAULT_SIGNALS

if TYPE_CHECKING:
    from ._app import Lauren
    from ._asgi import LaurenApp


async def serve_hypercorn(
    app: LaurenApp | Lauren,
    config: Any = None,
    *,
    shutdown_delay: float = 0.0,
    signals: Iterable[int] = DEFAULT_SIGNALS,
) -> None:
    """Serve ``app`` with hypercorn until a signal arrives, then stop it gracefully.

    ``config`` is a ``hypercorn.config.Config`` (default: ``Config()``, port 8000 of
    localhost). Use it as ``asyncio.run(serve_hypercorn(app, config))``.

    On the first of ``signals`` readiness fails while everything is served for
    ``shutdown_delay`` more seconds. Then ``app.close_connections()`` ends WebSockets
    and endless streams, and hypercorn stops accepting connections. Other requests
    may finish within ``config.graceful_timeout`` seconds (hypercorn's default is 3)
    and are cancelled afterwards; hypercorn alone would wait for them without a limit
    on Python 3.12.1 and newer. ``app.shutdown()`` runs last, through the lifespan.

    A second signal skips what is left of the waiting and cancels the open requests
    at once; ``app.shutdown()`` still runs. ``config.max_requests`` stops the server
    in the same way as a signal. Raises :class:`ImportError` without hypercorn.
    """
    check_seconds("serve_hypercorn", "shutdown_delay", shutdown_delay)
    try:
        from hypercorn.asyncio import serve
        from hypercorn.config import Config
    except ImportError as exc:
        raise ImportError(
            "serve_hypercorn() needs hypercorn; install it with `pip install hypercorn`."
        ) from exc

    if config is None:
        config = Config()
    served: Any = app  # hypercorn's own ASGI types are narrower
    told, hurry = asyncio.Event(), asyncio.Event()
    closing = asyncio.Event()  # hypercorn is about to stop, or has begun to

    def on_signal(signum: int) -> None:
        if told.is_set():
            hurry.set()
            return
        told.set()
        app.begin_draining(reason=f"signal {signal.Signals(signum).name}")

    async def shutdown_trigger() -> None:
        try:
            await told.wait()
            await _unless(hurry, asyncio.sleep(shutdown_delay))
        finally:  # hypercorn cancels this when it stops for ``max_requests``
            await _unless(hurry, app.close_connections())
            closing.set()

    async def bound_the_rest() -> None:
        await closing.wait()
        await _unless(hurry, asyncio.sleep(config.graceful_timeout))
        _cancel_requests(app)
        await asyncio.wait({serving}, timeout=CANCEL_WAIT)
        if not serving.done():  # slow shutdown hooks, or a client that does not hang up
            await app.shutdown()
            await asyncio.wait({serving}, timeout=CANCEL_WAIT)
            serving.cancel("the app has stopped")

    with _handling(signals, on_signal):
        serving = asyncio.ensure_future(serve(served, config, shutdown_trigger=shutdown_trigger))
        bound = asyncio.ensure_future(bound_the_rest())
        try:
            await serving
        except asyncio.CancelledError as exc:
            if exc.args != ("the app has stopped",):
                raise
        finally:
            bound.cancel()


async def _unless(event: asyncio.Event, work: Awaitable[Any]) -> None:
    """Await ``work``, but no longer than until ``event`` is set."""
    task, stop = asyncio.ensure_future(work), asyncio.ensure_future(event.wait())
    try:
        await asyncio.wait({task, stop}, return_when=asyncio.FIRST_COMPLETED)
        if task.done():
            task.result()
    finally:
        task.cancel()
        stop.cancel()


def _cancel_requests(app: Any) -> None:
    """Cancel what ``app`` and the Lauren apps mounted in it are still answering."""
    compiled = getattr(app, "_compiled", app)  # a ``Lauren`` holds its ``LaurenApp`` there
    if compiled is not None:
        for each in compiled._with_mounted():
            for task in tuple(each._in_flight):
                task.cancel()


@contextlib.contextmanager
def _handling(signals: Iterable[int], handler: Any) -> Iterator[None]:
    """Call ``handler(signum)`` on the running loop for ``signals``; the old handlers return afterwards."""
    loop = asyncio.get_running_loop()
    before = {sig: signal.getsignal(sig) for sig in signals}
    of_the_loop = []
    try:
        for sig in before:
            try:
                loop.add_signal_handler(sig, handler, sig)
                of_the_loop.append(sig)
            except NotImplementedError:  # Windows
                signal.signal(sig, lambda signum, _: loop.call_soon_threadsafe(handler, signum))
        yield
    finally:
        for sig in of_the_loop:
            loop.remove_signal_handler(sig)
        for sig, previous in before.items():
            signal.signal(sig, previous if previous is not None else signal.SIG_DFL)


__all__ = ["serve_hypercorn"]
