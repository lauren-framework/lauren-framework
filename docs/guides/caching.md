# Stores & Caching

> One async key-value contract — `Store` — underneath every stateful feature:
> sessions, session revocation, the `Cache` service, response caching,
> idempotency keys and locks. Point them all at one backend and they share its
> connection, its key naming and its bounded memory.

Core ships the protocol, a bounded in-process `MemoryStore`, `Lock`, the
session adapters and `StoresModule` (in `lauren.stores`), plus `CacheModule`,
`Cache`, `@cache_response` and `@idempotent` (in `lauren.cache`). Networked
backends — Redis, a database — belong in extension packages, so core keeps
zero third-party dependencies.

---

## Quick start

<!-- docs-contract: run -->
```python
from lauren import LaurenFactory, controller, get, injectable, module, post
from lauren.cache import Cache, CacheModule, cache_response, idempotent
from lauren.stores import MemoryStore, StoresModule
from lauren.testing import TestClient


@injectable()
class Catalog:
    def __init__(self, cache: Cache) -> None:
        self._cache = cache
        self.queries = 0

    async def product(self, pid: int) -> dict:
        async def load() -> dict:              # the expensive part
            self.queries += 1
            return {"id": pid, "name": f"product {pid}"}

        return await self._cache.get_or_set(f"product:{pid}", load, ttl=60, tags=(f"product:{pid}",))


@controller("/catalog")
class CatalogController:
    def __init__(self, catalog: Catalog, cache: Cache) -> None:
        self.catalog, self.cache = catalog, cache
        self.orders = 0

    @get("/products/{pid}")
    @cache_response(ttl=30, tags=lambda ctx: (f"product:{ctx.request.path_params['pid']}",))
    async def product(self, pid: int) -> dict:
        return await self.catalog.product(pid)

    @post("/products/{pid}/rename")
    async def rename(self, pid: int) -> dict:
        await self.cache.invalidate_tags(f"product:{pid}")
        return {"ok": True}

    @post("/orders")
    @idempotent(ttl=24 * 3600)
    async def order(self) -> dict:
        self.orders += 1
        return {"order": self.orders}


@module(
    imports=[StoresModule.for_root(default=MemoryStore(max_entries=50_000)), CacheModule.for_root()],
    providers=[Catalog],
    controllers=[CatalogController],
)
class AppModule:
    pass


app = LaurenFactory.create(AppModule)
with TestClient(app) as client:
    client.get("/catalog/products/1")
    assert "age" in client.get("/catalog/products/1").headers   # served by the response cache
    client.post("/catalog/products/1/rename")                    # tag invalidation
    client.get("/catalog/products/1")
    assert client.resolve(Catalog).queries == 2

    first = client.post("/catalog/orders", headers={"Idempotency-Key": "abc"})
    retry = client.post("/catalog/orders", headers={"Idempotency-Key": "abc"})
    assert first.json() == retry.json() == {"order": 1}
```

---

## The `Store` model

```python
class Store(Protocol):
    async def get(self, key: str) -> bytes | None: ...
    async def set(self, key: str, value: bytes, *, ttl: float | None = None) -> None: ...
    async def delete(self, *keys: str) -> int: ...
    async def exists(self, key: str) -> bool: ...
    async def expire(self, key: str, ttl: float) -> bool: ...
    async def ttl(self, key: str) -> float | None: ...
    async def incr(self, key: str, amount: int = 1, *, ttl: float | None = None) -> int: ...
    async def set_if_absent(self, key: str, value: bytes, *, ttl: float | None = None) -> bool: ...
    async def delete_if_equal(self, key: str, expected: bytes) -> bool: ...
    def namespace(self, prefix: str) -> Store: ...
```

A store may also define `expire_if_equal(key, expected, ttl) -> bool`, which sets a new TTL only when the key holds
`expected`. It is optional, and [renewed locks](#locks) are safer with it.

| Operation | Semantics |
|---|---|
| `get` / `set` / `delete` / `exists` | Bytes values, string keys; `delete` returns how many keys existed. |
| Values | `bytes`; a `bytearray` or `memoryview` is copied. `str`, `int` and everything else raise `TypeError`. |
| `ttl=` | Seconds as a float. `None` means no expiry; `<= 0`, infinity and NaN raise `ValueError`. Any other number is accepted; a backend may cut it to its own maximum, of 100 years or more. |
| `expire` / `ttl` | Set / read the remaining lifetime (`ttl()` is `None` when absent or without expiry). |
| `incr` | Atomic; creates the key at `0`; applies `ttl` **only when it creates the key** — the rate-limit and quota idiom. |
| Counters | Signed 64-bit integers, stored as `str()` writes them. Going past the range, or `incr` of a value like `b"007"` or `b"+1"`, raises `ValueError` and changes nothing. |
| `set_if_absent` | Atomic `SET NX` — locks, idempotency keys, single-flight across processes. |
| `delete_if_equal` | Atomic compare-and-delete — safe lock release. |
| `namespace("cache")` | A cheap view writing `cache:<key>`; views nest and share the parent's capacity and connection. |

There is no `keys()` / `scan()` / `clear()`: bulk invalidation uses generation
counters (see [tags](#tags-without-scanning)), which every backend can implement
without walking its keyspace.

### `MemoryStore`

```python
from lauren.stores import MemoryStore

store = MemoryStore(max_entries=100_000, sweep_interval=60.0)
```

- **Bounded.** `max_entries` is required; the least recently used entries are
  evicted beyond it, whatever the traffic.
- **No leaks from write-once keys.** Expired entries are dropped on read and
  swept in one pass at most every `sweep_interval` seconds.
- **Loop-agnostic.** Every operation is a short synchronous critical section
  under a `threading.Lock` that never awaits, so one store works across event
  loops and worker threads.
- **Test-friendly.** `clock=` takes a zero-argument callable returning seconds
  (`time.monotonic` by default) — see [Testing](#testing).

!!! warning "Namespaces share the bound"
    `max_entries` counts entries across every namespace of a store. If one
    bounded store holds public response-cache entries *and* security state
    (revocation entries, sessions, idempotency records), heavy cache traffic
    can evict the latter. Give security state its own store — for example
    `named={"cache": MemoryStore(max_entries=50_000)}` with
    `CacheModule.for_root(store="cache")` — or a backend that does not evict
    it.

---

## Registering stores — `StoresModule`

```python
from typing import Annotated
from lauren import Inject, injectable, module
from lauren.stores import MemoryStore, Store, StoreRegistry, StoresModule, StoreToken


@module(
    imports=[
        StoresModule.for_root(
            default=MemoryStore(max_entries=200_000),
            named={"local": lambda: MemoryStore(max_entries=1_000)},
        )
    ],
)
class InfraModule:
    pass


@injectable()
class Quotas:
    def __init__(
        self,
        store: Store,                                           # the default store
        local: Annotated[Store, Inject(StoreToken("local"))],   # a named store
        registry: StoreRegistry,                                # registry.get("local")
    ) -> None:
        self._store = store.namespace("quota")

    async def consume(self, user_id: str) -> bool:
        used = await self._store.incr(user_id, ttl=3600)        # window starts on first use
        return used <= 1_000
```

- Stores are registered **globally**: any module can inject them.
- A value may be an instance or a **zero-argument factory**, called once per
  app — several apps built from one module (tests do this) never share a store.
  `default=None` creates a per-app `MemoryStore(max_entries=100_000)`.
- Each store is a lifecycle-managed singleton: a backend's `startup()` /
  `aclose()` (or `@post_construct` / `@pre_destruct`) run at `app.startup()` /
  `app.shutdown()` — before any provider the container constructs starts, and
  after the last one stops, so a service may warm the cache in its own
  `@post_construct`. A bare `use_value(provide=Store, value=...)` registration
  never runs hooks.

### Sessions on the same store

`SessionConfig(store=..., revocation_store=...)` accept any `Store` and adapt it
(`StoreSessionStore`, `StoreRevocationStore`), keyed under `session:` and
`revocation:`. One backend then serves sessions, revocation and the cache:

<!-- docs-contract: fragment -->
```python
store = MemoryStore(max_entries=200_000)

@module(imports=[StoresModule.for_root(default=store), CacheModule.for_root()])
class AppModule: ...

app = LaurenFactory.create(
    AppModule,
    sessions=SessionConfig(secret=SECRET, store=store, revocation_store=store, max_age=3600),
)
```

The backend's lifecycle hooks run once, even though three features use it.

---

## The `Cache` service

Import `CacheModule.for_root()` once and inject `cache: Cache` anywhere.

```python
from lauren.cache import CacheModule

CacheModule.for_root(
    store=None,          # None: the default Store, else a private MemoryStore; "name": a named store
    namespace="cache",   # entries live under "cache:"
    default_ttl=300,     # seconds; None = no expiry
    codec=None,          # None: JSON through the app's encoder
)
```

| Method | What it does |
|---|---|
| `await cache.get(key, type=None)` | The decoded value, or `None` on a miss. |
| `await cache.set(key, value, ttl=..., tags=())` | Encode and store. |
| `await cache.delete(*keys)` | Remove entries. |
| `await cache.get_or_set(key, factory, ttl=..., tags=(), type=None, lock=False, stale_ttl=None)` | Cache-aside with stampede protection. |
| `await cache.invalidate_tags(*tags)` | Evict every entry written under the tags. |
| `cache.typed(T)` | A view whose reads decode into `T`. |

### Typed values

Values are stored as JSON, encoded exactly as a response would be (models,
dataclasses, datetimes …). A hit decodes back to JSON data unless you pass
`type=` — then it is validated into the type, whichever validation backend owns
it (pydantic, msgspec, dataclass, `TypedDict`), including `list[T]`,
`dict[str, T]` and `T | None`:

<!-- docs-contract: fragment -->
```python
product = await cache.get_or_set(f"product:{pid}", lambda: repo.find(pid), ttl=60, type=ProductOut)
products = cache.typed(ProductOut)
same = await products.get(f"product:{pid}")
```

Cached data that no longer validates — the model changed since it was written —
is a miss, so a deploy that changes a schema recomputes instead of failing.

An entry has the names of the fields, not their aliases. `type=` knows both and gives back the model you stored. Some
things are not in the entry, so think twice before you cache such a model:

- **Secrets** (`SecretStr`, `SecretBytes`, `Secret`) are written as asterisks. Reading the entry with `type=` is a miss,
  so the value is computed again each time, and a warning in the log names the class (since 1.17.1; before, the
  asterisks came back as the secret). Leave the secret out of what you cache.
- **Fields with `exclude=True`** are left out. They come back with their default, or, without one, the entry is a miss.
- **Models inside a dataclass or `TypedDict`** come back as dicts, as nothing in these is validated here. A secret
  inside one is a miss too (since 1.17.2), as in a tuple or union (since 1.18).
- **Which member of a union it was** is not in the entry either. If two members have the same field names, or one is a
  `dict[str, str]`, the other one can come back.

### Stampede protection

- **Single-flight (always on).** Concurrent misses for one key in one process
  share one factory call. If the factory raises, every waiter gets the exception
  and nothing is cached.
- **`lock=True`.** Also takes a store lease (`set_if_absent`) so only one
  *process* computes; the others poll for up to `lock_wait` seconds and then
  compute themselves — never a deadlock.
- **`stale_ttl=`.** After `ttl`, the entry is kept `stale_ttl` seconds longer:
  readers get it immediately while one caller refreshes it in the background
  (errors are logged, never raised to readers). The refresh may run after the
  request that triggered it ended, so its factory must not close over
  request-scoped objects.

### Tags without scanning

Every tag has a generation counter. An entry records the generations of its
tags when written; a read compares them and treats any difference as a miss.
`invalidate_tags("catalog")` is one `incr` — no `KEYS`, no `SCAN`, on any
backend. Generations are read *before* the factory runs, so an invalidation
that lands while a value is being computed leaves that value already stale.

### When the store fails

A cache that is down or full costs speed, not the request:

| Call | When the store raises |
|---|---|
| `get` | Returns `None`, a miss |
| `get_or_set` | Calls the factory and returns its value without storing it |
| `@cache_response` | Runs the handler and sends its response without storing it |
| `set`, `delete`, `invalidate_tags` | Raise the store's error |

The last three raise because the old data may still be there: catch the error where
old data is acceptable until its `ttl` ends. An entry whose tags cannot be checked is
a miss. After the first error, the same call does not use the store again, except to
release a lock it holds.

The error is logged with its traceback at most once a minute per `Cache`. Errors of your
factory or handler are raised as always. A store that hangs still costs its
timeout, so give the client of your backend a short one. `@idempotent`
[needs its store](#when-something-goes-wrong).

---

## Response caching — `@cache_response`

```python
from lauren import controller, get
from lauren.cache import cache_response

@controller("/catalog")
class CatalogController:
    @get("/products")
    @cache_response(ttl=30, vary=("accept-language",), tags=("catalog",))
    async def list_products(self, page: int = 1) -> list[ProductOut]: ...

    @get("/me/recommendations")
    @cache_response(ttl=10, key=lambda ctx: ctx.request.state.get("user_id"))   # per user
    async def recommendations(self) -> list[ProductOut]: ...
```

The decorator only attaches metadata; `LaurenFactory.create` compiles it into
the route's **innermost** interceptor. Guards therefore run before every lookup
(an unauthorised request never sees a cached response) and your own
interceptors still observe hits. Routes without the decorator pay nothing.

**The key** is the base URL of the request (scheme, host, port and
`root_path`), the method, the route template, the path parameters, the query
string (parameter order does not matter), the request headers named in `vary`,
and whatever `key(ctx)` returns. A `HEAD` request reads the `GET` entry but
never writes it (its response may have no body). Use `key=` for anything
user-specific; returning `None` from it skips the cache for that request.
`query=("page", "sort")` keys on those parameters only, so a client appending
`?_=<random>` cannot fill the cache with copies.

**Hosts.** Every host has its own entries, so a tenant never gets the response
of another tenant, and nobody can put links to a host of their choice
(`url_for`, `request.host`) into a response that others receive. The host is
the one `request.host` shows, after [`ProxyConfig`](urls-and-proxies.md#trusted-reverse-proxies);
upper and lower case do not matter. A client can send any `Host` header and so
create entries, as with query parameters. [`trusted_hosts`](middlewares.md#trusted-hosts)
refuses unknown hosts, but any port of a known one. `max_entries` bounds a
`MemoryStore`; in Redis, only `ttl` and Redis's own memory limit do.

**Credentialed requests.** A request that carries an `Authorization` header
bypasses the cache — no lookup, no store — unless the entries are per caller
(`key=`, or `vary=("authorization",)`), or you pass `allow_authenticated=True`
to declare that the response is the same for every caller (a catalog behind a
bearer-token guard, say).

**A response is stored only when every rule holds** — anything else is a normal
miss, never an error:

| Rule | Why |
|---|---|
| Method is `GET` or `HEAD` | Unsafe methods are never cached (`@idempotent` exists for them). |
| Status in `statuses` (200, 203, 204, 300, 301, 404, 405, 410) | Heuristically cacheable statuses the handler *returned*; raised errors are never stored. |
| Not streamed | A stream cannot be replayed. |
| No `Set-Cookie` | Never replay one client's cookie to another. |
| `Cache-Control` has no `private` / `no-store` / `no-cache` | The handler said so. |
| `Vary` names only headers in `vary=` (and is never `*`) | The key must cover what the response varies on. |

**On a hit** the status, headers (minus hop-by-hop ones) and body are replayed
with an `Age` header; `debug_header=True` adds `X-Cache: HIT` / `MISS`. Session
cookies are written by the session engine outside the cache, so the current
user's session still rolls. Concurrent misses for one key share one handler run
when the result is storable.

`@cache_response` is the *server-side* cache. It never emits `Cache-Control`;
whatever `Cache-Control`, `ETag` or `Last-Modified` the handler sets is stored
and replayed, so downstream caches and conditional requests see the same
headers on hits. A request's own `Cache-Control: no-cache` is ignored unless you
pass `respect_client_no_cache=True` (otherwise any client could bust the cache at
will). OpenAPI marks cached operations with `x-cache-ttl`.

!!! warning "Per-user data needs `key=`"
    Without `key=`, every caller shares one entry per URL. A cached route that
    injects `session: Session` without `key=` (or `vary` on `cookie` /
    `authorization`) logs a startup warning.

### Cached routes behind a guard

The guard runs before the cache, so nobody gets a response that the guard refuses. But the cache does not know *whom*
the guard let in. If the guard reads a cookie, a session or a header such as `X-API-Key`, all admitted callers share
one entry per URL. If it reads `Authorization`, nothing is cached at all. Say which one you want:

<!-- docs-contract: run -->
```python
from lauren import ExecutionContext, LaurenFactory, controller, get, injectable, module, use_guards
from lauren.cache import CacheModule, cache_response
from lauren.testing import TestClient


@injectable()
class SignedIn:
    async def can_activate(self, ctx: ExecutionContext) -> bool:
        ctx.request.state.user = ctx.request.cookies.get("user")    # verify a real login here
        return ctx.request.state.user is not None


@controller("/account")
@use_guards(SignedIn)
class AccountController:
    @get("/orders")
    @cache_response(ttl=30, key=lambda ctx: ctx.request.state.user)    # one entry per user
    async def orders(self, ctx: ExecutionContext) -> dict:
        return {"orders of": ctx.request.state.user}

    @get("/prices")
    @cache_response(ttl=30, allow_authenticated=True)    # the same for everybody who is signed in
    async def prices(self) -> dict:
        return {"basic": 5}

    @get("/profile")
    @cache_response(ttl=30)    # wrong, and lauren warns at startup
    async def profile(self, ctx: ExecutionContext) -> dict:
        return {"name": ctx.request.state.user}


@module(imports=[CacheModule.for_root()], controllers=[AccountController])
class AccountModule:
    pass


with TestClient(LaurenFactory.create(AccountModule)) as client:

    def fetch(path: str, user: str) -> dict:
        return client.get(path, headers={"cookie": f"user={user}"}).json()

    assert fetch("/account/orders", "ada") == {"orders of": "ada"}
    assert fetch("/account/orders", "bob") == {"orders of": "bob"}
    assert fetch("/account/profile", "ada") == {"name": "ada"}
    assert fetch("/account/profile", "bob") == {"name": "ada"}    # somebody else's profile
    assert client.get("/account/profile").status_code == 403
```

A cached route behind a guard (of the route, its controller, its module or the whole app) that has none of `key=`,
`vary` on a header with credentials (`Cookie`, `Authorization`, `X-API-Key`, `API-Key`, `X-Auth-Token`,
`X-Access-Token`) and `allow_authenticated=True` logs a startup warning. Lauren cannot know which header a guard reads,
what `key=` returns, or whether a middleware does the login instead, so no warning does not mean that the entries are
kept apart.

---

## Idempotency keys — `@idempotent`

Retrying a `POST` must not charge twice. Clients send an `Idempotency-Key`
header; the first request runs the handler and its response is stored; retries
replay it.

```python
from lauren import Json, post
from lauren.cache import idempotent

@post("/payments")
@idempotent(ttl=24 * 3600, scope=lambda ctx: ctx.request.state.get("user_id"))
async def create_payment(self, body: Json[PaymentIn]) -> PaymentOut: ...
```

| Situation | Response |
|---|---|
| No header (`required=True`, the default) | `400`, `code="idempotency_key_missing"` |
| First request with key `K` | Handler runs; a response with status < 500 is stored for `ttl` |
| Same `K`, same payload, finished | Stored response replayed with `Idempotent-Replayed: true` |
| Same `K` while the first request still runs | `409` `ConflictError` with `Retry-After: 1` |
| Same `K`, different payload | `422`, `code="idempotency_key_mismatch"` |
| Same `K`, same payload, not clearly the same caller, another host, or a logout of another session | `422`, `code="idempotency_caller_mismatch"` |
| Same `K`, finished, but the response was streamed or the store rejected it | `409`, `code="idempotency_response_not_stored"` |
| Handler raised, answered 5xx or ran out of time | Nothing stored — the retry runs the handler again |

- The payload fingerprint covers the method, route template, path, query and
  body; the body is read (within `max_body_size`) before the handler runs.
- `scope(ctx)` partitions keys per user or tenant; see below for routes without it.
  lauren uses its result as it is and does not add the host. If user 7 of one tenant is
  somebody else than user 7 of another, return both:
  `scope=lambda ctx: f"{ctx.request.host}:{ctx.request.state.get('user_id')}"`.
- `Set-Cookie` is dropped from stored responses, so a retry gets the body but no
  cookie. A logout is the exception, see [Sessions and retries](#sessions-and-retries).
- The OpenAPI document lists the header and the `400`, `409` and `422` answers.
- After `ttl` (one day by default) the key is forgotten, and a request with it
  runs the handler.
- Several workers need a shared store. A `MemoryStore` belongs to one process
  and evicts old entries when it is full.

### When something goes wrong

- **Streams** (`EventStream`, `Response.stream`, files) are not kept, but lauren
  remembers that the handler ran. A retry gets a `409`
  (`idempotency_response_not_stored`), also when the first stream broke off
  half-way. Offer a `GET` route for the result if clients need it again.
- **Big bodies** are stored whole, with no limit in lauren. When the store
  rejects one, the client still gets its response and a retry gets the same
  `409` as for a stream.
- **Long handlers** keep their key: lauren renews the claim while the handler
  runs. Only code that blocks the event loop for longer than `lock_ttl`
  (default 60 s) prevents that.
- **A process that dies** leaves the key claimed for at most `lock_ttl`. After
  that a retry runs the handler again, since nobody knows how far it got; make
  its steps safe to repeat, or commit them in one transaction.
- **A store that fails before the handler** fails the request, because the
  handler must not run without a claim. **After the handler** the client gets
  its response and the error is logged. If nothing could be stored, retries get
  a `409` until the claim expires, and then the handler runs again.

### Who is the caller?

Callers that lauren can tell apart never get each other's response. Best is a `scope` that returns the id of the user
or tenant: it stays the same when a token is renewed. Without `scope`, or when it returns `None` or an empty
string, the request itself has to show who sent it:

| The request carries | Same key, same payload |
|---|---|
| `Authorization`, `X-API-Key`, `API-Key`, `X-Auth-Token` or `X-Access-Token` | Every value has its own keys |
| A lauren session with an id (any server-side store) | Every session has its own keys |
| Other cookies, without a session or bearer token | Replayed only for the same `Cookie` header, else `422` |
| None of these | All such requests count as one caller; only the key separates them |

Consequences:

- A retry with a renewed token or after a new login counts as another caller, so the handler runs again. `scope`
  avoids that.
- Cookies may identify a user or just count visits. If they changed, the retry is refused rather than answered or run
  a second time.
- The same goes for a retry at another host or `root_path`: the host may name another tenant, or be a second name of
  the same service. The port does not matter. With `scope`, the host does not matter.
- lauren cannot see other credentials, such as a client certificate, a custom header or a token in the query. Such
  routes need `scope`. A route with guards logs a warning the first time a request shows no known credentials.

### Sessions and retries

A replay never contains the session cookie of the first response: whoever gets it would be in that session.

- **Logout.** If the handler called `session.invalidate()` or `session.clear()`, a retry ends its session as well: the
  answer deletes the cookie, and the session is removed from the store or revoked. So a browser that lost the first
  answer is logged out after the retry.
- **`clear()` and then new data** is a logout only if no user is left: lauren looks at `SessionConfig(user_id_key=)`,
  by default `"user_id"`. If the session had no user under that key before either, it counts as ended only when it is
  empty. If you keep the user under another key, set `user_id_key` or log out with `invalidate()`. `clear()` in a
  request without a session, or with an empty one, is not recorded as a logout, so a retry is answered like any other.
- **Another session.** If the retry comes with a session that is still valid and not the one that was ended, it gets
  `422` (`idempotency_caller_mismatch`) and its session stays as it is. This happens when a `scope` covers several
  users, and when somebody logged in again before the retry. With the cookie store and no `revocation_store`, lauren
  knows a session only by its cookie, so a cookie that was renewed or changed in the meantime counts as another
  session too. The client then sends the logout with a new key. A valid `Session` that your own middleware made
  without an `id` gets the `422` always.
- **A key taken out of the session** (`del session["user"]`) is not recognised as a logout. Use `invalidate()`.
- **Login.** A retry gets the body but no session cookie, so the user is not logged in. Do not put `@idempotent` on a
  login route.

---

## Locks

`Lock` is a lease over any store: `set_if_absent` with a random token to
acquire, `delete_if_equal` to release, so a holder whose lease already expired
can never release someone else's lock.

<!-- docs-contract: fragment -->
```python
from lauren.stores import Lock

async with Lock(store, "nightly-report", ttl=300, wait=5):
    await build_report()          # TimeoutError if the lock stayed taken for 5 s
```

### Work that may take longer than the `ttl`

By default the lock ends after `ttl`, even if the holder is still working, and then a second worker can start the same
job. With `renew=True` lauren extends the lock every `ttl / 3` while the block runs:

<!-- docs-contract: fragment -->
```python
async with Lock(store, "nightly-report", ttl=30, renew=True) as lock:
    report = await build_report()
    if lock.lost:
        raise RuntimeError("another worker may have taken over")
    await publish(report)
```

- Renewal ends with the block, also when the block raises or is cancelled. After a crash the lock is free within `ttl`,
  so a short `ttl` is fine.
- A block shorter than `ttl / 3` makes no extra store calls.
- A lock can still be lost: when the store is unreachable or the event loop is blocked for `ttl`, or when the store
  drops the key. Lauren then logs a warning and sets `lock.lost`, but does not stop your code. Check `lock.lost` before
  each step that must not happen twice. It makes no store call, and after the block it says whether the lock was held to
  the end. `lost` also works without `renew=True`.
- `renew=True` is opt-in because without it `ttl` also limits a holder that hangs. A renewed lock stays taken for as
  long as its holder hangs, so give the work itself a time limit, for example with `asyncio.timeout()`. With `acquire()`
  instead of `async with`, renewal runs until `release()`.
- Renewing is one atomic step when the store has `expire_if_equal`, as `MemoryStore` does. With other stores it is `get`
  and then `expire`. If the lock changes hands between the two calls, the new holder's remaining time is set to `ttl`
  once; the lock itself stays with the new holder.

The same two primitives give other features a distributed lock. A scheduler's
single-runner lock (`acquire(key, *, ttl) -> bool`, `release(key)`), for
example, plugs into any store like this:

<!-- docs-contract: fragment -->
```python
import secrets

class StoreBackedLock:
    def __init__(self, store: Store) -> None:
        self._store = store.namespace("locks")
        self._tokens: dict[str, bytes] = {}

    async def acquire(self, key: str, *, ttl: float) -> bool:
        token = secrets.token_hex(16).encode()
        if await self._store.set_if_absent(key, token, ttl=ttl):
            self._tokens[key] = token
            return True
        return False

    async def release(self, key: str) -> None:
        token = self._tokens.pop(key, None)
        if token is not None:
            await self._store.delete_if_equal(key, token)
```

---

## Several workers

`MemoryStore` lives in one process. With several workers, give every feature a
shared backend: implement `Store` over Redis (or use an extension package that
does) and pass it to `StoresModule.for_root(default=...)`. Implement
`namespace()` by returning `PrefixedStore(self, prefix)` and prove the backend
with the [contract suite](#testing).

Keep the clocks of the workers synchronised, for example with NTP. A `ttl` runs on the backend's clock, but
`stale_ttl` and the `Age` header compare the times of different workers: one whose clock is ahead refreshes
entries too early.

<!-- docs-contract: fragment -->
```python
import redis.asyncio as redis
from lauren.stores import PrefixedStore


class RedisStore:
    def __init__(self, url: str) -> None:
        self._url = url
        self._r: redis.Redis | None = None

    async def startup(self) -> None:              # run by StoresModule at app.startup()
        # Waits for a free connection under load; the default pool raises an error.
        self._r = redis.Redis.from_pool(redis.BlockingConnectionPool.from_url(self._url))

    async def aclose(self) -> None:               # run at app.shutdown()
        await self._r.aclose()

    async def get(self, key: str) -> bytes | None:
        return await self._r.get(key)

    async def set_if_absent(self, key: str, value: bytes, *, ttl: float | None = None) -> bool:
        return bool(await self._r.set(key, value, nx=True, px=int(ttl * 1000) if ttl else None))

    # … set / delete / exists / expire / ttl / incr (a Lua script: the TTL applies only to
    #   a new key) / delete_if_equal (a Lua compare-and-delete) …
    #   optional: expire_if_equal (a Lua compare-and-pexpire), for atomic lock renewal

    def namespace(self, prefix: str) -> PrefixedStore:
        return PrefixedStore(self, prefix)
```

---

## Testing

Inject a fake clock instead of sleeping:

<!-- docs-contract: run -->
```python
import asyncio

from lauren.cache import Cache
from lauren.stores import MemoryStore


class ManualClock:
    def __init__(self) -> None:
        self.now = 0.0

    def __call__(self) -> float:
        return self.now


async def entries_expire() -> None:
    clock = ManualClock()
    cache = Cache(MemoryStore(max_entries=100, clock=clock), clock=clock)
    await cache.set("greeting", "hi", ttl=10)
    clock.now += 11
    assert await cache.get("greeting") is None


asyncio.run(entries_expire())
```

`CacheModule.for_root(clock=...)` and `MemoryStore(clock=...)` do the same for a
whole app (the `Age` header and stale-while-revalidate use the cache's clock).
Swap the cache or a store in a test with provider overrides:
`Test.create_testing_module(AppModule).override_provider(Cache).use_value(fake).compile()`.

A store backend proves it implements the protocol with the shared contract
suite:

<!-- docs-contract: fragment -->
```python
import pytest
from lauren.testing.store_contract import STORE_CONTRACT_CHECKS, run_store_contract

@pytest.mark.parametrize("check", STORE_CONTRACT_CHECKS)
async def test_my_store_contract(check: str) -> None:
    clock = ManualClock()
    await run_store_contract(lambda: MyStore(clock=clock), advance=clock.advance, checks=[check])
```

`advance(seconds)` may be async — a networked backend can pass `asyncio.sleep`
with short TTLs. Without it the expiry checks are skipped.

Later lauren versions can add checks. A failure says which rule is broken and what
the store did instead. To postpone one, leave its name out of `checks=`.

---

## What fails at startup

| Mistake | Error |
|---|---|
| `@cache_response` / `@idempotent` on a route but no `CacheModule` (or `Cache` provider) | `StartupError`, `reason="cache_module_missing"` |
| `@cache_response` used bare, without `ttl`, with an unsafe method, stacked, or together with `@idempotent` | `DecoratorUsageError` |
| `MemoryStore(max_entries=0)` | `ValueError` at construction |
| `CacheModule.for_root(store="name")` naming an unregistered store | `StartupError`, `reason="invalid_store"` |
| Two different `CacheModule.for_root(...)` modules | `StartupError`, `reason="conflicting_cache_options"` |
| Two default stores, or one name registered twice | `StartupError`, `reason="duplicate_store_name"` |

---

## Non-goals

- **Method caching by decorator** (`@cached` on service methods). It would need
  the container to wrap methods at construction — decorators in Lauren never
  wrap. `Cache.get_or_set` is the explicit alternative.
- **A pickle codec.** Values cross process boundaries; JSON is the default and a
  custom `CacheCodec` is an explicit choice.
- **Downstream cache semantics.** `Cache-Control`, `ETag` and conditional
  requests are a separate concern; `@cache_response` only caches server-side.
