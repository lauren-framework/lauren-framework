"""``serve_hypercorn`` around a stand-in for hypercorn; ``tests/e2e`` has the real one."""

from __future__ import annotations

import asyncio
import signal
import sys
import types
from collections.abc import Awaitable, Callable
from typing import Any

import pytest

from lauren import DecoratorUsageError, Lauren, LaurenFactory, controller, get, module
from lauren.servers import serve_hypercorn

from ..integration.disconnect_harness import Harness

Trigger = Callable[[], Awaitable[None]]


@controller("/")
class Slow:
    @get("/slow")
    async def slow(self) -> str:
        await asyncio.sleep(3600)
        return "done"


@module(controllers=[Slow])
class AppModule: ...


@pytest.fixture
def hypercorn(monkeypatch: pytest.MonkeyPatch) -> types.SimpleNamespace:
    """Installs a fake hypercorn; a test sets ``serve`` and may read ``config``."""
    fake = types.SimpleNamespace(serve=None, config=None)

    class Config:
        graceful_timeout = 0.05

    async def serve(app: Any, config: Any, *, shutdown_trigger: Trigger) -> None:
        fake.config = config
        compiled = await app.startup()  # a ``Lauren`` only compiles
        if compiled is not None:
            await compiled.startup()
        await fake.serve(app, shutdown_trigger)

    modules = {
        "hypercorn": types.ModuleType("hypercorn"),
        "hypercorn.asyncio": types.ModuleType("hypercorn.asyncio"),
        "hypercorn.config": types.ModuleType("hypercorn.config"),
    }
    modules["hypercorn.asyncio"].serve = serve  # type: ignore[attr-defined]
    modules["hypercorn.config"].Config = Config  # type: ignore[attr-defined]
    for name, made in modules.items():
        monkeypatch.setitem(sys.modules, name, made)
    return fake


posix_only = pytest.mark.skipif(sys.platform == "win32", reason="a process cannot signal itself there")


async def test_without_hypercorn_the_error_says_what_to_install(monkeypatch: pytest.MonkeyPatch) -> None:
    monkeypatch.setitem(sys.modules, "hypercorn", None)
    monkeypatch.delitem(sys.modules, "hypercorn.asyncio", raising=False)
    with pytest.raises(ImportError, match="pip install hypercorn"):
        await serve_hypercorn(LaurenFactory.create(AppModule))


@pytest.mark.parametrize("delay", [-1, True, "1"])
async def test_an_invalid_delay_is_refused(delay: Any) -> None:
    with pytest.raises(DecoratorUsageError, match=r"serve_hypercorn\.shutdown_delay"):
        await serve_hypercorn(LaurenFactory.create(AppModule), shutdown_delay=delay)


@posix_only
async def test_readiness_fails_during_the_delay(hypercorn: types.SimpleNamespace) -> None:
    seen: list[Any] = []

    async def serve(app: Any, trigger: Trigger) -> None:
        waiting = asyncio.ensure_future(trigger())
        await asyncio.sleep(0.01)
        signal.raise_signal(signal.SIGTERM)
        await asyncio.sleep(0.05)
        seen.append((app.lifecycle_state.name, waiting.done()))
        await waiting

    hypercorn.serve = serve
    before = signal.getsignal(signal.SIGTERM)
    app = Lauren()
    app.include_module(AppModule)
    await serve_hypercorn(app, shutdown_delay=0.3)

    assert seen == [("DRAINING", False)]
    assert hypercorn.config is not None
    assert signal.getsignal(signal.SIGTERM) is before


@posix_only
async def test_a_second_signal_cuts_the_delay_short(hypercorn: types.SimpleNamespace) -> None:
    async def serve(app: Any, trigger: Trigger) -> None:
        waiting = asyncio.ensure_future(trigger())
        for _ in range(2):
            await asyncio.sleep(0.01)
            signal.raise_signal(signal.SIGINT)
        await waiting

    hypercorn.serve = serve
    async with asyncio.timeout(10):
        await serve_hypercorn(LaurenFactory.create(AppModule), shutdown_delay=3600)


@posix_only
async def test_a_server_that_never_ends_is_left_after_the_app_has_stopped(
    hypercorn: types.SimpleNamespace,
) -> None:
    """For example, a WebSocket client that does not answer the close frame."""

    async def serve(app: Any, trigger: Trigger) -> None:
        hypercorn.request = Harness(app, path="/slow").start()
        await asyncio.sleep(0.01)
        signal.raise_signal(signal.SIGTERM)
        await trigger()
        await asyncio.sleep(3600)

    hypercorn.serve = serve
    app = LaurenFactory.create(AppModule)
    async with asyncio.timeout(20):
        await serve_hypercorn(app)

    assert app.lifecycle_state.name == "STOPPED"
    assert hypercorn.request.task.cancelled()


async def test_errors_and_cancellation_of_the_server_are_passed_on(hypercorn: types.SimpleNamespace) -> None:
    async def fails(app: Any, trigger: Trigger) -> None:
        raise OSError("address already in use")

    async def runs(app: Any, trigger: Trigger) -> None:
        await trigger()

    hypercorn.serve = fails
    with pytest.raises(OSError, match="already in use"):
        await serve_hypercorn(LaurenFactory.create(AppModule))

    hypercorn.serve = runs
    serving = asyncio.create_task(serve_hypercorn(LaurenFactory.create(AppModule)))
    await asyncio.sleep(0.05)
    serving.cancel()
    await asyncio.wait({serving}, timeout=5)
    assert serving.cancelled()
