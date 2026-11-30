"""A plugin installs a package with one line (F25, PRD section 5.1)."""

import pytest

from lauren import (
    AppBuilder,
    ConfigurableModule,
    Lauren,
    LaurenFactory,
    LaurenPlugin,
    OpenAPIConfig,
    RequestComplete,
    controller,
    exception_handler,
    get,
    injectable,
    middleware,
    module,
    post_construct,
    pre_destruct,
)
from lauren._di.custom import use_value
from lauren.exceptions import StartupError
from lauren.signals import get_default_bus
from lauren.testing import TestClient

EVENTS: list[str] = []


@pytest.fixture(autouse=True)
def _clear_events():
    EVENTS.clear()


@middleware()
class Stamp:
    async def dispatch(self, request, call_next):
        response = await call_next(request)
        return response.with_header("x-stamp", "yes")


@injectable()
class Greeting:
    text = "hello"


@injectable()
class PluginGuard:
    async def can_activate(self, ctx) -> bool:
        return ctx.request.path != "/forbidden"


class Boom(Exception): ...


@exception_handler(Boom)
class BoomHandler:
    async def catch(self, exc, request):
        from lauren import Response

        return Response(b"boomed", status=418)


@injectable()
class Lifecycle:
    @post_construct
    async def up(self) -> None:
        EVENTS.append("post_construct")

    @pre_destruct
    async def down(self) -> None:
        EVENTS.append("pre_destruct")


@controller("/")
class AppController:
    def __init__(self, greeting: Greeting) -> None:
        self.greeting = greeting

    @get("/hello")
    async def hello(self) -> dict:
        return {"text": self.greeting.text}

    @get("/forbidden")
    async def forbidden(self) -> dict:
        return {}

    @get("/boom")
    async def boom(self) -> dict:
        raise Boom()


@module(controllers=[AppController], providers=[Lifecycle])
class AppModule: ...


class FullPlugin(LaurenPlugin):
    name = "full"

    def on_app_init(self, app: AppBuilder) -> None:
        app.add_global_middleware(Stamp)
        app.add_provider(use_value(provide=Greeting, value=Greeting()))
        app.add_global_guard(PluginGuard)
        app.add_global_exception_handler(BoomHandler)
        app.on_startup(lambda: EVENTS.append("plugin.startup"))
        app.on_shutdown(lambda: EVENTS.append("plugin.shutdown"))


class TestContributions:
    def test_one_plugin_installs_middleware_provider_guard_handler_and_hooks(self):
        app = LaurenFactory.create(AppModule, plugins=[FullPlugin()])

        with TestClient(app) as client:
            hello = client.get("/hello")
            assert (hello.status_code, hello.headers.get("x-stamp"), hello.json()) == (
                200,
                "yes",
                {"text": "hello"},
            )
            assert client.get("/forbidden").status_code == 403
            assert client.get("/boom").status_code == 418
        assert EVENTS == ["post_construct", "plugin.startup", "plugin.shutdown", "pre_destruct"]

    def test_a_plugin_module_joins_the_graph_and_can_be_global(self):
        @injectable()
        class ExtraService:
            value = "from-plugin-module"

        @module(providers=[ExtraService], exports=[ExtraService])
        class ExtraModule: ...

        @controller("/extra")
        class ExtraController:
            def __init__(self, extra: ExtraService) -> None:
                self.extra = extra

            @get("/")
            async def read(self) -> dict:
                return {"value": self.extra.value}

        @module(controllers=[ExtraController])
        class Feature: ...

        class ModulePlugin(LaurenPlugin):
            name = "module-plugin"

            def on_app_init(self, app: AppBuilder) -> None:
                app.add_module(ExtraModule, is_global=True)

        @module(imports=[Feature])
        class Root: ...

        app = LaurenFactory.create(Root, plugins=[ModulePlugin()])

        with TestClient(app) as client:
            assert client.get("/extra/").json() == {"value": "from-plugin-module"}
        assert app.describe().sections["plugins"]["modules"] == [
            {
                "module": f"{ExtraModule.__module__}.{ExtraModule.__qualname__}",
                "plugin": "module-plugin",
                "global": True,
            }
        ]

    def test_a_non_global_plugin_module_is_not_visible_elsewhere(self):
        @injectable()
        class Hidden:
            value = "x"

        @module(providers=[Hidden], exports=[Hidden])
        class HiddenModule: ...

        @controller("/h")
        class Ctl:
            def __init__(self, hidden: Hidden) -> None:
                self.hidden = hidden

            @get("/")
            async def read(self) -> dict:
                return {}

        @module(controllers=[Ctl])
        class Feature: ...

        class P(LaurenPlugin):
            name = "p"

            def on_app_init(self, app: AppBuilder) -> None:
                app.add_module(HiddenModule)

        with pytest.raises(Exception, match="Hidden"):
            LaurenFactory.create(Feature, plugins=[P()])

    def test_a_plugin_can_ship_a_configurable_module(self):
        from dataclasses import dataclass

        @dataclass(frozen=True)
        class Opts:
            greeting: str = "hi"

        @injectable()
        class GreetingFromOpts:
            def __init__(self, opts: Opts) -> None:
                self.opts = opts

        @module(providers=[GreetingFromOpts], exports=[GreetingFromOpts])
        class GreetModule(ConfigurableModule[Opts]): ...

        @controller("/g")
        class Ctl:
            def __init__(self, g: GreetingFromOpts) -> None:
                self.g = g

            @get("/")
            async def read(self) -> dict:
                return {"greeting": self.g.opts.greeting}

        @module(controllers=[Ctl])
        class Feature: ...

        class GreetPlugin(LaurenPlugin):
            name = "greet"

            def on_app_init(self, app: AppBuilder) -> None:
                app.add_module(GreetModule.for_root(Opts(greeting="bonjour")), is_global=True)

        with TestClient(LaurenFactory.create(Feature, plugins=[GreetPlugin()])) as client:
            assert client.get("/g/").json() == {"greeting": "bonjour"}

    def test_a_failing_startup_callback_names_the_plugin(self):
        def fail():
            raise RuntimeError("no exporter")

        class P(LaurenPlugin):
            name = "otel"

            def on_app_init(self, app: AppBuilder) -> None:
                app.on_startup(fail)

        app = LaurenFactory.create(
            AppModule, plugins=[P()], global_providers=[use_value(provide=Greeting, value=Greeting())]
        )

        with pytest.raises(StartupError, match="otel:fail"):
            with TestClient(app):
                pass

    def test_async_callbacks_are_awaited(self):
        class P(LaurenPlugin):
            name = "async"

            def on_app_init(self, app: AppBuilder) -> None:
                async def start():
                    EVENTS.append("async.start")

                async def stop():
                    EVENTS.append("async.stop")

                app.on_startup(start)
                app.on_shutdown(stop)

        app = LaurenFactory.create(
            AppModule, plugins=[P()], global_providers=[use_value(provide=Greeting, value=Greeting())]
        )
        with TestClient(app):
            pass

        assert EVENTS == ["post_construct", "async.start", "async.stop", "pre_destruct"]


class TestMounts:
    def test_a_plugin_mount_is_routed_and_started_with_the_app(self):
        started: list[str] = []

        @injectable()
        class SubService:
            @post_construct
            async def up(self) -> None:
                started.append("sub")

        @controller("/")
        class SubController:
            def __init__(self, service: SubService) -> None:
                self.service = service

            @get("/hi")
            async def hi(self) -> dict:
                return {"sub": True}

        @module(controllers=[SubController], providers=[SubService])
        class SubModule: ...

        sub = LaurenFactory.create(SubModule)

        class MountPlugin(LaurenPlugin):
            name = "mount"

            def on_app_init(self, app: AppBuilder) -> None:
                app.mount("/sub", sub)

        app = LaurenFactory.create(
            AppModule,
            plugins=[MountPlugin()],
            global_providers=[use_value(provide=Greeting, value=Greeting())],
        )
        with TestClient(app) as client:
            assert started == ["sub"]
            assert client.get("/sub/hi").json() == {"sub": True}
        assert [prefix for prefix, _ in app.mounts] == ["/sub"]


class TestIsolation:
    def test_listeners_registered_in_on_app_built_stay_on_the_apps_own_bus(self):
        seen: list[str] = []
        default_listeners = {k: list(v) for k, v in get_default_bus()._listeners.items()}

        class Audit(LaurenPlugin):
            name = "audit"

            def __init__(self, label: str) -> None:
                self.label = label

            def on_app_init(self, app: AppBuilder) -> None:
                app.add_provider(use_value(provide=Greeting, value=Greeting()))

            def on_app_built(self, app) -> None:
                app.signals.on(RequestComplete)(lambda event: seen.append(f"{self.label}:{event.status}"))

        first = LaurenFactory.create(AppModule, plugins=[Audit("first")])
        second = LaurenFactory.create(AppModule, plugins=[Audit("second")])

        with TestClient(first) as client:
            client.get("/hello")
        with TestClient(second) as client:
            client.get("/hello")
            client.get("/hello")

        assert seen == ["first:200", "second:200", "second:200"]
        assert {k: list(v) for k, v in get_default_bus()._listeners.items()} == default_listeners

    def test_two_apps_with_different_plugin_sets_stay_isolated(self):
        stamped = LaurenFactory.create(AppModule, plugins=[FullPlugin()])
        plain = LaurenFactory.create(
            AppModule, global_providers=[use_value(provide=Greeting, value=Greeting())]
        )

        with TestClient(stamped) as a, TestClient(plain) as b:
            assert a.get("/hello").headers.get("x-stamp") == "yes"
            assert b.get("/hello").headers.get("x-stamp") is None


class TestOpenApi:
    def _app(self, extend):
        class P(LaurenPlugin):
            name = "doc"

            def on_app_init(self, app: AppBuilder) -> None:
                app.add_provider(use_value(provide=Greeting, value=Greeting()))
                app.extend_openapi(extend)

        return LaurenFactory.create(
            AppModule, openapi=OpenAPIConfig(info={"title": "T", "version": "1"}), plugins=[P()]
        )

    def test_the_returned_document_replaces_the_built_one(self):
        def extend(doc):
            return {**doc, "x-plugin": "returned"}

        assert self._app(extend).openapi()["x-plugin"] == "returned"

    def test_an_in_place_edit_without_a_return_value_works(self):
        def extend(doc):
            doc["x-plugin"] = "mutated"

        assert self._app(extend).openapi()["x-plugin"] == "mutated"

    def test_it_runs_after_the_users_transformers(self):
        order: list[str] = []

        class P(LaurenPlugin):
            name = "doc"

            def on_app_init(self, app: AppBuilder) -> None:
                app.add_provider(use_value(provide=Greeting, value=Greeting()))
                app.extend_openapi(lambda doc: order.append("plugin"))

        config = OpenAPIConfig(transformers=[lambda doc, ctx: order.append("user")])
        LaurenFactory.create(AppModule, openapi=config, plugins=[P()]).openapi()

        assert order == ["user", "plugin"]

    def test_it_applies_to_the_legacy_docs_kwargs_too(self):
        class P(LaurenPlugin):
            name = "doc"

            def on_app_init(self, app: AppBuilder) -> None:
                app.add_provider(use_value(provide=Greeting, value=Greeting()))
                app.extend_openapi(lambda doc: {**doc, "x-legacy": True})

        app = LaurenFactory.create(AppModule, openapi_url="/openapi.json", plugins=[P()])

        with TestClient(app) as client:
            assert client.get("/openapi.json").json()["x-legacy"] is True


class TestManifest:
    def test_sections_advisories_and_positions_are_reported(self):
        class P(LaurenPlugin):
            name = "report"

            def on_app_init(self, app: AppBuilder) -> None:
                app.add_provider(use_value(provide=Greeting, value=Greeting()))
                app.add_global_middleware(Stamp, position="outermost")
                app.add_manifest_section(
                    "report", lambda built: {"routes": len(built.routes()), "odd": {1, 2}}
                )
                app.add_advisory("tracing is sampled at 1%", code="sampling")

        app = LaurenFactory.create(AppModule, plugins=[P()])
        sections = app.describe().sections
        qualified = f"{Stamp.__module__}.Stamp"

        assert sections["report"] == {"routes": 3, "odd": [1, 2]}
        plugins = sections["plugins"]
        assert [p["name"] for p in plugins["installed"]] == ["report"]
        assert plugins["middlewares"] == {"outermost": [qualified], "outer": [], "inner": []}
        assert plugins["advisories"] == [
            {"plugin": "report", "code": "sampling", "message": "tracing is sampled at 1%"}
        ]
        assert app.describe().globals.middlewares == (qualified,)
        assert "report" in app.describe().to_json()

    def test_a_failing_section_function_names_the_plugin(self):
        def broken(built):
            raise RuntimeError("nope")

        class P(LaurenPlugin):
            name = "report"

            def on_app_init(self, app: AppBuilder) -> None:
                app.add_provider(use_value(provide=Greeting, value=Greeting()))
                app.add_manifest_section("report", broken)

        app = LaurenFactory.create(AppModule, plugins=[P()])

        with pytest.raises(StartupError) as caught:
            app.describe()

        assert caught.value.detail["plugin"] == "report"

    def test_apps_without_plugins_have_no_sections(self):
        app = LaurenFactory.create(
            AppModule, global_providers=[use_value(provide=Greeting, value=Greeting())]
        )

        assert app.describe().sections == {}


class TestImperativeFrontDoor:
    def test_lauren_accepts_plugins(self):
        app = Lauren(plugins=[FullPlugin()])

        @app.get("/hello")
        async def hello() -> dict:
            return {"hi": True}

        with TestClient(app) as client:
            assert client.get("/hello").headers.get("x-stamp") == "yes"

    def test_add_plugin_before_compile(self):
        app = Lauren()
        app.add_plugin(FullPlugin())

        @app.get("/hello")
        async def hello() -> dict:
            return {}

        with TestClient(app) as client:
            assert client.get("/hello").headers.get("x-stamp") == "yes"

    def test_add_plugin_after_compile_is_rejected(self):
        from lauren.exceptions import LifecycleViolationError

        app = Lauren()
        app._compile_now()

        with pytest.raises(LifecycleViolationError):
            app.add_plugin(FullPlugin())

    def test_a_mount_that_opts_out_of_lifespan_is_not_started(self):
        seen: list[str] = []

        async def foreign(scope, receive, send):
            seen.append(scope["type"])
            if scope["type"] == "http":
                await send({"type": "http.response.start", "status": 200, "headers": []})
                await send({"type": "http.response.body", "body": b"ok"})

        app = Lauren()
        app.mount("/ext", foreign, lifespan=False)

        with TestClient(app) as client:
            assert client.get("/ext/x").text == "ok"
        assert seen == ["http"]

    def test_lauren_mounts_follow_the_default_lifespan(self):
        seen: list[str] = []

        async def foreign(scope, receive, send):
            seen.append(scope["type"])
            if scope["type"] == "lifespan":
                await receive()
                await send({"type": "lifespan.startup.complete"})
                await receive()
                await send({"type": "lifespan.shutdown.complete"})

        app = Lauren()
        app.mount("/ext", foreign)

        with TestClient(app):
            pass

        assert seen == ["lifespan"]


class TestCreateContext:
    def test_plugins_work_through_create_context(self):
        import asyncio

        async def scenario() -> None:
            ctx = LaurenFactory.create_context(AppModule, plugins=[FullPlugin()])
            async with ctx:
                pass

        asyncio.run(scenario())

        assert "plugin.startup" in EVENTS
