"""``signals.on(..., background=True, timeout=..., max_running=...)``."""

from __future__ import annotations

import asyncio
import contextvars
import functools
import threading
from collections.abc import Callable
from typing import Any

import pytest

from lauren import LaurenApp, LaurenFactory, controller, get, module
from lauren.signals import (
    LifecycleEvent,
    LifecycleStateChanged,
    RequestComplete,
    ShutdownBegin,
    SignalBus,
    StartupBegin,
    get_default_bus,
    on,
)
from lauren.testing import TestClient


class RecordingLogger:
    def __init__(self) -> None:
        self.warnings: list[str] = []
        self.errors: list[str] = []

    def warn(self, message: str, **_: Any) -> None:
        self.warnings.append(message)

    def error(self, message: str, **_: Any) -> None:
        self.errors.append(message)


@pytest.fixture
def logger() -> RecordingLogger:
    return RecordingLogger()


@pytest.fixture
def bus(logger: RecordingLogger) -> SignalBus:
    return SignalBus(logger=logger)  # type: ignore[arg-type]


async def _app() -> LaurenApp:
    @module()
    class App: ...

    app = LaurenFactory.create(App)
    await app.startup()
    return app


# -- background -----------------------------------------------------------------------


@pytest.mark.parametrize("emit", ["emit", "_emit_to_all", "emit_sync"])
async def test_an_emission_does_not_wait_for_a_background_listener(bus: SignalBus, emit: str) -> None:
    release = asyncio.Event()
    order: list[str] = []

    async def slow(event: LifecycleEvent) -> None:
        await release.wait()
        order.append("slow")

    assert bus.on(StartupBegin, background=True)(slow) is slow
    bus.on(StartupBegin)(lambda event: order.append("next"))
    result = getattr(bus, emit)(StartupBegin())
    if result is not None:
        await result
    assert order == ["next"]
    release.set()
    await bus._drain(30.0)
    assert order == ["next", "slow"]


async def test_a_sync_background_listener_runs_in_a_worker_thread(bus: SignalBus) -> None:
    threads: list[int] = []
    bus.on(StartupBegin, background=True)(lambda event: threads.append(threading.get_ident()))
    await bus.emit(StartupBegin())
    await bus._drain(30.0)
    assert len(threads) == 1
    assert threads[0] != threading.get_ident()


async def test_every_kind_of_async_callable_runs_on_the_event_loop(bus: SignalBus) -> None:
    threads: list[int] = []

    async def listener(event: LifecycleEvent, extra: int = 0) -> None:
        threads.append(threading.get_ident())

    class Callable_:
        async def __call__(self, event: LifecycleEvent) -> None:
            await listener(event)

    def wrapper(event: LifecycleEvent) -> Any:  # called in a thread, awaited on the loop
        return listener(event)

    for fn in (listener, functools.partial(listener, extra=1), Callable_(), wrapper):
        bus.on(StartupBegin, background=True)(fn)
    await bus.emit(StartupBegin())
    await bus._drain(30.0)
    assert threads == [threading.get_ident()] * 4


async def test_a_failing_background_listener_is_logged_by_its_name(
    bus: SignalBus, logger: RecordingLogger
) -> None:
    async def broken(event: LifecycleEvent) -> None:
        raise LookupError("no such row")

    bus.on(StartupBegin, background=True)(broken)
    await bus.emit(StartupBegin())
    await bus._drain(30.0)
    (error,) = logger.errors
    assert "broken failed on StartupBegin: no such row" in error


async def test_a_background_listener_sees_the_context_of_the_emission(bus: SignalBus) -> None:
    tenant: contextvars.ContextVar[str] = contextvars.ContextVar("tenant")
    seen: list[str] = []

    async def listener(event: LifecycleEvent) -> None:
        await asyncio.sleep(0)
        seen.append(tenant.get())
        tenant.set("changed by the listener")

    bus.on(StartupBegin, background=True)(listener)
    for name in ("a", "b"):
        tenant.set(name)
        await bus.emit(StartupBegin())
    assert tenant.get() == "b"
    await bus._drain(30.0)
    assert seen == ["a", "b"]
    assert tenant.get() == "b"


async def test_calls_start_in_the_order_of_the_events(bus: SignalBus) -> None:
    started: list[LifecycleEvent] = []

    async def listener(event: LifecycleEvent) -> None:
        started.append(event)
        await asyncio.sleep(0)

    bus.on(StartupBegin, background=True)(listener)
    events = [StartupBegin() for _ in range(5)]
    for event in events:
        await bus.emit(event)
    await bus._drain(30.0)
    assert [id(e) for e in started] == [id(e) for e in events]


async def test_events_beyond_max_running_are_dropped_and_reported_once(
    bus: SignalBus, logger: RecordingLogger
) -> None:
    release = asyncio.Event()
    calls = 0

    async def slow(event: LifecycleEvent) -> None:
        nonlocal calls
        calls += 1
        await release.wait()

    bus.on(StartupBegin, background=True, max_running=2)(slow)
    for _ in range(7):
        await bus.emit(StartupBegin())
    assert len(logger.warnings) == 1
    assert "has 2 unfinished calls" in logger.warnings[0]
    release.set()
    await bus._drain(30.0)
    assert calls == 2
    assert len(logger.warnings) == 2
    assert "5 event(s) dropped" in logger.warnings[1]
    await bus.emit(StartupBegin())
    await bus._drain(30.0)
    assert calls == 3


async def test_one_listeners_backlog_does_not_drop_events_of_another(bus: SignalBus) -> None:
    release = asyncio.Event()
    seen: list[LifecycleEvent] = []

    async def slow(event: LifecycleEvent) -> None:
        await release.wait()

    async def quick(event: LifecycleEvent) -> None:
        seen.append(event)

    bus.on(StartupBegin, background=True, max_running=1)(slow)
    bus.on(StartupBegin, background=True, max_running=1)(quick)
    for _ in range(3):
        await bus.emit(StartupBegin())
        while len(bus._tasks) > 1:  # until only the slow one is left
            await asyncio.sleep(0)
    release.set()
    await bus._drain(30.0)
    assert len(seen) == 3


def test_without_an_event_loop_a_sync_background_listener_runs_inline(bus: SignalBus) -> None:
    seen: list[str] = []

    async def skipped(event: LifecycleEvent) -> None:
        seen.append("async")

    bus.on(StartupBegin, background=True)(lambda event: seen.append("sync"))
    bus.on(StartupBegin, background=True)(skipped)
    bus.on(StartupBegin, timeout=1)(skipped)
    bus.emit_sync(StartupBegin())
    assert seen == ["sync"]


def test_a_response_does_not_wait_for_a_background_listener() -> None:
    @controller("/x")
    class X:
        @get("/")
        async def index(self) -> dict[str, bool]:
            return {"ok": True}

    @module(controllers=[X])
    class App: ...

    app = LaurenFactory.create(App)

    async def stuck(event: LifecycleEvent) -> None:
        await asyncio.Event().wait()

    app.signals.on(RequestComplete, background=True)(stuck)
    assert TestClient(app).get("/x/").status_code == 200


# -- timeout --------------------------------------------------------------------------


@pytest.mark.parametrize("background", [False, True])
async def test_a_listener_over_its_timeout_is_cancelled_and_logged(
    bus: SignalBus, logger: RecordingLogger, background: bool
) -> None:
    order: list[str] = []

    async def stuck(event: LifecycleEvent) -> None:
        try:
            await asyncio.Event().wait()
        except asyncio.CancelledError:
            order.append("cancelled")
            raise

    bus.on(StartupBegin, background=background, timeout=0.01)(stuck)
    bus.on(StartupBegin)(lambda event: order.append("next"))
    await asyncio.wait_for(bus.emit(StartupBegin()), timeout=30)
    await bus._drain(30.0)
    assert sorted(order) == ["cancelled", "next"]
    (error,) = logger.errors
    assert "stuck failed on StartupBegin: not finished after 0.01 s" in error


async def test_a_listeners_own_timeout_error_keeps_its_message(
    bus: SignalBus, logger: RecordingLogger
) -> None:
    async def listener(event: LifecycleEvent) -> None:
        raise TimeoutError("database did not answer")

    bus.on(StartupBegin, timeout=60)(listener)
    await bus.emit(StartupBegin())
    assert "database did not answer" in logger.errors[0]


async def test_a_timeout_does_not_wait_for_a_worker_thread(bus: SignalBus, logger: RecordingLogger) -> None:
    release = threading.Event()
    bus.on(StartupBegin, background=True, timeout=0.01)(lambda event: release.wait(60))
    try:
        await bus.emit(StartupBegin())
        await asyncio.wait_for(bus._drain(50.0), timeout=30)
        assert "not finished after" in logger.errors[0]
    finally:
        release.set()


# -- registration ---------------------------------------------------------------------


@pytest.mark.parametrize(
    "options",
    [
        {"timeout": 0},
        {"timeout": -1},
        {"timeout": True},
        {"timeout": float("inf")},
        {"timeout": float("nan")},
        {"timeout": "1"},
        {"max_running": 5},
        {"background": True, "max_running": 0},
        {"background": True, "max_running": 1.5},
        {"background": True, "max_running": True},
    ],
)
def test_options_that_make_no_sense_are_refused(bus: SignalBus, options: dict[str, Any]) -> None:
    with pytest.raises(ValueError):
        bus.on(StartupBegin, **options)


async def test_registering_again_replaces_the_options(bus: SignalBus) -> None:
    seen: list[int] = []

    def listener(event: LifecycleEvent) -> None:
        seen.append(threading.get_ident())

    for options in ({}, {"background": True}, {"background": True, "timeout": 5}, {}):
        bus.on(StartupBegin, **options)(listener)  # type: ignore[arg-type]
        assert bus.listener_count(StartupBegin) == 1
    await bus.emit(StartupBegin())
    assert seen == [threading.get_ident()]  # the last registration has no options
    bus.on(StartupBegin, background=True)(listener)
    assert bus.off(StartupBegin, listener) is True
    assert bus.off(StartupBegin, listener) is False
    assert bus.listener_count(StartupBegin) == 0


async def test_options_of_the_default_bus_reach_the_app() -> None:
    never = asyncio.Event()

    async def stuck(event: LifecycleEvent) -> None:
        await never.wait()

    async def limited(event: LifecycleEvent) -> None:
        await never.wait()

    try:
        on(StartupBegin, background=True, max_running=3)(stuck)
        on(StartupBegin, timeout=0.01)(limited)
        app = await asyncio.wait_for(_app(), timeout=30)
        assert len(app.signals._tasks) == 1
        assert not get_default_bus()._tasks
        await app.shutdown(drain_timeout=0.0)
    finally:
        get_default_bus().off(StartupBegin, stuck)
        get_default_bus().off(StartupBegin, limited)


# -- shutdown -------------------------------------------------------------------------


async def test_shutdown_waits_for_background_listeners_of_every_event() -> None:
    app = await _app()
    finished: list[str] = []

    @app.signals.on(LifecycleStateChanged, background=True)
    async def listener(event: LifecycleStateChanged) -> None:  # type: ignore[misc]
        await asyncio.sleep(0.01)
        finished.append(event.current.value)

    await app.shutdown()
    assert finished == ["draining", "stopped"]


async def _wrapped(app: LaurenApp) -> None:
    await asyncio.create_task(app.shutdown(drain_timeout=60.0))


async def _gathered(app: LaurenApp) -> None:
    await asyncio.gather(app.shutdown(drain_timeout=60.0))


async def _with_time_limit(app: LaurenApp) -> None:
    await asyncio.wait_for(app.shutdown(drain_timeout=60.0), timeout=120)


async def _direct(app: LaurenApp) -> None:
    await app.shutdown(drain_timeout=60.0)


@pytest.mark.parametrize("how", [_direct, _wrapped, _gathered, _with_time_limit])
@pytest.mark.parametrize("background", [False, True])
async def test_a_listener_may_shut_the_app_down_in_another_task(
    how: Callable[[LaurenApp], Any], background: bool
) -> None:
    app = await _app()
    done = asyncio.Event()

    async def stop(event: LifecycleEvent) -> None:
        await how(app)
        done.set()

    app.signals.on(StartupBegin, background=background)(stop)
    app.signals.emit_sync(StartupBegin())
    await asyncio.wait_for(done.wait(), timeout=30)
    assert app.lifecycle_state.value == "stopped"


async def test_the_listener_that_shuts_down_does_not_excuse_the_others() -> None:
    app = await _app()
    order: list[str] = []

    async def other(event: LifecycleEvent) -> None:
        await asyncio.sleep(0.01)
        order.append("other")

    async def stop(event: LifecycleEvent) -> None:
        await _wrapped(app)

    app.on_shutdown(lambda: order.append("on_shutdown"))
    app.signals.on(StartupBegin, background=True)(other)
    app.signals.on(StartupBegin, background=True)(stop)
    await app.signals.emit(StartupBegin())
    await asyncio.wait_for(app._shutdown_complete.wait(), timeout=30)
    assert order == ["other", "on_shutdown"]


async def test_a_listener_joining_a_running_shutdown_does_not_break_it() -> None:
    app = await _app()

    @app.signals.on(ShutdownBegin, background=True)
    async def join(event: LifecycleEvent) -> None:
        await app.shutdown()

    await asyncio.wait_for(app.shutdown(drain_timeout=0.05), timeout=30)
    assert app.lifecycle_state.value == "stopped"
