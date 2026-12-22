"""Integration tests \u2014 :class:`LoggingModule` plugged into lauren's DI graph.

These tests exercise the full path:

* ``LoggingModule.for_root(...)`` produces a real ``@module``-decorated
  class;
* a consumer module imports it and injects :class:`LoggingService`;
* the service emits records through whatever backend the config holds;
* the records show up in the test's :class:`InMemoryBackend`.

Both static (``for_root``) and async (``for_root_async``) factories
are covered, including the case where the factory itself depends on
another injectable.
"""

from __future__ import annotations

import asyncio

import pytest
from lauren import (
    LaurenFactory,
    controller,
    get,
    injectable,
    module,
)
from lauren.testing import TestClient

from lauren.logging import (
    InMemoryBackend,
    LoggingConfig,
    LoggingModule,
    LoggingService,
    LogLevel,
    StdlibBackend,
)

# ---------------------------------------------------------------------------
# Static configuration
# ---------------------------------------------------------------------------


class TestStaticConfiguration:
    @pytest.mark.asyncio
    async def test_service_is_resolvable(self):
        backend = InMemoryBackend()
        LogModule = LoggingModule.for_root(LoggingConfig(level="DEBUG", backend=backend))

        @injectable()
        class Probe:
            def __init__(self, log: LoggingService) -> None:
                self.log = log

        @module(imports=[LogModule], providers=[Probe])
        class AppModule:
            pass

        app = LaurenFactory.create(AppModule)
        probe = await app.container.resolve(Probe)
        assert isinstance(probe.log, LoggingService)
        probe.log.info("hello", who="world")
        assert backend.records[0].message == "hello"
        assert backend.records[0].extra == {"who": "world"}

    @pytest.mark.asyncio
    async def test_global_tags_flow_through(self):
        backend = InMemoryBackend()
        LogModule = LoggingModule.for_root(
            LoggingConfig(
                backend=backend,
                level="DEBUG",
                global_tags={"service": "billing", "env": "test"},
            )
        )

        @injectable()
        class Worker:
            def __init__(self, log: LoggingService) -> None:
                self.log = log

        @module(imports=[LogModule], providers=[Worker])
        class App:
            pass

        app = LaurenFactory.create(App)
        worker = await app.container.resolve(Worker)
        worker.log.info("ping", request_id="abc-123")
        assert backend.records[0].extra == {
            "service": "billing",
            "env": "test",
            "request_id": "abc-123",
        }

    @pytest.mark.asyncio
    async def test_two_independent_modules_isolated(self):
        # Two LoggingModule.for_root() calls produce two distinct
        # module classes, each with its own LoggingService instance.
        # The framework does not let an importer mix them \u2014 they're
        # completely separate provider graphs.
        b1, b2 = InMemoryBackend(), InMemoryBackend()
        L1 = LoggingModule.for_root(LoggingConfig(backend=b1, global_tags={"k": "1"}))
        L2 = LoggingModule.for_root(LoggingConfig(backend=b2, global_tags={"k": "2"}))
        assert L1 is not L2

        @injectable()
        class P1:
            def __init__(self, log: LoggingService) -> None:
                self.log = log

        @injectable()
        class P2:
            def __init__(self, log: LoggingService) -> None:
                self.log = log

        @module(imports=[L1], providers=[P1])
        class A:
            pass

        @module(imports=[L2], providers=[P2])
        class B:
            pass

        appA = LaurenFactory.create(A)
        appB = LaurenFactory.create(B)
        (await appA.container.resolve(P1)).log.info("a")
        (await appB.container.resolve(P2)).log.info("b")
        assert b1.records[0].extra == {"k": "1"}
        assert b2.records[0].extra == {"k": "2"}

    @pytest.mark.asyncio
    async def test_config_reachable_through_service(self):
        # The LoggingConfig is encapsulated inside the module; consumers
        # reach it via the resolved service rather than as a separate
        # token. This avoids leaking the function-provider machinery
        # through the export surface (lauren's export validator does
        # not yet follow ``provides=`` chains — see module.for_root
        # docstring for the rationale).
        backend = InMemoryBackend()
        LogModule = LoggingModule.for_root(LoggingConfig(backend=backend, level="WARN"))

        @injectable()
        class Reporter:
            def __init__(self, log: LoggingService) -> None:
                self.log = log

        @module(imports=[LogModule], providers=[Reporter])
        class App:
            pass

        app = LaurenFactory.create(App)
        rep = await app.container.resolve(Reporter)
        assert rep.log.config.level is LogLevel.WARN
        assert rep.log.config.backend is backend

    @pytest.mark.asyncio
    async def test_validates_arg_type(self):
        with pytest.raises(TypeError):
            LoggingModule.for_root({"level": "INFO"})  # type: ignore[arg-type]


# ---------------------------------------------------------------------------
# Async / factory configuration
# ---------------------------------------------------------------------------


class TestAsyncConfiguration:
    @pytest.mark.asyncio
    async def test_factory_with_no_deps(self):
        backend = InMemoryBackend()

        def make_cfg() -> LoggingConfig:
            return LoggingConfig(backend=backend, level="DEBUG")

        LogModule = LoggingModule.for_root_async(factory=make_cfg)

        @injectable()
        class Probe:
            def __init__(self, log: LoggingService) -> None:
                self.log = log

        @module(imports=[LogModule], providers=[Probe])
        class App:
            pass

        app = LaurenFactory.create(App)
        (await app.container.resolve(Probe)).log.info("hi")
        assert backend.records[0].message == "hi"

    @pytest.mark.asyncio
    async def test_factory_receives_injected_dep(self):
        # The classic case: the logging config is built from a
        # Settings injectable that itself was loaded from environment
        # variables.
        backend = InMemoryBackend()

        @injectable()
        class Settings:
            def __init__(self) -> None:
                self.json_logs = True
                self.level = "DEBUG"

        captured: dict = {}

        def make_cfg(settings: Settings) -> LoggingConfig:
            captured["seen"] = settings
            return LoggingConfig(backend=backend, level=settings.level)

        @module(providers=[Settings], exports=[Settings])
        class CoreModule:
            pass

        # Tell LoggingModule to import CoreModule so Settings is
        # visible to the synthetic factory provider.
        LogModule = LoggingModule.for_root_async(
            factory=make_cfg,
            injects=[Settings],
            imports=[CoreModule],
        )

        @injectable()
        class Probe:
            def __init__(self, log: LoggingService) -> None:
                self.log = log

        @module(imports=[CoreModule, LogModule], providers=[Probe])
        class AppModule:
            pass

        app = LaurenFactory.create(AppModule)
        probe = await app.container.resolve(Probe)
        # The factory ran with the resolved Settings instance.
        assert isinstance(captured["seen"], Settings)
        # The service is wired up.
        probe.log.info("ok")
        assert backend.records[0].message == "ok"

    @pytest.mark.asyncio
    async def test_async_factory_awaited(self):
        backend = InMemoryBackend()

        async def make_cfg() -> LoggingConfig:
            await asyncio.sleep(0)  # prove it's awaited
            return LoggingConfig(backend=backend, level="DEBUG")

        LogModule = LoggingModule.for_root_async(factory=make_cfg)

        @injectable()
        class Probe:
            def __init__(self, log: LoggingService) -> None:
                self.log = log

        @module(imports=[LogModule], providers=[Probe])
        class App:
            pass

        app = LaurenFactory.create(App)
        (await app.container.resolve(Probe)).log.info("yo")
        assert backend.records[0].message == "yo"

    @pytest.mark.asyncio
    async def test_factory_must_return_logging_config(self):
        def bad_factory() -> dict:
            return {"oops": True}  # type: ignore[return-value]

        LogModule = LoggingModule.for_root_async(factory=bad_factory)

        @module(imports=[LogModule])
        class App:
            pass

        # LoggingService is a singleton resolved during startup().
        # The bad-factory error surfaces then — catching it before any
        # traffic flows is much friendlier than at the first request.
        app = LaurenFactory.create(App)
        with pytest.raises(TypeError, match="LoggingConfig"):
            await app.startup()

    def test_non_callable_factory_rejected(self):
        with pytest.raises(TypeError):
            LoggingModule.for_root_async(factory="not callable")  # type: ignore[arg-type]


# ---------------------------------------------------------------------------
# End-to-end: the service used inside an HTTP handler
# ---------------------------------------------------------------------------


class TestEndToEndHTTP:
    def test_request_handler_logs(self):
        backend = InMemoryBackend()
        LogModule = LoggingModule.for_root(
            LoggingConfig(backend=backend, level="DEBUG"),
        )

        @controller("/things")
        class ThingsController:
            def __init__(self, log: LoggingService) -> None:
                self.log = log

            @get("/")
            async def index(self) -> dict:
                self.log.info("listing things", count=3)
                return {"ok": True}

        @module(imports=[LogModule], controllers=[ThingsController])
        class AppModule:
            pass

        client = TestClient(LaurenFactory.create(AppModule))
        r = client.get("/things/")
        assert r.status_code == 200
        # The service emitted the line via DI inside the controller.
        msgs = backend.messages()
        assert "listing things" in msgs

    def test_request_scoped_bound_logger(self):
        # Demonstrate the canonical pattern: bind a request id once
        # at the top of the handler, log through the bound view for
        # the rest of the request.
        backend = InMemoryBackend()
        LogModule = LoggingModule.for_root(
            LoggingConfig(backend=backend, level="DEBUG"),
        )

        @controller("/orders")
        class OrdersController:
            def __init__(self, log: LoggingService) -> None:
                self.log = log

            @get("/")
            async def list_orders(self) -> dict:
                bound = self.log.bind(request_id="req-1", user="alice")
                bound.info("authorising")
                bound.info("loaded", n=5)
                return {"n": 5}

        @module(imports=[LogModule], controllers=[OrdersController])
        class AppModule:
            pass

        client = TestClient(LaurenFactory.create(AppModule))
        client.get("/orders/")
        assert len(backend.records) == 2
        for rec in backend.records:
            assert rec.extra["request_id"] == "req-1"
            assert rec.extra["user"] == "alice"


# ---------------------------------------------------------------------------
# Misc: factory namespace contract
# ---------------------------------------------------------------------------


class TestForRootAsyncInjectsParameter:
    """Tests for the injects= parameter (preferred) and inject= deprecated alias."""

    def test_for_root_async_injects_preferred_spelling(self):
        """injects=[...] is the preferred spelling; behaves identically to inject=."""

        class FakeDep:
            level = "DEBUG"

        def factory(dep: FakeDep) -> LoggingConfig:
            return LoggingConfig(
                level=dep.level,
                backend=StdlibBackend(format="text"),
            )

        cls = LoggingModule.for_root_async(factory, injects=[FakeDep])
        assert cls is not None


class TestFactoryNamespaceContract:
    def test_cannot_instantiate(self):
        with pytest.raises(TypeError):
            LoggingModule()
