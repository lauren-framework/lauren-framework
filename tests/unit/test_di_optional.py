"""Optional injection: ``T | None`` resolves to the visible provider, else ``None``.

Covers constructor parameters, function providers, class-body fields and the
regression for the silent field skip (an optional field with a registered
provider used to be classified as plain data and never injected).
"""

from __future__ import annotations

from typing import Annotated, Optional, Protocol, runtime_checkable

import pytest

from lauren import Inject, Scope, Token, injectable
from lauren._di import DIContainer
from lauren.exceptions import (
    CircularDependencyError,
    DIScopeViolationError,
    MissingProviderError,
    ProtocolAmbiguityError,
)


@injectable()
class Cache:
    pass


class SmsGateway:
    """Never registered in these tests."""


class TestOptionalFields:
    async def test_optional_field_is_injected_when_the_provider_exists(self) -> None:
        # Regression: ``cache: Cache | None`` was skipped even with Cache registered.
        @injectable()
        class Reports:
            cache: Cache | None

        c = DIContainer()
        c.register(Cache)
        c.register(Reports)
        c.compile()

        reports = await c.resolve(Reports)

        assert isinstance(reports.cache, Cache)

    async def test_optional_field_is_none_when_no_provider_exists(self) -> None:
        @injectable()
        class Reports:
            sms: SmsGateway | None

        c = DIContainer()
        c.register(Reports)
        c.compile()

        reports = await c.resolve(Reports)

        assert reports.sms is None

    async def test_optional_typing_spelling_is_equivalent(self) -> None:
        @injectable()
        class Reports:
            cache: Optional[Cache]  # noqa: UP045 - the spelling under test

        c = DIContainer()
        c.register(Cache)
        c.register(Reports)
        c.compile()

        assert isinstance((await c.resolve(Reports)).cache, Cache)

    async def test_optional_field_never_clobbers_a_value_assigned_in_init(self) -> None:
        # A plain ``attr: Foo | None`` that ``__init__`` fills must keep working
        # when no provider for Foo exists.
        marker = SmsGateway()

        @injectable()
        class Reports:
            sms: SmsGateway | None

            def __init__(self) -> None:
                self.sms = marker

        c = DIContainer()
        c.register(Reports)
        c.compile()

        assert (await c.resolve(Reports)).sms is marker

    async def test_optional_field_of_a_primitive_stays_plain_data(self) -> None:
        @injectable()
        class Plain:
            label: str | None

        c = DIContainer()
        c.register(Plain)
        c.compile()

        assert not hasattr(await c.resolve(Plain), "label")

    async def test_optional_field_with_a_class_default_is_not_injected(self) -> None:
        @injectable()
        class Defaulted:
            cache: Cache | None = None

        c = DIContainer()
        c.register(Cache)
        c.register(Defaulted)
        c.compile()

        assert (await c.resolve(Defaulted)).cache is None

    async def test_optional_field_honours_inject_markers(self) -> None:
        token = Token("conn")

        @injectable()
        class Holder:
            conn: Annotated[object | None, Inject(token)]
            missing: Annotated[object | None, Inject("NOPE")]

        from lauren import use_value

        c = DIContainer()
        c.register_custom(use_value(provide=token, value="live"))
        c.register(Holder)
        c.compile()

        holder = await c.resolve(Holder)

        assert holder.conn == "live"
        assert holder.missing is None


class TestOptionalConstructorParameters:
    async def test_constructor_parameter_gets_the_provider(self) -> None:
        @injectable()
        class Notifier:
            def __init__(self, cache: Cache | None) -> None:
                self.cache = cache

        c = DIContainer()
        c.register(Cache)
        c.register(Notifier)
        c.compile()

        assert isinstance((await c.resolve(Notifier)).cache, Cache)

    async def test_constructor_parameter_is_none_without_a_provider(self) -> None:
        # Previously a startup MissingProviderError: "No provider for SmsGateway | None".
        @injectable()
        class Notifier:
            def __init__(self, sms: SmsGateway | None) -> None:
                self.sms = sms

        c = DIContainer()
        c.register(Notifier)
        c.compile()

        assert (await c.resolve(Notifier)).sms is None

    async def test_parameter_default_wins_over_none_when_the_provider_is_absent(self) -> None:
        sentinel = SmsGateway()

        @injectable()
        class Notifier:
            def __init__(self, sms: SmsGateway | None = sentinel) -> None:
                self.sms = sms

        c = DIContainer()
        c.register(Notifier)
        c.compile()

        assert (await c.resolve(Notifier)).sms is sentinel

    async def test_parameter_with_none_default_receives_a_registered_provider(self) -> None:
        # Regression: ``cache: Cache | None = None`` always got None.
        @injectable()
        class Notifier:
            def __init__(self, cache: Cache | None = None) -> None:
                self.cache = cache

        c = DIContainer()
        c.register(Cache)
        c.register(Notifier)
        c.compile()

        assert isinstance((await c.resolve(Notifier)).cache, Cache)

    async def test_primitive_optional_parameter_is_still_a_startup_error(self) -> None:
        @injectable()
        class Needs:
            def __init__(self, api_key: str | None) -> None:
                self.api_key = api_key

        c = DIContainer()
        c.register(Needs)

        with pytest.raises(MissingProviderError):
            c.compile()

    async def test_multi_member_unions_are_not_optional_injection(self) -> None:
        @injectable()
        class Needs:
            def __init__(self, dep: Cache | SmsGateway | None) -> None:
                self.dep = dep

        c = DIContainer()
        c.register(Needs)

        with pytest.raises(MissingProviderError):
            c.compile()


class TestOptionalFunctionProviders:
    async def test_function_provider_receives_none_without_a_provider(self) -> None:
        @injectable()
        def make_reports(sms: SmsGateway | None) -> dict[str, object]:
            return {"sms": sms}

        c = DIContainer()
        c.register(make_reports)
        c.compile()

        assert await c.resolve(make_reports) == {"sms": None}

    async def test_function_provider_receives_a_registered_provider(self) -> None:
        @injectable()
        def make_reports(cache: Cache | None) -> dict[str, object]:
            return {"cache": cache}

        c = DIContainer()
        c.register(Cache)
        c.register(make_reports)
        c.compile()

        assert isinstance((await c.resolve(make_reports))["cache"], Cache)


class TestOptionalStillValidatesAtStartup:
    def test_ambiguity_still_fails_startup(self) -> None:
        @runtime_checkable
        class Sender(Protocol):
            def send(self) -> None: ...

        @injectable(provides=[Sender])
        class A:
            def send(self) -> None: ...

        @injectable(provides=[Sender])
        class B:
            def send(self) -> None: ...

        @injectable()
        class Needs:
            def __init__(self, sender: Sender | None) -> None:
                self.sender = sender

        c = DIContainer()
        for cls in (A, B, Needs):
            c.register(cls)

        with pytest.raises(ProtocolAmbiguityError):
            c.compile()

    def test_scope_violation_still_fails_startup(self) -> None:
        @injectable(scope=Scope.REQUEST)
        class PerRequest:
            pass

        @injectable()
        class Long:
            def __init__(self, dep: PerRequest | None) -> None:
                self.dep = dep

        c = DIContainer()
        c.register(PerRequest)
        c.register(Long)

        with pytest.raises(DIScopeViolationError):
            c.compile()

    def test_a_cycle_through_an_existing_optional_provider_still_fails(self) -> None:
        @injectable()
        class A:
            def __init__(self, b: B | None) -> None:
                self.b = b

        @injectable()
        class B:
            def __init__(self, a: A) -> None:
                self.a = a

        c = DIContainer()
        c.register(A)
        c.register(B)

        with pytest.raises(CircularDependencyError):
            c.compile()

    def test_an_optional_edge_without_a_provider_adds_no_cycle_edge(self) -> None:
        @injectable()
        class A:
            def __init__(self, ghost: SmsGateway | None) -> None:
                self.ghost = ghost

        c = DIContainer()
        c.register(A)
        c.compile()

        misses = c.optional_misses()
        assert [(m.parameter, m.reason) for m in misses] == [("ghost", "no_provider")]

    def test_a_provider_hidden_by_module_visibility_is_reported_as_not_visible(self) -> None:
        @injectable()
        class Hidden:
            pass

        @injectable()
        class A:
            def __init__(self, hidden: Hidden | None) -> None:
                self.hidden = hidden

        class ModA:
            pass

        class ModB:
            pass

        c = DIContainer()
        c.register(Hidden, owning_module=ModB)
        c.register(A, owning_module=ModA)
        c.set_visible(ModA, frozenset({A}))
        c.set_visible(ModB, frozenset({Hidden}))
        c.compile()

        assert [(m.parameter, m.reason) for m in c.optional_misses()] == [("hidden", "not_visible")]
