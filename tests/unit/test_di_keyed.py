"""Keyed providers: ``key=``, ``Annotated[T, Keyed(...)]`` and ``dict[str, T]``."""

from __future__ import annotations

from typing import Annotated

import pytest

from lauren import Keyed, Scope, injectable, use_class, use_factory, use_value
from lauren._di import DIContainer
from lauren.exceptions import (
    DecoratorUsageError,
    DuplicateBindingError,
    MissingProviderError,
    ProtocolAmbiguityError,
)


class PaymentProcessor:
    name = "base"


@injectable(provides=[PaymentProcessor], key="stripe")
class StripeProcessor(PaymentProcessor):
    name = "stripe"


@injectable(provides=[PaymentProcessor], key="paypal")
class PaypalProcessor(PaymentProcessor):
    name = "paypal"


def _container(*classes: type) -> DIContainer:
    c = DIContainer()
    for cls in classes:
        c.register(cls)
    return c


class TestKeyedBinding:
    async def test_keyed_provider_does_not_satisfy_the_bare_token(self) -> None:
        @injectable()
        class Needs:
            def __init__(self, processor: PaymentProcessor) -> None:
                self.processor = processor

        c = _container(StripeProcessor, Needs)

        with pytest.raises(MissingProviderError):
            c.compile()

    async def test_keyed_marker_selects_one_binding(self) -> None:
        @injectable()
        class Checkout:
            def __init__(self, default: Annotated[PaymentProcessor, Keyed("stripe")]) -> None:
                self.default = default

        c = _container(StripeProcessor, PaypalProcessor, Checkout)
        c.compile()

        checkout = await c.resolve(Checkout)

        assert isinstance(checkout.default, StripeProcessor)

    async def test_keyed_marker_on_a_class_field(self) -> None:
        @injectable()
        class Checkout:
            backup: Annotated[PaymentProcessor, Keyed("paypal")]

        c = _container(StripeProcessor, PaypalProcessor, Checkout)
        c.compile()

        assert isinstance((await c.resolve(Checkout)).backup, PaypalProcessor)

    async def test_a_keyed_provider_is_still_injectable_by_its_own_class(self) -> None:
        @injectable()
        class Checkout:
            def __init__(self, stripe: StripeProcessor) -> None:
                self.stripe = stripe

        c = _container(StripeProcessor, Checkout)
        c.compile()

        assert isinstance((await c.resolve(Checkout)).stripe, StripeProcessor)

    async def test_unknown_key_fails_startup(self) -> None:
        @injectable()
        class Checkout:
            def __init__(self, p: Annotated[PaymentProcessor, Keyed("adyen")]) -> None:
                self.p = p

        c = _container(StripeProcessor, Checkout)

        with pytest.raises(MissingProviderError):
            c.compile()

    async def test_optional_keyed_marker(self) -> None:
        @injectable()
        class Checkout:
            def __init__(self, p: Annotated[PaymentProcessor, Keyed("adyen")] | None) -> None:
                self.p = p

        c = _container(StripeProcessor, Checkout)
        c.compile()

        assert (await c.resolve(Checkout)).p is None

    async def test_keyed_providers_do_not_join_multi_binding_lists(self) -> None:
        @injectable(provides=[PaymentProcessor], multi=True)
        class Plain(PaymentProcessor):
            pass

        @injectable()
        class All:
            def __init__(self, items: list[PaymentProcessor]) -> None:
                self.items = items

        c = _container(StripeProcessor, Plain, All)
        c.compile()

        items = (await c.resolve(All)).items

        assert [type(i) for i in items] == [Plain]


class TestKeyedMap:
    async def test_dict_collects_every_key_in_registration_order(self) -> None:
        @injectable()
        class Checkout:
            def __init__(self, processors: dict[str, PaymentProcessor]) -> None:
                self.processors = processors

        c = _container(StripeProcessor, PaypalProcessor, Checkout)
        c.compile()

        processors = (await c.resolve(Checkout)).processors

        assert list(processors) == ["stripe", "paypal"]
        assert isinstance(processors["stripe"], StripeProcessor)
        assert isinstance(processors["paypal"], PaypalProcessor)

    async def test_dict_order_follows_registration(self) -> None:
        @injectable()
        class Checkout:
            def __init__(self, processors: dict[str, PaymentProcessor]) -> None:
                self.processors = processors

        c = _container(PaypalProcessor, StripeProcessor, Checkout)
        c.compile()

        assert list((await c.resolve(Checkout)).processors) == ["paypal", "stripe"]

    async def test_dict_without_any_keyed_provider_fails_startup(self) -> None:
        @injectable()
        class Checkout:
            def __init__(self, processors: dict[str, PaymentProcessor]) -> None:
                self.processors = processors

        c = _container(Checkout)

        with pytest.raises(MissingProviderError) as excinfo:
            c.compile()

        assert excinfo.value.detail["reason"] == "no_keyed_providers"

    async def test_dict_parameter_with_a_default_is_not_an_error_without_keyed_providers(self) -> None:
        @injectable()
        class Checkout:
            def __init__(self, processors: dict[str, PaymentProcessor] | None = None) -> None:
                self.processors = processors

        c = _container(Checkout)
        c.compile()

        assert (await c.resolve(Checkout)).processors is None

    async def test_dict_field_is_injected_when_keyed_providers_exist(self) -> None:
        @injectable()
        class Checkout:
            processors: dict[str, PaymentProcessor]

        c = _container(StripeProcessor, Checkout)
        c.compile()

        assert list((await c.resolve(Checkout)).processors) == ["stripe"]

    async def test_dict_field_without_keyed_providers_stays_plain_data(self) -> None:
        # Existing apps declare ``handlers: dict[str, Handler]`` and fill it in __init__.
        @injectable()
        class Registry:
            handlers: dict[str, PaymentProcessor]

            def __init__(self) -> None:
                self.handlers = {}

        c = _container(Registry)
        c.compile()

        assert (await c.resolve(Registry)).handlers == {}

    async def test_scope_narrowing_applies_to_every_keyed_member(self) -> None:
        @injectable(provides=[PaymentProcessor], key="live", scope=Scope.REQUEST)
        class PerRequest(PaymentProcessor):
            pass

        @injectable()
        class Checkout:
            def __init__(self, processors: dict[str, PaymentProcessor]) -> None:
                self.processors = processors

        c = _container(PerRequest, Checkout)

        from lauren.exceptions import DIScopeViolationError

        with pytest.raises(DIScopeViolationError):
            c.compile()


class TestDuplicateAndVisibility:
    def test_two_providers_for_one_key_are_rejected(self) -> None:
        @injectable(provides=[PaymentProcessor], key="stripe")
        class AlsoStripe(PaymentProcessor):
            pass

        c = _container(StripeProcessor)

        with pytest.raises(DuplicateBindingError) as excinfo:
            c.register(AlsoStripe)

        assert excinfo.value.detail["reason"] == "duplicate_key"
        assert excinfo.value.detail["key"] == "stripe"

    def test_the_same_key_for_different_tokens_is_fine(self) -> None:
        class Mailer:
            pass

        @injectable(provides=[Mailer], key="stripe")
        class StripeMailer(Mailer):
            pass

        c = _container(StripeProcessor, StripeMailer)
        c.compile()

    async def test_dict_only_includes_providers_visible_from_the_consumer(self) -> None:
        class ModA:
            pass

        class ModB:
            pass

        @injectable()
        class Checkout:
            def __init__(self, processors: dict[str, PaymentProcessor]) -> None:
                self.processors = processors

        c = DIContainer()
        c.register(StripeProcessor, owning_module=ModA)
        c.register(PaypalProcessor, owning_module=ModB)
        c.register(Checkout, owning_module=ModA)
        c.set_visible(ModA, frozenset({StripeProcessor, Checkout}))
        c.set_visible(ModB, frozenset({PaypalProcessor}))
        c.compile()

        assert list((await c.resolve(Checkout)).processors) == ["stripe"]


class TestCustomProviderKeys:
    async def test_use_value_key(self) -> None:
        fake = PaymentProcessor()

        @injectable()
        class Checkout:
            def __init__(self, p: Annotated[PaymentProcessor, Keyed("test")]) -> None:
                self.p = p

        c = DIContainer()
        c.register_custom(use_value(provide=PaymentProcessor, value=fake, key="test"))
        c.register(Checkout)
        c.compile()

        assert (await c.resolve(Checkout)).p is fake

    async def test_use_class_and_use_factory_keys_join_the_dict(self) -> None:
        @injectable()
        class Checkout:
            def __init__(self, processors: dict[str, PaymentProcessor]) -> None:
                self.processors = processors

        c = DIContainer()
        c.register_custom(use_class(provide=PaymentProcessor, use=StripeProcessor, key="a"))
        c.register_custom(use_factory(provide=PaymentProcessor, factory=PaypalProcessor, key="b"))
        c.register(Checkout)
        c.compile()

        processors = (await c.resolve(Checkout)).processors

        assert list(processors) == ["a", "b"]
        assert isinstance(processors["a"], StripeProcessor)

    def test_keyed_custom_provider_does_not_collide_with_the_bare_token(self) -> None:
        c = DIContainer()
        c.register_custom(use_value(provide=PaymentProcessor, value=PaymentProcessor()))
        c.register_custom(use_value(provide=PaymentProcessor, value=PaymentProcessor(), key="other"))
        c.compile()

    def test_duplicate_custom_key_is_rejected(self) -> None:
        c = DIContainer()
        c.register_custom(use_value(provide=PaymentProcessor, value=PaymentProcessor(), key="k"))

        with pytest.raises(DuplicateBindingError):
            c.register_custom(use_value(provide=PaymentProcessor, value=PaymentProcessor(), key="k"))

    @pytest.mark.parametrize("bad", ["", 3, 1.5])
    def test_invalid_key_is_rejected(self, bad: object) -> None:
        with pytest.raises(DecoratorUsageError):
            use_value(provide=PaymentProcessor, value=1, key=bad)  # type: ignore[arg-type]

    def test_key_with_multi_is_rejected(self) -> None:
        with pytest.raises(DecoratorUsageError):
            use_value(provide=PaymentProcessor, value=1, key="k", multi=True)

    def test_keyed_marker_needs_a_string_key(self) -> None:
        with pytest.raises(DecoratorUsageError):
            Keyed("")

    async def test_keyed_token_names_render_the_key(self) -> None:
        c = DIContainer()
        c.register_custom(use_value(provide=PaymentProcessor, value=PaymentProcessor(), key="k"))
        provider = next(iter(c.all_providers()))

        assert provider.cls.__name__ == "PaymentProcessor[key='k']"

    async def test_keyed_marker_with_a_non_class_base_token(self) -> None:
        @injectable()
        class Needs:
            def __init__(self, rates: Annotated[object, Keyed("eu")]) -> None:
                self.rates = rates

        c = DIContainer()
        c.register_custom(use_value(provide=object, value="eur", key="eu"))
        c.register(Needs)
        c.compile()

        assert (await c.resolve(Needs)).rates == "eur"


class TestAmbiguity:
    def test_two_bare_providers_and_a_keyed_one_stay_unambiguous_per_key(self) -> None:
        @injectable(provides=[PaymentProcessor])
        class Default(PaymentProcessor):
            pass

        c = _container(Default, StripeProcessor)
        c.compile()

    def test_two_unkeyed_providers_of_one_token_still_conflict(self) -> None:
        @injectable(provides=[PaymentProcessor])
        class One(PaymentProcessor):
            pass

        @injectable(provides=[PaymentProcessor])
        class Two(PaymentProcessor):
            pass

        c = _container(One, Two)

        with pytest.raises(ProtocolAmbiguityError):
            c.compile()
