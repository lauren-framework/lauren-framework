"""Edge cases of the advanced DI shapes: values, ordering, aliases and validation."""

from __future__ import annotations

from typing import Annotated, Protocol, runtime_checkable

import pytest

from lauren import Keyed, ModuleRef, injectable, post_construct, use_existing
from lauren._di import DIContainer
from lauren._di._advanced import (
    FactorySpec,
    KeyedMapSpec,
    KeyedToken,
    LazySpec,
    OptionalSpec,
)
from lauren._lifecycle import LifecycleScheduler
from lauren.exceptions import (
    DecoratorUsageError,
    LifecycleViolationError,
    MissingProviderError,
)
from lauren.types import Request


class Port:
    name = "port"


@injectable(provides=[Port], key="a")
class PortA(Port):
    name = "a"


@injectable(provides=[Port], key="b")
class PortB(Port):
    name = "b"


class TestValueSemantics:
    def test_keyed_markers_and_tokens_compare_by_value(self) -> None:
        assert Keyed("x") == Keyed("x") and Keyed("x") != Keyed("y")
        assert hash(Keyed("x")) == hash(Keyed("x"))
        assert repr(Keyed("x")) == "Keyed('x')"
        assert KeyedToken(Port, "a") == KeyedToken(Port, "a")
        assert KeyedToken(Port, "a") != KeyedToken(Port, "b")
        assert KeyedToken(Port, "a") != Port
        assert hash(KeyedToken(Port, "a")) == hash(KeyedToken(Port, "a"))
        assert repr(KeyedToken(Port, "a")) == f"KeyedToken({Port!r}, 'a')"

    def test_specs_compare_by_type_and_token(self) -> None:
        assert OptionalSpec(Port) == OptionalSpec(Port)
        assert OptionalSpec(Port) != LazySpec(Port)
        assert OptionalSpec(Port) != Port
        assert hash(LazySpec(Port)) == hash(LazySpec(Port))
        assert KeyedMapSpec(Port) == KeyedMapSpec(Port)
        assert KeyedMapSpec(Port) != KeyedMapSpec(Port, soft=True)
        assert hash(KeyedMapSpec(Port, soft=True)) == hash(KeyedMapSpec(Port, soft=True))
        assert repr(FactorySpec(Port)) == f"FactorySpec({Port!r})"

    def test_specs_render_for_messages(self) -> None:
        assert OptionalSpec(Port).__name__ == "Port | None"
        assert LazySpec(Port).__name__ == "Lazy[Port]"
        assert FactorySpec(Port).__name__ == "Factory[Port]"
        assert KeyedMapSpec(Port).__name__ == "dict[str, Port]"
        assert KeyedToken(Port, "a").__name__ == "Port[key='a']"


class TestDecoratorValidation:
    @pytest.mark.parametrize("bad", ["", 3])
    def test_key_must_be_a_non_empty_string(self, bad: object) -> None:
        with pytest.raises(DecoratorUsageError) as excinfo:
            injectable(provides=[Port], key=bad)  # type: ignore[arg-type]

        assert excinfo.value.detail["reason"] == "invalid_key"

    def test_key_needs_provides(self) -> None:
        with pytest.raises(DecoratorUsageError) as excinfo:
            injectable(key="a")

        assert excinfo.value.detail["reason"] == "key_without_provides"

    def test_key_cannot_be_combined_with_multi(self) -> None:
        with pytest.raises(DecoratorUsageError) as excinfo:
            injectable(provides=[Port], key="a", multi=True)

        assert excinfo.value.detail["reason"] == "key_with_multi"

    def test_the_key_is_recorded_on_the_metadata(self) -> None:
        from lauren.reflect import reflect_injectable

        assert reflect_injectable(PortA).key == "a"


class TestOptionalEdges:
    async def test_optional_runtime_protocol_binds_structurally(self) -> None:
        @runtime_checkable
        class Greeter(Protocol):
            def greet(self) -> str: ...

        @injectable()
        class English:
            def greet(self) -> str:
                return "hello"

        @injectable()
        class Uses:
            def __init__(self, greeter: Greeter | None) -> None:
                self.greeter = greeter

        c = DIContainer()
        c.register(English)
        c.register(Uses)
        c.compile()

        assert isinstance((await c.resolve(Uses)).greeter, English)

    async def test_optional_framework_value_is_supplied_at_resolution(self) -> None:
        @injectable()
        class Needs:
            def __init__(self, request: Request | None) -> None:
                self.request = request

        c = DIContainer()
        c.register(Needs)
        c.compile()
        marker = object()

        assert (await c.resolve(Needs, framework_values={Request: marker})).request is marker

    async def test_optional_module_ref(self) -> None:
        @injectable()
        class Needs:
            def __init__(self, refs: ModuleRef | None) -> None:
                self.refs = refs

        c = DIContainer()
        c.register(Needs)
        c.compile()

        assert (await c.resolve(Needs)).refs is c.module_ref(None)

    async def test_optional_keyed_field_with_a_provider(self) -> None:
        @injectable()
        class Needs:
            port: Annotated[Port, Keyed("a")] | None

        c = DIContainer()
        c.register(PortA)
        c.register(Needs)
        c.compile()

        assert isinstance((await c.resolve(Needs)).port, PortA)

    async def test_optional_inject_marker_on_the_base(self) -> None:
        from lauren import Inject

        @injectable()
        class Needs:
            def __init__(self, conn: Annotated[object | None, Inject("CONN")]) -> None:
                self.conn = conn

        c = DIContainer()
        c.register(Needs)
        c.compile()

        assert (await c.resolve(Needs)).conn is None


class TestKeyedEdges:
    async def test_resolving_an_empty_keyed_map_directly_is_missing(self) -> None:
        c = DIContainer()
        c.compile()

        with pytest.raises(MissingProviderError):
            await c.resolve(dict[str, Port])

    async def test_keyed_token_resolves_directly(self) -> None:
        c = DIContainer()
        c.register(PortA)
        c.compile()

        assert isinstance(await c.resolve(KeyedToken(Port, "a")), PortA)

    async def test_non_str_keyed_maps_are_ordinary_tokens(self) -> None:
        @injectable()
        class Needs:
            def __init__(self, by_id: dict[int, Port] = None) -> None:  # type: ignore[assignment]
                self.by_id = by_id

        c = DIContainer()
        c.register(PortA)
        c.register(Needs)
        c.compile()

        assert (await c.resolve(Needs)).by_id is None

    async def test_has_provider_sees_keyed_maps_and_module_ref(self) -> None:
        c = DIContainer()
        c.register(PortA)

        assert c.has_provider(dict[str, Port])
        assert not c.has_provider(dict[str, int])
        assert c.has_provider(ModuleRef)

    async def test_keyed_map_edges_order_lifecycle_hooks(self) -> None:
        order: list[str] = []

        @injectable(provides=[Port], key="hooked")
        class Hooked(Port):
            @post_construct
            def ready(self) -> None:
                order.append("hooked")

        @injectable()
        class Registry:
            def __init__(self, ports: dict[str, Port]) -> None:
                self.ports = ports

            @post_construct
            def ready(self) -> None:
                order.append("registry")

        c = DIContainer()
        c.register(Registry)  # registered first: ordering must still put Hooked ahead
        c.register(Hooked)
        c.compile()
        await LifecycleScheduler(c).run_post_construct()

        assert order == ["hooked", "registry"]

    async def test_optional_edges_order_lifecycle_hooks(self) -> None:
        order: list[str] = []

        @injectable()
        class Dependency:
            @post_construct
            def ready(self) -> None:
                order.append("dependency")

        @injectable()
        class Consumer:
            def __init__(self, dep: Dependency | None) -> None:
                self.dep = dep

            @post_construct
            def ready(self) -> None:
                order.append("consumer")

        c = DIContainer()
        c.register(Consumer)
        c.register(Dependency)
        c.compile()
        await LifecycleScheduler(c).run_post_construct()

        assert order == ["dependency", "consumer"]


class TestModuleRefAliases:
    async def test_get_and_resolve_follow_a_use_existing_alias(self) -> None:
        @injectable()
        class Real:
            pass

        c = DIContainer()
        c.register(Real)
        c.register_custom(use_existing(provide="alias", existing=Real))
        c.compile()
        refs = c.module_ref(None)

        built = await refs.resolve("alias")

        assert isinstance(built, Real)
        assert refs.get("alias") is built

    async def test_a_non_strict_view_reports_the_app_when_nothing_is_registered(self) -> None:
        c = DIContainer()
        c.compile()

        with pytest.raises(MissingProviderError, match="<app>"):
            await c.module_ref(None).resolve("nothing")

    async def test_get_of_a_keyed_dict_is_a_lifecycle_violation(self) -> None:
        c = DIContainer()
        c.register(PortA)
        c.compile()

        with pytest.raises(LifecycleViolationError):
            c.module_ref(None).get(dict[str, Port])

    async def test_resolve_unwraps_annotated_markers(self) -> None:
        c = DIContainer()
        c.register(PortA)
        c.compile()

        assert isinstance(await c.module_ref(None).resolve(Annotated[Port, Keyed("a")]), PortA)


class TestRemainingEdges:
    async def test_compile_twice_is_a_no_op(self) -> None:
        c = DIContainer()
        c.register(PortA)
        c.compile()
        c.compile()

        assert isinstance(await c.resolve(PortA), PortA)

    async def test_list_of_a_token_registered_only_in_another_module_is_missing(self) -> None:
        class ModA:
            pass

        class ModB:
            pass

        @injectable(provides=[Port], multi=True)
        class Elsewhere(Port):
            pass

        @injectable()
        class Needs:
            def __init__(self, ports: list[Port]) -> None:
                self.ports = ports

        c = DIContainer()
        c.register(Elsewhere, owning_module=ModB)
        c.register(Needs, owning_module=ModA)
        c.set_visible(ModA, frozenset({Needs}))
        c.set_visible(ModB, frozenset({Elsewhere}))

        with pytest.raises(MissingProviderError, match="visible from module ModA"):
            c.compile()

    async def test_resolving_a_keyed_dict_through_a_module_ref(self) -> None:
        c = DIContainer()
        c.register(PortA)
        c.register(PortB)
        c.compile()

        ports = await c.module_ref(None).resolve(dict[str, Port])

        assert list(ports) == ["a", "b"]

    async def test_an_alias_to_an_unregistered_token_is_reported_when_resolved(self) -> None:
        c = DIContainer()
        c.register_custom(use_existing(provide="alias", existing="nowhere"))
        refs = c.module_ref(None)

        with pytest.raises(MissingProviderError):
            await refs.resolve("alias")

    async def test_an_optional_field_on_a_slotted_class_without_room_stays_unset(self) -> None:
        @injectable()
        class Slotted:
            __slots__ = ()
            ghost: Port | None

        c = DIContainer()
        c.register(Slotted)
        c.compile()

        assert isinstance(await c.resolve(Slotted), Slotted)

    async def test_waiters_of_a_cancelled_leader_pick_up_the_new_result(self) -> None:
        import asyncio

        started = asyncio.Event()
        release = asyncio.Event()
        calls: list[int] = []

        @injectable()
        class Slow:
            pass

        @injectable(provides=[Slow])
        async def make_slow() -> Slow:
            calls.append(1)
            if len(calls) == 1:
                started.set()
                await release.wait()
            return Slow()  # the second build never suspends

        c = DIContainer()
        c.register(make_slow)
        c.compile()

        leader = asyncio.ensure_future(c.resolve(make_slow))
        await started.wait()
        waiters = [asyncio.ensure_future(c.resolve(make_slow)) for _ in range(3)]
        await asyncio.sleep(0)
        leader.cancel()
        results = await asyncio.gather(*waiters)

        assert len(calls) == 2
        assert all(r is results[0] for r in results)
