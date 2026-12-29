# Sessions

Persist per-client state across requests — a shopping cart, a CSRF token, a
flash message, or the authenticated user id — behind a signed cookie. Lauren's
sessions are **first-class and secure by default**: one factory kwarg enables
them, handlers receive a mutable `session: Session`, and any unsafe
configuration fails inside `LaurenFactory.create(...)`, never at runtime.

---

## Minimal example

```python
from lauren import LaurenFactory, SessionConfig, Session, controller, get, post, module

@controller("/account")
class AccountController:
    @get("/visits")
    async def visits(self, session: Session) -> dict:
        session["visits"] = session.get("visits", 0) + 1   # marks the session modified
        return {"visits": session["visits"]}

@module(controllers=[AccountController])
class AppModule:
    pass

app = LaurenFactory.create(
    AppModule,
    sessions=SessionConfig(secret="a-long-random-secret"),
)
```

Declare `session: Session` as a handler parameter. Lauren detects this at
compile time — exactly like `request: Request` or `tasks: BackgroundTasks` — and
injects a per-request session at **zero per-request reflection cost**. The
session engine loads it from the cookie before your handler runs and persists it
(setting the `Set-Cookie` header) after the response is built.

The same value is available as `request.state.session` for middleware, guards,
and interceptors that hold only a `Request`.

---

## SessionConfig

`SessionConfig` is the single declaration point, passed as the `sessions=` kwarg
to `LaurenFactory.create` (or the `Lauren(sessions=...)` constructor).

| Field | Type | Default | Purpose |
|---|---|---|---|
| `secret` | `str \| bytes \| Secret[...] \| Sequence[...]` | `None` | HMAC signing key(s). **Required.** A list rotates keys (first signs, all verify). A [`Secret`](configuration.md#secrets) from typed configuration is unwrapped internally. |
| `store` | `SessionStore` | `InMemorySessionStore()` | Backend (see [Stores](#stores)). |
| `cookie_name` | `str` | `"lauren_session"` | Cookie name. `__Host-`/`__Secure-` prefixes are validated. |
| `max_age` | `int \| None` | `1209600` | Absolute cookie lifetime + server TTL, in seconds (14 days). |
| `idle_timeout` | `int \| None` | `None` | Optional sliding server-side TTL. |
| `rolling` | `bool` | `False` | Re-issue the cookie (slide the window) on every request. |
| `path` | `str` | `"/"` | Cookie `Path`. |
| `domain` | `str \| None` | `None` | Cookie `Domain`. |
| `secure` | `bool` | `True` | `Secure` attribute (HTTPS only). |
| `http_only` | `bool` | `True` | `HttpOnly` attribute (no JS access). |
| `same_site` | `str` | `"lax"` | `"lax"`, `"strict"`, or `"none"`. |
| `serializer` | `SessionSerializer` | JSON | Payload codec for the cookie store. |
| `revocation_store` | `RevocationStore \| None` | `None` | Opt in to [revocation](#revocation) (deny-list + per-user cutoff). |
| `user_id_key` | `str` | `"user_id"` | Session key holding the user id, for per-user revocation. |
| `load_timeout` | `float \| None` | `None` | The most seconds a request [waits for its session](#limit-the-wait-for-a-slow-store). |

`autoload=` is deprecated: it never had an effect, and setting it emits a `DeprecationWarning`. Leave it out.

Validation runs at startup and raises [`SessionConfigError`](#what-fails-at-startup):

- `same_site="none"` requires `secure=True`.
- A `__Host-` cookie requires `secure=True`, `path="/"`, and `domain=None`; a
  `__Secure-` cookie requires `secure=True`.
- `secret` must be non-empty (the cookie is always signed).
- `max_age` / `idle_timeout` / `load_timeout` must be positive or `None`.

---

## The Session object

`Session` is a mutable `MutableMapping[str, Any]` — use it like a `dict`:

```python
session["cart"] = ["book", "pen"]
items = session.get("cart", [])
session.setdefault("seen", 0)
session.pop("flash", None)
del session["temp"]
session.update(theme="dark")
"cart" in session
len(session)
session.as_dict()          # a shallow copy
```

It also carries identity and lifecycle:

| Member | Meaning |
|---|---|
| `session.id` | Opaque server-side id (`""` for the cookie store before first save). |
| `session.is_new` | `True` when no valid session cookie was presented. |
| `session.is_modified` | `True` after any mutation, regeneration, or invalidation. |
| `session.mark_modified()` | Save the session, for a value you [changed in place](#pay-for-what-you-touch-persistence). |
| `session.is_invalidated` | `True` after `invalidate()`. |
| `session.regenerate_id()` | Issue a fresh id, keeping the data — see [Login / logout](#login-logout-and-session-fixation). |
| `session.invalidate()` | Clear the session, delete the server row, expire the cookie. |

### Pay-for-what-you-touch persistence

Persistence is **dirty-tracked**. The engine writes to the store and re-emits the
cookie only when the session is new-with-content, modified, regenerated,
invalidated, or (under `rolling=True`) refreshed. A handler that only *reads* the
session costs no store write and emits no `Set-Cookie`:

```python
@get("/whoami")
async def whoami(self, session: Session) -> dict:
    return {"user": session.get("user_id")}   # pure read → no Set-Cookie
```

Changing a value **in place** does not count as a modification, so it is lost, whatever the store.
Call `mark_modified()` to save it:

<!-- docs-contract: fragment -->
```python
session["cart"].append(item)     # not saved on its own
session.mark_modified()          # saved
```

When a request loses such a change, lauren logs a warning, once per name. It names the key, never the
value. It notices changes in plain dicts, lists, tuples and sets, not in your own objects;
`mark_modified()` saves those too. Assigning the value again (`session["cart"] = session["cart"]`) also works.

`mark_modified()` does nothing after `invalidate()`. On a new, empty session, a server-side store
saves it and the visitor gets a cookie; the cookie store sends none until there is data.

With `rolling=True` every request saves the session, so nothing is lost.

---

## Stores

A `SessionStore` is the pluggable backend. Two ship in core; production
multi-worker deployments implement the Protocol over Redis or a database.

```python
class SessionStore(Protocol):
    requires_secret: ClassVar[bool]
    client_side: ClassVar[bool]
    async def load(self, session_id: str) -> dict | None: ...
    async def save(self, session_id: str, data: dict, *, max_age: int | None) -> None: ...
    async def delete(self, session_id: str) -> None: ...
    def new_id(self) -> str: ...
```

### `InMemorySessionStore`

The default: process-local and **bounded**. Sessions expire after `max_age`
(checked on load and swept proactively, so a session written once and never
revisited — an anonymous visitor, a bot — does not linger), and at most
`max_entries` (default 100 000) are kept, least recently used dropped first.
`InMemorySessionStore(max_entries=..., sweep_interval=60.0, clock=None, strict=False)`; the
`clock` exists for tests. Fine for development and single-worker deployments —
**not** for multi-worker production (each worker has its own map).

It keeps your objects as they are. Every other store **serializes** the session, so some code works
only until you change the store. With `strict=True` the in-memory store serializes too, and you
notice in development and tests:

| Value in the session | Default | `strict=True`, a shared store or the cookie store |
|---|---|---|
| `date`, `set`, `bytes`, your own object | Kept | `TypeError` that names the place, so a `500` |
| Dict with keys of different types, such as `1` and `"a"` | Kept | `TypeError` that names the place, so a `500` |
| `(1, 2)` | A tuple | A list |
| `{1: "a"}` | Key `1` | Key `"1"` |
| Order of dict keys | Kept | Sorted |

```python
from lauren import InMemorySessionStore, SessionConfig

sessions = SessionConfig(secret="…", store=InMemorySessionStore(strict=True))
```

The table is for the default JSON serializer. With a `serializer` of your own in the
`SessionConfig`, `strict=True` uses that one.

### `SignedCookieSessionStore`

Stateless: there is no server-side row. The whole session payload is serialised,
signed, and stored **in the cookie**. Great when you have no shared store and the
payload is small.

```python
from lauren import SignedCookieSessionStore

app = LaurenFactory.create(
    AppModule,
    sessions=SessionConfig(secret="…", store=SignedCookieSessionStore(max_bytes=4096)),
)
```

!!! warning "Signed, not encrypted"
    The cookie is **tamper-proof** (a client cannot forge it without the secret)
    but **not encrypted** — the client can read it. Never put confidential data
    in the cookie store, and keep payloads small (`max_bytes`, default 4 KB; an
    over-size payload raises `ValueError`).

### Any `Store`

`SessionConfig(store=...)` (and `revocation_store=`) also accept any key-value
[`Store`](caching.md) — the in-core `MemoryStore` or a networked backend — and
adapt it with `StoreSessionStore` (payloads JSON-serialised under `session:`,
expiring with `max_age`) or `StoreRevocationStore`. One backend then serves
sessions, revocation and the cache side by side:

```python
from lauren import LaurenFactory, SessionConfig
from lauren.stores import MemoryStore

store = MemoryStore(max_entries=200_000)
app = LaurenFactory.create(
    AppModule,
    sessions=SessionConfig(secret=SECRET, store=store, revocation_store=store, max_age=3600),
)
```

### A Redis backend (recipe)

Implement the same Protocol and pass an **instance** via
`SessionConfig(store=...)`. Lauren registers that instance as a
lifecycle-managed singleton, so its hooks run with the app: `@post_construct`
at `app.startup()` and `@pre_destruct` at `app.shutdown()` (a store without
those markers may define `async def startup(self)` / `async def aclose(self)`
instead). Open the connection there:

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

The pool matters: since redis-py 8, the one `redis.from_url` creates raises
`MaxConnectionsError` when 100 commands already run, and those requests get a `500`.
`BlockingConnectionPool` waits up to 20 seconds for a free connection (`timeout=`).

Write a store of your own? [Test it](#testing-a-store-of-your-own) with lauren's contract suite.

The same rule applies to `revocation_store=`. Each object's hooks run once, even
if you also register it elsewhere. (A plain `use_value(provide=..., value=...)`
registration still never runs hooks.)

Because the store is registered as a global provider, any service can inject
`store: SessionStore` directly — for example an admin endpoint that revokes a
user's session.

### When a store fails

While the session store or the revocation store cannot be reached, nobody knows whether a cookie is still
valid. lauren then logs nobody in and nobody out:

| Situation | The client gets |
|---|---|
| The route does not use the session | The normal response; the cookie stays |
| A handler declares `session: Session`, or a guard or middleware reads `request.state.session` | `503` (`session_unavailable`); a handler that declares it does not run |
| A changed session cannot be saved | `503`, although the handler has run |
| `rolling=True` cannot renew the lifetime of an unchanged session | The normal response, without a new cookie |
| A logout (`invalidate()`, `clear()`) cannot end the session | `503`; the cookie stays, so the client can try again |
| `session.regenerate_id()` cannot save the new session or end the old one | `503`; the cookie stays |

Every use of such a session raises `SessionUnavailableError`, also `bool(session)`, `"key" in session` and
`session.is_new`. Only `repr(session)` works. The cause is in the log, at most once a minute for each kind of failure,
and never in the response.

A global middleware that reads the session, for example to log the user, turns every route into a `503` for
visitors with a cookie. Let it catch `SessionUnavailableError` and log "unknown" instead. The same goes for an exception
handler that reads the session: an error in a handler is a `500`. Never treat such a visitor as logged out.

If a route with `@idempotent` changes the session and that cannot be saved, the client gets a `503`, but the handler's
response is stored. A retry with the same key gets that response, and the change to the session is missing. A retried
logout does end the session.

A `503` does not say whether the store carried out the last step: a connection can break after it. So data may have been
saved, and after a failed logout or `regenerate_id()` the old session may have ended. The visitor then has to log in
again. The reverse does not happen: a logout that was answered normally is done, and no later request brings the
session back. With a store of your own, this has the limits described
[below](#a-logout-while-other-requests-are-running).

A stored session that the serializer cannot decode counts as an invalid cookie: the visitor gets a new session
and has to log in again. If your serializer needs a service, for example for a key, let its connection
and timeout errors through, or raise your own error `from` them. They then give a `503`. Any other error, such as
"too many requests" from a key service, counts as undecodable unless you raise `SessionUnavailableError` for it. In a
session store of your own, return `None` from `load` for data you cannot decode: any error it raises is a `503`.

### Limit the wait for a slow store

The session is loaded for every request with a session cookie, before the route is known. So a store that hangs delays
all of these, also those to routes that do not use the session, until its client gives up. `load_timeout` limits that:

```python
sessions = SessionConfig(secret=SECRET, store=RedisSessionStore(), load_timeout=2.0)
```

After that many seconds the request goes on [as if the store were down](#when-a-store-fails): routes that do not use the
session answer, everything that uses it gets a `503`, and the cookie stays. The log says "could not load a session within
load_timeout". Without the option, or with `None`, there is no limit.

**Use 1 second or more.** With a shorter limit, a brief pause of the store or of your own process turns into `503`s for
visitors whose session is fine.

It does not replace the timeout of the store's client (`socket_timeout=` in redis-py). Set both:

| | `load_timeout` | Timeout of the store's client |
|---|---|---|
| Limits | The whole load: up to three calls, the wait for a free connection and retries included | Each command or each connection attempt |
| Saving, logout, `regenerate_id()` | Not limited: after a save that was cut off, nobody would know whether it has happened | Limited |
| Everything else that uses the client | Not limited | Limited |

When the time is up, lauren cancels the call to the store. redis-py then closes that connection and opens a new one
for the next call. In a store of your own, `load` (and `is_token_revoked` and `user_cutoff` of a revocation store) must
stand being cancelled at any `await`: release connections in `finally` or with `async with`, and do not catch
`asyncio.CancelledError` without raising it again. A store that ignores the cancellation, or that blocks the event loop,
is not limited.

On Python 3.11, `asyncio.wait_for`, which redis-py uses, can lose a cancellation that arrives at the very moment its
result does. That is rare. The request then waits until the client's own timeout, one more reason to set it. Python 3.12
fixed this.

---

## Login, logout, and session fixation

At a privilege change (login), call `regenerate_id()` **before** writing the new
identity. This issues a fresh session id, deletes the old server-side row, and
re-sends the cookie — the canonical defence against session fixation:

```python
@post("/login")
async def login(self, session: Session, body: Json[Credentials]) -> dict:
    user = await self._auth.verify(body)
    session.regenerate_id()          # fixation defence
    session["user_id"] = user.id
    return {"ok": True}

@post("/logout")
async def logout(self, session: Session) -> dict:
    session.invalidate()             # drop server row + expire cookie (Max-Age=0)
    return {"ok": True}
```

!!! note "Cookie-store revocation"
    `invalidate()` truly revokes a **server-side** session (the row is deleted).
    A bare `SignedCookieSessionStore` session cannot be revoked server-side —
    logout there relies on the browser honouring `Max-Age=0`, so a replayed
    cookie still validates until it expires. To make the cookie store revocable,
    add a [`revocation_store`](#revocation).

    The same holds when a handler empties the session, with `session.clear()` or by
    deleting the last key: the browser is told to drop the cookie, but a copy of it
    keeps working. Use `invalidate()` to log somebody out. With a `revocation_store`,
    `clear()` refuses the copy too.

If the logout route is `@idempotent`, a retry deletes the cookie too, see
[Sessions and retries](caching.md#sessions-and-retries).

### A logout while other requests are running

A session that has ended stays ended, also when a slower request of the same browser loaded it before the logout and
saves it afterwards. What that request wrote to the session is dropped, and it sets no cookie. A session ends when a
handler calls `invalidate()` or `clear()`, or takes the user (`user_id_key`) out of it. What the handler leaves in the
session, such as a flash message, moves to a new id. A login is never dropped: if the session it started from has ended
meanwhile, it gets one of its own.

This holds for `InMemorySessionStore`, for every [`Store`](#any-store), and for the cookie store with a
[`revocation_store`](#revocation). They keep a small note that a session has ended, for a day longer than a session
lasts, and lauren looks for it when it loads a session and after it saved one. With a `SessionStore` you wrote
yourself, lauren can only call `load()` once more before it saves. That covers a logout that is over by then, not one
that happens between the two calls. Put a `Store` behind `StoreSessionStore` if you need the guarantee.

---

## Revocation

Stateless cookie sessions have a well-known limitation: there is no server-side
record, so a logged-out (or stolen) cookie can be replayed until it expires —
exactly like a JWT. Opt in to a `RevocationStore` to fix this. It stays **off by
default**, so the cookie store remains truly stateless unless you ask for
revocation; when enabled, only *revoked* tokens/users are stored, each
self-pruning at the cookie's natural expiry.

```python
from lauren import LaurenFactory, SessionConfig, SignedCookieSessionStore, InMemoryRevocationStore

app = LaurenFactory.create(
    AppModule,
    sessions=SessionConfig(
        secret="…",
        store=SignedCookieSessionStore(),
        revocation_store=InMemoryRevocationStore(),   # opt in
        max_age=3600,                                 # finite lifetime required
    ),
)
```

Two mechanisms come on together:

**Per-session deny-list (automatic).** `session.invalidate()` (logout),
`session.regenerate_id()` (login) and, with the cookie store, emptying a session
(`session.clear()`, or deleting the last key while a user is logged in) record the prior
cookie's token id; a replayed cookie carrying it is rejected on load. This is the cookie store's equivalent of
deleting a server-side row — logout now truly revokes.

**Per-user "log out everywhere" (you call it).** Inject the store and stamp a
cutoff for the user; any session minted before it is rejected — across every
device, and for server-side stores too. Ideal for "log out all devices" and
force-logout-on-password-change:

```python
from lauren import RevocationStore

@post("/logout-everywhere")
async def logout_everywhere(self, session: Session, revocation: RevocationStore) -> dict:
    await revocation.revoke_user(session["user_id"])   # revokes all OTHER sessions
    session.regenerate_id()                            # keep THIS device logged in
    return {"ok": True}
```

**This device stays logged in only with `InMemoryRevocationStore`.** A `revoke_user()` before `regenerate_id()` no
longer ends this session there, one after it does. The session does not last longer than before. If another request
revokes the user while this one is running, the session ends with all others.

With a shared [`Store`](#any-store) such as Redis, or a revocation store you wrote yourself, the example logs out
**this device as well**: lauren cannot tell reliably which request set the cutoff. Say so to the user, end the session
and send them to the login page. The new login works at once:

```python
from lauren import RevocationStore
from lauren.types import Response

@post("/logout-everywhere")
async def logout_everywhere(self, session: Session, revocation: RevocationStore) -> Response:
    await revocation.revoke_user(session["user_id"])   # revokes ALL sessions
    session.invalidate()                               # and drops this cookie
    return Response.redirect("/login", status=303)
```

A login must call `session.regenerate_id()`, as [above](#login-logout-and-session-fixation). Without it, a login in a
browser that still has a session from before the last `revoke_user()` has no effect: the session keeps its old start
time.

Cookies that the `SignedCookieSessionStore` issued before you set `revocation_store` cannot be revoked, neither by
`revoke_user()` nor by `invalidate()`: they carry no token id and no start time. They work until they expire. To end
them at once, change the `secret`; that logs out everybody.

Ids are compared as text, so `42` and `"42"` are the same user. A member of an enum counts as its `value`.
`revoke_user(None)` raises a `TypeError`. In a store of your own, convert the id with `str()` in `revoke_user` and
`user_cutoff`: lauren asks for `str(session["user_id"])`. Pass the `value` of an enum to such a store, not the member.

The default `InMemoryRevocationStore` is dev/single-worker: TTL-pruned and
bounded by `max_entries` (default 100 000). An entry evicted to make room is no
longer enforced — size `max_entries` above the revocations you expect within
one `max_age`; a warning is logged the first time a live entry is evicted. For
multi-worker production pass a shared [`Store`](#any-store) as `revocation_store=`, or implement
the `RevocationStore` Protocol and [test it](#testing-a-store-of-your-own). Revocation requires a finite `max_age` (or
`idle_timeout`) so entries can self-prune — `SessionConfigError` at startup
otherwise.

**Several workers need synchronised clocks** (NTP or chrony, which most servers run already). The cutoff is
the time of the worker that calls `revoke_user()`, and a session carries the time of the worker that started
it. If that worker's clock was 5 seconds ahead, a session it started less than 5 seconds before the call counts
as newer and stays valid. The end of a cookie's lifetime is compared in the same way.

!!! note "Cost"
    Revocation trades a little of the cookie store's statelessness for true
    logout: each authenticated request does one small deny-list / cutoff lookup.
    That is still far cheaper than a full session store — active sessions read
    their data from the cookie, and server state stays bounded to "revoked within
    the last `max_age`."

---

## Security

| Concern | Default |
|---|---|
| Forgery | HMAC-SHA256 signature, constant-time verify |
| XSS theft | `HttpOnly` on |
| Plaintext transport | `Secure` on |
| CSRF | `SameSite=Lax`; JSON routes log mismatched `Content-Type`s (`strict_content_type="warn"`) — set `True`; form-encoded routes need a CSRF token, which core does not provide |
| Fixation | `regenerate_id()` at login |
| Stale sessions | absolute `max_age` + optional `idle_timeout` / `rolling` |
| Secret compromise | rotate by passing `secret=[new, old]` |

### CSRF and JSON routes

A cookie session turns every state-changing route into a CSRF target. A JSON
body is parsed regardless of `Content-Type` unless you opt in, and a cross-site
HTML form or a `fetch(..., {mode: "no-cors"})` can send `text/plain` **without a
CORS preflight** — the browser attaches the session cookie (`SameSite=Lax` stops
cross-*site* subresource requests, but not same-site attackers such as a taken-over
subdomain, nor `SameSite=None` cookies). Close the gap by requiring a JSON
`Content-Type`:

```python
from lauren import ContentConfig, LaurenFactory, SessionConfig

app = LaurenFactory.create(
    AppModule,
    sessions=SessionConfig(secret=SECRET),
    content=ContentConfig(strict_content_type=True),   # text/plain JSON → 415
)
```

With `strict_content_type=True`, a `Json[T]` (or implicit model) body accepts
only `application/json` / `application/*+json`; anything else — including a
body announced by `Content-Length` or `Transfer-Encoding` without a
`Content-Type` — is rejected with **415**
`UnsupportedMediaTypeError` before the body is read. A browser can only send
`application/json` cross-origin after a CORS preflight, which your CORS policy
controls.

Until you choose, session-enabled apps run in `"warn"` mode: mismatched
requests are accepted and logged once per route and media type, and
`LaurenFactory.create` logs one startup warning listing the JSON `POST` routes
(PUT/PATCH/DELETE need a CORS preflight cross-site, so CORS already guards them). Setting `strict_content_type` explicitly — `True`, `"warn"`, or `False`
(for example after adding your own CSRF-token guard) — silences the startup
warning. Form-encoded routes still need CSRF tokens. Core does not provide them: check a
token in a guard or middleware.

### What fails at startup

`SessionConfigError` (a `StartupError`) is raised by `LaurenFactory.create` for
any unsafe configuration — and for the inverse mistake of injecting a `Session`
into an app that never enabled sessions:

```python
@get("/")
async def h(self, session: Session) -> dict:   # no sessions=SessionConfig(...) →
    return {}                                   # SessionConfigError at startup
```

---

## Testing sessions

A lifespan-managed `TestClient` keeps a browser-like **cookie jar**: the session
cookie a response sets is replayed on the next request, `Max-Age=0` (logout)
removes it, and the default `secure=True` cookie works on the default
`http://testserver` base URL (browsers treat test hosts as secure contexts).

```python
from lauren import LaurenFactory, SessionConfig
from lauren.testing import TestClient

app = LaurenFactory.create(AppModule, sessions=SessionConfig(secret="x" * 32))

with TestClient(app) as client:
    assert client.get("/account/visits").json() == {"visits": 1}
    assert client.get("/account/visits").json() == {"visits": 2}   # cookie replayed

    other = client.new_session()              # a second browser with an empty jar
    assert other.get("/account/visits").json() == {"visits": 1}

    client.set_session({"visits": 41})        # a valid signed cookie, issued by the app's engine
    assert client.get("/account/visits").json() == {"visits": 42}
```

`client.cookies.get("lauren_session")` reads the stored value; pass
`cookies={...}` to override a cookie for a single request (tampering tests). A
bare `TestClient(app)` — not used with `with` — keeps the 1.x behaviour of not
storing `Set-Cookie` (opt in with `persist_cookies=True`). See the
[Testing guide](testing.md#cookies-and-sessions).

---

### Testing a store of your own

`run_session_store_contract` checks what lauren expects from a `SessionStore`. The built-in
stores and the Redis recipe above pass the same checks:

<!-- docs-contract: fragment -->
```python
import asyncio

import pytest

from lauren.testing.sessions_contract import SESSION_STORE_CONTRACT_CHECKS, run_session_store_contract


@pytest.mark.parametrize("check", SESSION_STORE_CONTRACT_CHECKS)
async def test_my_session_store(check: str) -> None:
    store = RedisSessionStore("redis://localhost:6379/0")
    await store.connect()
    try:
        await run_session_store_contract(lambda: store, advance=asyncio.sleep, checks=[check])
    finally:
        await store.close()
```

| Check | What the store must do |
|---|---|
| `protocol`, `new_id` | Have the attributes and methods. Return a new id every time, with at least 120 random bits |
| `round_trip`, `independent` | Return what was saved, `None` for an unknown id and `{}` for an empty session. Replace the whole session on `save()` |
| `types` | Return JSON values with their types: `None`, booleans, integers of up to 64 bits, finite floats, strings, lists, and dicts with any string as key |
| `copies` | Keep its data when the caller changes a saved or loaded dict, nested values too |
| `deletion` | Delete only the named session. Do nothing for an unknown id |
| `max_age`, `expiry` | Forget a session after `max_age` seconds. `0` and `None` mean no limit. Every `save()` sets the limit anew; `load()` does not |
| `concurrency` | Keep sessions apart, and each one whole, with 1000 at the same time (`concurrency=` changes the number) |

- `advance` moves the store's clock. Pass `asyncio.sleep` for a real one, or the method of a fake
  clock. Without it, `expiry` is skipped.
- Tuples, sets, other objects, larger integers and NUL characters are not covered: some stores keep
  them, others change or refuse them.
- The suite deletes the sessions it saves, so the store need not be empty.
- For a `client_side` store, only `protocol` and `new_id` run.

`run_revocation_store_contract` does the same for a `RevocationStore`. For a key-value `Store`, use the
[`Store` suite](caching.md#testing) instead; the adapters for sessions and revocation are lauren's.

## Comparison with FastAPI / Starlette sessions

| | Lauren | Starlette `SessionMiddleware` |
|---|---|---|
| Enablement | `sessions=SessionConfig(...)` factory kwarg | `app.add_middleware(SessionMiddleware, ...)` |
| Handler access | `session: Session` (typed, zero-cost) | `request.session` (dict on `request`) |
| Storage | pluggable `SessionStore` (server-side or cookie) | cookie-only (signed) |
| Signing | HMAC, multi-key rotation | `itsdangerous` |
| Dirty tracking | ✅ (no write/cookie on pure reads) | ❌ (re-signs every request) |
| Startup validation | ✅ (unsafe config fails at `create()`) | ❌ |
| Fixation helper | ✅ `regenerate_id()` | ❌ (manual) |

---

## Sessions and authentication

Core `lauren.Session` is the general-purpose **session-state** mechanism; it does
not authenticate anyone. Gate routes with a [guard](custom-guards.md) that reads
the session and populates `request.state.user`.

---

## Non-goals

- **Encryption** of cookie payloads — the cookie store *signs* but does not
  *encrypt*. Use a server-side store for confidential data.
- **A bundled Redis backend** — Lauren core has no third-party runtime deps; the
  Redis store above is a recipe, and any Redis implementation of the
  [`Store`](caching.md) protocol works as a session store too.
- **Sessions in WebSocket gateways** — sessions are loaded and saved for HTTP requests only, and a
  WebSocket has no response to attach a `Set-Cookie` to. A gateway cannot inject `Session`.
