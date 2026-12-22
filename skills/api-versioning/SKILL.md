---
name: api-versioning
description: Implements API versioning and deprecation in a Lauren application with @version, Versioning strategies (path, header, query, media type) and @deprecated. Use when shipping breaking changes alongside an existing API, when different clients need different response shapes, or when retiring an endpoint or a whole version with Deprecation and Sunset headers.
---

> Use `codemap find "controller"` to list existing controllers before adding versioned ones.

# API Versioning

Write **one handler per version** and choose where requests carry the version in `LaurenFactory.create(versioning=...)`. Never branch on the version inside a handler. The full guide is `docs/guides/api-versioning.md`.

## Steps

1. Pick a strategy. Use path versions unless the API already promises another one.
2. Put `@version("1")` on the existing controllers (or `version="1"` on their module).
3. Add a second controller with `@version("2")` for the changed routes only. Routes that did not change can declare both: `@version("1", "2")`.
4. Mark health, status and similar routes `@version(VERSION_NEUTRAL)`. `HealthModule` already is.
5. Mark the old version `@deprecated(...)` when you know its dates.

```python
from __future__ import annotations

from datetime import date

from lauren import LaurenFactory, Versioning, controller, deprecated, get, module, version


@version("1")
@deprecated(sunset=date(2027, 3, 1), successor="users.show")
@controller("/users", name="users")
class UsersV1Controller:
    @get("/{id:int}", name="show")
    async def show(self, id: int) -> dict:
        return {"id": id, "name": "Ada Lovelace"}


@version("2")
@controller("/users", name="users")
class UsersV2Controller:
    @get("/{id:int}", name="show")
    async def show(self, id: int) -> dict:
        return {"id": id, "first": "Ada", "last": "Lovelace"}


@module(controllers=[UsersV1Controller, UsersV2Controller])
class AppModule:
    pass


app = LaurenFactory.create(
    AppModule,
    global_prefix="/api",
    versioning=Versioning.uri(default="2"),     # /api/v1/users/7, /api/v2/users/7
    openapi_url="/openapi/{version}.json",      # one document per version
    docs_url="/docs",
)
```

## Strategies

| Need | Use | Version 2 looks like |
|---|---|---|
| Public API, CDN caching, visible in logs | `Versioning.uri()` | `/v2/users` |
| One URL per resource, clients you control | `Versioning.header("X-API-Version")` | `X-API-Version: 2` |
| Azure-style query parameter | `Versioning.query("api-version")` | `?api-version=2` |
| Versioned representations | `Versioning.media_type()` | `Accept: application/json; version=2` |
| GitHub-style vendor types | `Versioning.vendor_media_type("application/vnd.acme.v{version}+json")` | `Accept: application/vnd.acme.v2+json` |
| Migrating between two of them | `Versioning.any_of(Versioning.header(), Versioning.query())` | either |

When you turn a non-path strategy on for an existing API, set `default=` to the current version. Without it, clients that send no version get an error.

## Rules

- The closest `@version` wins (route, controller, module, `default=`) and **replaces** the outer one.
- Read the version with a `v: ApiVersion` parameter or `request.api_version`.
- `@deprecated(on=, sunset=, link=, successor=, after_sunset="serve" | "warn" | "gone")`. `"gone"` answers 410 once the sunset date has passed.
- `Versioning(..., deprecations={"1": Deprecation(...)})` retires a whole version; `report=True` lists supported versions in response headers.
- Links from `request.url_path_for(...)` stay in the current version; pass `version="2"` to leave it.
- Test one case per version, plus an unsupported version.

## Without the feature

Module prefixes alone also give path versions, with no `versioning=` option. You then have no version reporting, per-version documents or version-aware links:

```python
from lauren import controller, get, module


@controller("/users")
class UsersV1:
    @get("/")
    async def index(self) -> dict:
        return {"version": "v1"}


@controller("/users")
class UsersV2:
    @get("/")
    async def index(self) -> dict:
        return {"version": "v2"}


@module(controllers=[UsersV1], prefix="/api/v1")
class V1Module:
    pass


@module(controllers=[UsersV2], prefix="/api/v2")
class V2Module:
    pass


@module(imports=[V1Module, V2Module])
class ApiModule:
    pass
```

`imports=` never carries a prefix; nest version areas with `RouterModule.register([Route("/api/v1", V1Module, children=[...])])`. Do not combine these prefixes with `Versioning.uri()`, or the version appears twice in the path.
