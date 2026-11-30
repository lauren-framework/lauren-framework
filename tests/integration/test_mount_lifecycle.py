"""Mounted sub-applications share the parent's lifecycle (F25, PRD section 5.5).

``LaurenApp.startup()`` starts every mounted Lauren app (``LaurenApp`` or
``Lauren``) before the parent reports ``StartupComplete``; ``shutdown()`` stops
them after the parent's drain and before the parent's ``@pre_destruct`` hooks.
A foreign ASGI sub-application receives the ASGI lifespan protocol through a
small relay, and a sub-application that does not speak lifespan is tolerated.
"""

import pytest

from lauren import (
    Lauren,
    LaurenFactory,
    StartupComplete,
    controller,
    get,
    injectable,
    module,
    post_construct,
    pre_destruct,
)
from lauren.exceptions import StartupError
from lauren.signals import AppLifecycleState
from lauren.testing import TestClient


def _sub_module(name: str, events: list[str], *, fail_on_start: bool = False) -> type:
    """A module whose singleton records its lifecycle in ``events``."""

    @injectable()
    class Service:
        @post_construct
        async def up(self) -> None:
            if fail_on_start:
                raise RuntimeError(f"{name} refuses to start")
            events.append(f"{name}.up")

        @pre_destruct
        async def down(self) -> None:
            events.append(f"{name}.down")

    @controller("/")
    class Ctrl:
        def __init__(self, service: Service) -> None:
            self.service = service

        @get("/ping")
        async def ping(self) -> dict[str, str]:
            return {"app": name}

    @module(controllers=[Ctrl], providers=[Service])
    class Mod: ...

    Mod.__name__ = f"{name.title()}Module"
    return Mod


class _LifespanApp:
    """A minimal foreign ASGI app that speaks the lifespan protocol."""

    def __init__(self, events: list[str], *, fail_startup: bool = False) -> None:
        self.events = events
        self.fail_startup = fail_startup
        self.scopes: list[str] = []

    async def __call__(self, scope, receive, send):
        self.scopes.append(scope["type"])
        if scope["type"] == "lifespan":
            while True:
                message = await receive()
                if message["type"] == "lifespan.startup":
                    if self.fail_startup:
                        await send({"type": "lifespan.startup.failed", "message": "no database"})
                        return
                    self.events.append("foreign.startup")
                    await send({"type": "lifespan.startup.complete"})
                elif message["type"] == "lifespan.shutdown":
                    self.events.append("foreign.shutdown")
                    await send({"type": "lifespan.shutdown.complete"})
                    return
        await send({"type": "http.response.start", "status": 200, "headers": []})
        await send({"type": "http.response.body", "body": b"foreign"})


async def _no_lifespan_app(scope, receive, send):
    """A foreign app that only understands HTTP (it raises for any other scope)."""
    assert scope["type"] == "http", "http only"
    await send({"type": "http.response.start", "status": 200, "headers": []})
    await send({"type": "http.response.body", "body": b"plain"})


def _parent(events: list[str], **create_kwargs) -> tuple:
    parent_mod = _sub_module("parent", events)
    return parent_mod, LaurenFactory.create(parent_mod, **create_kwargs)


class TestMountedLaurenAppLifecycle:
    def test_sub_app_is_started_and_stopped_with_the_parent(self):
        events: list[str] = []
        sub = LaurenFactory.create(_sub_module("sub", events))
        _, parent = _parent(events, mounts={"/sub": sub})

        with TestClient(parent):
            assert "sub.up" in events
            assert sub.lifecycle_state is AppLifecycleState.READY
        assert "sub.down" in events
        assert sub.lifecycle_state is AppLifecycleState.STOPPED

    def test_sub_app_starts_before_the_parent_is_ready_and_stops_before_its_pre_destruct(self):
        events: list[str] = []
        sub = LaurenFactory.create(_sub_module("sub", events))
        _, parent = _parent(events, mounts={"/sub": sub})

        @parent.signals.on(StartupComplete)
        async def _complete(event: StartupComplete) -> None:
            events.append("parent.complete")

        with TestClient(parent):
            pass

        assert events.index("sub.up") < events.index("parent.complete")
        assert events.index("sub.down") < events.index("parent.down")

    def test_sub_app_serves_requests_once_the_parent_started(self):
        events: list[str] = []
        sub = LaurenFactory.create(_sub_module("sub", events), lazy_startup=False)
        _, parent = _parent(events, mounts={"/sub": sub})

        with TestClient(parent) as client:
            assert client.get("/sub/ping").json() == {"app": "sub"}

    def test_lauren_instances_are_compiled_and_started_by_the_parent(self):
        events: list[str] = []
        sub = Lauren(lazy_startup=False)
        sub.include_module(_sub_module("sub", events))
        parent = Lauren(lazy_startup=False)
        parent.include_module(_sub_module("parent", events))
        parent.mount("/sub", sub)

        with TestClient(parent):
            assert "sub.up" in events
            assert sub.lifecycle_state is AppLifecycleState.READY
        assert "sub.down" in events

    def test_a_sub_app_started_by_hand_is_left_alone(self):
        events: list[str] = []
        sub = LaurenFactory.create(_sub_module("sub", events))
        _, parent = _parent(events, mounts={"/sub": sub})

        import asyncio

        async def scenario() -> None:
            await sub.startup()
            await parent.startup()  # does not raise LifecycleViolationError
            await parent.shutdown()
            assert sub.lifecycle_state is AppLifecycleState.READY  # not ours to stop
            await sub.shutdown()

        asyncio.run(scenario())
        assert events.count("sub.up") == 1
        assert events.count("sub.down") == 1

    def test_sub_app_startup_failure_fails_the_parent_with_the_mount_prefix(self):
        events: list[str] = []
        sub = LaurenFactory.create(_sub_module("sub", events, fail_on_start=True))
        _, parent = _parent(events, mounts={"/billing": sub})

        with pytest.raises(StartupError) as caught:
            with TestClient(parent):
                pass

        assert caught.value.detail["mount"] == "/billing"
        assert isinstance(caught.value.__cause__, Exception)
        assert "sub.up" not in events

    def test_a_failed_mount_stops_the_mounts_that_already_started(self):
        events: list[str] = []
        good = LaurenFactory.create(_sub_module("good", events))
        bad = LaurenFactory.create(_sub_module("bad", events, fail_on_start=True))
        _, parent = _parent(events, mounts={"/a": good, "/b": bad})

        with pytest.raises(StartupError):
            with TestClient(parent):
                pass

        assert "good.up" in events
        assert "good.down" in events


class TestMountedForeignAsgiLifespan:
    def test_foreign_app_receives_startup_and_shutdown(self):
        events: list[str] = []
        foreign = _LifespanApp(events)
        _, parent = _parent(events, mounts={"/ext": foreign})

        with TestClient(parent) as client:
            assert "foreign.startup" in events
            assert client.get("/ext/anything").text == "foreign"
        assert "foreign.shutdown" in events
        assert foreign.scopes.count("lifespan") == 1

    def test_an_app_without_lifespan_support_is_tolerated(self):
        events: list[str] = []
        _, parent = _parent(events, mounts={"/plain": _no_lifespan_app})

        with TestClient(parent) as client:
            assert client.get("/plain/x").text == "plain"

    def test_foreign_startup_failure_fails_the_parent(self):
        events: list[str] = []
        foreign = _LifespanApp(events, fail_startup=True)
        _, parent = _parent(events, mounts={"/ext": foreign})

        with pytest.raises(StartupError) as caught:
            with TestClient(parent):
                pass

        assert caught.value.detail["mount"] == "/ext"
        assert "no database" in str(caught.value)

    def test_lifespan_relay_can_be_disabled_per_mount(self):
        events: list[str] = []
        foreign = _LifespanApp(events)
        _, parent = _parent(events)
        parent.mount("/ext", foreign, lifespan=False)

        with TestClient(parent) as client:
            assert client.get("/ext/x").text == "foreign"
        assert foreign.scopes == ["http"]
        assert "foreign.startup" not in events


class TestMountedAppStates:
    @staticmethod
    def _run_start(sub, state, *, shutdown_running=False):
        import asyncio
        from unittest import mock

        owner = LaurenFactory.create(_sub_module("owner", []))
        sub._lifecycle_state = state
        sub._shutdown_running = shutdown_running
        calls: list[str] = []

        async def fake_startup() -> None:
            calls.append("startup")

        with mock.patch.object(sub, "startup", fake_startup):
            owner.mount("/sub", sub)
            lifecycle = owner._mount_lifecycle

            async def scenario() -> None:
                await lifecycle.start(owner, owner._mount_log, logger=owner.logger)

            asyncio.run(scenario())
        return calls, lifecycle

    def test_a_sub_app_whose_own_startup_failed_is_retried(self):
        sub = LaurenFactory.create(_sub_module("sub", []))

        calls, lifecycle = self._run_start(sub, AppLifecycleState.FAILED)

        assert calls == ["startup"]
        assert lifecycle.active

    @pytest.mark.parametrize(
        "state", [AppLifecycleState.READY, AppLifecycleState.STARTING, AppLifecycleState.STOPPED]
    )
    def test_a_running_or_stopped_sub_app_is_left_alone(self, state):
        sub = LaurenFactory.create(_sub_module("sub", []))

        calls, lifecycle = self._run_start(sub, state)

        assert calls == []
        assert not lifecycle.active

    def test_a_failed_sub_app_that_is_shutting_down_is_left_alone(self):
        sub = LaurenFactory.create(_sub_module("sub", []))

        calls, _ = self._run_start(sub, AppLifecycleState.FAILED, shutdown_running=True)

        assert calls == []

    def test_an_app_mounted_into_itself_is_not_started_again(self):
        import asyncio

        app = LaurenFactory.create(_sub_module("self", []))
        app.mount("/me", app)

        async def scenario() -> None:
            await app.startup()
            await app.shutdown()

        asyncio.run(scenario())

        assert app.lifecycle_state is AppLifecycleState.STOPPED

    def test_a_lauren_instance_that_fails_to_compile_fails_the_parent_with_its_prefix(self):
        broken = Lauren()
        broken.include_module(type("NotAModule", (), {}))  # not decorated: compiling fails
        _, parent = _parent([])
        parent.mount("/broken", broken)

        with pytest.raises(StartupError) as caught:
            with TestClient(parent):
                pass

        assert caught.value.detail["mount"] == "/broken"


class TestForeignLifespanRelay:
    """The relay's edge cases, driven directly (no parent app)."""

    @staticmethod
    def _run(coro):
        import asyncio

        return asyncio.run(coro)

    def test_stopping_an_app_that_already_returned_is_a_no_op(self):
        from lauren._asgi._mounts import ForeignLifespan

        async def app(scope, receive, send):
            await receive()
            await send({"type": "lifespan.startup.complete"})  # then it just returns

        async def scenario() -> bool:
            relay = ForeignLifespan(app)
            assert await relay.start() is True
            await relay._task  # type: ignore[misc]
            await relay.stop(timeout=1.0)
            return True

        assert self._run(scenario())

    def test_an_app_that_ignores_shutdown_is_cancelled_after_the_timeout(self):
        import asyncio

        from lauren._asgi._mounts import ForeignLifespan

        async def app(scope, receive, send):
            await receive()
            await send({"type": "lifespan.startup.complete"})
            await asyncio.Event().wait()  # never reads the shutdown message, never returns

        async def scenario() -> bool:
            relay = ForeignLifespan(app)
            await relay.start()
            await relay.stop(timeout=0.05)
            return relay._task.cancelled()  # type: ignore[union-attr]

        assert self._run(scenario()) is True

    def test_a_shutdown_failure_is_logged_not_raised(self):
        events: list[str] = []

        async def app(scope, receive, send):
            if scope["type"] != "lifespan":
                return
            await receive()
            await send({"type": "lifespan.startup.complete"})
            await receive()
            await send({"type": "lifespan.shutdown.failed", "message": "disk full"})

        _, parent = _parent(events, mounts={"/ext": app})

        with TestClient(parent):
            pass  # leaving the block runs the parent's shutdown; it must not raise

        assert "parent.down" in events

    def test_an_unexpected_message_on_a_lifespan_scope_makes_the_app_unsupported(self):
        from lauren._asgi._mounts import ForeignLifespan

        async def app(scope, receive, send):
            await receive()
            await send({"type": "http.response.start", "status": 200})

        async def scenario() -> bool:
            return await ForeignLifespan(app).start()

        assert self._run(scenario()) is False  # it raised before startup.complete: lifespan unsupported
