"""``Lazy[T]`` and ``Factory[T]``: deferred and per-call dependencies.

``Lazy`` resolves on first ``await .get()`` and memoises; its edge is excluded
from construction-time cycle detection. ``Factory`` builds a fresh transient
per ``await factory()``. Both are validated when the container compiles.
"""

from __future__ import annotations

import asyncio
from typing import Any

import pytest

from lauren import Factory, Lazy, Scope, injectable
from lauren._di import DIContainer
from lauren.types import Request
from lauren.exceptions import (
    CircularDependencyError,
    DIScopeViolationError,
    MissingProviderError,
)


class TestLazy:
    async def test_lazy_is_resolved_on_first_get_and_memoised(self) -> None:
        built: list[int] = []

        @injectable()
        class Billing:
            def __init__(self) -> None:
                built.append(1)

        @injectable()
        class Orders:
            def __init__(self, billing: Lazy[Billing]) -> None:
                self.billing = billing

        c = DIContainer()
        c.register(Billing)
        c.register(Orders)
        c.compile()

        orders = await c.resolve(Orders)
        assert built == []  # nothing constructed while Orders was built

        first = await orders.billing.get()
        second = await orders.billing.get()

        assert isinstance(first, Billing)
        assert first is second
        assert built == [1]

    async def test_lazy_breaks_a_construction_cycle(self) -> None:
        @injectable()
        class Orders:
            def __init__(self, billing: Lazy[Billing]) -> None:
                self.billing = billing

        @injectable()
        class Billing:
            def __init__(self, orders: Orders) -> None:
                self.orders = orders

        c = DIContainer()
        c.register(Orders)
        c.register(Billing)
        c.compile()  # would raise CircularDependencyError without the Lazy edge

        orders = await c.resolve(Orders)
        billing = await orders.billing.get()

        assert billing.orders is orders

    async def test_a_cycle_without_a_lazy_edge_still_fails(self) -> None:
        @injectable()
        class Orders:
            def __init__(self, billing: Billing) -> None:
                self.billing = billing

        @injectable()
        class Billing:
            def __init__(self, orders: Lazy[Orders], extra: Extra) -> None:
                self.orders = orders

        @injectable()
        class Extra:
            def __init__(self, billing: Billing) -> None:
                self.billing = billing

        c = DIContainer()
        for cls in (Orders, Billing, Extra):
            c.register(cls)

        with pytest.raises(CircularDependencyError):
            c.compile()

    async def test_concurrent_first_get_calls_share_one_resolution(self) -> None:
        built: list[int] = []

        @injectable(scope=Scope.TRANSIENT)
        class Report:
            pass

        @injectable(scope=Scope.TRANSIENT, provides=[Report])
        async def make_report() -> Report:
            built.append(1)
            await asyncio.sleep(0)
            return Report()

        @injectable(scope=Scope.TRANSIENT)
        class Holder:
            def __init__(self, report: Lazy[Report]) -> None:
                self.report = report

        c = DIContainer()
        c.register(make_report)
        c.register(Holder)
        c.compile()

        holder = await c.resolve(Holder)
        results = await asyncio.gather(*(holder.report.get() for _ in range(6)))

        assert len(built) == 1
        assert all(r is results[0] for r in results)

    async def test_lazy_of_a_missing_provider_fails_startup(self) -> None:
        class Ghost:
            pass

        @injectable()
        class Needs:
            def __init__(self, ghost: Lazy[Ghost]) -> None:
                self.ghost = ghost

        c = DIContainer()
        c.register(Needs)

        with pytest.raises(MissingProviderError):
            c.compile()

    async def test_lazy_of_request_scoped_from_a_singleton_is_rejected(self) -> None:
        @injectable(scope=Scope.REQUEST)
        class PerRequest:
            pass

        @injectable()
        class Long:
            def __init__(self, dep: Lazy[PerRequest]) -> None:
                self.dep = dep

        c = DIContainer()
        c.register(PerRequest)
        c.register(Long)

        with pytest.raises(DIScopeViolationError):
            c.compile()

    async def test_lazy_in_a_request_scoped_consumer_sees_that_requests_instances(self) -> None:
        @injectable(scope=Scope.REQUEST)
        class Db:
            pass

        @injectable(scope=Scope.REQUEST)
        class Handler:
            def __init__(self, db: Lazy[Db]) -> None:
                self.db = db

        c = DIContainer()
        c.register(Db)
        c.register(Handler)
        c.compile()
        cache: dict[Any, Any] = {}

        handler = await c.resolve(Handler, request_cache=cache)
        db = await handler.db.get()
        again = await c.resolve(Db, request_cache=cache)

        assert db is again

    async def test_singleton_lazy_never_captures_the_request_that_built_it(self) -> None:
        @injectable()
        class NeedsRequest:
            def __init__(self, request: Request) -> None:
                self.request = request

        @injectable()
        class Long:
            def __init__(self, dep: Lazy[NeedsRequest]) -> None:
                self.dep = dep

        c = DIContainer()
        c.register(NeedsRequest)
        c.register(Long)
        c.compile()

        stale = object()
        long_lived = await c.resolve(Long, framework_values={Request: stale})

        # The Lazy was built under ``stale`` but must not remember it.
        with pytest.raises(MissingProviderError):
            await long_lived.dep.get()

    async def test_lazy_get_failure_is_not_memoised(self) -> None:
        attempts: list[int] = []
        fail = True

        class Flaky:
            pass

        @injectable(provides=[Flaky])
        def make_flaky() -> Flaky:
            attempts.append(1)
            if fail:
                raise RuntimeError("boom")
            return Flaky()

        @injectable()
        class Holder:
            def __init__(self, flaky: Lazy[Flaky]) -> None:
                self.flaky = flaky

        c = DIContainer()
        c.register(make_flaky)
        c.register(Holder)
        c.compile()
        holder = await c.resolve(Holder)

        with pytest.raises(RuntimeError):
            await holder.flaky.get()
        fail = False

        assert isinstance(await holder.flaky.get(), Flaky)
        assert len(attempts) == 2

    async def test_lazy_repr_reports_its_state(self) -> None:
        @injectable()
        class Billing:
            pass

        @injectable()
        class Orders:
            def __init__(self, billing: Lazy[Billing]) -> None:
                self.billing = billing

        c = DIContainer()
        c.register(Billing)
        c.register(Orders)
        c.compile()
        orders = await c.resolve(Orders)

        assert repr(orders.billing) == "Lazy(Billing, pending)"
        await orders.billing.get()
        assert repr(orders.billing) == "Lazy(Billing, resolved)"

    async def test_lazy_class_field(self) -> None:
        @injectable()
        class Billing:
            pass

        @injectable()
        class Orders:
            billing: Lazy[Billing]

        c = DIContainer()
        c.register(Billing)
        c.register(Orders)
        c.compile()

        orders = await c.resolve(Orders)

        assert isinstance(await orders.billing.get(), Billing)


class TestFactory:
    async def test_factory_builds_a_fresh_instance_per_call(self) -> None:
        @injectable(scope=Scope.TRANSIENT)
        class UnitOfWork:
            pass

        @injectable()
        class JobRunner:
            def __init__(self, uow: Factory[UnitOfWork]) -> None:
                self.uow = uow

        c = DIContainer()
        c.register(UnitOfWork)
        c.register(JobRunner)
        c.compile()

        runner = await c.resolve(JobRunner)
        a = await runner.uow()
        b = await runner.uow()

        assert isinstance(a, UnitOfWork)
        assert a is not b

    async def test_factory_of_a_singleton_is_rejected_with_a_hint(self) -> None:
        @injectable()
        class Shared:
            pass

        @injectable()
        class Runner:
            def __init__(self, shared: Factory[Shared]) -> None:
                self.shared = shared

        c = DIContainer()
        c.register(Shared)
        c.register(Runner)

        with pytest.raises(DIScopeViolationError) as excinfo:
            c.compile()

        assert excinfo.value.detail["reason"] == "factory_requires_transient"
        assert any("inject Shared directly" in hint for hint in excinfo.value.detail["hints"])

    async def test_factory_of_a_request_scoped_provider_is_rejected(self) -> None:
        @injectable(scope=Scope.REQUEST)
        class PerRequest:
            pass

        @injectable(scope=Scope.REQUEST)
        class Handler:
            def __init__(self, dep: Factory[PerRequest]) -> None:
                self.dep = dep

        c = DIContainer()
        c.register(PerRequest)
        c.register(Handler)

        with pytest.raises(DIScopeViolationError):
            c.compile()

    async def test_factory_edges_take_part_in_cycle_detection(self) -> None:
        @injectable(scope=Scope.TRANSIENT)
        class A:
            def __init__(self, b: Factory[B]) -> None:
                self.b = b

        @injectable(scope=Scope.TRANSIENT)
        class B:
            def __init__(self, a: A) -> None:
                self.a = a

        c = DIContainer()
        c.register(A)
        c.register(B)

        with pytest.raises(CircularDependencyError):
            c.compile()

    async def test_factory_class_field(self) -> None:
        @injectable(scope=Scope.TRANSIENT)
        class UnitOfWork:
            pass

        @injectable()
        class Runner:
            uow: Factory[UnitOfWork]

        c = DIContainer()
        c.register(UnitOfWork)
        c.register(Runner)
        c.compile()

        runner = await c.resolve(Runner)

        assert (await runner.uow()) is not (await runner.uow())

    async def test_factory_repr(self) -> None:
        @injectable(scope=Scope.TRANSIENT)
        class UnitOfWork:
            pass

        @injectable()
        class Runner:
            def __init__(self, uow: Factory[UnitOfWork]) -> None:
                self.uow = uow

        c = DIContainer()
        c.register(UnitOfWork)
        c.register(Runner)
        c.compile()

        assert repr((await c.resolve(Runner)).uow) == "Factory(UnitOfWork)"
