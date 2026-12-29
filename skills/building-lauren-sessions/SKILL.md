---
name: building-lauren-sessions
description: Adds signed-cookie sessions to a Lauren app. Covers sessions=SessionConfig(...), session: Session injection, request.state.session, SessionStore backends (InMemorySessionStore, SignedCookieSessionStore, Redis), secure cookie defaults, regenerate_id()/invalidate(), rolling/idle expiry, secret rotation, and the SessionConfigError startup checks. Use when persisting per-client state across requests (carts, flash messages, the authenticated user id).
---

> Use `codemap find "SymbolName"` to locate any symbol before reading — it gives
> exact file + line range and is faster than grep across the whole repo.


# Lauren Sessions

## Enable sessions

Pass a `SessionConfig` to the factory. The cookie is HMAC-signed; `secret` is
required. Unsafe config fails at startup.

```python
from lauren import LaurenFactory, SessionConfig, InMemorySessionStore

app = LaurenFactory.create(
    AppModule,
    sessions=SessionConfig(
        secret="a-long-random-secret",     # str | bytes | list[...] for rotation
        store=InMemorySessionStore(),       # default if omitted
        max_age=1_209_600,                  # 14 days
        same_site="lax",                    # "lax" | "strict" | "none"
        secure=True, http_only=True,        # secure-by-default
        rolling=False,                      # slide the window on each request
    ),
)
```

The `Lauren` imperative app takes the same `sessions=` kwarg.

## Use the session in a handler

Declare `session: Session`. Lauren injects it at compile time (like
`request: Request`), at zero per-request cost. `request.state.session` is the
non-injected equivalent for middleware/guards.

```python
from lauren import Session, controller, get, post
from lauren.extractors import Json

@controller("/account")
class AccountController:
    @get("/visits")
    async def visits(self, session: Session) -> dict:
        session["visits"] = session.get("visits", 0) + 1   # marks modified → persisted
        return {"visits": session["visits"]}

    @post("/login")
    async def login(self, session: Session, body: Json[Credentials]) -> dict:
        session.regenerate_id()        # session-fixation defence at login
        session["user_id"] = "u-42"
        return {"ok": True}

    @post("/logout")
    async def logout(self, session: Session) -> dict:
        session.invalidate()           # drop server row + expire cookie
        return {"ok": True}
```

`Session` is a `MutableMapping`: `session[k]`, `get`, `setdefault`, `pop`,
`update`, `clear`, `in`, `len`, `as_dict()`. Identity: `id`, `is_new`,
`is_modified`, `is_invalidated`.

## Persistence is dirty-tracked

The session is written back and the cookie re-issued **only** when it is
new-with-content, modified, regenerated, invalidated, or (under `rolling=True`)
refreshed. A pure read costs no store write and no `Set-Cookie`.

Changing a value in place is not a modification: `session["cart"].append(x)` alone is lost,
and a warning is logged. Call `session.mark_modified()` afterwards.

## Choose a store

| Store | Use |
|---|---|
| `InMemorySessionStore` | Dev / single-worker. Process-local, bounded (`max_entries`, expired sessions swept). |
| `SignedCookieSessionStore(max_bytes=4096)` | Stateless — payload lives in the (signed, not encrypted) cookie. No confidential data; small payloads only. |
| Custom `SessionStore` (Redis/DB) | Multi-worker production. |

A Redis store implements the Protocol and uses lifecycle hooks for the pool:

```python
from typing import Any, ClassVar
import json
import secrets

import redis.asyncio as redis

from lauren import post_construct, pre_destruct


class RedisSessionStore:
    requires_secret: ClassVar[bool] = True
    client_side: ClassVar[bool] = False

    def __init__(self, url: str = "redis://localhost:6379/0", max_connections: int = 50) -> None:
        self._url = url
        self._max_connections = max_connections
        self._r: redis.Redis | None = None

    @post_construct
    async def connect(self) -> None:          # runs at app.startup()
        # Under load, commands wait for a free connection. The default pool raises instead.
        pool = redis.BlockingConnectionPool.from_url(self._url, max_connections=self._max_connections)
        self._r = redis.Redis.from_pool(pool)
        await self._r.ping()

    @pre_destruct
    async def close(self) -> None:            # runs at app.shutdown()
        if self._r is not None:
            await self._r.aclose()

    def new_id(self) -> str:
        return secrets.token_urlsafe(32)

    async def load(self, session_id: str) -> dict[str, Any] | None:
        raw = await self._r.get(f"sess:{session_id}")
        try:
            return json.loads(raw) if raw else None
        except ValueError:
            return None                       # any error means "not reachable": a 503 every time

    async def save(self, session_id: str, data: dict[str, Any], *, max_age: int | None) -> None:
        await self._r.set(f"sess:{session_id}", json.dumps(data), ex=max_age or None)

    async def delete(self, session_id: str) -> None:
        await self._r.delete(f"sess:{session_id}")


app = LaurenFactory.create(AppModule, sessions=SessionConfig(secret=SECRET, store=RedisSessionStore()))
```

Keep the `BlockingConnectionPool`: since redis-py 8, the pool of `redis.from_url` raises an
error when 100 commands already run. A `Store` over Redis (see the `redis-caching` skill)
also works as `store=` and can serve the cache as well.

The store is registered as a global provider, so a service can inject
`store: SessionStore` directly (e.g. to revoke a session).

## Configuration (startup-validated)

`SessionConfigError` (a `StartupError`) is raised by `LaurenFactory.create` when:

- `same_site="none"` without `secure=True`;
- a `__Host-` cookie without `secure=True` / `path="/"` / `domain=None`, or a
  `__Secure-` cookie without `secure=True`;
- `secret` is empty (the cookie is always signed);
- `max_age` / `idle_timeout` / `load_timeout` is non-positive;
- a handler injects `Session` but `sessions=` was never passed.

Rotate secrets without logging everyone out: `secret=[new_key, old_key]` — the
first signs, all verify.

## Test sessions

A lifespan-managed `TestClient` keeps a cookie jar — no hand-threading:

```python
from lauren.testing import TestClient

with TestClient(app) as client:              # app built with sessions=SessionConfig(...)
    client.get("/account/visits")
    assert client.get("/account/visits").json()["visits"] == 2   # cookie replayed
    client.set_session({"user_id": "u-42"})  # signed by the app's own session engine
    other = client.new_session()             # second browser, empty jar
```

`secure=True` (the default) works on the default `http://testserver`. A bare
`TestClient(app)` (no `with`) does not store `Set-Cookie` unless
`persist_cookies=True` (1.x behaviour).

## Test a store of your own

```python fragment
import asyncio
from lauren.testing.sessions_contract import run_session_store_contract

store = RedisSessionStore("redis://localhost:6379/0")
await store.connect()
await run_session_store_contract(lambda: store, advance=asyncio.sleep)
```

`run_revocation_store_contract` does the same for a `RevocationStore`.

## Key points

- **Store plain JSON data with string keys.** The default in-memory store keeps any
  object, every other store fails on a `date` and turns tuples into lists. Use
  `InMemorySessionStore(strict=True)` in development and tests to notice.
- **A failing store is a 503, not a logout.** Every use of the session raises
  `SessionUnavailableError`; routes that do not use it answer as usual. Never
  catch it to treat the visitor as anonymous.
- **A store that hangs delays every request with a session cookie**, also on routes that do
  not use the session. `SessionConfig(load_timeout=2.0)` limits the wait (use 1 second or more).
  It does not limit saving: set the timeout of the store's client too.
- Always call `session.regenerate_id()` at login / privilege change (fixation).
- `invalidate()` truly revokes a server-side session; a `SignedCookieSessionStore`
  cannot be revoked server-side (logout relies on the browser dropping the cookie).
- The cookie store is **signed, not encrypted** — the client can read it.
- Sessions are state, not authentication: gate routes with a guard that reads the
  session and populates `request.state.user`.
- Never hand a live `Session` to `BackgroundTasks.add_task` — capture
  `session.as_dict()` or specific values (it is request-scoped).
