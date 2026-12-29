"""Dependency injection container.

Providers are discovered by the ``@injectable`` decorator and compiled into an
immutable graph at startup. Three scopes are supported:

* ``SINGLETON`` — one instance per application
* ``REQUEST``   — one instance per request
* ``TRANSIENT`` — new instance on every resolution

Dependency declaration styles
-----------------------------

A class marked ``@injectable()`` may declare its dependencies in one (or
both!) of two places:

* **Constructor parameters** — ``def __init__(self, repo: UserRepo): ...``
  The classic style. Parameters are introspected at registration time
  and resolved via the container during instantiation.

* **Class-body annotations** — ::

      @injectable()
      class Service:
          repo: UserRepo
          cache: Depends[cache_factory]

  Field annotations that don't have a class-level default are treated
  as dependencies. The container resolves them and sets them as plain
  attributes on the instance *before* invoking ``__init__``. This means
  a user-supplied ``__init__`` (or ``__new__``) sees the injected
  attributes already in place, so it can freely read them.

Parameters in ``__init__`` / ``__new__`` that name the same attribute
as a class-body annotation are injected by keyword as well — so existing
code that spells the dependencies in ``__init__`` keeps working, and
authors can mix the two forms to taste.

Function injectables
--------------------

``@injectable()`` also accepts a function. The function becomes a factory
provider whose return value is the dependency::

    @injectable()
    def async_sessionmaker(cfg: ConfigService) -> AsyncSessionmaker:
        return AsyncSessionmaker(cfg.db_url)

    @injectable()
    class UserRepo:
        sessmkr: Depends[async_sessionmaker]

The function's own parameters are resolved via DI, exactly like a class
constructor's. When resolving ``Depends[async_sessionmaker]`` the
container calls the function (once per scope) and returns the value.

Module-scoped resolution
------------------------

The container enforces NestJS-style module encapsulation. Each provider is
registered together with the *module class* that declared it. A caller (a
controller, an endpoint ``Depends[X]``, or another provider) resolves a
dependency **through** its owning module, and the container only considers
providers that are *visible* to that module — its own providers plus anything
re-exported by a module it imports.

When ``owning_module`` is ``None`` (legacy callers, unit tests, the framework
itself) the container skips visibility checks and behaves like a flat
registry; this preserves backward compatibility and keeps test setup concise.
"""

from __future__ import annotations

import inspect
import logging
import sys
from abc import get_cache_token
from collections.abc import Awaitable, Mapping
from dataclasses import dataclass, field
from typing import Any, Callable

from .._context import _CURRENT
from .._typing import resolve_type_hints

from ..exceptions import (
    CircularDependencyError,
    DIScopeViolationError,
    DuplicateBindingError,
    LifecycleViolationError,
    MissingProviderError,
    ProtocolAmbiguityError,
    StartupError,
    UnresolvableParameterError,
)
from ..types import Scope
from ._advanced import (
    MISS,
    DepSpec,
    Factory,
    FactorySpec,
    Keyed,
    KeyedMapSpec,
    KeyedToken,
    Lazy,
    LazySpec,
    ModuleRef,
    OptionalMiss,
    OptionalSpec,
    lead_flight,
    single_flight,
)
from ._overrides import OverridePlan, ProviderOverride
from .custom import (
    CustomProvider,
    OptionalDep,
    Token,
    _InjectMarker,
    custom_token,
)

_logger = logging.getLogger("lauren")

INJECTABLE_META = "__lauren_injectable__"


class _GeneratorContextWrapper:
    """Wraps a one-shot generator dependency (FastAPI-style lifecycle).

    Code before ``yield`` runs as setup (post_construct); code after runs as
    teardown (pre_destruct). The wrapped ``value`` is what callers receive.
    ``aclose()`` advances the generator past the ``yield`` to run teardown.
    """

    __slots__ = ("value", "_gen", "_is_async", "_closed")

    def __init__(self, value: Any, gen: Any, *, is_async: bool) -> None:
        self.value = value
        self._gen = gen
        self._is_async = is_async
        self._closed = False

    async def aclose(self) -> None:
        if self._closed:
            return
        self._closed = True
        if self._is_async:
            try:
                # Advance past the yield to run teardown code; expect StopAsyncIteration.
                await self._gen.__anext__()
            except StopAsyncIteration:
                pass
        else:
            try:
                # Advance the sync generator past the yield to run teardown code.
                # next() raises StopIteration when the generator is exhausted (normal case).
                next(self._gen)  # type: ignore[call-overload]
            except StopIteration:
                pass


# ---------------------------------------------------------------------------
# Multi-binding collection tokens (``list[T]``)
# ---------------------------------------------------------------------------


def _multi_binding_element_type(token: Any) -> Any | None:
    """Return ``T`` when ``token`` is ``list[T]`` (or ``typing.List[T]``).

    This is the *only* collection shape the container treats as a
    multi-binding request. A handler parameter, constructor argument, or
    class-body annotation typed as ``list[SomeProtocol]`` tells the
    container: "give me every provider registered with ``multi=True``
    for ``SomeProtocol``, wrapped in a list."

    The narrow scope is intentional — widening to ``Sequence[T]`` /
    ``Iterable[T]`` / ``Collection[T]`` would quietly capture
    ``BaseModel`` fields, third-party generics and a host of unrelated
    type hints. ``list[T]`` is the canonical, unambiguous spelling and
    mirrors the shape that ``DIContainer.resolve(T)`` already returns
    for multi-bound tokens.

    Returns ``None`` for anything else (bare types, ``dict[K, V]``,
    ``Optional[X]``, …) so the caller can fall through to its normal
    single-provider resolution path.
    """
    import typing as _typing

    origin = _typing.get_origin(token)
    # ``list[X]`` has ``list`` as its origin (the builtin); ``typing.List[X]``
    # normalises to the same thing in 3.9+. Anything else — ``dict``,
    # ``tuple``, ``Annotated``, ``Union`` — is not a multi-binding request.
    if origin is not list:
        return None
    args = _typing.get_args(token)
    # ``list[T]`` has exactly one type argument; reject ``list`` (bare),
    # ``list[T, U]`` (illegal), and similar oddities defensively.
    if len(args) != 1:
        return None
    return args[0]


@dataclass
class InjectableMeta:
    scope: Scope = Scope.SINGLETON
    provides: tuple[type, ...] = ()
    multi: bool = False
    #: Binds the provider under ``(token, key)`` for every ``provides`` token
    #: instead of the bare token (keyed providers, ``dict[str, T]``).
    key: str | None = None


@dataclass
class Provider:
    """A compiled provider entry.

    ``cls`` is the DI token the provider binds to. Despite the legacy
    name, it is **not** required to be a class — string tokens and
    :class:`Token` instances live here too, registered through the
    custom-provider helpers (:func:`use_value`, :func:`use_class`,
    :func:`use_factory`, :func:`use_existing`). The annotation stays
    typed as ``type`` for backward compatibility with the wide surface
    of code that already imports ``Provider``; callers that need to
    reason about non-class tokens should use :attr:`provider_kind`.

    ``factory`` is the callable actually invoked to produce an instance.
    For classes it's the class itself (``Cls(**kwargs)``); for function
    providers it's the decorated function. Keeping the split explicit
    means the runtime never needs to ask "is this a class or a function?"
    — it always calls ``factory(**kwargs)``.

    ``deps`` are constructor / function arguments to resolve via DI.
    ``field_deps`` are class-body-annotated attributes resolved to plain
    attributes set on the instance after construction. Each entry's second
    element is a DI token, or a dependency spec (``T | None``, ``Lazy[T]``,
    ``Factory[T]``, ``dict[str, T]`` — see ``_advanced``).
    """

    cls: type
    scope: Scope
    provides: tuple[type, ...]
    multi: bool
    deps: tuple[tuple[str, Any], ...]
    #: The first ``@post_construct`` / ``@pre_destruct`` hook (kept for
    #: readers of a single hook); :attr:`post_construct_hooks` /
    #: :attr:`pre_destruct_hooks` hold every hook in run order.
    post_construct: Callable[..., Any] | None = None
    pre_destruct: Callable[..., Any] | None = None
    #: Module class that declared this provider. ``None`` means the provider
    #: was registered without a module context (test fixtures, late-registered
    #: helpers like auto-discovered middleware/guards) and is therefore visible
    #: to every module.
    owning_module: type | None = None
    #: The callable invoked to produce an instance. Usually ``cls`` itself
    #: for class providers; for function providers (``@injectable()`` on a
    #: ``def``) it's the decorated function. Kept nullable so existing
    #: construction sites that set ``cls`` continue to work — see
    #: :meth:`_call_factory` for the fallback.
    factory: Callable[..., Any] | None = None
    #: Class-body annotated dependencies: ``(attribute_name, token)`` pairs.
    #: Resolved and set as plain attributes right after construction.
    field_deps: tuple[tuple[str, Any], ...] = ()
    #: True when this provider was declared via ``@injectable()`` on a
    #: function rather than a class. Affects lifecycle semantics (no
    #: ``@post_construct`` / ``@pre_destruct`` on a plain value).
    is_function_provider: bool = False
    #: True when the factory is a generator or async generator function.
    #: Code before ``yield`` runs as setup; code after runs as teardown.
    #: Teardown is invoked via ``aclose()`` at end of scope lifetime.
    is_generator_provider: bool = False
    #: Custom-provider kind: ``"value"`` / ``"class"`` / ``"factory"`` /
    #: ``"existing"`` for the four NestJS-style recipes, or ``None`` for
    #: the legacy ``@injectable``-decorated registration. Used by the
    #: dispatcher to skip lifecycle hooks on value providers, redirect
    #: alias resolutions, and forbid duplicate registration when one
    #: side is custom.
    provider_kind: str | None = None
    #: For ``provider_kind == "existing"`` only: the token this alias
    #: redirects to. The dispatcher sees this and forwards the resolve
    #: call rather than running its own factory.
    alias_target: Any = None
    #: Indices into ``deps`` whose values may resolve to ``None``
    #: instead of raising :class:`MissingProviderError`. Populated by
    #: :meth:`DIContainer.register_factory` when an entry of
    #: ``injects=[...]`` was wrapped in :class:`OptionalDep`.
    optional_dep_names: frozenset[str] = field(default_factory=frozenset)
    #: Positional-argument names (in order) for factory-style providers.
    #: When present the resolver passes the resolved deps positionally
    #: rather than by keyword — supporting raw lambdas where parameter
    #: names are arbitrary placeholders.
    positional_arg_names: tuple[str, ...] = ()
    #: Every ``@post_construct`` hook in run order: base classes first,
    #: definition order within a class. Empty means "use
    #: :attr:`post_construct`" (providers built by hand).
    post_construct_hooks: tuple[Callable[..., Any], ...] = ()
    #: Every ``@pre_destruct`` hook in run order: subclasses first,
    #: definition order within a class.
    pre_destruct_hooks: tuple[Callable[..., Any], ...] = ()
    #: What the signature of the callable says, see :func:`_call_shape`. Kept here, and not in a
    #: table of the container or on the user's class, so that it lives as long as the provider.
    _shape: _CallShape | None = field(default=None, init=False, repr=False, compare=False)

    @property
    def post_construct_chain(self) -> tuple[Callable[..., Any], ...]:
        """The ``@post_construct`` hooks to run, in order (empty when none)."""
        if self.post_construct_hooks:
            return self.post_construct_hooks
        return (self.post_construct,) if self.post_construct is not None else ()

    @property
    def pre_destruct_chain(self) -> tuple[Callable[..., Any], ...]:
        """The ``@pre_destruct`` hooks to run, in order (empty when none)."""
        if self.pre_destruct_hooks:
            return self.pre_destruct_hooks
        return (self.pre_destruct,) if self.pre_destruct is not None else ()


class DIContainer:
    """Compiled DI container; immutable after :meth:`compile`."""

    def __init__(self, *, overrides: OverridePlan | None = None, strict_request_scope: bool = False) -> None:
        self._providers: dict[type, Provider] = {}
        # Token -> list of providers (for protocols / multi-bindings)
        self._token_bindings: dict[type, list[Provider]] = {}
        # Keys are normally the provider token (type | str | Token) but
        # multi-binding providers use id(provider) (int) to keep each
        # sibling's singleton slot distinct.
        self._singletons: dict[Any, Any] = {}
        self._singletons_initialized: set[Any] = set()
        self._compiled = False
        #: module_cls -> frozenset of provider tokens visible inside that module.
        #: An absent entry means "no visibility restrictions for this module" —
        #: callers that specify a module not present here fall back to global
        #: resolution (used by unit tests that bypass ModuleGraph).
        self._visible: dict[type, frozenset[type]] = {}
        #: Every provider in registration order, keyed by ``id(provider)``.
        #: Unlike ``_providers`` (keyed by token), multi-bound siblings that
        #: share a token all appear here.
        self._registered: dict[int, Provider] = {}
        #: Instance-cache key -> provider, for scope teardown. Built by
        #: :meth:`compile` and rebuilt lazily after a late registration.
        self._instance_index: dict[Any, Provider] | None = None
        #: ``id(provider)`` -> the provider, which keeps the id taken, and which of its factory's
        #: parameters have a default. Filled by :meth:`compile`, which the factory runs twice.
        self._default_maps: dict[int, tuple[Provider, dict[str, bool]]] = {}
        #: ``(token, owning_module)`` -> the one provider :meth:`resolve` picked
        #: for it. Bindings and visibility only change through registration, so
        #: the choice is made once; every registration path clears this map.
        self._resolved_providers: dict[tuple[Any, type | None], Provider] = {}
        #: Build-time overrides (``lauren.testing.Test``); ``None`` in production.
        #: Every registration path consults it, so an override replaces its
        #: target wherever — and whenever — the target would be registered.
        self._overrides: OverridePlan | None = overrides
        #: token -> provider rows built from an override, once applied.
        self._override_rows: dict[Any, list[Provider]] = {}
        #: ``LaurenFactory.create(strict_request_scope=...)``: resolving a
        #: ``Scope.REQUEST`` provider outside any request / ``app.scope()``
        #: raises instead of falling back to an untracked transient.
        self._strict_request_scope = strict_request_scope
        #: Request-scoped providers already warned about (lax mode warns once each).
        self._unscoped_warned: set[Any] = set()
        #: id -> object for pre-built instances whose lifecycle hooks this
        #: container runs (see :meth:`register_instance`). Holding the object
        #: keeps the id stable; one entry per object, whatever its tokens.
        self._lifecycle_owners: dict[int, Any] = {}
        #: In-flight constructions (single-flight): singleton key, or
        #: ``(id(request_cache), key)`` for a request-scoped provider.
        self._flights: dict[Any, Any] = {}
        #: Keyed bindings by base token, in registration order: ``T -> {key: provider}``.
        self._keyed_index: dict[Any, dict[str, Provider]] = {}
        #: One :class:`ModuleRef` per module (``None`` = app-wide providers).
        self._module_refs: dict[type | None, ModuleRef] = {}
        #: Optional dependencies that found no provider, rebuilt by every compile.
        self._optional_misses: list[OptionalMiss] = []
        #: The same for handler parameters (recorded while routes compile).
        self._handler_optional_misses: list[OptionalMiss] = []

    # -- Registration ------------------------------------------------------

    def register(self, target: type | Callable[..., Any], *, owning_module: type | None = None) -> Provider:
        """Register a class or function provider.

        Both flavours are accepted. The decorator
        (:func:`lauren.injectable`) already attaches
        :class:`InjectableMeta`; this method reads that marker, inspects
        the target's callable signature (and, for classes, class-body
        field annotations), and installs an immutable :class:`Provider`
        entry. Classes and functions are routed by the same registry
        so module visibility, scope validation, and multi-binding all
        work uniformly.
        """
        meta = _get_injectable_meta(target)
        if self._overrides is not None:
            override = self._overrides.get(target)
            if override is not None:
                return self._register_override(
                    target,
                    override,
                    owning_module=owning_module,
                    target_scope=meta.scope if meta is not None else Scope.SINGLETON,
                    provides=_provided_tokens(meta) if meta is not None else (),
                    multi=meta.multi if meta is not None else False,
                )
        if meta is None:
            raise MissingProviderError(f"{_describe(target)} is not marked @injectable")
        provided = _provided_tokens(meta)

        # Function providers: the token the container indexes by is the
        # function itself (functions are hashable and unique), so
        # ``Depends[my_factory]`` resolves correctly.
        if not inspect.isclass(target):
            token: Any = target
            if token in self._providers:
                raise DuplicateBindingError(f"{_describe(target)} already registered")
            deps = _inspect_callable_deps(target, is_class_init=False)
            _is_gen = inspect.isgeneratorfunction(target) or inspect.isasyncgenfunction(target)
            if _is_gen and meta.scope == Scope.TRANSIENT:
                raise StartupError(
                    f"Generator function provider {_describe(target)!r} cannot use "
                    "Scope.TRANSIENT — transient instances are not tracked for cleanup.",
                    detail={"provider": _describe(target)},
                )
            provider = Provider(
                cls=token,  # type: ignore[arg-type]
                scope=meta.scope,
                provides=provided,
                multi=meta.multi,
                deps=tuple(deps),
                post_construct=None,
                pre_destruct=None,
                owning_module=owning_module,
                factory=target,
                field_deps=(),
                is_function_provider=True,
                is_generator_provider=_is_gen,
            )
            self._providers[token] = provider
            self._bind_token(token, provider)
            for tok in provided:
                self._bind_token(tok, provider)
            return provider

        cls = target
        if cls in self._providers:
            raise DuplicateBindingError(f"{cls.__name__} already registered")

        # Class-body field annotations: any name annotated on the class
        # body that (a) has no class-level default value AND (b) whose
        # type resolves to a real class (not a ``ClassVar`` / primitive
        # with an explicit default) is a candidate for injection. The
        # compiler cross-references these against the DI graph during
        # :meth:`compile` so missing providers surface at startup.
        field_deps = _collect_field_deps(cls)

        # Use ``inspect.signature(cls)`` as the single source of truth
        # for the class's callable surface. The stdlib walks any
        # ``__signature__`` attribute, the metaclass's ``__call__``,
        # and only then falls back to ``__init__`` / ``__new__`` — so
        # this one call handles every shape Python supports, including
        # Pydantic models, attrs classes, and metaclass-driven
        # factories. The legacy two-callable merge would have ignored
        # all three.
        deps = _inspect_class_deps(cls)

        post = _find_lifecycle_hooks(cls, "__lauren_post_construct__")
        pre = _find_lifecycle_hooks(cls, "__lauren_pre_destruct__", subclass_first=True)
        provider = Provider(
            cls=cls,
            scope=meta.scope,
            provides=provided,
            multi=meta.multi,
            deps=tuple(deps),
            post_construct=post[0] if post else None,
            pre_destruct=pre[0] if pre else None,
            owning_module=owning_module,
            factory=cls,
            field_deps=tuple(field_deps),
            is_function_provider=False,
            post_construct_hooks=post,
            pre_destruct_hooks=pre,
        )
        self._providers[cls] = provider
        self._bind_token(cls, provider)
        for tok in provided:
            self._bind_token(tok, provider)
        return provider

    def _bind_token(self, token: Any, provider: Provider) -> None:
        if self._overrides is not None:
            override = self._overrides.get(token)
            if override is not None and not any(
                row is provider for row in self._override_rows.get(token, ())
            ):
                # ``provider`` reaches an overridden token through ``provides``
                # (a Protocol / multi-binding token): the override replaces
                # the binding instead of joining it.
                self._register_override(
                    token,
                    override,
                    owning_module=None,
                    target_scope=provider.scope,
                    provides=(),
                    multi=provider.multi,
                )
                return
        if isinstance(token, KeyedToken):
            self._index_keyed(token, provider)
        self._token_bindings.setdefault(token, []).append(provider)
        self._registered.setdefault(id(provider), provider)
        self._instance_index = None
        self._resolved_providers.clear()

    def _index_keyed(self, token: KeyedToken, provider: Provider) -> None:
        """Record a keyed binding; one key may name one provider per base token."""
        by_key = self._keyed_index.setdefault(token.base, {})
        existing = by_key.get(token.key)
        if existing is not None and existing is not provider:
            raise DuplicateBindingError(
                f"{_describe(token.base)} already has a provider for key {token.key!r} "
                f"({_describe(existing.cls)}); keys must be unique per token",
                detail={
                    "token": _describe(token.base),
                    "key": token.key,
                    "reason": "duplicate_key",
                    "providers": [_describe(existing.cls), _describe(provider.cls)],
                },
            )
        by_key[token.key] = provider

    # ------------------------------------------------------------------
    # Build-time overrides (``lauren.testing.Test``)
    # ------------------------------------------------------------------

    def applied_overrides(self) -> frozenset[Any]:
        """Tokens whose registration an override has replaced in this container."""
        return frozenset(self._override_rows)

    def _register_override(
        self,
        token: Any,
        override: ProviderOverride,
        *,
        owning_module: type | None,
        target_scope: Scope,
        provides: tuple[Any, ...],
        multi: bool,
    ) -> Provider:
        """Install the provider rows ``override`` describes in place of ``token``.

        The rows keep the target's token, owning module, ``provides`` and
        ``multi`` flag, so module visibility, Protocol bindings and
        ``list[T]`` membership are exactly what the replaced provider had.
        Applied once per token: later registrations of the same token (a
        multi-binding sibling, a repeated lazy registration) reuse the rows.
        No user class is mutated — the rows are built directly.
        """
        existing = self._override_rows.get(token)
        if existing:
            return existing[0]
        if override.kind == "values":
            rows = [
                self._override_value_row(
                    token, value, owning_module=owning_module, provides=provides, multi=True
                )
                for value in override.values
            ]
        elif override.kind == "value":
            rows = [
                self._override_value_row(
                    token, override.value, owning_module=owning_module, provides=provides, multi=multi
                )
            ]
        else:
            rows = [
                self._override_built_row(
                    token,
                    override,
                    owning_module=owning_module,
                    scope=override.scope if override.scope is not None else target_scope,
                    provides=provides,
                    multi=multi,
                )
            ]
        self._override_rows[token] = rows
        for row in rows:
            self._providers[token] = row
            self._token_bindings.setdefault(token, []).append(row)
            self._resolved_providers.clear()
            if row.provider_kind == "value":
                key: Any = id(row) if row.multi else token
                self._singletons[key] = row.factory() if row.factory is not None else None
                self._singletons_initialized.add(key)
            for tok in provides:
                self._bind_token(tok, row)
        return rows[0]

    def _override_value_row(
        self,
        token: Any,
        value: Any,
        *,
        owning_module: type | None,
        provides: tuple[Any, ...],
        multi: bool,
    ) -> Provider:
        def _value_factory() -> Any:
            return value

        return Provider(
            cls=token,
            scope=Scope.SINGLETON,
            provides=provides,
            multi=multi,
            deps=(),
            owning_module=owning_module,
            factory=_value_factory,
            is_function_provider=True,
            provider_kind="value",
        )

    def _override_built_row(
        self,
        token: Any,
        override: ProviderOverride,
        *,
        owning_module: type | None,
        scope: Scope,
        provides: tuple[Any, ...],
        multi: bool,
    ) -> Provider:
        if override.kind == "class":
            cls = override.use_class
            if not isinstance(cls, type):
                raise UnresolvableParameterError(
                    f"use_class override for {_describe(token)} needs a class; got {cls!r}"
                )
            post = _find_lifecycle_hooks(cls, "__lauren_post_construct__")
            pre = _find_lifecycle_hooks(cls, "__lauren_pre_destruct__", subclass_first=True)
            return Provider(
                cls=token,
                scope=scope,
                provides=provides,
                multi=multi,
                deps=tuple(_inspect_class_deps(cls)),
                owning_module=owning_module,
                factory=cls,
                field_deps=tuple(_collect_field_deps(cls)),
                is_function_provider=False,
                provider_kind="class",
                post_construct=post[0] if post else None,
                pre_destruct=pre[0] if pre else None,
                post_construct_hooks=post,
                pre_destruct_hooks=pre,
            )
        if override.kind == "factory":
            optional_names: set[str] = set()
            deps: list[tuple[str, Any]] = []
            for i, raw in enumerate(override.injects):
                name = f"__factory_arg_{i}"
                if isinstance(raw, OptionalDep):
                    optional_names.add(name)
                    raw = raw.token
                deps.append((name, raw))
            return Provider(
                cls=token,
                scope=scope,
                provides=provides,
                multi=multi,
                deps=tuple(deps),
                owning_module=owning_module,
                factory=override.factory,
                is_function_provider=True,
                provider_kind="factory",
                optional_dep_names=frozenset(optional_names),
                positional_arg_names=tuple(name for name, _ in deps),
            )
        # "existing": an alias row; the resolver forwards to the target.
        return Provider(
            cls=token,
            scope=Scope.SINGLETON,
            provides=provides,
            multi=multi,
            deps=(),
            owning_module=owning_module,
            factory=None,
            is_function_provider=True,
            provider_kind="existing",
            alias_target=override.existing,
        )

    # ------------------------------------------------------------------
    # Custom-provider registration
    # ------------------------------------------------------------------
    #
    # The four methods below mirror NestJS's useValue / useClass /
    # useFactory / useExisting recipes. Each lowers a high-level
    # description into a :class:`Provider` row that the existing
    # resolver path already knows how to handle. Keeping the lowering
    # here (rather than in the factory pipeline) means tests can drive
    # the container directly without booting an entire LaurenApp.

    def register_value(
        self,
        token: Any,
        value: Any,
        *,
        owning_module: type | None = None,
        multi: bool = False,
    ) -> Provider:
        """Register a literal ``value`` under ``token`` (NestJS ``useValue``).

        The container caches the value as if it were a singleton and
        returns it untouched on every resolve. The factory the
        :class:`Provider` carries is a no-op closure so the resolver's
        "call factory" path still runs without special-casing.

        Multi-binding registrations don't pre-populate the singleton
        cache because that cache is keyed by token — two providers for
        the same token would race each other. The factory still runs
        on resolve, so the value still bypasses any user-construction.
        """
        if token in self._providers and not multi:
            raise DuplicateBindingError(
                f"{_describe(token)} already registered",
            )

        # Closure over ``value`` — the resolver invokes the factory
        # exactly once on first resolve, after which the singleton
        # cache short-circuits subsequent calls.
        def _value_factory() -> Any:
            return value

        # Multi-binding: keep ``token`` as ``provider.cls`` (needed for the
        # module-visibility check), but pre-populate the singleton cache
        # with the provider's identity key (see ``_singleton_key``) instead
        # of the token. This prevents the first multi-bound value from
        # "claiming" the shared token slot in ``_singletons``, which would
        # cause every sibling provider to return that same value.
        cache_key: Any = token
        provider = Provider(
            cls=cache_key,  # type: ignore[arg-type]
            scope=Scope.SINGLETON,
            provides=(),
            multi=multi,
            deps=(),
            owning_module=owning_module,
            factory=_value_factory,
            is_function_provider=True,
            provider_kind="value",
        )
        self._providers[cache_key] = provider
        self._bind_token(token, provider)
        # Pre-populate the singleton cache.  For multi-binding providers
        # we key by ``id(provider)`` instead of the token so that sibling
        # providers sharing the same ``provide=`` token don't collide in
        # the singleton cache (see ``_singleton_key`` helper).
        singleton_key = id(provider) if multi else cache_key
        self._singletons[singleton_key] = value
        self._singletons_initialized.add(singleton_key)
        return provider

    def register_instance(
        self,
        token: Any,
        instance: Any,
        *,
        owning_module: type | None = None,
    ) -> Provider:
        """Register a pre-built singleton whose lifecycle hooks run with the app.

        Unlike :meth:`register_value` (``use_value``), the hooks declared on
        ``type(instance)`` — ``@post_construct`` / ``@pre_destruct``, or else
        ``startup()`` / ``aclose()`` methods — run at ``app.startup()`` /
        ``app.shutdown()``. They run once per object: registering the same
        object under a second token (or adopting it again) adds no hooks.
        A build-time override of ``token`` (``lauren.testing``) wins.
        """
        if self._overrides is not None:
            override = self._overrides.get(token)
            if override is not None:
                return self._register_override(
                    token,
                    override,
                    owning_module=owning_module,
                    target_scope=Scope.SINGLETON,
                    provides=(),
                    multi=False,
                )
        provider = self.register_value(token, instance, owning_module=owning_module)
        if id(instance) not in self._lifecycle_owners:
            post, pre = instance_lifecycle_hooks(type(instance))
            if post or pre:
                self._lifecycle_owners[id(instance)] = instance
                provider.post_construct = post[0] if post else None
                provider.pre_destruct = pre[0] if pre else None
                provider.post_construct_hooks = post
                provider.pre_destruct_hooks = pre
        return provider

    def adopt_lifecycle(self, instance: Any) -> None:
        """Run ``instance``'s lifecycle hooks with the app without exposing it as a token.

        Used for objects the framework holds directly — a store handed to
        ``SessionConfig(store=...)`` or the backend behind a store adapter.
        A no-op when the object declares no hooks or already has them run.
        """
        if id(instance) in self._lifecycle_owners:
            return
        post, pre = instance_lifecycle_hooks(type(instance))
        if not post and not pre:
            return
        name = getattr(type(instance), "__qualname__", type(instance).__name__)
        self.register_instance(Token(f"lauren.lifecycle:{name}"), instance)

    def register_class(
        self,
        token: Any,
        cls: type,
        *,
        owning_module: type | None = None,
        scope: Scope = Scope.SINGLETON,
        multi: bool = False,
    ) -> Provider:
        """Register ``cls`` under ``token`` (NestJS ``useClass``).

        Unlike a plain ``@injectable`` registration, the bound class
        does not have to be the same as the token — that's the whole
        point of ``useClass``. The class's ``__init__`` and class-body
        deps are introspected as usual so its own collaborators
        resolve through DI.

        If the class isn't already marked ``@injectable`` we synthesise
        the metadata so the user doesn't have to remember to decorate
        a target they're only re-binding under another token.
        """
        if not isinstance(cls, type):
            raise UnresolvableParameterError(
                f"register_class expected a class; got {cls!r}",
            )
        if token in self._providers and not multi:
            raise DuplicateBindingError(
                f"{_describe(token)} already registered",
            )
        # Synthesise injectable meta on the class if missing so the
        # standard inspection path does not balk — the user explicitly
        # opted in by passing it to use_class.
        if INJECTABLE_META not in cls.__dict__:
            setattr(cls, INJECTABLE_META, InjectableMeta(scope=scope))
        field_deps = _collect_field_deps(cls)
        # Same rationale as :meth:`register` — inspect the class as a
        # callable to honour custom ``__signature__`` / metaclass
        # ``__call__`` overrides instead of demanding ``__init__``
        # parameters that may never run.
        deps = _inspect_class_deps(cls)
        post = _find_lifecycle_hooks(cls, "__lauren_post_construct__")
        pre = _find_lifecycle_hooks(cls, "__lauren_pre_destruct__", subclass_first=True)
        provider = Provider(
            cls=token,  # type: ignore[arg-type]
            scope=scope,
            provides=(),
            multi=multi,
            deps=tuple(deps),
            owning_module=owning_module,
            factory=cls,
            field_deps=tuple(field_deps),
            is_function_provider=False,
            provider_kind="class",
            post_construct=post[0] if post else None,
            pre_destruct=pre[0] if pre else None,
            post_construct_hooks=post,
            pre_destruct_hooks=pre,
        )
        self._providers[token] = provider
        self._bind_token(token, provider)
        return provider

    def register_factory(
        self,
        token: Any,
        factory: Callable[..., Any],
        *,
        inject: tuple[Any, ...] = (),
        scope: Scope = Scope.SINGLETON,
        owning_module: type | None = None,
        multi: bool = False,
    ) -> Provider:
        """Register a factory callable under ``token`` (NestJS ``useFactory``).

        ``inject`` lists the tokens lauren resolves and passes
        positionally to ``factory``. Optional dependencies are wrapped
        in :class:`OptionalDep` and lower to ``None`` when no provider
        is visible — mirroring NestJS's ``{ token, optional: true }``.

        The factory itself does **not** need to be ``@injectable``
        decorated. We treat its parameters as pure positional slots
        keyed by ``inject``, so a bare lambda works just as well as a
        named function. This contrasts with ``register()`` for a
        function provider, where lauren introspects the function's
        own signature and resolves by *parameter type annotation*.
        """
        if token in self._providers and not multi:
            raise DuplicateBindingError(
                f"{_describe(token)} already registered",
            )
        # Build synthetic param names so the existing kwargs-based
        # resolver code path keeps working. Optional positions are
        # tracked separately so the resolver can fall back to ``None``.
        optional_names: set[str] = set()
        deps: list[tuple[str, Any]] = []
        positional_names: list[str] = []
        for i, raw in enumerate(inject):
            name = f"__factory_arg_{i}"
            if isinstance(raw, OptionalDep):
                optional_names.add(name)
                tok = raw.token
            else:
                tok = raw
            deps.append((name, tok))
            positional_names.append(name)
        provider = Provider(
            cls=token,  # type: ignore[arg-type]
            scope=scope,
            provides=(),
            multi=multi,
            deps=tuple(deps),
            owning_module=owning_module,
            factory=factory,
            is_function_provider=True,
            provider_kind="factory",
            optional_dep_names=frozenset(optional_names),
            positional_arg_names=tuple(positional_names),
        )
        self._providers[token] = provider
        self._bind_token(token, provider)
        return provider

    def register_alias(
        self,
        token: Any,
        existing: Any,
        *,
        owning_module: type | None = None,
    ) -> Provider:
        """Alias ``token`` to ``existing`` (NestJS ``useExisting``).

        Alias rows carry no factory of their own; the resolver detects
        ``provider_kind == 'existing'`` and forwards the lookup to
        the target. Cycle detection runs at compile time.
        """
        if token in self._providers:
            raise DuplicateBindingError(
                f"{_describe(token)} already registered",
            )
        provider = Provider(
            cls=token,  # type: ignore[arg-type]
            scope=Scope.SINGLETON,  # placeholder; the real scope is the alias target's
            provides=(),
            multi=False,
            deps=(),
            owning_module=owning_module,
            factory=None,
            is_function_provider=True,
            provider_kind="existing",
            alias_target=existing,
        )
        self._providers[token] = provider
        self._bind_token(token, provider)
        return provider

    def register_custom(self, custom: CustomProvider, *, owning_module: type | None = None) -> Provider:
        """Single entry point that dispatches to the right helper.

        Used by :class:`LaurenFactory` so the module-graph compiler
        doesn't need to know the four-way branch. A ``key=`` on the record
        binds the provider under the composite ``(provide, key)`` token.
        """
        token = custom_token(custom)
        if self._overrides is not None:
            override = self._overrides.get(token)
            if override is not None:
                return self._register_override(
                    token,
                    override,
                    owning_module=owning_module,
                    target_scope=custom.scope if custom.kind in ("class", "factory") else Scope.SINGLETON,
                    provides=(),
                    multi=custom.multi,
                )
        if custom.kind == "value":
            return self.register_value(
                token,
                custom.value,
                owning_module=owning_module,
                multi=custom.multi,
            )
        if custom.kind == "class":
            assert custom.use_class is not None
            return self.register_class(
                token,
                custom.use_class,
                owning_module=owning_module,
                scope=custom.scope,
                multi=custom.multi,
            )
        if custom.kind == "factory":
            assert custom.factory is not None
            return self.register_factory(
                token,
                custom.factory,
                inject=custom.inject,
                scope=custom.scope,
                owning_module=owning_module,
                multi=custom.multi,
            )
        if custom.kind == "existing":
            return self.register_alias(
                token,
                custom.existing,
                owning_module=owning_module,
            )
        raise ValueError(f"unknown custom provider kind: {custom.kind!r}")

    # -- Visibility --------------------------------------------------------

    def set_visible(self, module_cls: type, tokens: frozenset[type]) -> None:
        """Install the visible-token set for ``module_cls``.

        Called once per module during Phase 2 of startup with the module's
        own providers plus anything re-exported by a transitively imported
        module. Subsequent ``resolve(..., owning_module=module_cls)`` calls
        are restricted to bindings whose provider class is in that set.
        """
        self._visible[module_cls] = frozenset(tokens)
        self._resolved_providers.clear()

    def _is_visible(self, provider: Provider, owning_module: type | None) -> bool:
        """Return True if ``provider`` is visible from ``owning_module``."""
        if owning_module is None:
            return True
        visible = self._visible.get(owning_module)
        if visible is None:
            # No explicit visibility installed — legacy / unit-test mode.
            return True
        if provider.cls in visible:
            return True
        # Providers without an owning module are "globally visible" helpers
        # (auto-registered middleware, guards, test fixtures).
        return provider.owning_module is None

    # -- Compilation -------------------------------------------------------

    def _check_scope(self, chosen: Provider, *, for_scope: Scope) -> None:
        """Enforce the scope-narrowing rule on a single edge.

        A wider-scoped consumer must never depend on a narrower-scoped
        provider — that would either keep a short-lived instance alive
        past its sensible lifetime (``SINGLETON`` consumers) or silently
        cache a per-resolution value (``REQUEST`` consumers of a
        ``TRANSIENT`` provider).

        :class:`~lauren.types.Scope` is an ``IntEnum`` whose values are
        explicitly ordered from narrowest (``TRANSIENT = 0``) to widest
        (``SINGLETON = 2``). That lets us replace the previous lookup
        table with a single comparison — a dependent outlives its
        dependency exactly when ``consumer_scope > dependency_scope``.
        """
        if for_scope > chosen.scope:
            raise DIScopeViolationError(
                f"{for_scope.label.capitalize()} depends on "
                f"{chosen.scope.label}-scoped {_describe(chosen.cls)}",
                detail={
                    "dependent_scope": for_scope.label,
                    "dependency_scope": chosen.scope.label,
                    "dependency": _describe(chosen.cls),
                },
            )

    def _resolve_edges(self, token: Any, *, for_scope: Scope, owning_module: type | None) -> list[Provider]:
        """Resolve ``token`` to the list of dep-graph providers it expands to.

        Normal (scalar) tokens resolve to a single-element list. A
        ``list[T]`` token resolves to every multi-bound provider for
        ``T``; the caller treats each element as an independent edge
        so cycle detection and scope checks apply per-binding.

        This function raises the same typed errors as before —
        ``MissingProviderError``, ``ProtocolAmbiguityError``,
        ``DIScopeViolationError`` — so callers that were relying on
        the original exception semantics keep working.
        """
        element_type = _multi_binding_element_type(token)
        if element_type is not None:
            # ``list[T]``: every registered provider for ``T`` becomes an
            # edge. Non-multi registrations are a programming error in
            # this context — the user either forgot ``multi=True`` or
            # should depend on ``T`` directly.
            inner_bindings = self._token_bindings.get(element_type)
            if not inner_bindings:
                raise MissingProviderError(
                    f"No provider for {_describe(element_type)} "
                    f"(requested as {_describe(token)}). "
                    "Register at least one provider with multi=True.",
                    detail={"token": _describe(token)},
                )
            visible = [b for b in inner_bindings if self._is_visible(b, owning_module)]
            if not visible:
                owner_name = owning_module.__name__ if owning_module is not None else "<global>"
                raise MissingProviderError(
                    f"No provider for {_describe(element_type)} "
                    f"(requested as {_describe(token)}) "
                    f"visible from module {owner_name}.",
                    detail={
                        "token": _describe(token),
                        "module": owner_name,
                    },
                )
            if not all(b.multi for b in visible):
                # A mix of multi / non-multi (or a lone non-multi) is a
                # registration error. Surface it with the same exception
                # class users already handle for "multiple bindings".
                raise ProtocolAmbiguityError(
                    f"{_describe(token)} requires every provider for "
                    f"{_describe(element_type)} to be registered with "
                    "multi=True",
                    detail={
                        "token": _describe(token),
                        "element": _describe(element_type),
                        "count": len(visible),
                    },
                )
            # Scope narrowing applies to each provider independently:
            # a singleton consumer of ``list[T]`` must not receive a
            # request-scoped member.
            for b in visible:
                self._check_scope(b, for_scope=for_scope)
            return list(visible)

        bindings = self._token_bindings.get(token)
        if not bindings and getattr(token, "_is_runtime_protocol", False):
            # Structural Protocol fallback — when no provider is explicitly
            # registered under a Protocol token, scan for providers whose
            # class is a structural subtype of the Protocol. The scan is
            # scoped to the *owning module* of the consumer so that each
            # module sees only its own runner/service, not those imported
            # from sibling modules.
            bindings = _structural_protocol_providers(
                token,
                owning_module,
                self._providers,
                is_visible=self._is_visible if self._visible else None,
            )
        if not bindings:
            raise MissingProviderError(
                f"No provider for {_describe(token)}",
                detail={"token": _describe(token)},
            )
        # Filter by visibility first — a caller can only see bindings
        # within its module's reach.
        visible_bindings = [b for b in bindings if self._is_visible(b, owning_module)]
        if not visible_bindings:
            owner_name = owning_module.__name__ if owning_module is not None else "<global>"
            raise MissingProviderError(
                f"No provider for {_describe(token)} "
                f"visible from module {owner_name}. "
                "Either declare it in this module or import a module that exports it.",
                detail={
                    "token": _describe(token),
                    "module": owner_name,
                },
            )
        if len(visible_bindings) > 1 and not all(b.multi for b in visible_bindings):
            raise ProtocolAmbiguityError(
                f"Multiple bindings for {_describe(token)}",
                detail={"count": len(visible_bindings)},
            )
        chosen = visible_bindings[0]
        self._check_scope(chosen, for_scope=for_scope)
        return [chosen]

    def _framework_tokens(self) -> set[Any]:
        """Tokens the runtime supplies instead of a provider (skipped by dependency checks)."""
        from ..types import Request as _Request
        from ._scope import framework_value_types

        return {_Request, ModuleRef, *framework_value_types()}

    def _validate_dependency(
        self,
        name: str,
        dep: Any,
        consumer: Provider,
        defaults: Mapping[str, bool],
        framework_tokens: set[Any],
        *,
        record: bool = True,
        for_scope: Scope | None = None,
    ) -> list[Provider]:
        """Validate one dependency of ``consumer``; return its construction edges.

        The edges are the providers that must exist before ``consumer`` can be
        built — the ones cycle detection follows. Three escape hatches turn a
        missing provider into "not an edge": a parameter default, an explicit
        :class:`OptionalDep` wrap on a ``use_factory`` inject entry, and a
        ``T | None`` annotation (which records an :class:`OptionalMiss`).
        ``Lazy[T]`` validates ``T`` but contributes no edge, so a cycle that
        passes through one is allowed. ``for_scope`` replaces the consumer's
        scope in the narrowing check (``Factory[T]`` holds no instance, so any
        consumer may ask for a fresh transient).
        """
        scope = consumer.scope if for_scope is None else for_scope
        if isinstance(dep, DepSpec):
            try:
                return self._validate_spec(
                    name, dep, consumer, defaults, framework_tokens, record=record, for_scope=scope
                )
            except MissingProviderError:
                if defaults.get(name, False) or name in consumer.optional_dep_names:
                    return []
                raise
        if dep in framework_tokens:
            return []
        try:
            return self._resolve_edges(dep, for_scope=scope, owning_module=consumer.owning_module)
        except ProtocolAmbiguityError:
            raise
        except MissingProviderError:
            # Parameter defaults and an explicit OptionalDep wrap on a
            # use_factory inject entry are intentional; both share a handler.
            if defaults.get(name, False):
                return []
            if name in consumer.optional_dep_names:
                return []
            raise

    def _validate_spec(
        self,
        name: str,
        spec: DepSpec,
        consumer: Provider,
        defaults: Mapping[str, bool],
        framework_tokens: set[Any],
        *,
        record: bool,
        for_scope: Scope,
    ) -> list[Provider]:
        inner = spec.token
        if isinstance(spec, OptionalSpec):
            if inner in framework_tokens:
                return []
            try:
                return self._resolve_edges(inner, for_scope=for_scope, owning_module=consumer.owning_module)
            except MissingProviderError:
                if record:
                    self._optional_misses.append(self._optional_miss(consumer, name, inner))
                return []
        if isinstance(spec, KeyedMapSpec):
            entries = self._keyed_providers(inner, consumer.owning_module)
            if not entries:
                if spec.soft:
                    return []
                raise MissingProviderError(
                    f"No keyed provider for {_describe(inner)} (requested as {spec.__name__}). "
                    'Register one with @injectable(provides=[T], key="...") or use_*(provide=T, key="...").',
                    detail={"token": spec.__name__, "reason": "no_keyed_providers"},
                )
            providers = [provider for _, provider in entries]
            for provider in providers:
                self._check_scope(provider, for_scope=for_scope)
            return providers
        if isinstance(spec, LazySpec):
            # ``Lazy[T]``: ``T`` must exist and narrow like a normal edge, but the
            # edge never takes part in construction-time cycle detection.
            self._validate_dependency(
                name, inner, consumer, defaults, framework_tokens, record=record, for_scope=for_scope
            )
            return []
        # ``Factory[T]`` builds a fresh ``T`` per call and keeps none, so it may be
        # asked for by any consumer — as long as ``T`` really is transient.
        edges = self._validate_dependency(
            name, inner, consumer, defaults, framework_tokens, record=record, for_scope=Scope.TRANSIENT
        )
        for provider in edges:
            scope = self._terminal(provider, consumer.owning_module).scope
            if scope is not Scope.TRANSIENT:
                target = _describe(provider.cls)
                raise DIScopeViolationError(
                    f"Factory[{target}] needs a transient provider but {target} is {scope.label}-scoped; "
                    f"inject {target} directly, or declare it Scope.TRANSIENT",
                    detail={
                        "dependent_scope": consumer.scope.label,
                        "dependency_scope": scope.label,
                        "dependency": target,
                        "reason": "factory_requires_transient",
                        "hints": [
                            f"{target} is {scope.label}-scoped, so every call would return the same object: "
                            f"inject {target} directly.",
                            f"Or mark {target} @injectable(scope=Scope.TRANSIENT) to get a fresh instance per call.",
                        ],
                    },
                )
        return edges

    def _optional_miss(self, consumer: Provider, parameter: str, token: Any) -> OptionalMiss:
        reason = "not_visible" if self._candidate_bindings(token, consumer.owning_module) else "no_provider"
        module = consumer.owning_module
        return OptionalMiss(
            consumer=_describe(consumer.cls),
            parameter=parameter,
            token=_describe(token),
            reason=reason,
            module=_describe(module) if module is not None else None,
        )

    def optional_misses(self) -> tuple[OptionalMiss, ...]:
        """Optional (``T | None``) dependencies that resolve to ``None`` (compile + handlers)."""
        return (*self._optional_misses, *self._handler_optional_misses)

    def note_handler_optional_miss(
        self, handler: str, parameter: str, token: Any, *, owning_module: type | None
    ) -> None:
        """Record a handler parameter typed ``T | None`` that found no provider (route compile)."""
        reason = "not_visible" if self._candidate_bindings(token, owning_module) else "no_provider"
        self._handler_optional_misses.append(
            OptionalMiss(
                consumer=handler,
                parameter=parameter,
                token=_describe(token),
                reason=reason,
                module=_describe(owning_module) if owning_module is not None else None,
            )
        )

    def compile(self) -> None:
        """Validate graph: detect cycles, missing deps, scope violations."""
        if self._compiled:
            return
        WHITE, GRAY, BLACK = 0, 1, 2
        color: dict[Any, int] = {c: WHITE for c in self._providers}
        stack: list[Any] = []
        self._optional_misses = []

        # Framework-provided types that are resolved by the runtime rather
        # than by DI (Request, ModuleRef, plus the context types features seed
        # into operation scopes). These are skipped during dep resolution.
        framework_tokens = self._framework_tokens()

        def visit(provider: Provider) -> None:
            tok = provider.cls
            c = color.get(tok, WHITE)
            if c == GRAY:
                cycle = [_describe(t) for t in stack[stack.index(tok) :] + [tok]]
                raise CircularDependencyError(
                    "Circular dependency: " + " -> ".join(cycle),
                    detail={"cycle": cycle},
                )
            if c == BLACK:
                return
            color[tok] = GRAY
            stack.append(tok)
            # ``existing`` aliases have no deps of their own — their
            # only edge is the alias_target. Validate that the target
            # exists and recurse so a chain of aliases is checked end
            # to end (and cycles are caught by the GRAY path above).
            if provider.provider_kind == "existing":
                target = provider.alias_target
                target_provider = self._providers.get(target)
                if target_provider is None:
                    raise MissingProviderError(
                        f"Alias {_describe(tok)} -> {_describe(target)} "
                        "points at an unknown token. Did you forget to "
                        "register the underlying provider?",
                        detail={
                            "alias": _describe(tok),
                            "target": _describe(target),
                        },
                    )
                visit(target_provider)
                stack.pop()
                color[tok] = BLACK
                return
            # Map param name -> has_default for this provider's factory.
            known = self._default_maps.get(id(provider))
            if known is None:
                known = self._default_maps[id(provider)] = (provider, _callable_default_map(provider))
            defaults = known[1]
            # Field-injected attributes are always required (they have no
            # parameter-level default concept); add them to the dep graph.
            dep_iter = list(provider.deps) + list(provider.field_deps)
            for name, dep in dep_iter:
                # ``list[T]`` deps expand to every bound provider; each edge
                # participates in cycle detection on its own terms.
                for dep_provider in self._validate_dependency(
                    name, dep, provider, defaults, framework_tokens
                ):
                    visit(dep_provider)
            stack.pop()
            color[tok] = BLACK

        for p in list(self._providers.values()):
            visit(p)

        # Validate all protocol bindings eagerly: any token with multiple
        # non-multi providers is an error, regardless of whether it is
        # referenced elsewhere.
        for token, bindings in self._token_bindings.items():
            if len(bindings) > 1 and not all(b.multi for b in bindings):
                raise ProtocolAmbiguityError(
                    f"Multiple bindings for {_describe(token)}",
                    detail={
                        "token": _describe(token),
                        "count": len(bindings),
                    },
                )

        # Precompute the teardown index once so scope finalisation never
        # rebuilds a provider map per request.
        self.instance_index()
        self._compiled = True

    # -- Resolution --------------------------------------------------------

    def has_provider(self, token: Any, *, owning_module: type | None = None) -> bool:
        """Return True when ``token`` could be resolved by this container.

        Recognises two shapes:

        * **Scalar tokens** — returns True iff at least one provider for
          ``token`` is visible from ``owning_module``.
        * **``list[T]`` tokens** — returns True iff at least one provider
          for ``T`` is visible from ``owning_module`` (the resolver
          enforces the ``multi=True`` requirement; visibility alone is
          enough to say "yes, this route can go through DI").

        Keeping the visibility check here (rather than deferring it to
        ``resolve``) lets the ASGI handler compiler distinguish a
        parameter that happens to be typed ``list[T]`` but has no
        providers at all from one whose DI path should be taken.
        """
        if token is ModuleRef:
            return True
        keyed_base = _keyed_map_element(token)
        if keyed_base is not None:
            return bool(self._keyed_providers(keyed_base, owning_module))
        effective = _multi_binding_element_type(token) or token
        try:
            bindings = self._token_bindings.get(effective)
        except TypeError:  # ``Annotated[int, {...}]`` has no hash, so nothing can be registered under it
            return False
        if not bindings:
            return False
        if owning_module is None:
            return True
        return any(self._is_visible(b, owning_module) for b in bindings)

    def _candidate_bindings(self, token: Any, owning_module: type | None) -> list[Provider]:
        """Every binding ``token`` names, whether or not ``owning_module`` can see it."""
        element = _multi_binding_element_type(token)
        if element is not None:
            return list(self._token_bindings.get(element, ()))
        keyed_base = _keyed_map_element(token)
        if keyed_base is not None:
            return list(self._keyed_index.get(keyed_base, {}).values())
        bindings = self._token_bindings.get(token)
        if not bindings and getattr(token, "_is_runtime_protocol", False):
            bindings = _structural_protocol_providers(
                token,
                owning_module,
                self._providers,
                is_visible=self._is_visible if self._visible else None,
            )
        return list(bindings or ())

    def _visible_bindings(self, token: Any, owning_module: type | None) -> list[Provider]:
        """The bindings of ``token`` that ``owning_module`` can see."""
        return [
            b for b in self._candidate_bindings(token, owning_module) if self._is_visible(b, owning_module)
        ]

    def _keyed_providers(self, base: Any, owning_module: type | None) -> list[tuple[str, Provider]]:
        """Every keyed binding of ``base`` visible from ``owning_module``, in registration order."""
        return [
            (key, provider)
            for key, provider in self._keyed_index.get(base, {}).items()
            if self._is_visible(provider, owning_module)
        ]

    def _terminal(self, provider: Provider, owning_module: type | None) -> Provider:
        """Follow ``use_existing`` aliases to the provider that actually builds the value."""
        seen: set[int] = set()
        while provider.provider_kind == "existing" and id(provider) not in seen:
            seen.add(id(provider))
            visible = self._visible_bindings(provider.alias_target, provider.owning_module or owning_module)
            if len(visible) != 1:
                break
            provider = visible[0]
        return provider

    def _is_resolvable(
        self, token: Any, owning_module: type | None, framework_values: Mapping[Any, Any]
    ) -> bool:
        """True when resolving ``token`` from ``owning_module`` would find a provider or a runtime value."""
        if token in framework_values or token is ModuleRef:
            return True
        return bool(self._visible_bindings(token, owning_module))

    def module_ref(self, module: type | None) -> ModuleRef:
        """The :class:`ModuleRef` of ``module`` (one per module, ``None`` for app-wide providers)."""
        ref = self._module_refs.get(module)
        if ref is None:
            ref = self._module_refs[module] = ModuleRef(self, module)
        return ref

    def get_provider(self, token: Any, *, owning_module: type | None = None) -> Provider:
        bindings = self._token_bindings.get(token)
        if not bindings:
            raise MissingProviderError(f"No provider for {_describe(token)}")
        if owning_module is not None:
            bindings = [b for b in bindings if self._is_visible(b, owning_module)]
            if not bindings:
                raise MissingProviderError(
                    f"No provider for {_describe(token)} visible from module {owning_module.__name__}"
                )
        if len(bindings) > 1 and not all(b.multi for b in bindings):
            raise ProtocolAmbiguityError(f"Multiple bindings for {_describe(token)}")
        return bindings[0]

    def all_providers(self) -> list[Provider]:
        return list(self._providers.values())

    def provides_class(self, cls: Any) -> bool:
        """Whether one of :meth:`all_providers` is for ``cls``; one lookup when it is, else a walk."""
        provider = self._providers.get(cls)
        if provider is not None and provider.cls is cls:
            return True
        return cls in {provider.cls for provider in self._providers.values()}

    def registered_providers(self) -> tuple[Provider, ...]:
        """Return every provider in registration order.

        Includes each multi-bound sibling, which :meth:`all_providers` (keyed
        by token) collapses to the last one registered.
        """
        return tuple(self._registered.values())

    def instance_index(self) -> Mapping[Any, Provider]:
        """Map each instance-cache key to the provider that produced it.

        A request-scoped instance is cached under ``provider.cls`` — or under
        ``id(provider)`` for multi-bound providers, which share their token.
        The scope finaliser uses this map to find an instance's
        ``@pre_destruct`` hook. It is built by :meth:`compile` and rebuilt on
        first use after a late registration.
        """
        index = self._instance_index
        if index is None:
            index = {}
            for provider in self._registered.values():
                if provider.provider_kind == "existing":
                    continue  # aliases redirect; they never own a cached instance
                index.setdefault(id(provider) if provider.multi else provider.cls, provider)
            self._instance_index = index
        return index

    async def resolve(
        self,
        token: Any,
        *,
        request_cache: dict[type, Any] | None = None,
        framework_values: dict[type, Any] | None = None,
        owning_module: type | None = None,
    ) -> Any:
        """Resolve an instance of ``token``.

        ``request_cache`` stores request-scoped instances for the current
        request. ``framework_values`` is a type-keyed map for objects supplied
        by the runtime (e.g. ``Request``). ``owning_module`` restricts which
        bindings may be returned: only providers visible to that module are
        considered — when omitted, all bindings are eligible.
        """
        framework_values = framework_values or {}
        if token in framework_values:
            return framework_values[token]
        known = self._resolved_providers.get((token, owning_module))
        if known is not None:
            if (
                known.scope is Scope.REQUEST
                and request_cache is not None
                and known.provider_kind != "existing"
                and (key := id(known) if known.multi else known.cls) not in request_cache
            ):
                # What ``_instantiate`` does for the first use in a request, one coroutine less.
                return await self._single_flight(known, key, request_cache, framework_values)
            return await self._instantiate(known, request_cache, framework_values)
        if token is ModuleRef:
            return self.module_ref(owning_module)
        # ``list[T]`` tokens expand to every visible multi-binding for
        # ``T``. The inner resolution reuses the same request cache and
        # framework values so request-scoped collaborators still see a
        # single instance per request.
        element_type = _multi_binding_element_type(token)
        if element_type is not None:
            return await self._resolve_multi_list(
                token,
                element_type,
                request_cache=request_cache,
                framework_values=framework_values,
                owning_module=owning_module,
            )
        if not isinstance(token, type):
            # Dependency specs (``T | None``, ``Lazy[T]``, ``Factory[T]``,
            # ``dict[str, T]``) never reach the binding table.
            if isinstance(token, DepSpec):
                return await self._resolve_spec(token, request_cache, framework_values, owning_module)
            keyed_base = _keyed_map_element(token)
            if keyed_base is not None:
                return await self._resolve_keyed_map(
                    keyed_base, request_cache, framework_values, owning_module
                )
        bindings = declared = self._token_bindings.get(token)
        if not bindings and getattr(token, "_is_runtime_protocol", False):
            bindings = _structural_protocol_providers(
                token,
                owning_module,
                self._providers,
                is_visible=self._is_visible if self._visible else None,
            )
        if not bindings:
            raise MissingProviderError(f"No provider for {_describe(token)}")
        # Narrow to visible bindings.
        visible_bindings = [b for b in bindings if self._is_visible(b, owning_module)]
        if not visible_bindings:
            owner_name = owning_module.__name__ if owning_module is not None else "<global>"
            raise MissingProviderError(
                f"No provider for {_describe(token)} visible from module {owner_name}",
                detail={
                    "token": _describe(token),
                    "module": owner_name,
                },
            )
        # Return all multi-bindings as a list when requested explicitly:
        if all(b.multi for b in visible_bindings) and len(visible_bindings) > 1:
            results = []
            for b in visible_bindings:
                results.append(await self._instantiate(b, request_cache, framework_values))
            return results
        if len(visible_bindings) > 1:
            raise ProtocolAmbiguityError(f"Multiple bindings for {_describe(token)}")
        if declared:  # a structural match depends on ``issubclass``, so it is looked up every time
            self._resolved_providers[(token, owning_module)] = visible_bindings[0]
        return await self._instantiate(visible_bindings[0], request_cache, framework_values)

    def _built(self, token: Any, framework_values: Mapping[Any, Any], owning_module: type | None) -> Any:
        """What :meth:`resolve` would return, when that needs no work; else :data:`MISS`.

        For singletons that exist and were resolved from ``owning_module`` before. It looks at
        what :meth:`resolve` looks at, every time, but without its two coroutines.
        """
        if token in framework_values:
            return framework_values[token]
        provider = self._resolved_providers.get((token, owning_module))
        if provider is None or provider.scope is not Scope.SINGLETON or provider.provider_kind == "existing":
            return MISS
        built = self._singletons.get(id(provider) if provider.multi else provider.cls, MISS)
        return built.value if isinstance(built, _GeneratorContextWrapper) else built

    async def _resolve_multi_list(
        self,
        token: Any,
        element_type: Any,
        *,
        request_cache: dict[type, Any] | None,
        framework_values: dict[type, Any],
        owning_module: type | None,
    ) -> list[Any]:
        """Resolve ``list[T]`` to a list of every visible multi-bound instance.

        Every provider for ``element_type`` that is both visible to
        ``owning_module`` and marked ``multi=True`` produces one element
        of the returned list, in registration order. The result type is
        a real ``list`` (not a tuple or a generator) so handler code can
        iterate it multiple times.

        Error modes, in priority order:

        * No providers for ``element_type`` at all →
          :class:`MissingProviderError`.
        * No *visible* providers for ``element_type`` from
          ``owning_module`` → :class:`MissingProviderError`.
        * At least one matching provider was **not** registered with
          ``multi=True`` → :class:`ProtocolAmbiguityError`, since
          returning a single-element list from a lone non-multi binding
          would silently diverge from how ``resolve(T)`` behaves on the
          same registration.
        """
        bindings = self._token_bindings.get(element_type)
        if not bindings:
            raise MissingProviderError(
                f"No provider for {_describe(element_type)} (requested as {_describe(token)})",
                detail={"token": _describe(token)},
            )
        visible = [b for b in bindings if self._is_visible(b, owning_module)]
        if not visible:
            owner_name = owning_module.__name__ if owning_module is not None else "<global>"
            raise MissingProviderError(
                f"No provider for {_describe(element_type)} "
                f"(requested as {_describe(token)}) "
                f"visible from module {owner_name}",
                detail={
                    "token": _describe(token),
                    "module": owner_name,
                },
            )
        if not all(b.multi for b in visible):
            raise ProtocolAmbiguityError(
                f"{_describe(token)} requires every provider for "
                f"{_describe(element_type)} to be registered with multi=True",
                detail={
                    "token": _describe(token),
                    "element": _describe(element_type),
                    "count": len(visible),
                },
            )
        results: list[Any] = []
        for provider in visible:
            results.append(await self._instantiate(provider, request_cache, framework_values))
        return results

    async def _resolve_spec(
        self,
        spec: DepSpec,
        request_cache: dict[Any, Any] | None,
        framework_values: dict[Any, Any],
        owning_module: type | None,
    ) -> Any:
        """Materialise a dependency spec for a consumer living in ``owning_module``."""
        inner = spec.token
        if isinstance(spec, OptionalSpec):
            if self._is_resolvable(inner, owning_module, framework_values):
                return await self.resolve(
                    inner,
                    request_cache=request_cache,
                    framework_values=framework_values,
                    owning_module=owning_module,
                )
            return None
        if isinstance(spec, LazySpec):
            return Lazy(self, inner, owning_module, request_cache, framework_values)
        if isinstance(spec, FactorySpec):
            return Factory(self, inner, owning_module, request_cache, framework_values)
        assert isinstance(spec, KeyedMapSpec)
        return await self._resolve_keyed_map(inner, request_cache, framework_values, owning_module)

    async def _resolve_keyed_map(
        self,
        base: Any,
        request_cache: dict[Any, Any] | None,
        framework_values: dict[Any, Any],
        owning_module: type | None,
    ) -> dict[str, Any]:
        """Resolve ``dict[str, T]`` to ``{key: instance}`` for every visible keyed binding of ``T``."""
        entries = self._keyed_providers(base, owning_module)
        if not entries:
            owner_name = owning_module.__name__ if owning_module is not None else "<global>"
            raise MissingProviderError(
                f"No keyed provider for {_describe(base)} (requested as dict[str, {_describe(base)}]) "
                f"visible from module {owner_name}",
                detail={"token": f"dict[str, {_describe(base)}]", "module": owner_name},
            )
        resolved: dict[str, Any] = {}
        for key, provider in entries:
            resolved[key] = await self._instantiate(provider, request_cache, framework_values)
        return resolved

    async def _resolve_dependency(
        self,
        dep: Any,
        consumer: Provider,
        request_cache: dict[Any, Any] | None,
        framework_values: dict[Any, Any],
    ) -> Any:
        """Resolve one dependency of ``consumer`` through the container."""
        if consumer.scope == Scope.SINGLETON and isinstance(dep, (LazySpec, FactorySpec)):
            # A singleton outlives every request: its deferred handles must never
            # capture the request that happened to build it (a pooled ``Request``).
            request_cache, framework_values = None, {}
        return await self.resolve(
            dep,
            request_cache=request_cache,
            framework_values=framework_values,
            owning_module=consumer.owning_module,
        )

    @staticmethod
    def _cached(table: dict[Any, Any], key: Any) -> Any:
        """The finished instance for ``key`` in ``table`` (singletons or a request cache), else :data:`MISS`."""
        if key in table:
            cached = table[key]
            return cached.value if isinstance(cached, _GeneratorContextWrapper) else cached
        return MISS

    async def _instantiate(
        self,
        provider: Provider,
        request_cache: dict[type, Any] | None,
        framework_values: dict[type, Any],
    ) -> Any:
        # Alias rows carry no factory — redirect to the underlying token
        # before doing any caching work. ``existing`` aliases inherit the
        # target's scope automatically because we delegate the resolve
        # back through :meth:`resolve`, which re-enters ``_instantiate``
        # on the real provider.
        if provider.provider_kind == "existing":
            return await self.resolve(
                provider.alias_target,
                request_cache=request_cache,
                framework_values=framework_values,
                owning_module=provider.owning_module,
            )

        # Multi-binding providers share the same ``provide=`` token as their
        # ``cls`` field — using ``cls`` as the singleton cache key would
        # cause every sibling provider to return the first one's value.
        # Use ``id(provider)`` instead so each binding gets its own slot.
        _singleton_key: Any = id(provider) if provider.multi else provider.cls

        if provider.scope == Scope.SINGLETON:
            if _singleton_key in self._singletons:
                cached = self._singletons[_singleton_key]
                return cached.value if isinstance(cached, _GeneratorContextWrapper) else cached
            return await self._single_flight(provider, _singleton_key, request_cache, framework_values)
        if provider.scope == Scope.REQUEST:
            if request_cache is None:
                # No request, WebSocket connection or OperationScope is active:
                # strict mode refuses; lax mode (the 1.x default) falls back to
                # an untracked transient and warns once per provider.
                self._unscoped_request_resolution(provider)
            elif _singleton_key in request_cache:
                cached = request_cache[_singleton_key]
                return cached.value if isinstance(cached, _GeneratorContextWrapper) else cached
            else:
                return await self._single_flight(provider, _singleton_key, request_cache, framework_values)
        return await self._construct(provider, _singleton_key, request_cache, framework_values)

    def _single_flight(
        self,
        provider: Provider,
        key: Any,
        request_cache: dict[Any, Any] | None,
        framework_values: dict[Any, Any],
    ) -> Awaitable[Any]:
        """Build a cached provider once, however many callers resolve it at the same time.

        Only the cache-miss path comes here, to be awaited at once; a cache hit never pays for it.
        """
        shared = provider.scope == Scope.SINGLETON
        table = self._singletons if shared else request_cache
        assert table is not None
        # A singleton is one flight per container; a request-scoped instance is one per request cache.
        flight_key = key if shared else (id(request_cache), key)
        if flight_key not in self._flights:
            return lead_flight(
                self._flights, flight_key, self._construct(provider, key, request_cache, framework_values)
            )

        def reentry() -> BaseException:
            name = _describe(provider.cls)
            return CircularDependencyError(
                f"{name} was resolved while it is being constructed ({name} -> {name}); "
                "a provider cannot await its own instance. Inject Lazy[...] or resolve it after construction.",
                detail={"cycle": [name, name], "reason": "reentrant_resolution"},
            )

        return single_flight(
            self._flights,
            flight_key,
            lambda: self._construct(provider, key, request_cache, framework_values),
            lambda: self._cached(table, key),
            reentry_error=reentry,
        )

    async def _construct(
        self,
        provider: Provider,
        key: Any,
        request_cache: dict[Any, Any] | None,
        framework_values: dict[Any, Any],
    ) -> Any:
        """Build ``provider``'s instance, cache it in its scope and run per-resolution hooks."""
        # Build ``kwargs`` for the factory: function-provider parameters
        # and class-provider __init__ / __new__ parameters are resolved
        # identically.
        known = self._default_maps.get(id(provider))
        defaults = known[1] if known is not None else _callable_default_map(provider)
        kwargs: dict[str, Any] = {}
        for name, dep_type in provider.deps:
            if (
                type(dep_type) is OptionalSpec
                and defaults.get(name, False)
                and not self._is_resolvable(dep_type.token, provider.owning_module, framework_values)
            ):
                continue  # no provider: the parameter's own default applies
            try:
                kwargs[name] = await self._resolve_dependency(
                    dep_type, provider, request_cache, framework_values
                )
            except MissingProviderError:
                if dep_type in framework_values:
                    kwargs[name] = framework_values[dep_type]
                elif name in provider.optional_dep_names:
                    # ``OptionalDep("...")`` from a use_factory inject
                    # list — missing provider lowers to ``None`` so the
                    # factory's positional argument receives a sentinel
                    # instead of an exception.
                    kwargs[name] = None
                elif defaults.get(name, False):
                    # Optional param — let the factory's default apply.
                    continue
                else:
                    raise

        # Class providers: resolve class-body annotated deps FIRST, then
        # construct through ``__new__`` / ``__init__`` with the same
        # kwargs. Setting the attributes *before* ``__init__`` runs is
        # deliberate — it mirrors how ``dataclasses`` populate fields
        # and lets user-written initializers read the injected values.
        if not provider.is_function_provider:
            field_values: dict[str, Any] = {}
            absent: list[str] = []
            for attr, dep_type in provider.field_deps:
                if type(dep_type) is OptionalSpec and not self._is_resolvable(
                    dep_type.token, provider.owning_module, framework_values
                ):
                    # ``cache: Cache | None`` with no provider: None, unless
                    # ``__init__`` already assigned the attribute.
                    absent.append(attr)
                    continue
                if (
                    type(dep_type) is KeyedMapSpec
                    and dep_type.soft
                    and not self._keyed_providers(dep_type.token, provider.owning_module)
                ):
                    continue  # plain data field typed dict[str, T]: leave it alone
                field_values[attr] = await self._resolve_dependency(
                    dep_type, provider, request_cache, framework_values
                )
            # For ``use_class`` the token (``cls`` field) and the
            # *concrete class to instantiate* (``factory`` field) are
            # different objects — the whole point of useClass is that
            # the consumer-facing token may be a string while the
            # implementation is a real Python class. Pick the right
            # one to pass to the constructor.
            target: Any = provider.factory if provider.provider_kind == "class" else provider.cls
            shape = _call_shape(provider, target)
            accepted = shape.accepted
            if accepted is not None and not accepted.issuperset(kwargs):
                kwargs = {name: value for name, value in kwargs.items() if name in accepted}
            instance = await _construct_class(shape, target, kwargs, field_values, absent)
        else:
            # Function provider: call the factory; the return value IS
            # the dependency. ``await`` if it returns a coroutine.
            factory = provider.factory
            if provider.positional_arg_names:
                # ``use_factory`` records: pass deps positionally so the
                # factory's parameter names stay irrelevant to the
                # contract (lambdas, lambdas with renamed params, and
                # named functions all work identically).
                positional = [kwargs[n] for n in provider.positional_arg_names]
                result = factory(*positional)  # type: ignore[misc]
            else:
                result = factory(**kwargs)  # type: ignore[misc]
            if provider.is_generator_provider:
                # Generator provider: advance to the yield point (setup),
                # wrap so teardown runs when the scope ends via aclose().
                if inspect.isasyncgen(result):
                    yielded = await result.__anext__()
                    instance = _GeneratorContextWrapper(yielded, result, is_async=True)
                else:
                    yielded = next(result)  # type: ignore[call-overload]
                    instance = _GeneratorContextWrapper(yielded, result, is_async=False)
            else:
                if inspect.isawaitable(result):
                    result = await result
                instance = result

        if provider.scope == Scope.SINGLETON:
            self._singletons[key] = instance
        elif provider.scope == Scope.REQUEST and request_cache is not None:
            request_cache[key] = instance

        # Run @post_construct for REQUEST and TRANSIENT scopes here — those
        # scopes construct per request (or per resolution) so there is no
        # other sensible place to invoke the hook. Singleton hooks are fired
        # exactly once by :class:`LifecycleScheduler` in topological order
        # during Phase 6; firing them here would cause a double-invoke.
        hooks = provider.post_construct_chain
        if hooks and provider.scope in (Scope.REQUEST, Scope.TRANSIENT):
            resolved_instance = instance.value if isinstance(instance, _GeneratorContextWrapper) else instance
            for hook in hooks:
                await _invoke_hook(resolved_instance, hook)

        return instance.value if isinstance(instance, _GeneratorContextWrapper) else instance

    def _unscoped_request_resolution(self, provider: Provider) -> None:
        """Handle a ``Scope.REQUEST`` provider resolved without a request cache."""
        token = provider.cls
        name = _describe(token)
        if self._strict_request_scope:
            raise DIScopeViolationError(
                f"{name} is request-scoped but was resolved outside a request or app.scope(); "
                f"resolve it inside `async with app.scope(...) as scope:` (scope.resolve({name}))",
                detail={"token": name, "reason": "no_active_scope"},
            )
        key = id(provider) if provider.multi else token
        if key in self._unscoped_warned:
            return
        self._unscoped_warned.add(key)
        _logger.warning(
            "%s is request-scoped but was resolved outside a request or `app.scope()`; it will never be "
            "torn down. Use `app.scope()` or enable `strict_request_scope=True`.",
            name,
        )

    # -- Dynamic resolution (ModuleRef) --------------------------------------

    def _dynamic_providers(self, token: Any, visibility: type | None, owner: type | None) -> list[Provider]:
        """The providers ``token`` names from ``visibility``; raises when there are none."""
        candidates = self._candidate_bindings(token, visibility)
        owner_name = owner.__name__ if owner is not None else "<app>"
        if not candidates:
            raise MissingProviderError(
                f"No provider for {_describe(token)} (ModuleRef of {owner_name})",
                detail={"token": _describe(token), "module": owner_name},
            )
        visible = [b for b in candidates if self._is_visible(b, visibility)]
        if not visible:
            raise MissingProviderError(
                f"No provider for {_describe(token)} visible from module {owner_name}. "
                "Export it from its module and import that module here, or use refs.strict(False).",
                detail={"token": _describe(token), "module": owner_name},
            )
        return visible

    def dynamic_get(self, token: Any, visibility: type | None, *, owner: type | None) -> Any:
        """Back :meth:`ModuleRef.get`: an already-constructed singleton visible from ``visibility``."""
        token = _normalise_dynamic_token(token)
        label = _describe(token)
        if _multi_binding_element_type(token) is not None or _keyed_map_element(token) is not None:
            raise LifecycleViolationError(
                f"ModuleRef.get returns one singleton, but {label} names a collection; "
                f"use `await refs.resolve({label})`",
                detail={"token": label, "reason": "get_collection"},
            )
        providers = self._dynamic_providers(token, visibility, owner)
        if len(providers) > 1 and not all(b.multi for b in providers):
            raise ProtocolAmbiguityError(
                f"Multiple bindings for {label}", detail={"token": label, "count": len(providers)}
            )
        provider = self._terminal(providers[0], visibility)
        if provider.scope != Scope.SINGLETON:
            raise LifecycleViolationError(
                f"{label} is {provider.scope.label}-scoped; ModuleRef.get only returns singletons. "
                f"Use `await refs.resolve({label})`",
                detail={"token": label, "scope": provider.scope.label, "reason": "get_not_singleton"},
            )
        key = id(provider) if provider.multi else provider.cls
        hit = self._cached(self._singletons, key)
        if hit is MISS:
            raise LifecycleViolationError(
                f"{label} has not been constructed yet (ModuleRef.get was called before startup, or the "
                f"singleton is built lazily); use `await refs.resolve({label})`",
                detail={"token": label, "reason": "not_constructed"},
            )
        return hit

    async def dynamic_resolve(self, token: Any, visibility: type | None, *, owner: type | None) -> Any:
        """Back :meth:`ModuleRef.resolve`: any singleton or transient visible from ``visibility``."""
        token = _normalise_dynamic_token(token)
        providers = self._dynamic_providers(token, visibility, owner)
        for provider in providers:
            scope = self._terminal(provider, visibility).scope
            if scope == Scope.REQUEST:
                # Inside a request or WebSocket connection the request context points at that
                # request's scope: the instance is the one a handler would have been given.
                context = _CURRENT.get()
                lease = context._lease if context is not None else None
                if lease is not None:
                    return await self.resolve(
                        token,
                        request_cache=lease.request_cache,
                        framework_values=dict(lease.framework_values),
                        owning_module=visibility,
                    )
                label = _describe(token)
                raise LifecycleViolationError(
                    f"{label} is request-scoped: it lives inside a request, so ModuleRef.resolve can build "
                    "it only while one is being served (a handler, a guard, a WebSocket message), not in a "
                    "singleton's startup, a background task or a script. Elsewhere inject it into a "
                    "request-scoped provider or a handler, or use `app.scope()`.",
                    detail={"token": label, "scope": scope.label, "reason": "request_scope_unavailable"},
                )
        return await self.resolve(token, owning_module=visibility)

    def creation_plan(self, cls: type, visibility: type | None, *, owner: type | None) -> Provider:
        """Compile the dependency plan :meth:`ModuleRef.create` uses for the unregistered class ``cls``."""
        if not isinstance(cls, type):
            raise UnresolvableParameterError(
                f"ModuleRef.create expects a class; got {cls!r}", detail={"target": repr(cls)}
            )
        post = _find_lifecycle_hooks(cls, "__lauren_post_construct__")
        plan = Provider(
            cls=cls,
            scope=Scope.TRANSIENT,
            provides=(),
            multi=False,
            deps=tuple(_inspect_class_deps(cls)),
            owning_module=visibility,
            factory=cls,
            field_deps=tuple(_collect_field_deps(cls)),
            post_construct=post[0] if post else None,
            post_construct_hooks=post,
        )
        defaults = _callable_default_map(plan)
        framework_tokens = self._framework_tokens()
        for name, dep in (*plan.deps, *plan.field_deps):
            for edge in self._validate_dependency(name, dep, plan, defaults, framework_tokens, record=False):
                if self._terminal(edge, visibility).scope == Scope.REQUEST:
                    label = _describe(edge.cls)
                    raise LifecycleViolationError(
                        f"{_describe(cls)}.{name} needs the request-scoped {label}, which ModuleRef.create "
                        "cannot supply outside a request",
                        detail={
                            "token": label,
                            "class": _describe(cls),
                            "reason": "request_scope_unavailable",
                        },
                    )
        return plan

    async def dynamic_create(self, plan: Provider) -> Any:
        """Build one instance from a :meth:`creation_plan` (not cached, not registered)."""
        return await self._construct(plan, plan.cls, None, {})

    # -- Lifecycle access --------------------------------------------------

    def singletons(self) -> dict[type, Any]:
        return dict(self._singletons)

    def holds(self, cls: type, instance: Any, request_cache: dict[type, Any]) -> bool:
        """Whether ``instance`` is what this container or ``request_cache`` keeps for ``cls``."""
        return self._singletons.get(cls) is instance or request_cache.get(cls) is instance

    def set_singleton(self, cls: type, instance: Any) -> None:
        self._singletons[cls] = instance
        self._singletons_initialized.add(cls)

    def mark_singleton_initialized(self, cls: type) -> None:
        """Record that a singleton's ``@post_construct`` has already run.

        Called by :class:`LifecycleScheduler` after it invokes the hook in
        topological order during startup so that subsequent ``resolve()``
        calls don't re-fire the hook.
        """
        self._singletons_initialized.add(cls)


# ---------------------------------------------------------------------------
# Helpers
# ---------------------------------------------------------------------------


def _get_injectable_meta(target: Any) -> InjectableMeta | None:
    """Return the ``@injectable`` metadata, or ``None`` if absent.

    Classes follow the usual no-inheritance rule: reading the marker off
    a base class without the subclass re-decorating raises
    :class:`MetadataInheritanceError`. Functions simply look at the
    attribute; there's no inheritance surface for plain functions.
    """
    if not isinstance(target, type):
        return getattr(target, INJECTABLE_META, None)
    own_meta = target.__dict__.get(INJECTABLE_META)
    if own_meta is not None:
        return own_meta
    # Attribute not in own __dict__ but reachable via MRO -> inherited.
    for base in target.__mro__[1:]:
        if INJECTABLE_META in base.__dict__:
            from ..exceptions import MetadataInheritanceError

            raise MetadataInheritanceError(
                f"{target.__name__} inherited injectable metadata from "
                f"{base.__name__}; re-decorate explicitly."
            )
    return None


def _find_lifecycle_hooks(
    cls: type, marker: str, *, subclass_first: bool = False
) -> tuple[Callable[..., Any], ...]:
    """Every method of ``cls`` carrying ``marker``, in run order.

    Method decorators propagate through the MRO, and an attribute's *first*
    MRO definition wins, so an override without the decorator drops the
    base hook (the route rule). Hooks are ordered by the class that defines
    them — base classes first, or subclasses first when ``subclass_first``
    (teardown) — and by definition order within a class. One function
    reachable under two names runs once.
    """
    owners: dict[str, type] = {}
    for klass in cls.__mro__:
        for attr_name in klass.__dict__:
            owners.setdefault(attr_name, klass)
    classes = [k for k in cls.__mro__ if k is not object]
    if not subclass_first:
        classes.reverse()
    hooks: list[Callable[..., Any]] = []
    seen: set[int] = set()
    for klass in classes:
        for attr_name in klass.__dict__:
            if owners[attr_name] is not klass or (attr_name.startswith("__") and attr_name.endswith("__")):
                continue  # dunders are never hooks (and may be deprecated class attributes)
            try:
                attr = getattr(cls, attr_name)
            except AttributeError:
                continue
            if not (callable(attr) and getattr(attr, marker, False)):
                continue
            key = id(getattr(attr, "__func__", attr))
            if key not in seen:
                seen.add(key)
                hooks.append(attr)
    return tuple(hooks)


def instance_lifecycle_hooks(
    cls: type,
) -> tuple[tuple[Callable[..., Any], ...], tuple[Callable[..., Any], ...]]:
    """Return ``(startup_hooks, shutdown_hooks)`` for a pre-built instance of ``cls``.

    Every ``@post_construct`` / ``@pre_destruct`` hook wins, in run order;
    otherwise ``startup()`` / ``aclose()`` methods (the store convention)
    are used.
    """
    post = _find_lifecycle_hooks(cls, "__lauren_post_construct__")
    pre = _find_lifecycle_hooks(cls, "__lauren_pre_destruct__", subclass_first=True)
    if not post:
        startup = _named_hook(cls, "startup")
        post = (startup,) if startup is not None else ()
    if not pre:
        aclose = _named_hook(cls, "aclose")
        pre = (aclose,) if aclose is not None else ()
    return post, pre


def _named_hook(cls: type, name: str) -> Callable[..., Any] | None:
    attr = getattr(cls, name, None)
    if attr is None or not callable(attr) or getattr(attr, "__name__", None) != name:
        return None
    return attr  # type: ignore[no-any-return]


async def _invoke_hook(instance: Any, hook: Callable[..., Any]) -> None:
    """Invoke a lifecycle hook bound to ``instance``, awaiting it if needed."""
    bound = getattr(instance, hook.__name__)
    result = bound()
    if inspect.isawaitable(result):
        await result


def _has_unresolved(hints: dict[str, Any]) -> bool:
    """Return True when any resolved annotation still contains a
    :class:`typing.ForwardRef` — i.e. the lenient resolver had to fall
    back for at least one name. The caller then retries with a wider
    namespace (typically the calling-frame stack) before giving up.

    Only the outermost layer is inspected, which covers the common cases
    (a bare name like ``"Config"`` or a one-level generic like
    ``"list[Config]"``). Deeper sweeps are unnecessary because any
    successful evaluation at the top level means the needed name was
    visible in the namespace.
    """
    import typing as _typing

    def _walk(ann: Any) -> bool:
        if isinstance(ann, _typing.ForwardRef):
            return True
        for arg in _typing.get_args(ann):
            if _walk(arg):
                return True
        return False

    return any(_walk(v) for v in hints.values())


def _safe_type_hints(fn: Callable[..., Any], *, include_extras: bool = True) -> dict[str, Any]:
    """Resolve a callable's annotations, tolerating unresolved refs.

    Delegates to :func:`lauren._typing.resolve_type_hints`, which first
    tries the stdlib ``typing.get_type_hints`` (fast path) and then
    falls back to a lenient walker that returns a
    :class:`typing.ForwardRef` for any name it cannot resolve. As a last
    resort we scan the calling frame stack for local names so that a
    ``Depends[factory]`` pointing at a function-scoped type still
    resolves when the test or plugin defined it inline.

    ``include_extras`` defaults to ``True`` so callers see the full
    ``Annotated[T, ...]`` wrapper and can react to ``Inject``,
    :class:`Depends`, and other markers. Callers that just want the
    bare type pass ``include_extras=False``; the helper still strips
    the metadata before returning.
    """
    try:
        hints = resolve_type_hints(fn, include_extras=include_extras)
        if not _has_unresolved(hints):
            return hints
    except Exception:
        hints = {}

    import sys

    frame = sys._getframe(1)
    merged_locals: dict[str, Any] = {}
    while frame is not None:
        for k, v in frame.f_locals.items():
            merged_locals.setdefault(k, v)
        frame = frame.f_back  # type: ignore[assignment]
    try:
        return resolve_type_hints(
            fn,
            globalns=dict(getattr(fn, "__globals__", {}) or {}),
            localns=merged_locals,
            include_extras=include_extras,
        )
    except Exception:
        return hints or {}


def _safe_class_hints(cls: type, *, include_extras: bool = False) -> dict[str, Any]:
    """Resolve class-body annotations, tolerating unresolved strings.

    Tries progressively broader namespaces so PEP 563 / ``from __future__
    import annotations`` stringified references to function-scoped names
    (the common shape when ``Depends[factory]`` is used inside a test
    method or a nested class) still resolve. The order is:

    1. Plain ``get_type_hints(cls)`` — the fast path that succeeds
       whenever the annotation references module-level names.
    2. ``get_type_hints`` with the caller's frame stack merged into a
       local namespace dict. Class-scoped and method-scoped names get
       picked up this way; real-dict ``globalns`` is required because
       the stdlib's ``_eval_type`` rejects mapping-likes.
    3. Raw ``__annotations__`` — unresolved string entries simply don't
       participate in DI, which is the safe fallback.

    ``include_extras`` preserves ``Annotated[...]`` wrappers so callers
    that care about attached metadata (``Depends``, ``Path``, ...) can
    see them. It defaults to ``False`` for backwards compatibility with
    the callable-deps path, which wants the bare inner type.
    """
    try:
        hints = resolve_type_hints(cls, include_extras=include_extras)
        if not _has_unresolved(hints):
            return hints
    except Exception:
        hints = {}

    import sys as _sys

    frame = _sys._getframe(1)
    merged_locals: dict[str, Any] = {}
    while frame is not None:
        for k, v in frame.f_locals.items():
            merged_locals.setdefault(k, v)
        frame = frame.f_back  # type: ignore[assignment]

    # Module globals for the class — look the module up on sys.modules
    # rather than trusting ``cls.__globals__`` (plain classes don't have
    # that attribute; only functions do).
    module = _sys.modules.get(getattr(cls, "__module__", ""))
    globalns: dict[str, Any] = dict(getattr(module, "__dict__", {})) if module is not None else {}
    try:
        return resolve_type_hints(
            cls,
            globalns=globalns,
            localns=merged_locals,
            include_extras=include_extras,
        )
    except Exception:
        return hints or dict(getattr(cls, "__annotations__", {}) or {})


def _describe(target: Any) -> str:
    """Pretty-name a class or function for error messages."""
    name = getattr(target, "__name__", None)
    if name is not None:
        return str(name)
    return str(target)


def _inspect_class_deps(cls: type) -> list[tuple[str, Any]]:
    """Collect ``(param_name, token)`` pairs for a class's DI deps.

    Uses :func:`inspect.signature` on the **class itself** — the only
    reliable way to discover what arguments a class accepts. The
    stdlib walks several alternative sources, in order:

    1. An explicit ``__signature__`` attribute on the class (Pydantic
       v2, attrs, and many DSLs publish their constructor surface
       this way).
    2. The metaclass's ``__call__`` if it is not ``type.__call__``
       (factory metaclasses, plug-in registries).
    3. ``__init__`` and/or ``__new__`` (the usual case).
    4. ``object.__init__`` — yielding an empty signature.

    Inspecting ``cls.__init__`` and ``cls.__new__`` directly — as the
    legacy ``__init__``/``__new__`` merge did — is wrong whenever
    Python's own callable-resolution lands somewhere else: a class
    with a metaclass that bypasses ``__init__`` would be told it
    needs the never-invoked initializer's parameters; a Pydantic
    model with ``__init__(*args, **kwargs)`` would expose no deps at
    all instead of its declared field surface.

    The behaviour is the same as :func:`_inspect_callable_deps` for
    the inner walking of parameters: ``self`` / ``cls`` skipped,
    ``*args``/``**kwargs`` skipped, missing-annotation-without-default
    rejected, ``Annotated[T, Inject("X")]`` honoured, plain
    ``Annotated[T, ...]`` unwrapped to ``T``.

    Forward references (PEP 563 / ``from __future__ import annotations``
    stringified hints) are resolved via :func:`_resolve_class_signature_hints`
    so a class defined in a function-local scope, or a model whose
    annotations were captured as strings, still produces real type
    tokens.
    """
    try:
        sig = inspect.signature(cls)
    except (TypeError, ValueError):
        # Some C-implemented classes refuse signature introspection
        # entirely (PyType_Type, raw bound methods on slot descriptors).
        # Treat them as zero-arg constructors — the user can still
        # write a function provider if they need to feed arguments.
        return []
    sig = _resolve_class_signature_hints(cls, sig)
    # The signature returned by ``inspect.signature(cls)`` does NOT
    # include ``self`` (the stdlib already drops it) but DOES include
    # ``cls`` for ``__new__``-derived signatures. We still skip both
    # defensively in case a custom ``__signature__`` carries them.
    return _params_to_deps(
        sig,
        callable_name=cls.__name__,
        owner_label=cls.__name__,
        skip_first_self_or_cls=False,
    )


def _resolve_class_signature_hints(cls: type, sig: inspect.Signature) -> inspect.Signature:
    """Replace string annotations on ``sig`` with resolved types.

    With ``from __future__ import annotations`` (or any other
    PEP-563-style deferral), :func:`inspect.signature` returns a
    :class:`Signature` whose ``annotation`` fields are still strings.
    The container needs real types to look up providers, so we walk
    every parameter and re-resolve those strings against the most
    informative namespace we can build:

    * the underlying initializer's globals (so module-level types
      always resolve);
    * the calling stack's locals (so class definitions inside a test
      method or factory function still resolve, mirroring what the
      legacy ``_safe_type_hints`` path did);
    * a fallback to the original string annotation if all else fails
      — the caller will then surface a clean ``MissingProviderError``
      pointing at the unresolved name.
    """
    import typing as _typing

    # Fast path: if no parameter has a string-or-ForwardRef annotation,
    # there's nothing to resolve. ``typing.ForwardRef`` shows up when a
    # class machinery (NamedTuple, TypedDict, etc.) captures annotations
    # at class-creation time under ``from __future__ import annotations``.
    def _needs_resolving(ann: Any) -> bool:
        return isinstance(ann, (str, _typing.ForwardRef))

    if not any(_needs_resolving(p.annotation) for p in sig.parameters.values()):
        return sig

    # Build the resolution namespace. Prefer the class's own module
    # globals; layer the most relevant initializer's globals on top so
    # type-only imports done in that file are visible.
    globalns: dict[str, Any] = {}
    init_fn = cls.__dict__.get("__init__")
    new_fn = cls.__dict__.get("__new__")
    for fn in (init_fn, new_fn):
        found = getattr(fn, "__globals__", None)
        if found and found is not globalns:
            # A module's namespace can be large, so it is copied only to merge two of them.
            globalns = {**globalns, **found} if globalns else found
    if not globalns:
        # No user-defined initializer; pull the class module's globals.
        mod = sys.modules.get(cls.__module__)
        if mod is not None:
            globalns = vars(mod)

    # Locally-defined types (class declared inside a function) resolve from
    # the calling stack, as in ``_safe_type_hints``. A local wins over a
    # module global of the same name.
    localns = _StackLocals(sys._getframe(1))
    new_params: list[inspect.Parameter] = []
    for param in sig.parameters.values():
        ann = param.annotation
        if isinstance(ann, str):
            param = param.replace(annotation=_resolve_string_annotation(ann, globalns, localns))
        elif isinstance(ann, _typing.ForwardRef):
            # NamedTuple / TypedDict-style — the class machinery
            # already wrapped the string in a ForwardRef. Use the same
            # eval-based resolution by extracting the inner string.
            inner = getattr(ann, "__forward_arg__", None)
            if isinstance(inner, str):
                param = param.replace(annotation=_resolve_string_annotation(inner, globalns, localns))
        new_params.append(param)
    return sig.replace(parameters=new_params)


class _StackLocals:
    """The local variables of a frame and its callers, the nearest first, looked up by name.

    Merging them into one dict would copy every variable of every caller. Here only a frame
    that has the name is asked for its locals.
    """

    __slots__ = ("_frame",)

    def __init__(self, frame: Any) -> None:
        self._frame = frame

    def __getitem__(self, name: str) -> Any:
        frame = self._frame
        while frame is not None:
            code = frame.f_code
            # A function's names are known without its ``f_locals``, which can be a copy.
            # The locals of a module or class body are its real namespace.
            if (
                not code.co_flags & inspect.CO_OPTIMIZED
                or name in code.co_varnames
                or name in code.co_cellvars
                or name in code.co_freevars
            ):
                found = frame.f_locals
                if name in found:  # else not assigned yet
                    return found[name]
            frame = frame.f_back
        raise KeyError(name)


def _resolve_string_annotation(ann: str, globalns: dict[str, Any], localns: _StackLocals) -> Any:
    # Stringified annotations under PEP 563 may carry an extra layer
    # of quoting when the source already wrote the annotation as a
    # literal string (``foo: "UpstreamService"`` becomes the Python
    # string ``"'UpstreamService'"`` after ``__future__`` defers it).
    # Plain :func:`eval` peels both layers cleanly and avoids
    # depending on the rapidly-evolving private API of
    # :class:`typing.ForwardRef` (Python 3.12 added ``type_params``;
    # Python 3.13 added ``recursive_guard`` as keyword-only). The
    # call is restricted to the dependency-resolution namespaces we
    # built above, so it cannot reach arbitrary expressions — the
    # same trust boundary applied by :func:`typing.get_type_hints`.
    try:
        resolved = eval(ann, globalns, localns)  # type: ignore[arg-type]  # noqa: S307
    except Exception:
        return ann
    # If the resolved value is itself a string the source had
    # nested quoting; peel one more layer.
    if isinstance(resolved, str) and resolved != ann:
        return _resolve_string_annotation(resolved, globalns, localns)
    return resolved


def _params_to_deps(
    sig: inspect.Signature,
    *,
    callable_name: str,
    owner_label: str,
    skip_first_self_or_cls: bool,
) -> list[tuple[str, Any]]:
    """Walk a :class:`inspect.Signature` and produce DI dep pairs.

    Shared backend for :func:`_inspect_class_deps` (which already
    receives the class-level signature with ``self``/``cls`` removed)
    and :func:`_inspect_callable_deps` (which receives a raw
    ``__init__`` / ``__new__`` / function and should drop the leading
    receiver). Keeping the parameter walk in one place means the
    Inject-vs-Annotated handling and the missing-annotation rule are
    not duplicated across two paths.
    """
    deps: list[tuple[str, Any]] = []
    items = list(sig.parameters.items())
    if skip_first_self_or_cls and items and items[0][0] in ("self", "cls"):
        items = items[1:]
    for name, param in items:
        if name in ("self", "cls"):
            continue
        if param.kind in (
            inspect.Parameter.VAR_POSITIONAL,
            inspect.Parameter.VAR_KEYWORD,
        ):
            continue
        ann = param.annotation
        has_default = param.default is not inspect.Parameter.empty
        if ann is inspect.Parameter.empty:
            if not has_default:
                raise UnresolvableParameterError(
                    f"{owner_label} parameter {name!r} missing annotation",
                    detail={"target": owner_label, "param": name},
                )
            continue
        deps.append((name, _dependency_token(ann)))
    return deps


def _inspect_callable_deps(
    fn: Callable[..., Any],
    *,
    is_class_init: bool,
    owning_class: type | None = None,
) -> list[tuple[str, Any]]:
    """Collect ``(param_name, token)`` pairs for a callable's DI deps.

    Shared by class ``__init__`` / ``__new__`` inspection and function-
    provider inspection. Rules:

    * ``self`` and ``cls`` are skipped.
    * ``*args`` / ``**kwargs`` are skipped.
    * Parameters without an annotation are rejected unless they carry a
      default; when they carry a default they are simply omitted from
      the DI plan.
    * Parameters annotated with ``Annotated[T, Inject("X")]`` resolve
      against ``"X"`` instead of ``T``. The annotation type is still
      kept on the parameter for static analysis but plays no role in
      runtime resolution. This is how non-class tokens (strings,
      :class:`Token` instances) reach into a class ``__init__``.
    * Plain ``Annotated[T, ...]`` whose metadata does NOT contain an
      :class:`_InjectMarker` is unwrapped to ``T`` so the existing
      class-token resolution path keeps working.
    """
    try:
        sig = inspect.signature(fn)
    except (TypeError, ValueError):
        return []
    hints = _safe_type_hints(fn)
    # Replace each parameter's annotation with the resolved type-hint
    # so forward refs work, then dispatch to the shared walker.
    new_params = [
        param.replace(annotation=hints.get(name, param.annotation)) for name, param in sig.parameters.items()
    ]
    sig = sig.replace(parameters=new_params)
    target_name = owning_class.__name__ if owning_class is not None else getattr(fn, "__name__", "?")
    return _params_to_deps(
        sig,
        callable_name=getattr(fn, "__name__", "<callable>"),
        owner_label=target_name,
        skip_first_self_or_cls=False,
    )


def _extract_inject_token(ann: Any) -> Any | None:
    """Return the token an ``Annotated[T, Inject(...)]`` carries, else ``None``.

    Walks the metadata tuple looking for the first :class:`_InjectMarker`.
    Multiple markers on the same parameter is a programming error; we
    take the first one and trust the user to spot the duplicate —
    raising a startup-time error here would force users to special-case
    re-decorations they have a legitimate reason to write.
    """

    metadata = getattr(ann, "__metadata__", None)
    if not metadata:
        return None
    for entry in metadata:
        if isinstance(entry, _InjectMarker):
            return entry.token
    return None


def _collect_field_deps(cls: type) -> list[tuple[str, Any]]:
    """Collect class-body-annotated DI fields.

    Only annotations that **clearly name an injectable collaborator**
    are harvested as DI fields. This deliberately narrow rule keeps
    lauren compatible with ``@dataclass`` and attrs-style classes out
    of the box: plain-data fields like ``name: str``,
    ``count: int = 0`` or ``tags: list[str] = field(default_factory=list)``
    are NOT mistaken for DI dependencies, so the container doesn't try
    to resolve a ``str`` / ``int`` / ``list`` provider it was never
    asked to create.

    A class-body annotation is treated as a DI field when **all** of
    the following hold:

    * The attribute name lives in the class's own ``__annotations__``
      dict (inherited annotations stay on their owner class).
    * The class body does NOT set a value for the attribute — neither a
      literal (``x: int = 5``) nor a dataclass descriptor
      (``x: int = field(default=...)``).
    * The dataclass machinery does NOT list the attribute in
      ``__dataclass_fields__`` (any field registered there has either
      a default, a default-factory, or is required by ``__init__`` and
      should be set by the caller rather than the container).
    * The resolved type is a concrete class that is either decorated
      with ``@injectable`` or a runtime-checkable ``Protocol``.

    Everything else is treated as plain data and left alone. Users who
    want true DI-injected class fields can still opt in: annotate the
    field with a type that carries an ``@injectable`` decorator (or is
    itself a ``Protocol`` bound by a provider) and omit any class-body
    default.
    """
    # Python 3.14+ (PEP 649/annotationlib) no longer stores ``__annotations__``
    # directly in ``cls.__dict__``; the key is absent and the annotations are
    # produced on demand via ``__annotate_func__``.  ``inspect.get_annotations``
    # handles this transparently on all supported Python versions (3.10+).
    own_annotations = inspect.get_annotations(cls, eval_str=False) or {}
    if not own_annotations:
        return []
    # Resolve hints with include_extras=True so ``Annotated[T, Depends]``
    # survives the ``get_type_hints`` pass. The DI collector needs the
    # metadata (``Depends``, ``Path``, ...) to decide whether a field
    # with a non-class annotation (e.g. ``Depends[function_factory]``)
    # should still be registered.
    hints = _safe_class_hints(cls, include_extras=True)
    # Dataclasses register every field in ``__dataclass_fields__`` —
    # we use that as a second defence against treating plain-data
    # fields (even those without an in-body default) as DI fields.
    dataclass_fields: dict[str, Any] = getattr(cls, "__dataclass_fields__", {}) or {}
    deps: list[tuple[str, Any]] = []
    for name in own_annotations:
        if name in cls.__dict__:
            # Class-level default present → not a DI field.
            continue
        if name in dataclass_fields:
            # Dataclass-declared field → initialised by the generated
            # ``__init__`` (or a default_factory); never DI-injected.
            continue
        ann = hints.get(name, own_annotations[name])
        # Stringified annotations we couldn't resolve stay as strings;
        # skip them so the class still loads (the user will see the
        # attribute absent and get a regular AttributeError if they try
        # to read it, which is the right signal).
        if isinstance(ann, str):
            continue
        # ``T | None`` is optional injection: peel the ``None`` and inject the
        # provider of ``T`` (or leave the field ``None``).
        inner, optional = _split_optional(ann)
        # ``Annotated[T, Inject("TOKEN")]`` overrides the default
        # type-hint-as-token convention. The injected token may be a
        # string or a Token instance, neither of which would pass
        # ``_looks_injectable`` — so we short-circuit BEFORE that gate.
        # ``Annotated[T, Keyed("k")]`` names a keyed binding the same way.
        explicit = _explicit_token(inner)
        if explicit is not None:
            deps.append((name, OptionalSpec(explicit) if optional else explicit))
            continue
        # ``Lazy[T]`` / ``Factory[T]`` / ``dict[str, T]`` are explicit shapes.
        spec = _generic_spec(_unwrap_annotated(inner), soft=True)
        if spec is not None:
            deps.append((name, spec))
            continue
        if not _looks_injectable(inner):
            # The annotation names something the container obviously
            # cannot produce (``str``, ``int``, ``list[str]``, ...). We
            # leave the attribute alone — the user's ``__init__`` (or a
            # future assignment) is responsible for populating it.
            continue
        # Unwrap ``Annotated[T, Depends]`` / ``Annotated[T, Marker]`` so
        # the downstream resolver sees the bare token it was registered
        # under (the function factory, the injectable class, etc.)
        # rather than the typing wrapper.
        token = _unwrap_annotated(inner)
        deps.append((name, OptionalSpec(token) if optional else token))
    return deps


def _provided_tokens(meta: InjectableMeta) -> tuple[Any, ...]:
    """The tokens a provider is bound under besides its own: ``provides``, keyed when ``key=`` is set."""
    if meta.key is None:
        return tuple(meta.provides)
    return tuple(KeyedToken(token, meta.key) for token in meta.provides)


def _split_optional(ann: Any) -> tuple[Any, bool]:
    """Split ``T | None`` / ``Optional[T]`` into ``(T, True)``; anything else is ``(ann, False)``.

    Only a union of exactly one type and ``None`` is optional injection —
    ``A | B | None`` stays an ordinary (unresolvable) token. ``Annotated``
    wrappers are looked through: ``Annotated[T | None, Inject("X")]`` and
    ``Annotated[T, Inject("X")] | None`` both split to the annotated ``T``.
    """
    import types as _types
    import typing as _typing

    origin = _typing.get_origin(ann)
    if origin is _typing.Annotated:
        base, *metadata = _typing.get_args(ann)
        inner, optional = _split_optional(base)
        if optional:
            return _typing.Annotated[(inner, *metadata)], True
        return ann, False
    if origin is _typing.Union or origin is _types.UnionType:
        args = _typing.get_args(ann)
        rest = [a for a in args if a is not type(None)]
        if len(args) == 2 and len(rest) == 1:
            return rest[0], True
    return ann, False


def _explicit_token(ann: Any) -> Any | None:
    """The token ``Annotated[T, Inject(...)]`` / ``Annotated[T, Keyed(...)]`` names, else ``None``."""
    inject_token = _extract_inject_token(ann)
    if inject_token is not None:
        return inject_token
    metadata = getattr(ann, "__metadata__", None)
    if metadata:
        for entry in metadata:
            if isinstance(entry, Keyed):
                return KeyedToken(_unwrap_annotated(ann), entry.key)
    return None


def _keyed_map_element(token: Any) -> Any | None:
    """Return ``T`` when ``token`` is ``dict[str, T]``, else ``None``."""
    import typing as _typing

    if _typing.get_origin(token) is not dict:
        return None
    args = _typing.get_args(token)
    if len(args) != 2 or args[0] is not str:
        return None
    return _unwrap_annotated(args[1])


def _generic_spec(token: Any, *, soft: bool = False) -> DepSpec | None:
    """The dependency spec a ``Lazy[T]`` / ``Factory[T]`` / ``dict[str, T]`` token stands for."""
    import typing as _typing

    origin = _typing.get_origin(token)
    if origin is None:
        return None
    if origin is Lazy or origin is Factory:
        inner = _dependency_token(_typing.get_args(token)[0])
        return LazySpec(inner) if origin is Lazy else FactorySpec(inner)
    element = _keyed_map_element(token)
    if element is not None:
        return KeyedMapSpec(element, soft=soft)
    return None


def _dependency_token(ann: Any) -> Any:
    """The DI token (or dependency spec) a parameter annotation asks for.

    ``Annotated[T, Inject(x)]`` → ``x``; ``Annotated[T, Keyed(k)]`` → the keyed
    token; ``Lazy[T]`` / ``Factory[T]`` / ``dict[str, T]`` → their spec;
    ``T | None`` → an optional spec when ``T`` could be a provider (a primitive
    such as ``str | None`` is left exactly as before); otherwise ``T`` itself.
    """
    inner, optional = _split_optional(ann)
    explicit = _explicit_token(inner)
    token = explicit if explicit is not None else _unwrap_annotated(inner)
    spec = _generic_spec(token)
    if spec is not None:
        return spec
    if not optional:
        return token
    if explicit is not None or _looks_injectable(inner):
        return OptionalSpec(token)
    # ``str | None`` and friends: not a provider token, left exactly as before.
    legacy = _extract_inject_token(ann)
    return legacy if legacy is not None else _unwrap_annotated(ann)


def _normalise_dynamic_token(token: Any) -> Any:
    """Normalise a token handed to :class:`ModuleRef` (``Annotated`` markers unwrapped)."""
    explicit = _explicit_token(token)
    return explicit if explicit is not None else _unwrap_annotated(token)


def _unwrap_annotated(ann: Any) -> Any:
    """Strip a top-level ``Annotated[T, ...]`` wrapper, returning ``T``.

    Leaves non-annotated types untouched. Used by the field-deps
    collector so the DI container's token lookup sees the registered
    class / function rather than the typing wrapper.
    """
    import typing as _typing

    if _typing.get_origin(ann) is None:
        return ann
    # Annotated[...] always has a non-empty ``__metadata__`` tuple; any
    # other typing generic (``list[int]``, ``dict[str, X]``) reaches
    # here with an empty metadata and we should leave it alone.
    if getattr(ann, "__metadata__", None):
        args = _typing.get_args(ann)
        if args:
            return args[0]
    return ann


# Primitive / stdlib types the container will never resolve as DI
# dependencies. Kept as a frozenset of tokens so the membership check
# is a single pointer comparison.
_NON_INJECTABLE_PRIMITIVES: frozenset[type] = frozenset(
    {
        str,
        bytes,
        bytearray,
        int,
        float,
        complex,
        bool,
        type(None),
        list,
        tuple,
        set,
        frozenset,
        dict,
    }
)


def _structural_protocol_providers(
    protocol: Any,
    owning_module: type | None,
    providers: dict[Any, "Provider"],
    is_visible: "Callable[[Provider, type | None], bool] | None" = None,
) -> list["Provider"]:
    """Return providers whose class is a structural subtype of *protocol*.

    Filtered by *is_visible*: only providers that are visible from
    *owning_module* are returned.  This ensures ``runner: AgentRunner``
    resolves to a runner that is actually reachable from the consumer's module
    (either owned by it or exported from an imported module), not an
    unrelated sibling runner.

    When *owning_module* is ``None`` or *is_visible* is ``None`` all providers
    are scanned (global / test context).
    """
    matches: list[Provider] = []
    for p in providers.values():
        if not isinstance(p.cls, type):
            continue
        if owning_module is not None and is_visible is not None:
            if not is_visible(p, owning_module):
                continue
        try:
            if issubclass(p.cls, protocol) and p.cls is not protocol:
                matches.append(p)
        except TypeError:
            pass
    return matches


def _looks_injectable(ann: Any) -> bool:
    """Return True when ``ann`` plausibly names an injectable collaborator.

    The check is deliberately structural so lauren stays compatible with
    the full range of idioms users reach for:

    * Bare ``@injectable`` classes — always accepted.
    * Runtime-checkable ``Protocol`` tokens — may be bound at
      registration time via ``provides=[...]``.
    * ``Depends[factory_fn]`` / ``Depends[SomeClass]`` — an explicit
      field-level opt-in to function-provider or class-provider
      injection. These arrive here wrapped in
      ``Annotated[T, Depends]``; we unwrap and recurse so the inner
      type is inspected on its own terms.
    * Other ``ExtractionMarker`` subclasses attached via ``Annotated``
      (``Path[int]``, ``Header[str]``, ...) — accepted on field level
      for symmetry with handler-parameter extractors.

    Stdlib primitives (``str``, ``int``, ``list[...]``, ``dict[...]``)
    are rejected so plain-data fields on ``@dataclass``-decorated
    providers aren't mistaken for DI dependencies.
    """
    import typing as _typing

    origin = _typing.get_origin(ann)
    # ``Annotated[T, Marker, ...]`` — inspect the metadata for a lauren
    # extractor marker (``Depends``, ``Path``, ...) and treat any such
    # form as an injectable field. Falling through to the inner type
    # check gives callers who wrote ``Annotated[int, SomeUnrelatedMeta]``
    # the right answer too.
    if origin is not None and _typing.get_origin(ann) is not None:
        # ``typing.Annotated`` identity test varies a little across Python
        # versions; ``__metadata__`` is the stable marker.
        metadata = getattr(ann, "__metadata__", ())
        if metadata:
            for meta in metadata:
                # A lauren extractor marker class or instance is enough
                # to justify collecting the field.
                if _is_extractor_marker(meta):
                    return True
            # Annotated with something unrelated — check the inner type.
            inner = _typing.get_args(ann)
            if inner:
                return _looks_injectable(inner[0])
            return False
        # ``list[T]`` is the one parameterised generic the container
        # knows how to materialise — it stands in for "every multi-bound
        # provider of T". Recurse into ``T`` so a field typed
        # ``list[SomeProtocol]`` is collected as a DI field when
        # ``SomeProtocol`` itself is injectable.
        element_type = _multi_binding_element_type(ann)
        if element_type is not None:
            return _looks_injectable(element_type)
        # Other parameterised generics (``dict[K, V]``, ``tuple[X, ...]``,
        # …) never name an injectable provider directly.
        return False
    if not isinstance(ann, type):
        return False
    if ann in _NON_INJECTABLE_PRIMITIVES:
        return False
    # Explicit opt-in: the class carries an ``@injectable`` marker.
    if hasattr(ann, "__lauren_injectable__"):
        return True
    # Protocol — may be bound by a provider at registration time.
    if getattr(ann, "_is_runtime_protocol", False):
        return True
    # Last resort: a user-defined class in the application itself.
    # The compiler will reject this as ``MissingProviderError`` if no
    # provider is actually registered, surfacing the mistake early
    # rather than silently skipping the field.
    return True


def _is_extractor_marker(obj: Any) -> bool:
    """Return True when ``obj`` is (or is a subclass of) a lauren extractor
    marker — ``Depends``, ``Path``, ``Header``, etc.

    Kept as a local helper to avoid importing the extractor module at
    the top of this file (which would drag pydantic into the DI core's
    import path).
    """
    try:
        from ..extractors import ExtractionMarker
    except Exception:  # pragma: no cover - defensive
        return False
    if isinstance(obj, type) and issubclass(obj, ExtractionMarker):
        return True
    if isinstance(obj, ExtractionMarker):
        return True
    return False


def _callable_default_map(provider: Provider) -> dict[str, bool]:
    """Map ``param_name -> has_default`` for the provider's factory.

    Used during compile and instantiation to detect optional params —
    those may silently skip DI resolution if no provider exists.

    For ``provider_kind == 'factory'`` (use_factory) we don't ask the
    user's lambda about its defaults: the dependency contract there is
    declared positionally via ``injects=[...]`` and optional entries
    are tagged by :class:`OptionalDep`. Returning ``{}`` here lets the
    OptionalDep path own that decision rather than the lambda's
    parameter defaults.
    """
    if provider.provider_kind in ("value", "factory", "existing"):
        return {}
    target: Any
    if provider.is_function_provider:
        target = provider.factory
    elif provider.provider_kind == "class":
        # use_class: the bound class lives on ``factory``; ``cls`` is
        # the token (which may be a string). Use the bound class for
        # signature introspection.
        target = provider.factory
        if target is None:
            return {}
    else:
        # Standard class provider — inspect the class as a callable
        # so the same ``__signature__`` / metaclass-``__call__``
        # priority applies as in :func:`_inspect_class_deps`.
        target = provider.cls
    return _call_shape(provider, target).defaults


class _CallShape:
    """What building an instance needs to know of a signature."""

    __slots__ = ("key", "accepted", "defaults", "not_awaitable")

    def __init__(self, target: Any, key: tuple[Any, ...]) -> None:
        self.key = key
        #: The names that can be passed by keyword; ``None`` when every name can, or when the
        #: signature cannot be read (some C types), and the call itself has to complain.
        self.accepted: frozenset[str] | None = None
        #: Parameter name -> whether it has a default.
        self.defaults: dict[str, bool] = {}
        #: The ABC cache token for which instances of the class were found not to be awaitable.
        self.not_awaitable: Any = None
        try:
            parameters = inspect.signature(target).parameters
        except (TypeError, ValueError):
            return
        accepted, takes_any = [], False
        for name, parameter in parameters.items():
            self.defaults[name] = parameter.default is not inspect.Parameter.empty
            kind = parameter.kind
            if kind is inspect.Parameter.VAR_KEYWORD:
                takes_any = True
            elif kind in (inspect.Parameter.POSITIONAL_OR_KEYWORD, inspect.Parameter.KEYWORD_ONLY):
                accepted.append(name)
        if not takes_any:
            self.accepted = frozenset(accepted)


def _call_shape(provider: Provider, target: Any) -> _CallShape:
    """The shape of ``target``, which ``provider`` calls; read again only after it was replaced.

    ``inspect.signature`` takes longer than the rest of building an instance. The key holds
    what it looks at, so an ``__init__`` that is replaced later (a test, a code reloader, also
    on a base class) still counts for the next instance.
    """
    key: tuple[Any, ...]
    if isinstance(target, type):
        try:
            new, init = target.__new__, target.__init__  # type: ignore[misc]
            key = (
                target,
                getattr(target, "__signature__", None),
                type(target).__call__,
                new,
                init,
                getattr(new, "__code__", None),
                getattr(init, "__code__", None),
            )
        except (TypeError, ValueError):  # from a property of the metaclass: ask every time
            return _CallShape(target, ())
    else:
        key = (target, getattr(target, "__code__", None))
    shape = provider._shape
    if shape is None or shape.key != key:
        shape = provider._shape = _CallShape(target, key)
    return shape


async def _construct_class(
    shape: _CallShape,
    cls: type,
    kwargs: dict[str, Any],
    field_values: dict[str, Any],
    absent_fields: list[str] | None = None,
) -> Any:
    """Construct an instance of ``cls`` via Python's normal call protocol.

    Strategy:

    1. The caller has filtered ``kwargs`` down to the parameters
       :func:`inspect.signature` advertises for ``cls`` — that's the
       authoritative shape, regardless of whether the eventual call
       reaches ``__init__`` / ``__new__`` / a metaclass ``__call__``
       / a ``__signature__``-published surface. A kwarg that doesn't
       match it is silently dropped (see :func:`_call_shape`).
    2. Invoke ``cls(**kwargs)``. Whatever construction path
       Python chooses (metaclass ``__call__`` first, then
       ``__new__`` + ``__init__`` by default) runs verbatim.
    3. Inject any class-body-annotated DI fields as plain attributes
       on the resulting instance.

    This is a deliberate departure from the original implementation,
    which emulated :meth:`type.__call__` directly by walking
    ``cls.__new__`` and ``cls.__init__`` itself. That approach broke
    every class whose construction is actually mediated by a custom
    metaclass or a published ``__signature__`` (Pydantic models,
    attrs classes, NestJS-style factory metaclasses, ORM identity
    caches — anything that wires its own call protocol). Letting
    Python do the call is simpler and correct for every shape.

    .. note::
        Class-body-annotated DI fields are now set **after** the
        instance returns from ``cls(**kwargs)``. If a user-written
        ``__init__`` needs the value, they should declare it as an
        ``__init__`` parameter (the standard, framework-agnostic
        contract) rather than as a class-body annotation.
    """
    result = cls(**kwargs)
    # ``cls(**kwargs)`` returning a coroutine is unusual but possible if
    # a metaclass ``__call__`` is async. Await it consistently with the
    # rest of the resolver path.
    if type(result) is not cls or result.__class__ is not cls:
        if inspect.isawaitable(result):
            result = await result
    elif shape.not_awaitable != (token := get_cache_token()):
        # For a plain instance the answer depends on its class only. ``isinstance`` itself
        # keeps a "no" until some class is registered with an ABC, which changes the token.
        if inspect.isawaitable(result):
            result = await result
        else:
            shape.not_awaitable = token

    # Field injection happens after construction. The class — and any
    # metaclass mediating its construction — has finished its work,
    # so we can safely layer DI-resolved fields on top. Frozen /
    # immutable instances reject ``__setattr__``; we skip those gracefully
    # because a user opting into immutability should be expressing
    # their dependencies through constructor parameters anyway.
    for attr, value in field_values.items():
        try:
            object.__setattr__(result, attr, value)
        except (AttributeError, TypeError):
            pass
    # An optional field (``cache: Cache | None``) with no provider is ``None``
    # — unless ``__init__`` already assigned it, which a plain annotation must
    # never clobber.
    for attr in absent_fields or ():
        if not hasattr(result, attr):
            try:
                object.__setattr__(result, attr, None)
            except (AttributeError, TypeError):
                pass
    return result


__all__ = [
    "DIContainer",
    "Provider",
    "InjectableMeta",
    "INJECTABLE_META",
]
