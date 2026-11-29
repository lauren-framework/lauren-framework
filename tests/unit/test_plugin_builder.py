"""``LaurenPlugin`` / ``AppBuilder``: ordering, validation and error attribution (F25)."""

import pytest

from lauren import (
    AppBuilder,
    AppOptions,
    LaurenFactory,
    LaurenPlugin,
    controller,
    get,
    injectable,
    middleware,
    module,
)
from lauren._plugins import run_plugins
from lauren.exceptions import DecoratorUsageError, StartupError
from lauren.serialization import StdlibJSONEncoder
from lauren.sessions import SessionConfig


def make_middleware(name: str) -> type:
    @middleware()
    class Mw:
        async def dispatch(self, request, call_next):
            return await call_next(request)

    Mw.__name__ = Mw.__qualname__ = name
    return Mw


@controller("/")
class _PingController:
    @get("/ping")
    async def ping(self) -> dict:
        return {"ok": True}


@module(controllers=[_PingController])
class _AppModule: ...


class Plugin(LaurenPlugin):
    """A plugin whose ``on_app_init`` runs the callable it was built with."""

    def __init__(self, name: str, init=None, *, requires: tuple[str, ...] = ()):
        self.name = name
        self.requires = requires
        self._init = init
        self.calls = 0

    def on_app_init(self, app: AppBuilder) -> None:
        self.calls += 1
        if self._init is not None:
            self._init(app)


def names(app) -> list[str]:
    return [cls.__name__ for cls in app._global_middlewares]


class TestMiddlewareOrder:
    def test_positions_produce_the_documented_order(self):
        outermost_a, outer_a, inner_a = (make_middleware(n) for n in ("OutermostA", "OuterA", "InnerA"))
        outermost_b, outer_b, inner_b = (make_middleware(n) for n in ("OutermostB", "OuterB", "InnerB"))
        user_1, user_2 = make_middleware("User1"), make_middleware("User2")

        def init_a(app):
            app.add_global_middleware(inner_a, position="inner")
            app.add_global_middleware(outer_a)
            app.add_global_middleware(outermost_a, position="outermost")

        def init_b(app):
            app.add_global_middleware(outermost_b, position="outermost")
            app.add_global_middleware(outer_b, position="outer")
            app.add_global_middleware(inner_b, position="inner")

        app = LaurenFactory.create(
            _AppModule,
            global_middlewares=[user_1, user_2],
            sessions=SessionConfig(secret="s" * 32),
            plugins=[Plugin("a", init_a), Plugin("b", init_b)],
        )

        order = names(app)
        engine = next(n for n in order if "Session" in n)
        assert order == [
            "OutermostA",
            "OutermostB",
            engine,
            "OuterA",
            "OuterB",
            "User1",
            "User2",
            "InnerA",
            "InnerB",
        ]

    def test_without_sessions_the_order_has_no_engine(self):
        a, b, c = (make_middleware(n) for n in "ABC")

        def init(app):
            app.add_global_middleware(a, position="inner")
            app.add_global_middleware(b, position="outermost")

        app = LaurenFactory.create(_AppModule, global_middlewares=[c], plugins=[Plugin("p", init)])

        assert names(app) == ["B", "C", "A"]

    def test_the_other_global_lists_append_after_the_users(self):
        @injectable()
        class UserGuard:
            async def can_activate(self, ctx) -> bool:
                return True

        @injectable()
        class PluginGuard:
            async def can_activate(self, ctx) -> bool:
                return True

        @injectable()
        class PluginInterceptor:
            async def intercept(self, ctx, call_handler):
                return await call_handler.handle()

        def init(app):
            app.add_global_guard(PluginGuard)
            app.add_global_interceptor(PluginInterceptor)

        app = LaurenFactory.create(_AppModule, global_guards=[UserGuard], plugins=[Plugin("p", init)])

        assert app._global_guards == [UserGuard, PluginGuard]
        assert app._global_interceptors == [PluginInterceptor]

    def test_an_invalid_position_is_rejected_naming_the_plugin(self):
        def init(app):
            app.add_global_middleware(make_middleware("M"), position="middle")  # type: ignore[arg-type]

        with pytest.raises(StartupError) as caught:
            LaurenFactory.create(_AppModule, plugins=[Plugin("p", init)])

        assert caught.value.detail["plugin"] == "p"
        assert isinstance(caught.value.__cause__, DecoratorUsageError)
        assert caught.value.__cause__.detail["reason"] == "invalid_position"


class TestExclusiveSetters:
    def test_two_plugins_cannot_both_set_the_json_encoder(self):
        with pytest.raises(StartupError) as caught:
            LaurenFactory.create(
                _AppModule,
                plugins=[
                    Plugin("first", lambda app: app.set_json_encoder(StdlibJSONEncoder())),
                    Plugin("second", lambda app: app.set_json_encoder(StdlibJSONEncoder())),
                ],
            )

        detail = caught.value.detail
        assert detail["reason"] == "option_conflict"
        assert (detail["plugin"], detail["option"]) == ("second", "json_encoder")
        assert "first" in detail["conflicts_with"]

    def test_a_plugin_cannot_override_an_explicit_json_encoder(self):
        with pytest.raises(StartupError) as caught:
            LaurenFactory.create(
                _AppModule,
                json_encoder=StdlibJSONEncoder(),
                plugins=[Plugin("p", lambda app: app.set_json_encoder(StdlibJSONEncoder()))],
            )

        assert caught.value.detail["reason"] == "option_conflict"
        assert "json_encoder=" in caught.value.detail["conflicts_with"]

    def test_error_format_conflicts_the_same_way(self):
        with pytest.raises(StartupError) as caught:
            LaurenFactory.create(
                _AppModule,
                error_format="rfc9457",
                plugins=[Plugin("p", lambda app: app.set_error_format("rfc7807"))],
            )

        assert caught.value.detail["option"] == "error_format"
        with pytest.raises(StartupError):
            LaurenFactory.create(
                _AppModule,
                plugins=[
                    Plugin("a", lambda app: app.set_error_format("rfc9457")),
                    Plugin("b", lambda app: app.set_error_format("rfc7807")),
                ],
            )

    def test_a_single_plugin_may_set_them(self):
        encoder = StdlibJSONEncoder()
        app = LaurenFactory.create(
            _AppModule,
            plugins=[
                Plugin("p", lambda app: (app.set_json_encoder(encoder), app.set_error_format("rfc9457")))
            ],
        )

        assert app.json_encoder is encoder
        assert app.error_format == "rfc9457"

    @pytest.mark.parametrize("bad", [object(), None, 3])
    def test_the_encoder_must_look_like_one(self, bad):
        with pytest.raises(StartupError) as caught:
            LaurenFactory.create(_AppModule, plugins=[Plugin("p", lambda app: app.set_json_encoder(bad))])

        assert caught.value.__cause__.detail["reason"] == "invalid_plugin_contribution"

    def test_the_error_format_must_be_a_string(self):
        with pytest.raises(StartupError):
            LaurenFactory.create(_AppModule, plugins=[Plugin("p", lambda app: app.set_error_format(""))])


class TestNamesAndDependencies:
    def test_duplicate_names_fail_startup(self):
        with pytest.raises(StartupError) as caught:
            LaurenFactory.create(_AppModule, plugins=[Plugin("same"), Plugin("same")])

        assert caught.value.detail["reason"] == "duplicate_plugin"
        assert caught.value.detail["plugin"] == "same"

    def test_the_same_instance_twice_is_installed_once(self):
        plugin = Plugin("once")

        LaurenFactory.create(_AppModule, plugins=[plugin, plugin])

        assert plugin.calls == 1

    def test_requires_must_be_present(self):
        with pytest.raises(StartupError) as caught:
            LaurenFactory.create(_AppModule, plugins=[Plugin("tracing", requires=("logging",))])

        detail = caught.value.detail
        assert (detail["reason"], detail["problem"], detail["requires"]) == (
            "plugin_dependency",
            "missing",
            "logging",
        )

    def test_requires_must_come_earlier(self):
        with pytest.raises(StartupError) as caught:
            LaurenFactory.create(
                _AppModule, plugins=[Plugin("tracing", requires=("logging",)), Plugin("logging")]
            )

        assert caught.value.detail["problem"] == "misordered"

    def test_a_satisfied_requirement_installs(self):
        tracing = Plugin("tracing", requires=("logging",))

        LaurenFactory.create(_AppModule, plugins=[Plugin("logging"), tracing])

        assert tracing.calls == 1

    def test_requires_must_be_names(self):
        with pytest.raises(StartupError) as caught:
            LaurenFactory.create(_AppModule, plugins=[Plugin("p", requires="logging")])  # type: ignore[arg-type]

        assert caught.value.detail["reason"] == "invalid_plugin"

    def test_a_missing_name_falls_back_to_the_class_name(self):
        class Anonymous:
            def on_app_init(self, app):
                app.add_advisory("hello")

        app = LaurenFactory.create(_AppModule, plugins=[Anonymous()])

        assert app.describe().sections["plugins"]["installed"][0]["name"] == "Anonymous"

    @pytest.mark.parametrize("bad", [Plugin, object(), "plugin", None])
    def test_a_non_plugin_is_rejected(self, bad):
        with pytest.raises(StartupError) as caught:
            LaurenFactory.create(_AppModule, plugins=[bad])

        assert caught.value.detail["reason"] == "invalid_plugin"


class TestHookErrors:
    def test_an_exception_in_on_app_init_names_the_plugin_and_chains(self):
        def init(app):
            raise RuntimeError("boom")

        with pytest.raises(StartupError) as caught:
            LaurenFactory.create(_AppModule, plugins=[Plugin("flaky", init)])

        assert caught.value.detail["plugin"] == "flaky"
        assert caught.value.detail["phase"] == "on_app_init"
        assert isinstance(caught.value.__cause__, RuntimeError)
        assert "flaky" in str(caught.value)

    def test_an_exception_in_on_app_built_names_the_plugin(self):
        class Built(Plugin):
            def on_app_built(self, app):
                raise ValueError("late")

        with pytest.raises(StartupError) as caught:
            LaurenFactory.create(_AppModule, plugins=[Built("late-plugin")])

        assert caught.value.detail["phase"] == "on_app_built"
        assert isinstance(caught.value.__cause__, ValueError)

    def test_on_app_built_receives_the_finished_app(self):
        seen = []

        class Built(Plugin):
            def on_app_built(self, app):
                seen.append(app)

        app = LaurenFactory.create(_AppModule, plugins=[Built("built")])

        assert seen == [app]


class TestBuilderValidation:
    @pytest.mark.parametrize(
        "contribute",
        [
            lambda app: app.add_global_middleware("nope"),
            lambda app: app.add_global_guard(object()),
            lambda app: app.add_global_interceptor(3),
            lambda app: app.add_global_ws_guard(None),
            lambda app: app.add_global_ws_interceptor("x"),
            lambda app: app.add_module(object),
            lambda app: app.add_module("module"),
            lambda app: app.mount("", object()),
            lambda app: app.mount(3, object()),
            lambda app: app.on_startup("not callable"),
            lambda app: app.on_shutdown(None),
            lambda app: app.extend_openapi(3),
            lambda app: app.add_manifest_section("", lambda a: 1),
            lambda app: app.add_manifest_section("plugins", lambda a: 1),
            lambda app: app.add_manifest_section("x", "not callable"),
            lambda app: app.add_advisory(""),
        ],
    )
    def test_invalid_contributions_fail_startup(self, contribute):
        with pytest.raises(StartupError) as caught:
            LaurenFactory.create(_AppModule, plugins=[Plugin("p", contribute)])

        assert caught.value.detail["plugin"] == "p"
        assert caught.value.__cause__.detail["reason"] == "invalid_plugin_contribution"

    def test_mounts_of_one_prefix_conflict_between_plugins(self):
        with pytest.raises(StartupError) as caught:
            LaurenFactory.create(
                _AppModule,
                plugins=[
                    Plugin("a", lambda app: app.mount("/x", object())),
                    Plugin("b", lambda app: app.mount("/x/", object())),
                ],
            )

        assert caught.value.detail["reason"] == "option_conflict"
        assert "plugin 'a'" in caught.value.detail["conflicts_with"]

    def test_a_plugin_mount_cannot_shadow_a_user_mount(self):
        with pytest.raises(StartupError) as caught:
            LaurenFactory.create(
                _AppModule,
                mounts={"/x": object()},
                plugins=[Plugin("a", lambda app: app.mount("/x", object()))],
            )

        assert "mounts=" in caught.value.detail["conflicts_with"]

    def test_manifest_section_names_are_unique(self):
        with pytest.raises(StartupError) as caught:
            LaurenFactory.create(
                _AppModule,
                plugins=[
                    Plugin("a", lambda app: app.add_manifest_section("otel", lambda built: {})),
                    Plugin("b", lambda app: app.add_manifest_section("otel", lambda built: {})),
                ],
            )

        assert caught.value.detail["reason"] == "option_conflict"

    def test_the_options_view_is_the_resolved_app_options(self):
        seen = []
        LaurenFactory.create(
            _AppModule,
            max_body_size=123,
            sessions=SessionConfig(secret="s" * 32),
            plugins=[Plugin("p", lambda app: seen.append(app.options))],
        )

        (options,) = seen
        assert isinstance(options, AppOptions)
        assert options.max_body_size == 123
        assert options.sessions is not None
        with pytest.raises(AttributeError):
            options.max_body_size = 1  # type: ignore[misc]


class TestRunPlugins:
    def test_plugin_modules_are_wrapped_in_a_synthetic_root(self):
        @module()
        class Extra: ...

        run = run_plugins(
            [Plugin("p", lambda app: app.add_module(Extra, is_global=True))], _AppModule, AppOptions()
        )

        assert run.user_root is _AppModule
        assert run.root_module is not _AppModule
        assert run.global_modules == frozenset({Extra})
        assert run.root_module.__lauren_module__.imports == (_AppModule, Extra)

    def test_without_modules_the_root_is_unchanged(self):
        run = run_plugins([Plugin("p")], _AppModule, AppOptions())

        assert run.root_module is _AppModule

    def test_the_graph_root_stays_the_users_root(self):
        @module()
        class Extra: ...

        app = LaurenFactory.create(_AppModule, plugins=[Plugin("p", lambda b: b.add_module(Extra))])

        assert app.module_graph.root is _AppModule
        assert Extra in app.module_graph.modules


class TestWebSocketContributions:
    def test_ws_guards_and_interceptors_append_after_the_users(self):
        @injectable()
        class WsGuard:
            async def can_activate(self, ctx) -> bool:
                return True

        @injectable()
        class WsInterceptor:
            async def intercept(self, ctx, call_handler):
                return await call_handler.handle()

        def init(app):
            app.add_global_ws_guard(WsGuard)
            app.add_global_ws_interceptor(WsInterceptor)

        app = LaurenFactory.create(_AppModule, plugins=[Plugin("ws", init)])

        assert app._global_ws_guards == [WsGuard]
        assert app._global_ws_interceptors == [WsInterceptor]
