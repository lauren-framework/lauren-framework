"""Unit tests for :class:`lauren.signals.SignalBus`.

Exercises the event bus in isolation (no ASGI app, no dispatcher) to
pin the behavioural contract that the framework's lifecycle-event
plumbing relies on:

* Listener registration is idempotent; re-registering the same
  callable is a no-op.
* ``off()`` returns a clean bool and never raises.
* ``emit`` walks the MRO so base-class listeners see every subclass
  event.
* Listener errors are swallowed and logged, never propagated.
* Async listeners are awaited sequentially in registration order.
* Snapshot semantics: mutating the listener set *during* emit does
  not affect the in-flight iteration.
"""

from __future__ import annotations

import asyncio
import dataclasses
import gc
import time
from typing import Any

import pytest

from lauren import LaurenFactory, module
from lauren.signals import (
    LifecycleEvent,
    RequestComplete,
    RequestFinished,
    RequestReceived,
    RequestRouted,
    ShutdownBegin,
    SignalBus,
    StartupBegin,
    StartupComplete,
)


# ---------------------------------------------------------------------------
# Registration + idempotency
# ---------------------------------------------------------------------------


async def test_emit_with_no_listeners_is_a_no_op() -> None:
    bus = SignalBus()
    await bus.emit(StartupBegin())  # must not raise


async def test_listener_receives_its_event() -> None:
    bus = SignalBus()
    seen: list[LifecycleEvent] = []

    @bus.on(StartupComplete)
    def listener(event: StartupComplete) -> None:
        seen.append(event)

    evt = StartupComplete(duration_s=0.5)
    await bus.emit(evt)
    assert seen == [evt]


async def test_registering_same_listener_twice_is_idempotent() -> None:
    bus = SignalBus()
    counter = {"n": 0}

    def listener(event: LifecycleEvent) -> None:
        counter["n"] += 1

    bus.on(StartupBegin)(listener)
    bus.on(StartupBegin)(listener)
    await bus.emit(StartupBegin())
    assert counter["n"] == 1


async def test_off_removes_registered_listener() -> None:
    bus = SignalBus()
    calls: list[str] = []

    def listener(event: LifecycleEvent) -> None:
        calls.append("hit")

    bus.on(StartupBegin)(listener)
    assert bus.off(StartupBegin, listener) is True
    await bus.emit(StartupBegin())
    assert calls == []


async def test_off_on_missing_listener_returns_false() -> None:
    bus = SignalBus()
    assert bus.off(StartupBegin, lambda e: None) is False


async def test_clear_drops_every_listener() -> None:
    bus = SignalBus()
    bus.on(StartupBegin)(lambda e: None)
    bus.on(RequestComplete)(lambda e: None)
    assert bus.listener_count(StartupBegin) == 1
    bus.clear()
    assert bus.listener_count(StartupBegin) == 0
    assert bus.listener_count(RequestComplete) == 0


# ---------------------------------------------------------------------------
# MRO dispatch — base-class listeners see every subclass event
# ---------------------------------------------------------------------------


async def test_base_class_listener_catches_every_subclass() -> None:
    """A listener registered on :class:`LifecycleEvent` must receive
    every subclass event, making it a firehose suitable for tracing.
    """
    bus = SignalBus()
    seen: list[type] = []

    @bus.on(LifecycleEvent)
    def trace(event: LifecycleEvent) -> None:
        seen.append(type(event))

    await bus.emit(StartupBegin())
    await bus.emit(RequestReceived(request=None))
    await bus.emit(ShutdownBegin())

    assert seen == [StartupBegin, RequestReceived, ShutdownBegin]


async def test_specific_listener_does_not_receive_sibling_events() -> None:
    """A listener on ``StartupBegin`` must not fire on ``ShutdownBegin``."""
    bus = SignalBus()
    seen: list[type] = []

    @bus.on(StartupBegin)
    def on_start(event: StartupBegin) -> None:
        seen.append(type(event))

    await bus.emit(ShutdownBegin())
    assert seen == []


async def test_specific_listener_does_not_receive_parent_plain_event() -> None:
    """A listener on ``StartupComplete`` should not catch a bare
    :class:`LifecycleEvent` (which is the base class)."""
    bus = SignalBus()
    seen = []
    bus.on(StartupComplete)(lambda e: seen.append(e))

    await bus.emit(LifecycleEvent())  # bare base class
    assert seen == []


# ---------------------------------------------------------------------------
# Async listeners are awaited sequentially in registration order
# ---------------------------------------------------------------------------


async def test_async_listeners_run_in_registration_order() -> None:
    bus = SignalBus()
    order: list[str] = []

    @bus.on(StartupBegin)
    async def first(event: LifecycleEvent) -> None:
        await asyncio.sleep(0)
        order.append("first")

    @bus.on(StartupBegin)
    async def second(event: LifecycleEvent) -> None:
        order.append("second")

    await bus.emit(StartupBegin())
    assert order == ["first", "second"]


async def test_sync_and_async_listeners_coexist() -> None:
    bus = SignalBus()
    order: list[str] = []

    @bus.on(StartupBegin)
    def sync_listener(event: LifecycleEvent) -> None:
        order.append("sync")

    @bus.on(StartupBegin)
    async def async_listener(event: LifecycleEvent) -> None:
        order.append("async")

    await bus.emit(StartupBegin())
    assert order == ["sync", "async"]


# ---------------------------------------------------------------------------
# Listener-error isolation
# ---------------------------------------------------------------------------


async def test_listener_exception_does_not_break_other_listeners() -> None:
    bus = SignalBus()
    observations: list[str] = []

    @bus.on(StartupBegin)
    def bad(event: LifecycleEvent) -> None:
        raise RuntimeError("kaboom")

    @bus.on(StartupBegin)
    def good(event: LifecycleEvent) -> None:
        observations.append("good")

    # Must not raise \u2014 observability must not break the app.
    await bus.emit(StartupBegin())
    assert observations == ["good"]


async def test_async_listener_exception_is_swallowed() -> None:
    bus = SignalBus()
    reached_second = {"yes": False}

    @bus.on(StartupBegin)
    async def bad(event: LifecycleEvent) -> None:
        raise ValueError("nope")

    @bus.on(StartupBegin)
    async def ok(event: LifecycleEvent) -> None:
        reached_second["yes"] = True

    await bus.emit(StartupBegin())
    assert reached_second["yes"] is True


# ---------------------------------------------------------------------------
# Snapshot semantics \u2014 self-modifying listeners don't corrupt emit
# ---------------------------------------------------------------------------


async def test_listener_registering_sibling_during_emit_is_safe() -> None:
    """A listener that registers a second listener mid-emit should
    not see the new listener fire until the *next* emit. Otherwise
    a misbehaving listener could create an unbounded dispatch loop
    simply by re-registering itself.
    """
    bus = SignalBus()
    call_log: list[str] = []

    def late_listener(event: LifecycleEvent) -> None:
        call_log.append("late")

    @bus.on(StartupBegin)
    def registrar(event: LifecycleEvent) -> None:
        call_log.append("registrar")
        bus.on(StartupBegin)(late_listener)

    await bus.emit(StartupBegin())
    # Only registrar fires on this emit; late is queued for next.
    assert call_log == ["registrar"]
    await bus.emit(StartupBegin())
    assert call_log == ["registrar", "registrar", "late"]


async def test_listener_count_walks_mro_correctly() -> None:
    bus = SignalBus()
    bus.on(LifecycleEvent)(lambda e: None)
    bus.on(StartupBegin)(lambda e: None)
    bus.on(StartupBegin)(lambda e: None)
    # StartupBegin inherits one MRO listener and has two direct ones.
    assert bus.listener_count(StartupBegin) == 3
    # LifecycleEvent only has its direct listener.
    assert bus.listener_count(LifecycleEvent) == 1


# ---------------------------------------------------------------------------
# emit_sync \u2014 scheduling async listeners onto the current loop
# ---------------------------------------------------------------------------


async def test_emit_sync_schedules_async_listener_on_running_loop() -> None:
    bus = SignalBus()
    done = asyncio.Event()

    @bus.on(StartupBegin)
    async def later(event: LifecycleEvent) -> None:
        done.set()

    bus.emit_sync(StartupBegin())
    await asyncio.wait_for(done.wait(), timeout=1.0)
    assert done.is_set()


def test_emit_sync_without_running_loop_drops_async_listener() -> None:
    """Called from a sync context with no loop, async listeners are\n    dropped (with their coroutines closed to avoid the\n    'never awaited' warning) rather than raising or creating a\n    new loop."""
    bus = SignalBus()

    async def al(event: LifecycleEvent) -> None:
        pass

    bus.on(StartupBegin)(al)
    # Must not raise.
    bus.emit_sync(StartupBegin())


class _Errors:
    """The two ``Logger`` methods the bus uses."""

    def __init__(self) -> None:
        self.lines: list[str] = []

    def error(self, message: str, **_: Any) -> None:
        self.lines.append(message)

    def warn(self, message: str, **_: Any) -> None:
        self.lines.append(message)


async def test_emit_sync_keeps_a_waiting_async_listener_alive() -> None:
    """The event loop itself only refers weakly to a task."""
    bus = SignalBus()
    done: list[str] = []

    @bus.on(StartupBegin)
    async def later(event: LifecycleEvent) -> None:
        await asyncio.sleep(0.02)
        done.append("ran")

    bus.emit_sync(StartupBegin())
    await asyncio.sleep(0)
    assert len(bus._tasks) == 1
    gc.collect()
    await bus._drain(5.0)
    assert done == ["ran"]
    await asyncio.sleep(0)
    assert not bus._tasks


async def test_emit_sync_logs_the_failure_of_an_async_listener() -> None:
    log = _Errors()
    bus = SignalBus(log)  # type: ignore[arg-type]

    @bus.on(StartupBegin)
    async def broken(event: LifecycleEvent) -> None:
        await asyncio.sleep(0)
        raise RuntimeError("kaboom")

    bus.emit_sync(StartupBegin())
    await bus._drain(5.0)
    (line,) = log.lines
    assert "broken failed on StartupBegin: kaboom" in line


async def test_drain_cancels_what_exceeds_its_budget() -> None:
    log = _Errors()
    bus = SignalBus(log)  # type: ignore[arg-type]
    seen: list[str] = []

    @bus.on(StartupBegin)
    async def endless(event: LifecycleEvent) -> None:
        try:
            await asyncio.Event().wait()
        finally:
            seen.append("cancelled")

    bus.emit_sync(StartupBegin())
    await bus._drain(0.0)
    assert seen == ["cancelled"]
    assert "cancelling 1 task(s)" in log.lines[0]


async def test_drain_ends_although_a_listener_keeps_emitting() -> None:
    bus = SignalBus(_Errors())  # type: ignore[arg-type]

    @bus.on(StartupBegin)
    async def again(event: LifecycleEvent) -> None:
        bus.emit_sync(StartupBegin())

    bus.emit_sync(StartupBegin())
    await asyncio.wait_for(bus._drain(0.02), timeout=30)
    bus.clear()


async def test_shutdown_waits_for_listeners_before_the_on_shutdown_callbacks() -> None:
    @module()
    class App: ...

    app = LaurenFactory.create(App)
    await app.startup()
    order: list[str] = []

    @app.signals.on(StartupBegin)
    async def flush(event: LifecycleEvent) -> None:
        await asyncio.sleep(0.01)
        order.append("listener")

    app.on_shutdown(lambda: order.append("on_shutdown"))
    app.signals.emit_sync(StartupBegin())
    await app.shutdown()
    assert order == ["listener", "on_shutdown"]


async def test_a_listener_may_shut_the_app_down_itself() -> None:
    @module()
    class App: ...

    app = LaurenFactory.create(App)
    await app.startup()
    done = asyncio.Event()

    @app.signals.on(StartupBegin)
    async def stop(event: LifecycleEvent) -> None:
        await app.shutdown(drain_timeout=60.0)
        done.set()

    app.signals.emit_sync(StartupBegin())
    await asyncio.wait_for(done.wait(), timeout=30)


# ---------------------------------------------------------------------------
# The resolved listeners are cached per event class
# ---------------------------------------------------------------------------


@pytest.mark.parametrize("emit", ["emit", "_emit_to_all", "emit_sync"])
async def test_every_registration_change_reaches_the_next_event(emit: str) -> None:
    bus = SignalBus()
    seen: list[str] = []

    async def fire() -> list[str]:
        seen.clear()
        result = getattr(bus, emit)(StartupBegin())
        if result is not None:
            await result
        return list(seen)

    def exact(event: LifecycleEvent) -> None:
        seen.append("exact")

    def base(event: LifecycleEvent) -> None:
        seen.append("base")

    assert await fire() == []
    bus.on(LifecycleEvent)(base)
    assert await fire() == ["base"]
    bus.on(StartupBegin)(exact)
    assert await fire() == ["exact", "base"]
    assert bus.off(LifecycleEvent, base)
    assert await fire() == ["exact"]
    bus.clear()
    assert await fire() == []
    assert not bus.wants(StartupBegin)
    bus.on(StartupBegin)(exact)
    assert await fire() == ["exact"]


@pytest.mark.parametrize("emit", ["emit", "_emit_to_all", "emit_sync"])
async def test_changes_made_by_a_listener_wait_for_the_next_event(emit: str) -> None:
    bus = SignalBus()
    seen: list[str] = []

    def second(event: LifecycleEvent) -> None:
        seen.append("second")

    def third(event: LifecycleEvent) -> None:
        seen.append("third")

    @bus.on(StartupBegin)
    def first(event: LifecycleEvent) -> None:
        seen.append("first")
        bus.off(StartupBegin, second)
        bus.on(StartupBegin)(third)

    bus.on(StartupBegin)(second)
    for expected in (["first", "second"], ["first", "third"]):
        seen.clear()
        result = getattr(bus, emit)(StartupBegin())
        if result is not None:
            await result
        assert seen == expected


# ---------------------------------------------------------------------------
# Request events
# ---------------------------------------------------------------------------


def test_request_events_keep_their_field_order() -> None:
    """The dispatcher builds them with positional arguments."""

    def names(event_type: type) -> list[str]:
        return [f.name for f in dataclasses.fields(event_type)]

    assert names(RequestReceived) == ["timestamp", "request", "context"]
    assert names(RequestRouted) == ["timestamp", "context", "route", "handler", "controller"]
    assert names(RequestComplete) == [
        "timestamp", "request", "response", "status", "duration_s", "error", "client_disconnected",
        "context", "route",
    ]  # fmt: skip
    assert names(RequestFinished) == [
        "timestamp", "context", "status", "bytes_sent", "streamed", "client_disconnected", "timed_out",
        "duration_s", "error",
    ]  # fmt: skip


async def test_request_events_carry_their_values_in_the_right_fields() -> None:
    from lauren import controller, get
    from lauren.testing import AsyncTestClient

    @controller("/items")
    class Items:
        @get("/{item}")
        async def read(self, item: int) -> dict:
            return {"item": item}

    @module(controllers=[Items])
    class App: ...

    app = LaurenFactory.create(App)
    events: list[Any] = []
    app.signals.on(LifecycleEvent)(events.append)
    started = time.monotonic()
    async with AsyncTestClient(app) as client:
        response = await client.get("/items/1")
    received, routed, complete, finished = [
        next(e for e in events if type(e) is t)
        for t in (RequestReceived, RequestRouted, RequestComplete, RequestFinished)
    ]
    stamps = [e.timestamp for e in (received, routed, complete, finished)]
    assert started <= stamps[0] and stamps == sorted(stamps) and stamps[-1] <= time.monotonic()
    assert received.request is complete.request and received.request.path == "/items/1"
    assert received.context is routed.context is complete.context is finished.context is not None
    assert routed.route == complete.route == "/items/{item}"
    assert routed.handler.endswith("Items.read") and "Items" in routed.controller
    assert routed.handler == routed.context.handler and routed.controller == routed.context.controller
    assert complete.response.status == complete.status == finished.status == 200
    assert 0 < complete.duration_s <= finished.duration_s
    assert complete.error is None and finished.error is None
    assert finished.bytes_sent == len(response.content)
    assert [complete.client_disconnected, finished.client_disconnected] == [False, False]
    assert [finished.streamed, finished.timed_out] == [False, False]
