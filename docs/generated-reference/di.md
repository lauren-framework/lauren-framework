# Dependency Injection

Custom provider recipes and DI container utilities.

## Custom providers

### `use_value`

```python
def use_value(provide: Any, value: Any, multi: bool = False, key: str | None = None) -> CustomProvider
```

Bind ``provide`` to a pre-built value.

The value is treated as a singleton (no factory ever runs) and is
returned by the container on every ``resolve()`` call. Common
uses:

* inject a mock service in tests::

      use_value(provide=CatsService, value=mock_cats_service)

* register an externally-constructed object as a DI citizen::

      use_value(provide="REDIS", value=redis.from_url(...))

* expose a literal config dict to handlers::

      use_value(provide="CONFIG", value={"debug": True})

``multi=True`` is supported for completeness — multiple
:func:`use_value` registrations sharing a token can be assembled
into a list with ``list[T]`` consumers, although the more common
multi-binding pattern is on services rather than values.

``key="test"`` binds the value under ``(provide, "test")`` instead of the
bare token — see :class:`~lauren.Keyed`.

### `use_class`

```python
def use_class(provide: Any, use: type, scope: Scope = Scope.SINGLETON, multi: bool = False, key: str | None = None) -> CustomProvider
```

Bind ``provide`` to a class — typically *different* from the token.

The classic example is environment-conditional configuration::

    configServiceProvider = use_class(
        provide=ConfigService,
        use=DevelopmentConfigService if dev else ProductionConfigService,
    )

The chosen class is constructed through the standard DI pipeline,
so its own ``__init__`` parameters resolve as if it had been
registered via ``@injectable``. It does not need to itself carry
the ``@injectable`` decoration: lauren auto-marks classes used in
``use_class`` with the matching scope so the factory machinery
works end-to-end.

``key="stripe"`` binds the class under ``(provide, "stripe")`` instead of
the bare token — see :class:`~lauren.Keyed`.

### `use_factory`

```python
def use_factory(provide: Any, factory: Callable[..., Any], injects: Iterable[Any] = (), scope: Scope = Scope.SINGLETON, multi: bool = False, key: str | None = None) -> CustomProvider
```

Bind ``provide`` to the result of calling ``factory``.

``injects`` lists the tokens lauren resolves and passes *positionally*
to the factory in declaration order. This positional contract is
deliberately the only one supported — it keeps the call site small
and unambiguous, and matches NestJS's `inject:` semantics::

    use_factory(
        provide="CONNECTION",
        factory=lambda opts, log: DatabaseConnection(opts.get(), log),
        injects=[OptionsProvider, "LOGGER"],
        #           ^^^               ^^^^^^^
        #           class token       string token
    )

Wrap any entry in :class:`OptionalDep` to soften the resolution::

    injects=[OptionsProvider, OptionalDep("LOGGER")]

Async factories work transparently — lauren awaits the return value
when it's a coroutine, so an ``async def`` factory is just a
factory.

``key="stripe"`` binds the result under ``(provide, "stripe")`` instead of
the bare token — see :class:`~lauren.Keyed`.

### `use_existing`

```python
def use_existing(provide: Any, existing: Any) -> CustomProvider
```

Alias ``provide`` to an already-registered ``existing`` token.

Both tokens resolve to the same instance under singleton scope.
Multiple aliases can chain through several ``use_existing`` rows
— lauren walks the chain at resolve time and rejects cycles loudly.
Aliases inherit the existing provider's scope.

Typical use case: expose the same logger under two names so
legacy code injecting ``"AliasedLoggerService"`` keeps working
while new code injects the class directly::

    use_existing(provide="AliasedLoggerService", existing=LoggerService)

## Injection helpers

### `Token`

```python
class Token(name: str, unique: bool = True)
```

A typed, branded identifier for non-class providers.

Plain strings already work as DI tokens, but ``Token("DB_URL")``
gives three benefits over a bare string:

* **Identity vs equality.** Two ``Token("X")`` instances are
  *different* tokens by default, mirroring Python's ``object``
  identity semantics. This is what NestJS's :class:`Symbol`-based
  tokens give you and what most Python users expect when they
  "create a new token". (Pass ``unique=False`` to opt into
  string-style equality if you need to share the same name across
  processes / modules.)
* **Repr.** Errors mentioning ``Token("DB_URL")`` are far easier
  to grep for than errors mentioning a bare ``"DB_URL"``, which
  could be any string anywhere in the codebase.
* **IDE friendliness.** A module-level ``DB_URL = Token("DB_URL")``
  gives autocomplete and "find usages" without making the token's
  name part of the public API surface.

Tokens are hashable and compare by identity by default, so they
are safe to use as dict keys and set members. They are *not*
classes — passing a Token to a place that expects a Python type
(like a function annotation) is fine because lauren's DI machinery
treats tokens as opaque hashable keys, not as type objects.

### `Inject`

```python
def Inject(token: Any) -> _InjectMarker
```

Override the resolution token for a parameter or class field.

By default lauren resolves a parameter by its type annotation —
``def __init__(self, repo: UserRepo)`` looks up the ``UserRepo``
provider. When the provider is registered against a non-class
token (a string or a :class:`Token`), the type hint cannot itself
*be* the token — Python wouldn't accept a string in that position.
:func:`Inject` is the escape hatch::

    @injectable()
    class CatsRepository:
        def __init__(
            self,
            connection: Annotated[Connection, Inject("CONNECTION")],
        ) -> None:
            self.connection = connection

The annotation type is still used by static checkers (mypy /
pyright will still verify ``connection.execute(...)`` against the
``Connection`` interface), but the runtime resolution uses
``"CONNECTION"`` as the lookup key.

Class fields work the same way::

    @injectable()
    class CatsRepository:
        connection: Annotated[Connection, Inject("CONNECTION")]

For convenience inside ``inject=[...]`` factory lists you may also
pass a bare token (string, :class:`Token`, class) directly without
wrapping it in :func:`Inject` — the wrapper is only needed when
you're writing a Python annotation.

### `OptionalDep`

```python
class OptionalDep(token: Any)
```

Mark a member of an ``injects=[...]`` list as optional.

When the matching provider is missing at resolution time, lauren
passes ``None`` to the factory's positional argument instead of
raising :class:`MissingProviderError`. NestJS exposes the same
capability via ``{ token, optional: true }``; lauren keeps the
affordance type-safe with a small wrapper class so the inject
list reads top-to-bottom.

Example::

    use_factory(
        provide="CONNECTION",
        factory=lambda opts, optional_logger=None: ...,
        injects=[Options, OptionalDep("LOGGER")],
    )

## Advanced injection

### `ModuleRef`

```python
class ModuleRef(container: DIContainer, module: type | None, strict: bool = True)
```

A module-scoped, read-only facade for resolving providers at run time.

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

#### `ModuleRef.strict`

```python
def strict(self, enabled: bool = True) -> ModuleRef
```

Return a view that is strict (module visibility) or not (every module).

``refs.strict(False)`` is for framework and library code that must
reach a provider no module exported; the explicit call keeps it
greppable. The original reference is unchanged.

#### `ModuleRef.get`

```python
def get(self, token: Any) -> Any
```

Return the already-constructed singleton for ``token``.

Raises :class:`~lauren.exceptions.MissingProviderError` when no provider
is visible, and :class:`~lauren.exceptions.LifecycleViolationError`
when the token is not a singleton or has not been constructed yet
(before startup, or lazily constructed and not yet requested) — use
:meth:`resolve` there.

#### `ModuleRef.resolve`

```python
def resolve(self, token: Any) -> Any
```

Resolve ``token`` (singleton: built once, however many callers race; transient: fresh).

A request-scoped token raises
:class:`~lauren.exceptions.LifecycleViolationError`: it lives in a
request, so inject it into a request-scoped consumer or a handler.

#### `ModuleRef.create`

```python
def create(self, cls: type[T]) -> T
```

Build an instance of the unregistered class ``cls``.

Its constructor (and class-body) dependencies are resolved with this
module's visibility; the instance is not cached or registered, and the
plan that resolves its dependencies is compiled once per class and
remembered on this reference. ``@post_construct`` hooks run, as for a
transient provider; ``@pre_destruct`` hooks never do (nothing tracks
the instance).

### `Lazy`

```python
class Lazy(container: DIContainer, dep: Any, module: type | None, request_cache: dict[Any, Any] | None, framework_values: Mapping[Any, Any])
```

A dependency resolved on first use, then memoised.

Inject ``Lazy[BillingService]`` instead of ``BillingService`` to defer
construction until ``await lazy.get()``. A cycle that contains at least one
``Lazy`` edge is allowed, because nothing is constructed while the consumer
is being built. Concurrent first ``get()`` calls share one resolution.

#### `Lazy.get`

```python
def get(self) -> T
```

Return the dependency, resolving it on the first call.

### `Factory`

```python
class Factory(container: DIContainer, dep: Any, module: type | None, request_cache: dict[Any, Any] | None, framework_values: Mapping[Any, Any])
```

A dependency built fresh on every call.

Inject ``Factory[UnitOfWork]`` into a long-lived provider that needs a new
short-lived collaborator per job: ``uow = await self._uow()``. The target
must be ``Scope.TRANSIENT`` (a singleton target is the same object every
time, so inject it directly).

### `Keyed`

```python
class Keyed(key: str)
```

Select one keyed binding: ``Annotated[PaymentProcessor, Keyed("stripe")]``.

A provider registered with ``key="stripe"`` is bound under the composite
token ``(PaymentProcessor, "stripe")`` instead of the bare
``PaymentProcessor``; this marker names that composite at the injection
site. It mirrors :func:`~lauren.Inject`: the annotation type is for static
checkers, the key picks the binding.

## Container

### `DIContainer`

```python
class DIContainer(overrides: OverridePlan | None = None, strict_request_scope: bool = False)
```

Compiled DI container; immutable after :meth:`compile`.

#### `DIContainer.register`

```python
def register(self, target: type | Callable[..., Any], owning_module: type | None = None) -> Provider
```

Register a class or function provider.

Both flavours are accepted. The decorator
(:func:`lauren.injectable`) already attaches
:class:`InjectableMeta`; this method reads that marker, inspects
the target's callable signature (and, for classes, class-body
field annotations), and installs an immutable :class:`Provider`
entry. Classes and functions are routed by the same registry
so module visibility, scope validation, and multi-binding all
work uniformly.

#### `DIContainer.applied_overrides`

```python
def applied_overrides(self) -> frozenset[Any]
```

Tokens whose registration an override has replaced in this container.

#### `DIContainer.register_value`

```python
def register_value(self, token: Any, value: Any, owning_module: type | None = None, multi: bool = False) -> Provider
```

Register a literal ``value`` under ``token`` (NestJS ``useValue``).

The container caches the value as if it were a singleton and
returns it untouched on every resolve. The factory the
:class:`Provider` carries is a no-op closure so the resolver's
"call factory" path still runs without special-casing.

Multi-binding registrations don't pre-populate the singleton
cache because that cache is keyed by token — two providers for
the same token would race each other. The factory still runs
on resolve, so the value still bypasses any user-construction.

#### `DIContainer.register_instance`

```python
def register_instance(self, token: Any, instance: Any, owning_module: type | None = None) -> Provider
```

Register a pre-built singleton whose lifecycle hooks run with the app.

Unlike :meth:`register_value` (``use_value``), the hooks declared on
``type(instance)`` — ``@post_construct`` / ``@pre_destruct``, or else
``startup()`` / ``aclose()`` methods — run at ``app.startup()`` /
``app.shutdown()``. They run once per object: registering the same
object under a second token (or adopting it again) adds no hooks.
A build-time override of ``token`` (``lauren.testing``) wins.

#### `DIContainer.adopt_lifecycle`

```python
def adopt_lifecycle(self, instance: Any) -> None
```

Run ``instance``'s lifecycle hooks with the app without exposing it as a token.

Used for objects the framework holds directly — a store handed to
``SessionConfig(store=...)`` or the backend behind a store adapter.
A no-op when the object declares no hooks or already has them run.

#### `DIContainer.register_class`

```python
def register_class(self, token: Any, cls: type, owning_module: type | None = None, scope: Scope = Scope.SINGLETON, multi: bool = False) -> Provider
```

Register ``cls`` under ``token`` (NestJS ``useClass``).

Unlike a plain ``@injectable`` registration, the bound class
does not have to be the same as the token — that's the whole
point of ``useClass``. The class's ``__init__`` and class-body
deps are introspected as usual so its own collaborators
resolve through DI.

If the class isn't already marked ``@injectable`` we synthesise
the metadata so the user doesn't have to remember to decorate
a target they're only re-binding under another token.

#### `DIContainer.register_factory`

```python
def register_factory(self, token: Any, factory: Callable[..., Any], inject: tuple[Any, ...] = (), scope: Scope = Scope.SINGLETON, owning_module: type | None = None, multi: bool = False) -> Provider
```

Register a factory callable under ``token`` (NestJS ``useFactory``).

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

#### `DIContainer.register_alias`

```python
def register_alias(self, token: Any, existing: Any, owning_module: type | None = None) -> Provider
```

Alias ``token`` to ``existing`` (NestJS ``useExisting``).

Alias rows carry no factory of their own; the resolver detects
``provider_kind == 'existing'`` and forwards the lookup to
the target. Cycle detection runs at compile time.

#### `DIContainer.register_custom`

```python
def register_custom(self, custom: CustomProvider, owning_module: type | None = None) -> Provider
```

Single entry point that dispatches to the right helper.

Used by :class:`LaurenFactory` so the module-graph compiler
doesn't need to know the four-way branch. A ``key=`` on the record
binds the provider under the composite ``(provide, key)`` token.

#### `DIContainer.set_visible`

```python
def set_visible(self, module_cls: type, tokens: frozenset[type]) -> None
```

Install the visible-token set for ``module_cls``.

Called once per module during Phase 2 of startup with the module's
own providers plus anything re-exported by a transitively imported
module. Subsequent ``resolve(..., owning_module=module_cls)`` calls
are restricted to bindings whose provider class is in that set.

#### `DIContainer.optional_misses`

```python
def optional_misses(self) -> tuple[OptionalMiss, ...]
```

Optional (``T | None``) dependencies that resolve to ``None`` (compile + handlers).

#### `DIContainer.note_handler_optional_miss`

```python
def note_handler_optional_miss(self, handler: str, parameter: str, token: Any, owning_module: type | None) -> None
```

Record a handler parameter typed ``T | None`` that found no provider (route compile).

#### `DIContainer.compile`

```python
def compile(self) -> None
```

Validate graph: detect cycles, missing deps, scope violations.

#### `DIContainer.has_provider`

```python
def has_provider(self, token: Any, owning_module: type | None = None) -> bool
```

Return True when ``token`` could be resolved by this container.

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

#### `DIContainer.module_ref`

```python
def module_ref(self, module: type | None) -> ModuleRef
```

The :class:`ModuleRef` of ``module`` (one per module, ``None`` for app-wide providers).

#### `DIContainer.get_provider`

```python
def get_provider(self, token: Any, owning_module: type | None = None) -> Provider
```

#### `DIContainer.all_providers`

```python
def all_providers(self) -> list[Provider]
```

#### `DIContainer.provides_class`

```python
def provides_class(self, cls: Any) -> bool
```

Whether one of :meth:`all_providers` is for ``cls``; one lookup when it is, else a walk.

#### `DIContainer.registered_providers`

```python
def registered_providers(self) -> tuple[Provider, ...]
```

Return every provider in registration order.

Includes each multi-bound sibling, which :meth:`all_providers` (keyed
by token) collapses to the last one registered.

#### `DIContainer.instance_index`

```python
def instance_index(self) -> Mapping[Any, Provider]
```

Map each instance-cache key to the provider that produced it.

A request-scoped instance is cached under ``provider.cls`` — or under
``id(provider)`` for multi-bound providers, which share their token.
The scope finaliser uses this map to find an instance's
``@pre_destruct`` hook. It is built by :meth:`compile` and rebuilt on
first use after a late registration.

#### `DIContainer.resolve`

```python
def resolve(self, token: Any, request_cache: dict[type, Any] | None = None, framework_values: dict[type, Any] | None = None, owning_module: type | None = None) -> Any
```

Resolve an instance of ``token``.

``request_cache`` stores request-scoped instances for the current
request. ``framework_values`` is a type-keyed map for objects supplied
by the runtime (e.g. ``Request``). ``owning_module`` restricts which
bindings may be returned: only providers visible to that module are
considered — when omitted, all bindings are eligible.

#### `DIContainer.dynamic_get`

```python
def dynamic_get(self, token: Any, visibility: type | None, owner: type | None) -> Any
```

Back :meth:`ModuleRef.get`: an already-constructed singleton visible from ``visibility``.

#### `DIContainer.dynamic_resolve`

```python
def dynamic_resolve(self, token: Any, visibility: type | None, owner: type | None) -> Any
```

Back :meth:`ModuleRef.resolve`: any singleton or transient visible from ``visibility``.

#### `DIContainer.creation_plan`

```python
def creation_plan(self, cls: type, visibility: type | None, owner: type | None) -> Provider
```

Compile the dependency plan :meth:`ModuleRef.create` uses for the unregistered class ``cls``.

#### `DIContainer.dynamic_create`

```python
def dynamic_create(self, plan: Provider) -> Any
```

Build one instance from a :meth:`creation_plan` (not cached, not registered).

#### `DIContainer.singletons`

```python
def singletons(self) -> dict[type, Any]
```

#### `DIContainer.holds`

```python
def holds(self, cls: type, instance: Any, request_cache: dict[type, Any]) -> bool
```

Whether ``instance`` is what this container or ``request_cache`` keeps for ``cls``.

#### `DIContainer.set_singleton`

```python
def set_singleton(self, cls: type, instance: Any) -> None
```

#### `DIContainer.mark_singleton_initialized`

```python
def mark_singleton_initialized(self, cls: type) -> None
```

Record that a singleton's ``@post_construct`` has already run.

Called by :class:`LifecycleScheduler` after it invokes the hook in
topological order during startup so that subsequent ``resolve()``
calls don't re-fire the hook.

## Operation scopes

### `OperationScope`

```python
class OperationScope(container: DIContainer, name: str = 'operation', values: Mapping[Any, Any] | None = None)
```

A named DI scope whose ``Scope.REQUEST`` providers live as long as the scope.

Obtain one from :meth:`LaurenApp.scope() <lauren.LaurenApp.scope>` and use it
as an async context manager; it is single-use.

* ``Scope.REQUEST`` instances are cached per scope; singletons come from the
  container; transients are new on every resolution and are not tracked.
* ``values`` seeds the scope's framework values: a token found there is
  returned as-is, both from :meth:`resolve` and for a provider's constructor
  parameter of that type.
* On exit, every request-scoped instance is torn down in reverse creation
  order — its ``@pre_destruct`` hook, then ``aclose()`` (generator
  providers' teardown) — with the same finaliser HTTP requests use.
  Teardown errors are logged and collected in :attr:`teardown_errors`;
  they are never raised, and an exception from the ``async with`` body
  propagates unchanged.

Several coroutines of one operation may share a scope. As within one HTTP
request, two of them resolving the same request-scoped token for the
first time concurrently share one construction (single-flight).

#### `OperationScope.resolve`

```python
def resolve(self, token: Any, owning_module: type | None = None) -> Any
```

Resolve ``token`` within this scope.

Visibility is global by default (``owning_module=None``); pass a module
class to resolve only what that module can see, as its own providers
would. Raises :class:`~lauren.exceptions.LifecycleViolationError`
outside the ``async with`` block.
