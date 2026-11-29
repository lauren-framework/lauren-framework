"""Advanced DI through a full app: optional, lazy, factory and keyed injection."""

from __future__ import annotations

from typing import Annotated

import pytest

from lauren import (
    Factory,
    Keyed,
    LaurenFactory,
    Lazy,
    ModuleRef,
    Scope,
    controller,
    get,
    injectable,
    module,
    use_value,
)
from lauren.exceptions import (
    CircularDependencyError,
    DIScopeViolationError,
    MissingProviderError,
)
from lauren.logging import InMemoryLogger, LogLevel
from lauren.testing import Test, TestClient


class SmsGateway:
    """Never registered anywhere."""


@injectable()
class Cache:
    label = "cache"


class PaymentProcessor:
    name = "base"


@injectable(provides=[PaymentProcessor], key="stripe")
class StripeProcessor(PaymentProcessor):
    name = "stripe"


@injectable(provides=[PaymentProcessor], key="paypal")
class PaypalProcessor(PaymentProcessor):
    name = "paypal"


@injectable(scope=Scope.TRANSIENT)
class UnitOfWork:
    pass


@injectable()
class Notifier:
    def __init__(self, sms: SmsGateway | None, cache: Cache | None) -> None:
        self.sms = sms
        self.cache = cache


@injectable()
class Checkout:
    def __init__(
        self,
        default: Annotated[PaymentProcessor, Keyed("stripe")],
        processors: dict[str, PaymentProcessor],
    ) -> None:
        self.default = default
        self.processors = processors


@injectable()
class JobRunner:
    def __init__(self, uow: Factory[UnitOfWork]) -> None:
        self._uow = uow

    async def fresh(self) -> UnitOfWork:
        return await self._uow()


@controller("/di")
class DiController:
    def __init__(self, notifier: Notifier, checkout: Checkout, runner: JobRunner) -> None:
        self.notifier = notifier
        self.checkout = checkout
        self.runner = runner

    @get("/notifier")
    async def notifier_state(self) -> dict:
        return {"sms": self.notifier.sms is None, "cache": type(self.notifier.cache).__name__}

    @get("/processors")
    async def processors(self) -> dict:
        return {"default": self.checkout.default.name, "all": list(self.checkout.processors)}

    @get("/uow")
    async def uow(self) -> dict:
        first, second = await self.runner.fresh(), await self.runner.fresh()
        return {"distinct": first is not second}

    @get("/handler-optional")
    async def handler_optional(self, sms: SmsGateway | None, cache: Cache | None) -> dict:
        return {"sms": sms is None, "cache": cache is not None}

    @get("/handler-keyed")
    async def handler_keyed(
        self,
        one: Annotated[PaymentProcessor, Keyed("paypal")],
        everyone: dict[str, PaymentProcessor],
        refs: ModuleRef,
    ) -> dict:
        return {"one": one.name, "everyone": sorted(everyone), "refs": refs.module.__name__}


@module(
    controllers=[DiController],
    providers=[Cache, StripeProcessor, PaypalProcessor, UnitOfWork, Notifier, Checkout, JobRunner],
)
class AppModule:
    pass


def test_optional_constructor_dependencies_resolve_or_are_none() -> None:
    with TestClient(LaurenFactory.create(AppModule)) as client:
        body = client.get("/di/notifier").json()

    assert body == {"sms": True, "cache": "Cache"}


def test_keyed_registry_and_keyed_marker() -> None:
    with TestClient(LaurenFactory.create(AppModule)) as client:
        body = client.get("/di/processors").json()

    assert body == {"default": "stripe", "all": ["stripe", "paypal"]}


def test_factory_gives_a_long_lived_provider_fresh_instances() -> None:
    with TestClient(LaurenFactory.create(AppModule)) as client:
        assert client.get("/di/uow").json() == {"distinct": True}


def test_handler_parameters_may_be_optional() -> None:
    with TestClient(LaurenFactory.create(AppModule)) as client:
        body = client.get("/di/handler-optional").json()

    assert body == {"sms": True, "cache": True}


def test_handler_parameters_may_be_keyed_dict_and_module_ref() -> None:
    with TestClient(LaurenFactory.create(AppModule)) as client:
        body = client.get("/di/handler-keyed").json()

    assert body == {"one": "paypal", "everyone": ["paypal", "stripe"], "refs": "AppModule"}


def test_optional_misses_are_logged_at_verbose_level() -> None:
    log = InMemoryLogger(level=LogLevel.VERBOSE)

    LaurenFactory.create(AppModule, logger=log)

    messages = [
        r.message for r in log.records if r.context == "DIContainer" and "optional dependency" in r.message
    ]
    assert any("Notifier.sms resolves to None" in m and "no_provider" in m for m in messages)
    assert any("DiController.handler_optional.sms resolves to None" in m for m in messages)
    assert not any("Notifier.cache" in m for m in messages)  # Cache exists: not a miss


def test_advanced_dependencies_render_in_the_manifest() -> None:
    from lauren.reflect import describe_app

    manifest = describe_app(LaurenFactory.create(AppModule))
    deps = {p.token.rsplit(".", 1)[-1]: {d.name: d.token for d in p.deps} for p in manifest.providers}

    assert deps["Notifier"]["sms"].endswith("SmsGateway | None")
    assert deps["JobRunner"]["uow"].startswith("Factory[") and deps["JobRunner"]["uow"].endswith(
        "UnitOfWork]"
    )
    assert "[key='stripe']" in deps["Checkout"]["default"]
    assert deps["Checkout"]["processors"].startswith("dict[str, ")
    stripe = next(p for p in manifest.providers if p.token.endswith("StripeProcessor"))
    assert any("[key='stripe']" in provided for provided in stripe.provides)


class TestLazyCyclesAtStartup:
    def test_a_cycle_broken_by_lazy_starts(self) -> None:
        @injectable()
        class Orders:
            def __init__(self, billing: Lazy[Billing]) -> None:
                self.billing = billing

            async def checkout(self) -> str:
                return (await self.billing.get()).charge()

        @injectable()
        class Billing:
            def __init__(self, orders: Orders) -> None:
                self.orders = orders

            def charge(self) -> str:
                return "charged"

        @controller("/orders")
        class OrdersController:
            def __init__(self, orders: Orders) -> None:
                self.orders = orders

            @get("/")
            async def go(self) -> dict:
                return {"result": await self.orders.checkout()}

        @module(controllers=[OrdersController], providers=[Orders, Billing])
        class OrdersModule:
            pass

        with TestClient(LaurenFactory.create(OrdersModule)) as client:
            assert client.get("/orders/").json() == {"result": "charged"}

    def test_a_cycle_without_lazy_fails_startup_with_a_lazy_hint(self) -> None:
        @injectable()
        class Orders:
            def __init__(self, billing: Billing) -> None:
                self.billing = billing

        @injectable()
        class Billing:
            def __init__(self, orders: Orders) -> None:
                self.orders = orders

        @module(providers=[Orders, Billing])
        class CyclicModule:
            pass

        with pytest.raises(CircularDependencyError) as excinfo:
            LaurenFactory.create(CyclicModule)

        assert any("Lazy[T]" in hint for hint in excinfo.value.detail["hints"])

    def test_factory_of_a_singleton_fails_startup_with_its_own_hint(self) -> None:
        @injectable()
        class Shared:
            pass

        @injectable()
        class Runner:
            def __init__(self, shared: Factory[Shared]) -> None:
                self.shared = shared

        @module(providers=[Shared, Runner])
        class BadModule:
            pass

        with pytest.raises(DIScopeViolationError) as excinfo:
            LaurenFactory.create(BadModule)

        hints = excinfo.value.detail["hints"]
        assert any("inject Shared directly" in hint for hint in hints)
        assert not any("request-scoped" in hint for hint in hints)

    def test_dependency_path_names_an_optional_edge(self) -> None:
        @injectable()
        class A:
            def __init__(self, b: B | None) -> None:
                self.b = b

        @injectable()
        class B:
            def __init__(self, a: A) -> None:
                self.a = a

        @module(providers=[A, B])
        class LoopModule:
            pass

        with pytest.raises(CircularDependencyError) as excinfo:
            LaurenFactory.create(LoopModule)

        assert [edge["parameter"] for edge in excinfo.value.detail["dependency_path"]] == ["b", "a"]


class TestVisibilityAndExports:
    def test_a_keyed_provider_must_be_exported_to_be_seen_elsewhere(self) -> None:
        @module(providers=[use_value(provide=PaymentProcessor, value=PaymentProcessor(), key="hidden")])
        class Private:
            pass

        @injectable()
        class Wants:
            def __init__(self, p: Annotated[PaymentProcessor, Keyed("hidden")]) -> None:
                self.p = p

        @module(imports=[Private], providers=[Wants])
        class Consumer:
            pass

        with pytest.raises(MissingProviderError):
            LaurenFactory.create(Consumer)

    def test_exporting_the_bare_token_exports_its_keyed_providers(self) -> None:
        fake = PaymentProcessor()

        @module(
            providers=[use_value(provide=PaymentProcessor, value=fake, key="shared")],
            exports=[PaymentProcessor],
        )
        class Shared:
            pass

        @injectable()
        class Wants:
            def __init__(self, p: Annotated[PaymentProcessor, Keyed("shared")]) -> None:
                self.p = p

        @controller("/w")
        class WantsController:
            def __init__(self, wants: Wants) -> None:
                self.wants = wants

            @get("/")
            async def go(self) -> dict:
                return {"same": self.wants.p is fake}

        @module(imports=[Shared], providers=[Wants], controllers=[WantsController])
        class Consumer:
            pass

        with TestClient(LaurenFactory.create(Consumer)) as client:
            assert client.get("/w/").json() == {"same": True}

    def test_a_testing_module_can_override_a_keyed_provider(self) -> None:
        class FakeStripe(PaymentProcessor):
            name = "fake"

        app = (
            Test.create_testing_module(AppModule)
            .override_provider(StripeProcessor)
            .use_value(FakeStripe())
            .compile()
        )

        with TestClient(app) as client:
            assert client.get("/di/processors").json() == {"default": "fake", "all": ["stripe", "paypal"]}


def test_scope_violation_through_a_lazy_edge_names_the_path() -> None:
    @injectable(scope=Scope.REQUEST)
    class PerRequest:
        pass

    @injectable()
    class Long:
        def __init__(self, dep: Lazy[PerRequest]) -> None:
            self.dep = dep

    @module(providers=[PerRequest, Long])
    class ScopeModule:
        pass

    with pytest.raises(DIScopeViolationError) as excinfo:
        LaurenFactory.create(ScopeModule)

    assert [edge["parameter"] for edge in excinfo.value.detail["dependency_path"]] == ["dep"]
