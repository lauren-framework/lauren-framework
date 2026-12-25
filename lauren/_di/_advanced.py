"""Advanced dependency shapes: optional, lazy, factory, keyed and ``ModuleRef`` (private).

The container's plain dependency is "the single visible provider of this
exact token, now, at construction time". This module holds everything else a
real application needs, as small immutable *dependency specs* that live in a
provider's ``deps`` next to ordinary tokens, plus the public objects the
container hands to user code:

* :class:`OptionalSpec` — ``T | None``: the visible provider of ``T`` or ``None``.
* :class:`LazySpec` / :class:`Lazy` — ``Lazy[T]``: resolved on first ``await .get()``.
* :class:`FactorySpec` / :class:`Factory` — ``Factory[T]``: a fresh ``T`` per call.
* :class:`KeyedToken` / :class:`Keyed` / :class:`KeyedMapSpec` — keyed providers and
  ``dict[str, T]``.
* :class:`ModuleRef` — a module-scoped facade for dynamic resolution.
* :func:`single_flight` — one construction for any number of concurrent callers.

The container (``lauren._di``) owns validation and resolution; nothing here
touches a container except through the narrow methods ``ModuleRef`` /
``Lazy`` / ``Factory`` call. Specs and tokens are hashable values, so a
provider's dependency tuple stays comparable and cacheable.
"""

from __future__ import annotations

import asyncio
import contextvars
from collections.abc import Awaitable, Callable, Mapping
from dataclasses import dataclass
from typing import TYPE_CHECKING, Any, Generic, TypeVar, overload

from ..exceptions import DecoratorUsageError

if TYPE_CHECKING:
    from . import DIContainer, Provider

T = TypeVar("T")

# ---------------------------------------------------------------------------
# Naming
# ---------------------------------------------------------------------------


def label(token: Any) -> str:
    """Pretty-name a token for messages (mirrors ``lauren._di._describe``)."""
    name = getattr(token, "__name__", None)
    return str(name) if name is not None else str(token)


# ---------------------------------------------------------------------------
# Keyed providers
# ---------------------------------------------------------------------------


class Keyed:
    """Select one keyed binding: ``Annotated[PaymentProcessor, Keyed("stripe")]``.

    A provider registered with ``key="stripe"`` is bound under the composite
    token ``(PaymentProcessor, "stripe")`` instead of the bare
    ``PaymentProcessor``; this marker names that composite at the injection
    site. It mirrors :func:`~lauren.Inject`: the annotation type is for static
    checkers, the key picks the binding.
    """

    __slots__ = ("key",)

    def __init__(self, key: str) -> None:
        if not isinstance(key, str) or not key:
            raise DecoratorUsageError(
                f"Keyed(key) needs a non-empty string key; got {key!r}. "
                'Write Annotated[PaymentProcessor, Keyed("stripe")].',
                detail={"reason": "invalid_key", "key": repr(key)},
            )
        self.key = key

    def __eq__(self, other: object) -> bool:
        return isinstance(other, Keyed) and other.key == self.key

    def __hash__(self) -> int:
        return hash(("lauren-keyed", self.key))

    def __repr__(self) -> str:
        return f"Keyed({self.key!r})"


class KeyedToken:
    """The composite DI token of a keyed binding: ``(base, key)``.

    Internal. The container binds a keyed provider under this token so the
    unkeyed ``base`` token is never satisfied by it, and ``dict[str, base]``
    can collect every key of one ``base``.
    """

    __slots__ = ("base", "key")

    def __init__(self, base: Any, key: str) -> None:
        self.base = base
        self.key = key

    def __eq__(self, other: object) -> bool:
        return isinstance(other, KeyedToken) and other.key == self.key and other.base == self.base

    def __hash__(self) -> int:
        return hash(("lauren-keyed-token", self.base, self.key))

    def __repr__(self) -> str:
        return f"KeyedToken({self.base!r}, {self.key!r})"

    @property
    def __name__(self) -> str:  # type: ignore[override]
        return f"{label(self.base)}[key={self.key!r}]"


# ---------------------------------------------------------------------------
# Dependency specs
# ---------------------------------------------------------------------------


class DepSpec:
    """Base of the dependency specs a provider's ``deps`` may hold besides a token."""

    __slots__ = ("token",)

    #: Rendered shape, with ``{}`` standing for the inner token.
    _shape = "{}"

    def __init__(self, token: Any) -> None:
        self.token = token

    def __eq__(self, other: object) -> bool:
        return type(other) is type(self) and other.token == self.token  # type: ignore[attr-defined]

    def __hash__(self) -> int:
        return hash((type(self).__name__, self.token))

    def render(self, namer: Callable[[Any], str]) -> str:
        """Render the spec with ``namer`` spelling the inner token."""
        return self._shape.format(namer(self.token))

    @property
    def __name__(self) -> str:  # type: ignore[override]
        return self.render(label)

    def __repr__(self) -> str:
        return f"{type(self).__name__}({self.token!r})"


class OptionalSpec(DepSpec):
    """``T | None`` — the visible provider of ``T``, or ``None`` when there is none."""

    __slots__ = ()
    _shape = "{} | None"


class LazySpec(DepSpec):
    """``Lazy[T]`` — a memoising handle that resolves ``T`` on first use."""

    __slots__ = ()
    _shape = "Lazy[{}]"


class FactorySpec(DepSpec):
    """``Factory[T]`` — a handle that builds a fresh ``T`` on every call."""

    __slots__ = ()
    _shape = "Factory[{}]"


class KeyedMapSpec(DepSpec):
    """``dict[str, T]`` — every keyed binding of ``T`` visible to the consumer.

    ``soft`` marks a class-body field: a field typed ``dict[str, T]`` is often
    plain data, so it is injected only when keyed providers of ``T`` exist and
    is otherwise left alone, exactly as before keyed providers existed.
    """

    __slots__ = ("soft",)
    _shape = "dict[str, {}]"

    def __init__(self, token: Any, *, soft: bool = False) -> None:
        super().__init__(token)
        self.soft = soft

    def __eq__(self, other: object) -> bool:
        return super().__eq__(other) and other.soft == self.soft  # type: ignore[attr-defined]

    def __hash__(self) -> int:
        return hash((type(self).__name__, self.token, self.soft))


@dataclass(frozen=True, slots=True)
class OptionalMiss:
    """An optional dependency that resolved to ``None`` (startup log / manifest)."""

    consumer: str
    parameter: str
    token: str
    #: ``"no_provider"`` (nothing registered) or ``"not_visible"`` (registered
    #: elsewhere, not reachable from the consumer's module).
    reason: str
    module: str | None = None


# ---------------------------------------------------------------------------
# Single-flight
# ---------------------------------------------------------------------------

#: Returned by a lookup that found nothing.
MISS: Any = object()
#: Handed to waiters when the construction they waited on was cancelled.
_RETRY: Any = object()
#: Flight keys the current task is building (re-entrancy detection), the innermost first:
#: ``(key, outer)``. Tasks started while building inherit it.
_BUILDING: contextvars.ContextVar[tuple[Any, Any] | None] = contextvars.ContextVar(
    "lauren_di_building", default=None
)


def _is_building(key: Any) -> bool:
    entry = _BUILDING.get()
    while entry is not None:
        if entry[0] == key:
            return True
        entry = entry[1]
    return False


async def lead_flight(table: dict[Any, Any], key: Any, computation: Awaitable[T]) -> T:
    """Await ``computation`` as the one flight for ``key``, which ``table`` must not contain.

    ``table[key]`` is only the event loop until somebody waits. The first waiter replaces it
    with a future (see :func:`single_flight`), and only then is there an outcome to publish.
    """
    table[key] = asyncio.get_running_loop()
    marker = _BUILDING.set((key, _BUILDING.get()))
    outcome: Any = _RETRY
    failure: BaseException | None = None
    try:
        outcome = await computation
        return outcome  # type: ignore[no-any-return]
    except asyncio.CancelledError:
        raise
    except BaseException as exc:
        failure = exc
        raise
    finally:
        _BUILDING.reset(marker)
        flight = table.pop(key)
        if asyncio.isfuture(flight):
            if failure is None:
                flight.set_result(outcome)
            else:
                flight.set_exception(failure)
                flight.exception()  # nobody may be waiting any more: mark it retrieved
        flight = failure = None  # the exception's traceback refers to this frame


async def single_flight(
    table: dict[Any, Any],
    key: Any,
    compute: Callable[[], Awaitable[T]],
    lookup: Callable[[], Any],
    *,
    reentry_error: Callable[[], BaseException] | None = None,
) -> T:
    """Run ``compute`` once for ``key``, however many callers ask at the same time.

    ``lookup`` returns the finished value or :data:`MISS`. The first caller to
    find ``key`` absent from ``table`` becomes the *leader* and computes
    (:func:`lead_flight`). Concurrent callers await its outcome instead of
    computing again.

    * A failure reaches every waiter and the entry is cleared, so a later call
      retries.
    * A cancelled leader does not cancel anyone else: its waiters are woken to
      retry, and one of them becomes the new leader.
    * A cancelled waiter does not cancel the computation (the future is shielded).
    * A caller that asks for a key its own task is already computing would wait
      on itself forever; ``reentry_error`` turns that into an exception.
    """
    while True:
        hit = lookup()
        if hit is not MISS:
            return hit  # type: ignore[no-any-return]
        pending = table.get(key)
        if pending is None:
            return await lead_flight(table, key, compute())
        if reentry_error is not None and _is_building(key):
            raise reentry_error()
        if not asyncio.isfuture(pending):
            # Made on the leader's loop, so that a waiter on another one gets an error, not a hang.
            pending = table[key] = pending.create_future()
        outcome = await asyncio.shield(pending)
        if outcome is not _RETRY:
            return outcome  # type: ignore[no-any-return]


# ---------------------------------------------------------------------------
# Lazy[T] / Factory[T]
# ---------------------------------------------------------------------------


class Lazy(Generic[T]):
    """A dependency resolved on first use, then memoised.

    Inject ``Lazy[BillingService]`` instead of ``BillingService`` to defer
    construction until ``await lazy.get()``. A cycle that contains at least one
    ``Lazy`` edge is allowed, because nothing is constructed while the consumer
    is being built. Concurrent first ``get()`` calls share one resolution.
    """

    __slots__ = (
        "_container",
        "_dep",
        "_module",
        "_request_cache",
        "_framework_values",
        "_value",
        "_ready",
        "_flights",
    )

    def __init__(
        self,
        container: DIContainer,
        dep: Any,
        module: type | None,
        request_cache: dict[Any, Any] | None,
        framework_values: Mapping[Any, Any],
    ) -> None:
        self._container = container
        self._dep = dep
        self._module = module
        self._request_cache = request_cache
        self._framework_values = framework_values
        self._value: Any = None
        self._ready = False
        self._flights: dict[Any, Any] = {}

    async def get(self) -> T:
        """Return the dependency, resolving it on the first call."""
        if self._ready:
            return self._value  # type: ignore[no-any-return]
        return await single_flight(self._flights, "get", self._load, self._peek)

    def _peek(self) -> Any:
        return self._value if self._ready else MISS

    async def _load(self) -> Any:
        value = await self._container.resolve(
            self._dep,
            request_cache=self._request_cache,
            framework_values=dict(self._framework_values),
            owning_module=self._module,
        )
        self._value = value
        self._ready = True
        return value

    def __repr__(self) -> str:
        state = "resolved" if self._ready else "pending"
        return f"Lazy({label(self._dep)}, {state})"


class Factory(Generic[T]):
    """A dependency built fresh on every call.

    Inject ``Factory[UnitOfWork]`` into a long-lived provider that needs a new
    short-lived collaborator per job: ``uow = await self._uow()``. The target
    must be ``Scope.TRANSIENT`` (a singleton target is the same object every
    time, so inject it directly).
    """

    __slots__ = ("_container", "_dep", "_module", "_request_cache", "_framework_values")

    def __init__(
        self,
        container: DIContainer,
        dep: Any,
        module: type | None,
        request_cache: dict[Any, Any] | None,
        framework_values: Mapping[Any, Any],
    ) -> None:
        self._container = container
        self._dep = dep
        self._module = module
        self._request_cache = request_cache
        self._framework_values = framework_values

    async def __call__(self) -> T:
        """Resolve a new instance."""
        return await self._container.resolve(  # type: ignore[no-any-return]
            self._dep,
            request_cache=self._request_cache,
            framework_values=dict(self._framework_values),
            owning_module=self._module,
        )

    def __repr__(self) -> str:
        return f"Factory({label(self._dep)})"


# ---------------------------------------------------------------------------
# ModuleRef
# ---------------------------------------------------------------------------


class ModuleRef:
    """A module-scoped, read-only facade for resolving providers at run time.

    Prefer constructor injection; reach for ``ModuleRef`` when the token is
    only known at run time (a runner chosen per request, a plug-in picked by
    name). Every lookup applies the owning module's visibility and the
    container's scope rules; nothing is registered, so the graph stays
    immutable after startup.

    ======================  =====================================================
    ``refs.get(token)``     sync; an already-built singleton visible from the module
    ``await refs.resolve``  any singleton or transient token visible from the module
    ``await refs.create``   an *unregistered* class built with DI-resolved dependencies
    ``refs.strict(False)``  a view that resolves across every module
    ======================  =====================================================

    Inject it like any dependency (``def __init__(self, refs: ModuleRef)``); a
    provider gets the reference of the module that declares it, a handler the
    reference of its controller's module.
    """

    __slots__ = ("_container", "_module", "_strict", "_plans", "_views")

    def __init__(self, container: DIContainer, module: type | None, *, strict: bool = True) -> None:
        self._container = container
        self._module = module
        self._strict = strict
        #: Memoised dependency plans of :meth:`create`, one per class.
        self._plans: dict[type, Provider] = {}
        self._views: dict[bool, ModuleRef] = {strict: self}

    @property
    def module(self) -> type | None:
        """The module this reference resolves for (``None`` for app-wide providers)."""
        return self._module

    @property
    def is_strict(self) -> bool:
        """``True`` when lookups are limited to what the module can see."""
        return self._strict

    def strict(self, enabled: bool = True) -> ModuleRef:
        """Return a view that is strict (module visibility) or not (every module).

        ``refs.strict(False)`` is for framework and library code that must
        reach a provider no module exported; the explicit call keeps it
        greppable. The original reference is unchanged.
        """
        view = self._views.get(bool(enabled))
        if view is None:
            view = ModuleRef(self._container, self._module, strict=bool(enabled))
            view._views = self._views
            self._views[bool(enabled)] = view
        return view

    @property
    def _visibility(self) -> type | None:
        return self._module if self._strict else None

    @overload
    def get(self, token: type[T]) -> T: ...

    @overload
    def get(self, token: Any) -> Any: ...

    def get(self, token: Any) -> Any:
        """Return the already-constructed singleton for ``token``.

        Raises :class:`~lauren.exceptions.MissingProviderError` when no provider
        is visible, and :class:`~lauren.exceptions.LifecycleViolationError`
        when the token is not a singleton or has not been constructed yet
        (before startup, or lazily constructed and not yet requested) — use
        :meth:`resolve` there.
        """
        return self._container.dynamic_get(token, self._visibility, owner=self._module)

    @overload
    async def resolve(self, token: type[T]) -> T: ...

    @overload
    async def resolve(self, token: Any) -> Any: ...

    async def resolve(self, token: Any) -> Any:
        """Resolve ``token`` (singleton: built once, however many callers race; transient: fresh).

        A request-scoped token raises
        :class:`~lauren.exceptions.LifecycleViolationError`: it lives in a
        request, so inject it into a request-scoped consumer or a handler.
        """
        return await self._container.dynamic_resolve(token, self._visibility, owner=self._module)

    async def create(self, cls: type[T]) -> T:
        """Build an instance of the unregistered class ``cls``.

        Its constructor (and class-body) dependencies are resolved with this
        module's visibility; the instance is not cached or registered, and the
        plan that resolves its dependencies is compiled once per class and
        remembered on this reference. ``@post_construct`` hooks run, as for a
        transient provider; ``@pre_destruct`` hooks never do (nothing tracks
        the instance).
        """
        plan = self._plans.get(cls)
        if plan is None:
            plan = self._container.creation_plan(cls, self._visibility, owner=self._module)
            self._plans[cls] = plan
        return await self._container.dynamic_create(plan)  # type: ignore[no-any-return]

    def __repr__(self) -> str:
        name = label(self._module) if self._module is not None else "<app>"
        return f"ModuleRef({name}{'' if self._strict else ', strict=False'})"


__all__ = [
    "DepSpec",
    "Factory",
    "FactorySpec",
    "Keyed",
    "KeyedMapSpec",
    "KeyedToken",
    "Lazy",
    "LazySpec",
    "MISS",
    "ModuleRef",
    "OptionalMiss",
    "OptionalSpec",
    "label",
    "lead_flight",
    "single_flight",
]
