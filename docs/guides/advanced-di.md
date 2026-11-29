# Advanced Dependency Injection

> The plain dependency is "the single visible provider of this exact token,
> built now, at construction time". This guide covers the shapes beyond it:
> **optional** (`T | None`), **deferred** (`Lazy[T]`), **per-call**
> (`Factory[T]`), **keyed** (`Annotated[T, Keyed("k")]`, `dict[str, T]`) and
> **dynamic** (`ModuleRef`) — plus the guarantee that a singleton is built
> exactly once however many callers race for it.

Prefer plain constructor injection. Reach for these when the dependency graph
genuinely needs them: a collaborator that may not exist, a cycle you cannot
restructure, a long-lived service that needs a fresh short-lived helper per
job, a strategy registry, or a token only known at run time. Everything here
keeps the framework's guarantees: the graph is validated in
`LaurenFactory.create`, module visibility and scope narrowing still apply, and
nothing is registered after startup.

---

## Optional injection: `T | None`

Annotate a constructor parameter, a function provider's parameter, a class-body
field or a handler parameter `T | None` (or `Optional[T]`). It resolves to the
visible provider of `T`, or to `None` when there is none:

<!-- docs-contract: run -->
```python
from lauren import LaurenFactory, injectable, module


class SmsGateway:
    """An integration this deployment does not have."""


@injectable()
class Cache:
    pass


@injectable()
class Notifier:
    cache: Cache | None            # a field: injected, never silently skipped

    def __init__(self, sms: SmsGateway | None) -> None:
        self.sms = sms             # no provider is visible: None


@module(providers=[Cache, Notifier])
class AppModule:
    pass


app = LaurenFactory.create(AppModule)
notifier = await app.container.resolve(Notifier)
assert notifier.sms is None
assert isinstance(notifier.cache, Cache)
```

The rules:

- **Ambiguity and scope violations still fail startup.** `T | None` only
  relaxes a *missing* provider. Two visible providers of `T`, or a singleton
  asking for a request-scoped `T`, raise exactly as they do without `| None`;
  the edge takes part in cycle detection whenever a provider exists.
- **Only a provider token is optional.** `str | None`, `A | B | None` and other
  non-provider unions are left exactly as before (a parameter default still
  applies, no default is still an error).
- **A parameter default wins over `None`** when no provider exists
  (`sms: SmsGateway | None = fallback` receives `fallback`).
- **Fields never clobber `__init__`.** An optional field with no provider is set
  to `None` only if `__init__` did not already assign it.
- **Handlers keep their body rules.** `Model | None` where `Model` is a JSON body
  type is still an optional body; DI wins only when `T` is a provider visible
  from the controller's module. A handler parameter whose `T` is neither a body,
  a query value nor a provider is `None`.
- **"Why is it `None`?"** Every optional dependency that found no provider is
  logged at `VERBOSE` level during startup with the consumer, the parameter and
  the reason (`no_provider`, or `not_visible` when it exists in a module the
  consumer cannot see), and appears in `describe_app` as `T | None`.

`Annotated[T | None, Inject("TOKEN")]` and `Annotated[T, Keyed("k")] | None`
work the same way.

---

## Single-flight construction

A singleton is constructed **once**, however many callers resolve it at the
same moment. Without a lifespan (`httpx.ASGITransport`, a server that sends no
lifespan events, `lazy_startup=False`) nothing builds singletons up front, so the
first requests resolve them concurrently; each of them used to run an async
factory and keep its own "singleton". Now the first caller constructs and the
others await the same result.

- A failure reaches every waiter and clears the entry, so a later call retries.
- A cancelled caller never cancels the others: if the *constructing* caller is
  cancelled, one waiter takes over; a cancelled waiter does not stop the build.
- A provider that resolves itself while it is being constructed would wait on
  itself forever, so it raises
  [`CircularDependencyError`](../reference/errors.md) with
  `detail["reason"] == "reentrant_resolution"` instead.
- Request-scoped providers get the same guarantee per request: two concurrent
  resolutions inside one request build one instance.

The cache-hit path is untouched, so steady-state resolution costs nothing extra.
The in-flight table belongs to the app's container and its futures are bound to
the event loop that runs the app, which is already the rule for one app.

---

## `ModuleRef`: dynamic resolution without a global container

When the token is only known at run time (an agent runner chosen per request, a
plug-in picked by name) the temptation is to stash the container in a
module-level variable. That is shared global state, and it bypasses module
visibility. Inject a `ModuleRef` instead:

<!-- docs-contract: fragment -->
```python
# Before: a global service locator (two apps in one process share it)
_container = None

def register_container(container): ...
def resolve_runner(agent_cls):
    return _container.resolve(AgentRunner[agent_cls])   # visibility is not checked
```

<!-- docs-contract: run -->
```python
import asyncio
from typing import Any, Generic, TypeVar

from lauren import LaurenFactory, ModuleRef, injectable, module, use_factory

A = TypeVar("A")


class ResearchAgent: ...
class SupportAgent: ...


class AgentRunner(Generic[A]):
    def __init__(self, agent_cls: type) -> None:
        self.agent_cls = agent_cls


def runner_for(agent_cls: type):
    async def build() -> AgentRunner[Any]:
        await asyncio.sleep(0)
        return AgentRunner(agent_cls)

    return use_factory(provide=AgentRunner[agent_cls], factory=build)


@injectable()
class ChatService:
    def __init__(self, refs: ModuleRef) -> None:
        self._refs = refs          # the reference of the module that declares ChatService

    async def runner_for(self, agent_cls: type) -> AgentRunner[Any]:
        return await self._refs.resolve(AgentRunner[agent_cls])


@module(providers=[ChatService, runner_for(ResearchAgent), runner_for(SupportAgent)])
class ChatModule:
    pass


app = LaurenFactory.create(ChatModule)
chat = await app.container.resolve(ChatService)
runners = await asyncio.gather(*(chat.runner_for(ResearchAgent) for _ in range(5)))
assert all(r is runners[0] for r in runners)        # built once, however many callers raced
assert runners[0].agent_cls is ResearchAgent
```

| Call | Meaning |
|---|---|
| `refs.get(token)` | Synchronous. Returns an **already-constructed singleton** visible from the module. `MissingProviderError` when absent or invisible; `LifecycleViolationError` when the token is not a singleton or has not been constructed yet (before startup, or built lazily and not yet requested). |
| `await refs.resolve(token)` | Any `SINGLETON` or `TRANSIENT` token visible from the module (singletons are single-flight). A `REQUEST` token raises `LifecycleViolationError`: it only exists inside a request. |
| `await refs.create(cls)` | Instantiates an **unregistered** class with its constructor and class-field dependencies resolved through this module. The instance is not cached or registered, `@post_construct` runs, and the dependency plan is compiled once per class and kept on the reference. |
| `refs.strict(False)` | A view that resolves across **every** module — explicit and greppable, for framework and library code. `refs.strict(True)` is the default view. |

Details:

- **One reference per module.** A provider gets the `ModuleRef` of the module
  that declares it; a handler parameter typed `ModuleRef` gets its controller's
  module; app-wide providers (`global_providers`) get an app-wide one that sees
  every provider. Two apps in one process never share a reference.
- **Strict visibility is the default.** A token registered in a module that this
  module does not import (or that was not exported) raises
  `MissingProviderError` naming the module, exactly like constructor injection.
- **Tokens** may be classes, strings, `Token`s, generic aliases such as
  `AgentRunner[X]`, `Annotated[T, Inject(...)]`, `Annotated[T, Keyed(...)]`,
  `list[T]` and `dict[str, T]`.
- **Not a replacement for constructor injection.** Each call filters bindings
  and checks scope; resolve once (in `@post_construct` or on first use) and keep
  the result.

---

## `Lazy[T]`: deferred, memoised

`Lazy[T]` injects a handle instead of the instance. `await lazy.get()` resolves
`T` on first use and returns the same object afterwards (concurrent first calls
share one resolution). A dependency cycle that contains at least one `Lazy`
edge is allowed — nothing is constructed while the consumer is being built:

<!-- docs-contract: run -->
```python
from lauren import LaurenFactory, Lazy, injectable, module


@injectable()
class OrderService:
    def __init__(self, billing: Lazy[BillingService]) -> None:   # BillingService depends on OrderService
        self._billing = billing

    async def checkout(self) -> str:
        billing = await self._billing.get()     # resolved on first use, then memoised
        return billing.charge()


@injectable()
class BillingService:
    def __init__(self, orders: OrderService) -> None:
        self.orders = orders

    def charge(self) -> str:
        return "charged"


@module(providers=[OrderService, BillingService])
class ShopModule:
    pass


app = LaurenFactory.create(ShopModule)
orders = await app.container.resolve(OrderService)
assert await orders.checkout() == "charged"
```

A cycle with **no** `Lazy` edge still raises `CircularDependencyError` at
startup (its hint suggests `Lazy[T]`). `Lazy[T]` is validated like any edge:
`T` must exist, be visible from the consumer's module and respect scope
narrowing (a singleton cannot hold a `Lazy[RequestScoped]`). A `Lazy` held by a
singleton never remembers the request that happened to build it.

## `Factory[T]`: a fresh instance per call

A singleton that needs a fresh short-lived collaborator per job cannot inject a
transient (`DIScopeViolationError`). Inject `Factory[T]` instead:

<!-- docs-contract: run -->
```python
from lauren import Factory, LaurenFactory, Scope, injectable, module


@injectable(scope=Scope.TRANSIENT)
class UnitOfWork:
    pass


@injectable()                                   # a singleton
class JobRunner:
    def __init__(self, uow: Factory[UnitOfWork]) -> None:
        self._uow = uow

    async def run(self) -> UnitOfWork:
        return await self._uow()                # a new UnitOfWork per call


@module(providers=[UnitOfWork, JobRunner])
class JobsModule:
    pass


app = LaurenFactory.create(JobsModule)
runner = await app.container.resolve(JobRunner)
assert await runner.run() is not await runner.run()
```

| | `Lazy[T]` | `Factory[T]` |
|---|---|---|
| Resolves | once, on the first `await .get()` | on every `await factory()` |
| `T` must be | any visible provider (normal scope rules) | **`Scope.TRANSIENT`** |
| In cycle detection | **excluded** — breaks a cycle | included like a normal edge |
| Typing | `Lazy[T].get() -> T` | `Factory[T]() -> T` |

`Factory[T]` of a singleton or request-scoped provider is rejected at startup
with `DIScopeViolationError` (`detail["reason"] == "factory_requires_transient"`)
and a hint: inject `T` directly, or declare it `Scope.TRANSIENT`. `Lazy` and
`Factory` are injected into constructors, function providers and class-body
fields; request-scoped targets wait for a request context that does not exist
yet.

---

## Keyed providers and `dict[str, T]`

`key=` binds a provider under `(token, key)` **instead of** the bare token, so
several implementations of one token coexist and the unkeyed token stays
unambiguous (or explicitly missing):

<!-- docs-contract: run -->
```python
from typing import Annotated

from lauren import Keyed, LaurenFactory, injectable, module, use_value


class PaymentProcessor:
    name = "base"


@injectable(provides=[PaymentProcessor], key="stripe")
class StripeProcessor(PaymentProcessor):
    name = "stripe"


@injectable(provides=[PaymentProcessor], key="paypal")
class PaypalProcessor(PaymentProcessor):
    name = "paypal"


@injectable()
class Checkout:
    def __init__(
        self,
        default: Annotated[PaymentProcessor, Keyed("stripe")],
        processors: dict[str, PaymentProcessor],       # every key, in registration order
    ) -> None:
        self.default = default
        self.processors = processors


@module(providers=[StripeProcessor, PaypalProcessor, Checkout])
class PaymentsModule:
    pass


app = LaurenFactory.create(PaymentsModule)
checkout = await app.container.resolve(Checkout)
assert checkout.default.name == "stripe"
assert list(checkout.processors) == ["stripe", "paypal"]
```

- `Annotated[T, Keyed("k")]` resolves the composite token, mirroring
  `Inject(...)`. It works on constructor parameters, fields and handler
  parameters.
- `dict[str, T]` injects every keyed binding of `T` visible from the consumer, in
  registration order. With no keyed provider it fails startup
  (`MissingProviderError`, `detail["reason"] == "no_keyed_providers"`); a
  *field* typed `dict[str, T]` is injected only when keyed providers exist, so
  an existing `handlers: dict[str, Handler]` field that `__init__` fills keeps
  working.
- A duplicate key for one `T` raises `DuplicateBindingError` at startup
  (`detail["reason"] == "duplicate_key"`).
- Keyed providers never appear in `list[T]`, and a key cannot be combined with
  `multi=True`.
- Custom providers take `key=` too: `use_value(provide=T, value=fake, key="test")`,
  `use_class(..., key=...)`, `use_factory(..., key=...)`. Exporting the bare
  token from a module (`exports=[T]`) exports every keyed provider of it;
  class-based keyed providers are exported by class like any other.
- A keyed provider can still be injected by its own class, and errors name it
  `PaymentProcessor[key='stripe']`.

---

## Startup validation

Everything above is checked in `LaurenFactory.create`, never at the first request:

| Mistake | Error |
|---|---|
| `Lazy[T]` / `Factory[T]` / `Keyed("k")` target missing or invisible | `MissingProviderError` |
| `Factory[T]` of a non-transient `T` | `DIScopeViolationError` |
| `Lazy[T]` of a narrower scope than the consumer | `DIScopeViolationError` |
| A cycle with no `Lazy` edge | `CircularDependencyError` |
| `dict[str, T]` with no keyed provider | `MissingProviderError` |
| The same key twice for one `T` | `DuplicateBindingError` |
| `@injectable(key=...)` without `provides=`, with `multi=True`, or an empty key | `DecoratorUsageError` |
| Two visible providers behind `T \| None` | `ProtocolAmbiguityError` |

Only `ModuleRef` lookups are inherently run-time; they apply the same
visibility and scope rules.

## Not available yet

- **Conditional providers** (`when=Profile(...)` / `when=Setting(...)`): the
  active profile and the validated settings are produced after providers are
  registered, so evaluating a condition before registration needs the
  configuration phase to move first.
- **Request-scoped dynamic resolution** (`ModuleRef.resolve` of a request-scoped
  token, `Factory[RequestScoped]`) needs a request context that does not exist
  yet.

---

## See also

- [Dependency Injection — Complete Reference](dependency-injection.md) — providers, scopes and visibility.
- [Custom Providers](custom-providers.md) — `use_value` / `use_class` / `use_factory` / `use_existing`.
- [Declaring an Injectable](declaring-injectables.md) — `@injectable`, scopes and lifecycle hooks.
- [Testing](testing.md) — `override_provider` replaces a keyed provider too.
