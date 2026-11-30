---
name: building-lauren-services
description: Writes Lauren injectable services, configures DI scopes, wires lifecycle hooks, and uses custom providers (Token, use_value, use_class, use_factory, use_existing). Also covers optional injection (T | None), ModuleRef for runtime resolution, Lazy[T] to break cycles, Factory[T], and keyed strategy registries (key=, Keyed, dict[str, T]). Use when adding a service, repository, or DI provider to a Lauren module.
---

> Use `codemap find "SymbolName"` to locate any symbol before reading — it gives
> exact file + line range and is faster than grep across the whole repo.


# Lauren Services & Dependency Injection

## Injectable service

```python
from lauren import injectable, post_construct, pre_destruct
from lauren.types import Scope

@injectable()
class UsersService:
    def __init__(self, repo: UserRepository, cfg: ConfigService) -> None:
        self._repo = repo
        self._cfg = cfg

    @post_construct
    async def on_init(self) -> None:
        # Called after DI construction, before first request
        await self._repo.connect()

    @pre_destruct
    async def on_shutdown(self) -> None:
        await self._repo.disconnect()

    async def find_all(self) -> list[User]:
        return await self._repo.list()
```

Register in a module:

```python
@module(
    controllers=[UsersController],
    providers=[UsersService, UserRepository, ConfigService],
    exports=[UsersService],   # expose to other modules
)
class UsersModule:
    pass
```

## Scopes

```python
from lauren.types import Scope

@injectable(scope=Scope.SINGLETON)   # default — one instance for app lifetime
class DatabaseService: ...

@injectable(scope=Scope.REQUEST)     # new instance per HTTP request
class TransactionService: ...

@injectable(scope=Scope.TRANSIENT)   # new instance every time it's resolved
class IdGenerator: ...
```

**Scope rule**: A `SINGLETON` cannot depend on a `REQUEST`-scoped provider — raises `DIScopeViolationError` at startup. `REQUEST` can depend on `SINGLETON`.

## Lifecycle hooks

| Decorator | When | Sync or async |
|---|---|---|
| `@post_construct` | After construction, before first request | Both |
| `@pre_destruct` | On shutdown, reverse topological order | Both |

Hooks are called in topological order (dependencies first for `@post_construct`, last for `@pre_destruct`).
Plain `def` lifecycle hooks are offloaded to a worker thread, so blocking sync
cleanup no longer freezes the event loop during startup or shutdown. Keep them
bounded anyway — they still delay readiness and teardown completion.

## Injectable function (factory provider)

```python
from lauren import injectable

@injectable()
def make_http_client(cfg: ConfigService) -> httpx.AsyncClient:
    return httpx.AsyncClient(base_url=cfg.api_url)

# Consumer:
class SomeService:
    def __init__(self, client: Depends[make_http_client]) -> None:
        self._client = client
```

The function itself is the DI token — reference it with `Depends[make_http_client]`.

## Class-body field injection

```python
from lauren.types import Depends

@injectable()
class OrderService:
    # Resolved by DI at construction — no __init__ needed
    repo: Depends[OrderRepository]
    cfg: Depends[ConfigService]

    async def create(self, data: CreateOrderDto) -> Order:
        ...
```

## Custom providers

See [custom-providers.md](custom-providers.md) for `Token`, `use_value`, `use_class`, `use_factory`, `use_existing`, and `Inject`.

Quick example — override a service for testing:

```python
from lauren import use_value

fake_svc = FakeUsersService()

@module(providers=[use_value(provide=UsersService, value=fake_svc)])
class TestModule:
    pass
```

## Advanced injection

Prefer constructor injection; use these when the graph needs them (full guide: `docs/guides/advanced-di.md`).

```python
from typing import Annotated

from lauren import Factory, Keyed, Lazy, ModuleRef, Scope, injectable


# Optional: `T | None` is the visible provider of T, or None. Fields too.
@injectable()
class Notifier:
    cache: Cache | None

    def __init__(self, sms: SmsGateway | None) -> None:
        self._sms = sms


# Break a provider cycle with ONE Lazy edge; resolve on first use.
@injectable()
class OrderService:
    def __init__(self, billing: Lazy[BillingService]) -> None:   # BillingService needs OrderService
        self._billing = billing

    async def checkout(self, order: Order) -> None:
        billing = await self._billing.get()          # memoised
        await billing.charge(order)


# A singleton that needs a fresh short-lived collaborator per job.
@injectable(scope=Scope.TRANSIENT)
class UnitOfWork: ...


@injectable()
class JobRunner:
    def __init__(self, uow: Factory[UnitOfWork]) -> None:
        self._uow = uow

    async def run(self) -> None:
        uow = await self._uow()                      # a new UnitOfWork per call


# A strategy registry: key= binds under (token, key) instead of the bare token.
@injectable(provides=[PaymentProcessor], key="stripe")
class StripeProcessor: ...


@injectable()
class Checkout:
    def __init__(
        self,
        default: Annotated[PaymentProcessor, Keyed("stripe")],
        processors: dict[str, PaymentProcessor],     # {"stripe": ..., "paypal": ...}
    ) -> None:
        self._processors = processors


# The token is only known at runtime: ModuleRef, never a global container.
@injectable()
class ChatService:
    def __init__(self, refs: ModuleRef) -> None:
        self._refs = refs

    async def runner_for(self, agent_cls: type):
        return await self._refs.resolve(AgentRunner[agent_cls])   # module visibility enforced
```

- `ModuleRef`: `refs.get(token)` (built singleton, sync), `await refs.resolve(token)` (singleton or transient), `await refs.create(cls)` (unregistered class), `refs.strict(False)` (all modules).
- A cycle with no `Lazy` edge still fails startup; `Factory[T]` needs a `Scope.TRANSIENT` `T`; a duplicate key raises `DuplicateBindingError`.
- Singletons are built once even when many requests race to resolve them.
- Conditional providers (`when=Profile(...)`) and request-scoped `ModuleRef.resolve` are not available yet.

## Common mistakes

- Not listing a provider in `providers=[]` → `MissingProviderError` at startup.
- `SINGLETON` depending on `REQUEST` → `DIScopeViolationError` at startup.
- Calling `await LaurenFactory.create()` — it is **synchronous**, not async.
- Reading env vars at import time (before `load_dotenv()`) — read in `__init__` or `@post_construct`.
- Storing `app.container` in a module-level global to resolve providers dynamically — inject `ModuleRef` instead.
- `Factory[T]` of a singleton `T` — every call returns the same object; inject `T` directly.
