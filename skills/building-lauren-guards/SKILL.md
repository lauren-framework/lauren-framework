---
name: building-lauren-guards
description: Writes Lauren guards, interceptors, and middlewares. Covers @guard, can_activate, ExecutionContext, @interceptor, intercept/CallHandler, @middleware() (parentheses required), dispatch/call_next, use_guards, use_interceptors, use_middlewares, set_metadata, propagate_metadata, and WebSocket guards via WsConnectionContext. Use when protecting routes, transforming responses, or adding cross-cutting logic to a Lauren app.
---

> Use `codemap find "SymbolName"` to locate any symbol before reading — it gives
> exact file + line range and is faster than grep across the whole repo.


# Lauren Guards, Interceptors & Middlewares

## Guards — route authorization

Guards decide whether a request may proceed. Return `True` to allow, `False` to deny (403), or raise an exception.

A guard is any class that defines `can_activate(self, ctx: ExecutionContext) -> bool`. No special decorator is required:

```python
from lauren import injectable
from lauren.types import ExecutionContext, Scope

class AuthGuard:
    async def can_activate(self, ctx: ExecutionContext) -> bool:
        token = ctx.request.headers.get("authorization", "")
        if not token.startswith("Bearer "):
            return False
        # validate token ...
        return True
```

For DI-injected guards, mark them `@injectable`:

```python
@injectable(scope=Scope.SINGLETON)
class JwtGuard:
    def __init__(self, jwt_service: JwtService) -> None:
        self._jwt = jwt_service

    async def can_activate(self, ctx: ExecutionContext) -> bool:
        token = ctx.request.headers.get("authorization", "")[7:]
        return await self._jwt.verify(token)
```

List the guard in your module's `providers=` when it uses DI.

### Attaching guards

```python
# Controller-level — applies to all routes in the class
@use_guards(AuthGuard)
@controller("/admin")
class AdminController: ...

# Method-level — applies only to this route
@get("/secret")
@use_guards(AuthGuard, RoleGuard)
async def secret(self) -> dict: ...

# Global — applies to every route in the app
app = LaurenFactory.create(AppModule, global_guards=[AuthGuard])
```

Guards run in order: global → controller → method. Any guard returning `False` short-circuits to 403.

### 401 vs 403 — `deny_error`

Authentication guards ("who are you?") should answer **401**, not 403. Declare
the error a `False` produces, or raise it yourself with a challenge header:

```python
from typing import ClassVar

from lauren import HTTPError, UnauthorizedError
from lauren.types import ExecutionContext

class ApiKeyGuard:
    deny_error: ClassVar[type[HTTPError]] = UnauthorizedError   # False → 401 (default: ForbiddenError)

    async def can_activate(self, ctx: ExecutionContext) -> bool:
        return ctx.request.headers.get("x-api-key") == "secret"

class BearerGuard:
    # A zero-argument factory builds a configured error (e.g. with a challenge).
    deny_error = staticmethod(lambda: UnauthorizedError("token required", challenge='Bearer realm="api"'))

    async def can_activate(self, ctx: ExecutionContext) -> bool:
        if not ctx.request.headers.get("authorization", "").startswith("Bearer "):
            return False
        return True
```

- A class is called as `deny_error("guard <Name> denied the request", detail={"guard": "<Name>"})`.
- `LaurenFactory.create` validates it: a non-`HTTPError` class, an exception
  *instance* or a callable needing arguments raises `GuardConfigError`.
- Raising `UnauthorizedError("...", challenge='Basic realm="x"')` inside
  `can_activate` sends `WWW-Authenticate` with no extra exception handler.
- On WebSocket gateways the denial closes with 1008 and the error's `code` as
  the close reason (per-message guards answer with its error frame).

### ExecutionContext

```python
class ExecutionContext:
    request: Request              # raw request object
    handler_class: type | None    # the controller class
    handler_func: Callable | None # the handler method
    route_template: str | None    # e.g. "/users/{id}"
    metadata: Mapping[str, Any]   # read-only, merged at startup

    def get_metadata(self, key: str, default=None) -> Any: ...
```

### Typed metadata and state keys

```python
from typing import Annotated
from lauren import MetadataKey, MetadataSetKey, StateKey, compose, provides_state, reject_bare_usage

is_public = MetadataKey[bool]("app.is_public", default=False)
roles = MetadataSetKey[str]("app.roles")
CURRENT_USER = StateKey[AuthUser]("app.user", on_missing=UnauthorizedError, require_provider=True)

@is_public(True)
@get("/health")
async def health(self) -> dict:
    return {"ok": True}

@provides_state(CURRENT_USER)
class TokenGuard:
    async def can_activate(self, ctx: ExecutionContext) -> bool:
        if ctx.get_metadata(is_public):
            return True
        ctx.request.state[CURRENT_USER] = await verify_token(ctx.request.headers)
        return True

# Handler injection: user: Annotated[AuthUser, CURRENT_USER]
# Reusable policy bundle; the target must never be wrapped or replaced.
def auth(*role_names: str):
    reject_bare_usage("auth", role_names[0] if role_names else None)
    return compose(use_guards(TokenGuard, RolesGuard), roles(*role_names), name="auth")
```

Collection keys union controller and route values (outer first), scalar keys
use `merge="override" | "outer" | "error"`. A missing required `StateKey`
raises `MissingStateError` (500) by default; `on_missing=UnauthorizedError`
answers 401. `require_provider=True` fails startup unless a guard, middleware
or interceptor on the route declares `@provides_state(CURRENT_USER)`.
Legacy `@set_metadata("app.is_public", True)` and string reads still work;
`@set_metadata` now reads a subclass's own metadata only. See
[Typed Metadata, State Keys & Composition](../../docs/guides/typed-metadata-and-state.md).

## Exception handlers — typed error mapping

Exception handlers catch typed exceptions and return structured HTTP responses. They can be class-based (with DI) or function-based.

### Class-form handler

```python
from lauren import exception_handler
from lauren.types import Request, Response

# NotFoundError / ConflictError are built in (lauren); subclasses are claimed too
@exception_handler(NotFoundError, ConflictError)
class DomainErrors:
    def __init__(self, log: Logger) -> None:
        self.log = log

    async def catch(self, exc: Exception, request: Request) -> Response:
        self.log.warn(f"domain error: {exc}")
        return Response.json({"error": str(exc)}, status=400)
```

### Function-form handler

```python
@exception_handler(ValueError)
async def handle_value_error(exc: ValueError, request: Request) -> Response:
    return Response.json({"detail": str(exc)}, status=422)
```

### Attaching exception handlers

```python
# Controller-level
@use_exception_handlers(DomainErrors)
@controller("/api")
class ApiController: ...

# Method-level
@get("/item")
@use_exception_handlers(DomainErrors)
async def get_item(self) -> dict: ...

# Global
app = LaurenFactory.create(AppModule, global_exception_handlers=[DomainErrors])
```

Resolution order: route → controller → global. First matching handler wins.

See [interceptors-middlewares.md](interceptors-middlewares.md) for interceptors and middlewares.

---

## `@propagate_metadata` — copy Lauren metadata between objects

Copies `@use_guards`, `@use_interceptors`, `@use_middlewares`,
`@use_exception_handlers`, `@use_encoder`, and `@set_metadata` from a *source*
to the decorated target. Like `functools.wraps` for Lauren annotations.

```python
from lauren import propagate_metadata, use_guards, controller

@use_guards(ApiKeyGuard)
class _AuthMixin:
    pass

# Both controllers behave as if @use_guards(ApiKeyGuard) was applied directly.
@propagate_metadata(_AuthMixin)
@controller("/users")
class UserController: ...

@propagate_metadata(_AuthMixin)
@controller("/orders")
class OrderController: ...
```

List entries (guards, interceptors, middlewares, exception_handlers) are
**prepended** — source entries run as the outermost layer.

Selective propagation via keyword args:

```python
@propagate_metadata(Source, interceptors=False, encoder=False)
@controller("/partial")
class Partial: ...
```

Reading propagated metadata back:

```python
from lauren.reflect import reflect_guards, reflect_user_metadata

reflect_guards(UserController)            # (ApiKeyGuard,)
reflect_user_metadata(UserController)     # merged @set_metadata dict
```

---

## Guards on WebSocket gateways

`@use_guards` works on `@ws_controller` classes. Guards run before `@on_connect`,
before the WebSocket handshake is accepted.

```python
from lauren import (
    injectable, Scope, use_guards,
    ws_controller, on_connect, WebSocket,
    WsConnectionContext,
)

@injectable(scope=Scope.SINGLETON)
class WsAuthGuard:
    async def can_activate(self, ctx: WsConnectionContext) -> bool:
        # ctx.request mirrors HTTP Request: .headers, .path, .path_params, .method
        # ctx.connection  — the live WebSocket
        # ctx.handler_class, ctx.route_template, ctx.get_metadata(key)
        token = ctx.request.headers.get("x-token", "")
        return token == "valid"

@use_guards(WsAuthGuard)
@ws_controller("/protected")
class ProtectedGateway:
    @on_connect
    async def on_open(self, ws: WebSocket) -> None:
        # Only called when all guards returned True.
        await ws.send_json({"event": "connected"})
```

A **rejected** connection gets close code `1008` (policy violation). The guard
runs before `ws.accept()` — the client never completes the handshake.

### Sharing one guard across HTTP and WebSocket

`WsConnectionContext.request` duck-types with the HTTP `Request` object on the
fields guards most commonly read (headers, path, path_params, method). A guard
that only touches those fields works unchanged on both transport types:

```python
@injectable(scope=Scope.SINGLETON)
class ApiKeyGuard:
    async def can_activate(self, ctx) -> bool:
        # Works for @controller (ctx is ExecutionContext)
        # AND @ws_controller (ctx is WsConnectionContext) — same code.
        return ctx.request.headers.get("x-api-key") == "secret"
```

### Global WebSocket guards

```python
app = LaurenFactory.create(AppModule, global_ws_guards=[WsAuthGuard])
# global guards run first, then class-level guards
```

### Reading guard metadata from a gateway class

```python
from lauren.reflect import reflect_guards, reflect_all

guards = reflect_guards(MyGateway)        # tuple[type, ...] — own __dict__ only
meta = reflect_all(MyGateway)             # ReflectedMeta(guards, interceptors, middlewares)
```
