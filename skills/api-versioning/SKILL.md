---
name: api-versioning
description: Implements API versioning in a Lauren application. Use when shipping breaking changes alongside an existing API, or when different clients need different response shapes. Covers URL-prefix versioning, Accept-Version header versioning, and content-negotiation versioning.
---

> Use `codemap find "controller"` to list existing controllers before adding versioned ones.

# API Versioning

Lauren supports three versioning strategies. Choose based on your API contract requirements.

## Strategy 1 — URL prefix versioning (recommended)

The simplest and most cacheable approach. Each version is a module that owns its URL prefix, so the `/api/vN` segment is written **once per version** instead of in every controller.

```python
from __future__ import annotations
from lauren import controller, get, module

@controller("/users")
class UsersV1Controller:
    @get("/")
    async def list(self) -> dict:
        return {"version": "v1", "users": [{"id": 1, "name": "Alice"}]}

    @get("/{user_id}")
    async def get_user(self, user_id: int) -> dict:
        return {"version": "v1", "id": user_id, "name": "Alice"}

@controller("/users")
class UsersV2Controller:
    @get("/")
    async def list(self) -> dict:
        return {
            "version": "v2",
            "users": [{"id": 1, "name": "Alice", "email": "alice@example.com"}],
        }

    @get("/{user_id}")
    async def get_user(self, user_id: int) -> dict:
        return {"version": "v2", "id": user_id, "name": "Alice", "email": "alice@example.com"}

@module(controllers=[UsersV1Controller], prefix="/api/v1")   # /api/v1/users
class V1Module:
    pass

@module(controllers=[UsersV2Controller], prefix="/api/v2")   # /api/v2/users
class V2Module:
    pass

@module(imports=[V1Module, V2Module])
class VersionedApiModule:
    pass
```

Moving the whole API under `/api` is then one option, not a search-and-replace: put `prefix="/v1"` on the version modules and `LaurenFactory.create(..., global_prefix="/api")`. Hang a version's shared policy on its module too (`@module(prefix="/api/v1", guards=[...], tags=["v1"])`); see `docs/guides/module-routing.md`. (A dedicated versioning feature with deprecation headers is a separate roadmap item; module prefixes are the foundation it builds on.)

## Strategy 2 — Accept-Version header versioning

Route requests to different handlers based on a custom header. Use a guard or middleware to enforce the header.

```python
from lauren import controller, get, module
from lauren.types import Request

@controller("/api/users")
class UsersController:
    @get("/")
    async def list(self, request: Request) -> dict:
        version = request.headers.get("accept-version", "v1")
        if version == "v2":
            return {"version": "v2", "users": [{"id": 1, "name": "Alice", "email": "alice@example.com"}]}
        return {"version": "v1", "users": [{"id": 1, "name": "Alice"}]}

@module(controllers=[UsersController])
class HeaderVersionedModule:
    pass
```

## Strategy 3 — Content negotiation (Accept header)

Use MIME type versioning for REST purists.

```python
from lauren import controller, get, module
from lauren.types import Request, Response

@controller("/api/users")
class UsersController:
    @get("/")
    async def list(self, request: Request) -> Response:
        accept = request.headers.get("accept", "")
        if "application/vnd.myapp.v2+json" in accept:
            return Response.json(
                {"version": "v2", "users": [{"id": 1, "name": "Alice", "email": "alice@example.com"}]}
            )
        return Response.json({"version": "v1", "users": [{"id": 1, "name": "Alice"}]})

@module(controllers=[UsersController])
class ContentNegotiatedModule:
    pass
```

## Organising versions into sub-modules

For large APIs, put each version in its own module and import them into a root module:

```python
@module(controllers=[UsersV1Controller, OrdersV1Controller], prefix="/api/v1")
class V1Module:
    pass

@module(controllers=[UsersV2Controller, OrdersV2Controller], prefix="/api/v2")
class V2Module:
    pass

@module(imports=[V1Module, V2Module])
class ApiModule:
    pass
```

`imports=` only makes the modules part of the app: each module's prefix applies to its own controllers. To nest a version's feature modules under shared prefixes and policies, use `RouterModule.register([Route("/api/v1", V1Module, children=[Route("/billing", BillingV1Module)])])`.

## Key points

- URL-prefix versioning is the most explicit and works best with CDN caching and OpenAPI docs (`/api/v1/openapi.json` vs `/api/v2/openapi.json`). Write the prefix on the version's module (`@module(prefix="/api/v1")`), not on every controller.
- Header versioning works well for internal APIs where you control clients.
- Content negotiation satisfies strict REST constraints but is harder to test and document.
- When deprecating a version, return a `Deprecation` or `Sunset` response header from a middleware.
