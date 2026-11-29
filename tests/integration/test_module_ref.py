"""``ModuleRef`` through a real app: visibility, scopes, ``create`` and handler injection."""

from __future__ import annotations

import asyncio

import pytest

from lauren import (
    LaurenFactory,
    ModuleRef,
    Scope,
    controller,
    get,
    injectable,
    module,
    post_construct,
)
from lauren.exceptions import (
    LifecycleViolationError,
    MissingProviderError,
    ProtocolAmbiguityError,
)
from lauren.testing import TestClient


@injectable()
class Clock:
    def __init__(self) -> None:
        self.label = "clock"


@injectable()
class Secret:
    """Registered in another module and never exported."""

    label = "secret"


@injectable(scope=Scope.TRANSIENT)
class Ticket:
    pass


@injectable(scope=Scope.REQUEST)
class PerRequest:
    pass


@injectable()
class Plain:
    """Unregistered anywhere; built by ``ModuleRef.create``."""

    def __init__(self, clock: Clock) -> None:
        self.clock = clock


class Hooked:
    built = 0

    def __init__(self, clock: Clock) -> None:
        self.clock = clock

    @post_construct
    def ready(self) -> None:
        Hooked.built += 1


class NeedsRequest:
    def __init__(self, scoped: PerRequest) -> None:
        self.scoped = scoped


class OptionalDeps:
    def __init__(self, clock: Clock | None, ghost: Plain | None = None) -> None:
        self.clock = clock
        self.ghost = ghost


@injectable()
class Locator:
    def __init__(self, refs: ModuleRef) -> None:
        self.refs = refs


@module(providers=[Secret], exports=[])
class VaultModule:
    pass


@controller("/refs")
class RefsController:
    def __init__(self, locator: Locator) -> None:
        self.locator = locator

    @get("/clock")
    async def clock(self, refs: ModuleRef) -> dict:
        clock = await refs.resolve(Clock)
        return {"label": clock.label, "same_as_provider": refs is self.locator.refs}


@module(
    imports=[VaultModule],
    controllers=[RefsController],
    providers=[Clock, Ticket, PerRequest, Locator],
)
class AppModule:
    pass


def _app():
    return LaurenFactory.create(AppModule)


class TestStrictVisibility:
    async def test_resolves_a_visible_singleton(self) -> None:
        app = _app()
        refs = (await app.container.resolve(Locator)).refs

        clock = await refs.resolve(Clock)

        assert isinstance(clock, Clock)
        assert await refs.resolve(Clock) is clock

    async def test_a_provider_registered_in_another_module_is_invisible(self) -> None:
        app = _app()
        refs = (await app.container.resolve(Locator)).refs

        with pytest.raises(MissingProviderError) as excinfo:
            await refs.resolve(Secret)

        assert "visible from module AppModule" in str(excinfo.value)
        assert excinfo.value.detail["module"] == "AppModule"

    async def test_strict_false_resolves_across_modules(self) -> None:
        app = _app()
        refs = (await app.container.resolve(Locator)).refs

        secret = await refs.strict(False).resolve(Secret)

        assert secret.label == "secret"
        assert refs.is_strict is True
        assert refs.strict(False).is_strict is False
        assert refs.strict(False) is refs.strict(False)
        assert refs.strict(True) is refs

    async def test_an_unknown_token_names_the_module(self) -> None:
        app = _app()
        refs = (await app.container.resolve(Locator)).refs

        class Nobody:
            pass

        with pytest.raises(MissingProviderError, match="ModuleRef of AppModule"):
            await refs.resolve(Nobody)

    async def test_each_module_gets_its_own_reference(self) -> None:
        app = _app()
        locator = await app.container.resolve(Locator)

        assert locator.refs.module is AppModule
        assert app.container.module_ref(VaultModule).module is VaultModule
        assert app.container.module_ref(AppModule) is locator.refs

    async def test_repr_names_the_module(self) -> None:
        app = _app()
        refs = (await app.container.resolve(Locator)).refs

        assert repr(refs) == "ModuleRef(AppModule)"
        assert repr(refs.strict(False)) == "ModuleRef(AppModule, strict=False)"


class TestScopes:
    async def test_transient_tokens_resolve_fresh(self) -> None:
        app = _app()
        refs = (await app.container.resolve(Locator)).refs

        first = await refs.resolve(Ticket)
        second = await refs.resolve(Ticket)

        assert isinstance(first, Ticket)
        assert first is not second

    async def test_request_scoped_tokens_are_refused(self) -> None:
        app = _app()
        refs = (await app.container.resolve(Locator)).refs

        with pytest.raises(LifecycleViolationError) as excinfo:
            await refs.resolve(PerRequest)

        assert excinfo.value.detail["reason"] == "request_scope_unavailable"

    async def test_concurrent_resolution_of_a_lazy_singleton_builds_once(self) -> None:
        built: list[int] = []

        @injectable()
        class Pool:
            pass

        @injectable(provides=[Pool])
        async def make_pool() -> Pool:
            built.append(1)
            await asyncio.sleep(0)
            return Pool()

        @module(providers=[make_pool, Locator])
        class PoolModule:
            pass

        app = LaurenFactory.create(PoolModule)
        refs = (await app.container.resolve(Locator)).refs

        pools = await asyncio.gather(*(refs.resolve(Pool) for _ in range(6)))

        assert len(built) == 1
        assert all(p is pools[0] for p in pools)


class TestGet:
    async def test_get_before_the_singleton_exists_is_a_lifecycle_violation(self) -> None:
        app = _app()
        refs = (await app.container.resolve(Locator)).refs

        with pytest.raises(LifecycleViolationError) as excinfo:
            refs.get(Clock)

        assert excinfo.value.detail["reason"] == "not_constructed"

    async def test_get_returns_the_constructed_singleton(self) -> None:
        app = _app()
        refs = (await app.container.resolve(Locator)).refs
        clock = await refs.resolve(Clock)

        assert refs.get(Clock) is clock

    async def test_get_after_startup(self) -> None:
        with TestClient(_app()) as client:
            refs = client.app.container.module_ref(AppModule)
            assert isinstance(refs.get(Clock), Clock)

    async def test_get_refuses_a_non_singleton(self) -> None:
        app = _app()
        refs = (await app.container.resolve(Locator)).refs

        with pytest.raises(LifecycleViolationError) as excinfo:
            refs.get(Ticket)

        assert excinfo.value.detail["reason"] == "get_not_singleton"

    async def test_get_of_an_invisible_token_is_missing(self) -> None:
        app = _app()
        refs = (await app.container.resolve(Locator)).refs

        with pytest.raises(MissingProviderError):
            refs.get(Secret)

    async def test_get_refuses_a_collection_token(self) -> None:
        app = _app()
        refs = (await app.container.resolve(Locator)).refs

        with pytest.raises(LifecycleViolationError) as excinfo:
            refs.get(list[Clock])

        assert excinfo.value.detail["reason"] == "get_collection"


class TestCreate:
    async def test_create_builds_an_unregistered_class_with_di_dependencies(self) -> None:
        app = _app()
        refs = (await app.container.resolve(Locator)).refs

        one = await refs.create(Hooked)
        two = await refs.create(Hooked)

        assert one.clock is two.clock  # the registered singleton
        assert one is not two  # never cached
        assert Hooked.built >= 2  # @post_construct ran for each

    async def test_create_does_not_register_the_class(self) -> None:
        app = _app()
        refs = (await app.container.resolve(Locator)).refs
        before = len(app.container.all_providers())

        await refs.create(Hooked)

        assert len(app.container.all_providers()) == before
        with pytest.raises(MissingProviderError):
            await refs.resolve(Hooked)

    async def test_create_compiles_its_plan_once_per_class(self) -> None:
        app = _app()
        refs = (await app.container.resolve(Locator)).refs

        await refs.create(Hooked)
        plan = refs._plans[Hooked]
        await refs.create(Hooked)

        assert refs._plans[Hooked] is plan

    async def test_create_resolves_optional_dependencies(self) -> None:
        app = _app()
        refs = (await app.container.resolve(Locator)).refs

        built = await refs.create(OptionalDeps)

        assert isinstance(built.clock, Clock)
        assert built.ghost is None

    async def test_create_rejects_a_request_scoped_dependency(self) -> None:
        app = _app()
        refs = (await app.container.resolve(Locator)).refs

        with pytest.raises(LifecycleViolationError) as excinfo:
            await refs.create(NeedsRequest)

        assert excinfo.value.detail["reason"] == "request_scope_unavailable"

    async def test_create_respects_module_visibility(self) -> None:
        class NeedsSecret:
            def __init__(self, secret: Secret) -> None:
                self.secret = secret

        app = _app()
        refs = (await app.container.resolve(Locator)).refs

        with pytest.raises(MissingProviderError):
            await refs.create(NeedsSecret)
        built = await refs.strict(False).create(NeedsSecret)

        assert built.secret.label == "secret"

    async def test_create_needs_a_class(self) -> None:
        from lauren.exceptions import UnresolvableParameterError

        app = _app()
        refs = (await app.container.resolve(Locator)).refs

        with pytest.raises(UnresolvableParameterError):
            await refs.create(lambda: 1)  # type: ignore[arg-type]

    async def test_a_created_class_can_ask_for_the_module_ref(self) -> None:
        class WantsRefs:
            def __init__(self, refs: ModuleRef) -> None:
                self.refs = refs

        app = _app()
        refs = (await app.container.resolve(Locator)).refs

        assert (await refs.create(WantsRefs)).refs is refs


class TestHandlers:
    def test_a_handler_parameter_typed_module_ref_gets_the_controllers_module(self) -> None:
        with TestClient(_app()) as client:
            response = client.get("/refs/clock")

        assert response.status_code == 200
        assert response.json() == {"label": "clock", "same_as_provider": True}

    def test_two_apps_in_one_process_have_independent_module_refs(self) -> None:
        first, second = _app(), _app()

        a = first.container.module_ref(AppModule)
        b = second.container.module_ref(AppModule)

        assert a is not b
        with TestClient(first) as one, TestClient(second) as two:
            assert one.get("/refs/clock").status_code == 200
            assert two.get("/refs/clock").status_code == 200
        assert first.container.module_ref(AppModule).get(Clock) is not second.container.module_ref(
            AppModule
        ).get(Clock)


class TestAmbiguity:
    async def test_get_of_an_ambiguous_token_raises(self) -> None:
        # ``LaurenFactory.create`` rejects this graph, so build the container by hand.
        from lauren._di import DIContainer

        class Port:
            pass

        @injectable(provides=[Port])
        class One(Port):
            pass

        @injectable(provides=[Port])
        class Two(Port):
            pass

        c = DIContainer()
        c.register(One)
        c.register(Two)

        with pytest.raises(ProtocolAmbiguityError):
            c.module_ref(None).get(Port)
