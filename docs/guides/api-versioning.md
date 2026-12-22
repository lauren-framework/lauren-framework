# API Versioning & Deprecation

> Give each version of an endpoint its own fully typed handler, tell the app where requests carry the version, and retire old versions with standard headers. Everything is resolved at startup, before the first request.

Without this, header or media-type versioning becomes `if version == "2":` inside a handler: one parameter plan, one response model and one OpenAPI operation for two contracts. Here `UsersV1.show` and `UsersV2.show` are separate routes with separate types.

## Quick start

<!-- docs-contract: run -->
```python
from lauren import LaurenFactory, Versioning, controller, get, module, version
from lauren.testing import TestClient


@version("1")
@controller("/users")
class UsersV1:
    @get("/{id:int}")
    async def show(self, id: int) -> dict:
        return {"id": id, "name": "Ada Lovelace"}


@version("2")
@controller("/users")
class UsersV2:
    @get("/{id:int}")
    async def show(self, id: int) -> dict:
        return {"id": id, "first": "Ada", "last": "Lovelace"}


@module(controllers=[UsersV1, UsersV2])
class AppModule: ...


app = LaurenFactory.create(AppModule, versioning=Versioning.uri())

with TestClient(app) as client:
    assert client.get("/v1/users/7").json()["name"] == "Ada Lovelace"
    assert client.get("/v2/users/7").json()["first"] == "Ada"
    assert client.get("/v3/users/7").status_code == 404
```

Switching the strategy changes one argument; the controllers stay as they are.

## Strategies

| Strategy | A request for version 2 | Unsupported version | `Vary` |
|---|---|---|---|
| `Versioning.uri("v")` | `GET /v2/users` | 404 | - |
| `Versioning.header("X-API-Version")` | `X-API-Version: 2` | 400 | the header |
| `Versioning.query("api-version")` | `GET /users?api-version=2` | 400 | - |
| `Versioning.media_type("version")` | `Accept: application/json; version=2` | 406 | `Accept` |
| `Versioning.vendor_media_type("application/vnd.acme.v{version}+json")` | `Accept: application/vnd.acme.v2+json` | 406 | `Accept` |
| `Versioning.custom(extract, vary=[...])` | whatever `extract(request)` reads | 400 | `vary` |
| `Versioning.any_of(a, b)` | the first one that finds a version | that of the first | all of them |

Prefer `uri()` for public APIs: links, logs and caches show the version. The others keep one URL per resource and suit clients you control.

- **Path versions** come after the global prefix: `/api/v2/users`. The prefix may be empty (`Versioning.uri("")` gives `/2/users`). `any_of` cannot include `uri()`: a path version is part of the route.
- **`Accept`** may name several versions. The highest `q` that some route serves wins, malformed members are ignored, and parameters may come in any order.
- **`custom`** runs on every request: keep it synchronous, pure and cheap, and list the headers it reads in `vary`.

The unsupported-version error says what would work, and `on_unsupported=404` (or 400, 406) replaces its status:

```json
{"error": {"code": "bad_request", "message": "...",
           "detail": {"reason": "unsupported_version", "requested": "9", "supported": ["1", "2"]}}}
```

### Options

| Option | Meaning |
|---|---|
| `default="1"` | The version of routes that declare none, and of requests that carry none |
| `supported=["1", "2"]` | Allow-list and release order; declaring anything else fails startup |
| `report=True` | Send `api-supported-versions` and `api-deprecated-versions` on every API response |
| `deprecations={"1": Deprecation(...)}` | Deprecate a whole version (see below) |
| `clock=` | The time source of `after_sunset`, for tests |

With path versions `default` only names the version of routes that declare none. `/users` without a segment is not redirected to `/v1/users`.

Versions are strings: `"2"`, `"2.1"` and `"2026-11-28"` are all valid. Without `supported=` they are ordered naturally, so `"2"` comes before `"10"`.

## Declaring versions

The **closest declaration wins**: route, controller, module, then `default`. It replaces the outer one; sets are never merged.

<!-- docs-contract: run -->
```python
from lauren import (
    VERSION_NEUTRAL, ApiVersion, LaurenFactory, Versioning, controller, get, module, version,
)
from lauren.testing import TestClient


@controller("/orders")
class Orders:                          # the module's version: 1
    @get("/")
    async def index(self) -> list[dict]:
        return []

    @version("2", "3")                 # this route: 2 and 3, not 1
    @get("/summary")
    async def summary(self, v: ApiVersion) -> dict:
        return {"served_as": v}


@version(VERSION_NEUTRAL)
@controller("/status")
class Status:
    @get("/")
    async def status(self) -> dict:
        return {"status": "ok"}


@module(controllers=[Orders], version="1")
class OrdersModule: ...


@module(imports=[OrdersModule], controllers=[Status])
class AppModule: ...


app = LaurenFactory.create(AppModule, versioning=Versioning.header())

with TestClient(app) as client:
    assert client.get("/orders", headers={"X-API-Version": "1"}).json() == []
    assert client.get("/orders/summary", headers={"X-API-Version": "3"}).json() == {"served_as": "3"}
    refused = client.get("/orders/summary", headers={"X-API-Version": "1"})
    assert refused.json()["error"]["detail"]["supported"] == ["2", "3"]
    assert client.get("/status").status_code == 200
```

- **`VERSION_NEUTRAL`** routes answer every version and requests without one. Under `uri()` they have no version segment. `HealthModule` and `StaticFilesModule` are neutral, so probes and assets do not move when you turn versioning on. A route of the requested version always beats a neutral one on the same path.
- **`ApiVersion`** injects the version as a string; `request.api_version` and `ExecutionContext.api_version` hold the same value in guards and interceptors. Use `ApiVersion | None` on a neutral route.
- Two routes with the same method, path **and** version fail startup with `RouterConflictError`, as they do without versioning. Different versions may use different converters and parameter names for the same path.
- `405`, `Allow` and automatic `HEAD` / `OPTIONS` are computed inside the requested version. An `OPTIONS` request without a version lists the methods of all versions, because a CORS preflight cannot send the header.

### Without versioning

An app that does not pass `versioning=` routes exactly as before. `@version("2")` in such an app fails startup (`reason="versioning_disabled"`) instead of being ignored.

## Deprecating

`@deprecated` works on a route, a controller or a module (stack `@version` and `@deprecated` in any order), with or without `versioning=`:

<!-- docs-contract: run -->
```python
from datetime import date

from lauren import LaurenFactory, Versioning, controller, deprecated, get, module, version
from lauren.testing import TestClient


@version("1")
@controller("/users", name="users")
class UsersV1:
    @deprecated(
        on=date(2026, 9, 1),
        sunset=date(2099, 3, 1),
        link="https://docs.example.com/migrate-v2",
        successor="users.show",
    )
    @get("/{id:int}", name="show")
    async def show(self, id: int) -> dict:
        return {"id": id}


@version("2")
@controller("/users", name="users")
class UsersV2:
    @get("/{id:int}", name="show")
    async def show(self, id: int) -> dict:
        return {"id": id}


@module(controllers=[UsersV1, UsersV2])
class AppModule: ...


app = LaurenFactory.create(AppModule, versioning=Versioning.uri())

with TestClient(app) as client:
    headers = client.get("/v1/users/7").headers
    assert headers["deprecation"] == "@1788220800"                   # RFC 9745
    assert headers["sunset"] == "Sun, 01 Mar 2099 00:00:00 GMT"       # RFC 8594
    assert '</v2/users/7>; rel="successor-version"' in headers["link"]
```

| Argument | Effect |
|---|---|
| `on` | `Deprecation` header: when the route is, or will be, deprecated |
| `sunset` | `Sunset` header: when it stops being served |
| `link` | `Link: <...>; rel="deprecation"` to your migration page |
| `successor` | `Link: <...>; rel="successor-version"`: a route name or handler reference, filled with the request's own path parameters |
| `after_sunset` | `"serve"` (default), `"warn"` (serve and log one warning per route) or `"gone"` (410, `detail.reason="sunset"`) |

- A plain `date` is midnight UTC; a `datetime` must be timezone-aware.
- Headers are on every response of the matched route, errors included. A header the handler sets itself is kept.
- The successor is resolved at startup. An unknown name, or one that needs a parameter the old route lacks, fails with `reason="unknown_successor"`. With a name that several versions share, the newest version other than the deprecated one is used.
- Without arguments `@deprecated()` only marks the operation in OpenAPI, like `@get(..., deprecated=True)`.
- To retire a whole version: `Versioning.uri(deprecations={"1": Deprecation(sunset=date(2027, 3, 1), after_sunset="gone")})`. A route's own `@deprecated` replaces it.

`"gone"` is evaluated per request, so a running server starts to answer 410 on the date without a deployment. Test it with `Versioning(..., clock=...)`.

## URLs

`request.url_path_for("users.show", id=7)` stays in the version of the current request when the target serves it, so links in a v1 response lead to v1. Otherwise the target's only version, or `default`, is used. Pass `version=` to choose:

```python fragment
request.url_path_for("users.show", id=7, version="2")   # /v2/users/7
urls.url_for("users.show", id=7, version="2")           # UrlBuilder, outside a request
```

When neither applies, the lookup raises instead of guessing. Under `query()` the URL carries `?api-version=2`, also in signed URLs, where it is part of the signature. Header and media-type versions cannot be part of a URL. If a route has a path parameter named `version`, the keyword fills that parameter.

One route name may be shared by all versions of an endpoint; the same name twice in one version is still a startup error.

## OpenAPI

Put `{version}` in the document URL to publish one document per version:

```python fragment
LaurenFactory.create(
    AppModule,
    versioning=Versioning.uri(default="2"),
    openapi_url="/openapi/{version}.json",   # /openapi/1.json, /openapi/2.json
    docs_url="/docs",                        # version 2 (the default, else the newest); /docs/1 for version 1
)
```

- Each document holds that version's operations plus the neutral ones, with the same operation ids in every document, so generated clients keep their method names.
- Deprecated operations have `deprecated: true`, and `x-sunset` when a date is set. Every versioned operation has `x-api-version`.
- Header and query strategies document the version as a parameter; media-type strategies document the response media type.
- A document without the placeholder (and `app.openapi()`) covers all versions. OpenAPI cannot hold two operations on one path and method, so with a same-path strategy it shows the default version, else the newest. Use per-version documents there.

## Clients, caching, tooling

- `ApiClient(..., api_version="2")` and `SyncApiClient(..., api_version="2")` pick that version's routes and send it. A client generated from a per-version document sends its version by itself.
- `@cache_response` and `@idempotent` keep versions apart. For shared caches the `Vary` header is set for you.
- `python -m lauren routes TARGET` prints the version of each route, and the application manifest has a `versioning` section, so a CI diff shows when a version appears or goes.
- `get_all_routes(app)` reports `version` and `deprecation`; `get_route_metadata(app, "GET", "/users/{id:int}", version="2")` selects one.

## WebSockets

Gateways are versioned by path: `@version("2") @ws_controller("/chat")` is served at `/v2/chat` under `uri()`, and `ws.api_version` and an `ApiVersion` hook parameter work. Browsers cannot set headers on a WebSocket handshake, so `@version` on a gateway fails startup under the other strategies; undecorated gateways are neutral there. `@deprecated` on a gateway is refused, because an accepted WebSocket has no response to carry the headers.

## Startup errors

| `detail["reason"]` | Cause |
|---|---|
| `versioning_disabled` | `@version(...)` without `versioning=` |
| `invalid_versioning` | A bad `versioning=` value: unknown default, duplicate or empty `supported`, `any_of(uri())` |
| `unsupported_version_declared` | `@version("9")` is not in `supported=` |
| `api_version_unavailable` | A required `ApiVersion` where a version can never be known |
| `invalid_deprecation` | `sunset` before `on`, a naive `datetime`, `after_sunset="gone"` without `sunset`, an unsafe `link` |
| `unknown_successor` | `successor=` matches no usable route |
| `gateway_version_unsupported`, `gateway_deprecation_unsupported` | See [WebSockets](#websockets) |
| `no_api_versions` | `{version}` in an OpenAPI URL, but the app has no versions |

## Pitfalls

- **Expecting `@version` on a method to add to the controller's set.** It replaces it; list every version the route serves.
- **Turning on `header()` without `default=`.** Clients that send no version now get 400. Set `default="1"` for an API that was unversioned.
- **Dropping `Vary` in a proxy or CDN.** A shared cache then serves v1 bodies to v2 clients. Path versions do not depend on it.
- **Trusting a version for authorization.** Clients choose it freely.
- **Subclassing a versioned controller.** Class declarations are not inherited; repeat `@version` on the subclass.

## Coming from NestJS

| NestJS | Lauren |
|---|---|
| `app.enableVersioning({ type: VersioningType.URI })` | `LaurenFactory.create(..., versioning=Versioning.uri())` |
| `@Controller({ path, version: '1' })`, `@Version('2')` | `@version("1")` on the controller, `@version("2")` on the route |
| `VERSION_NEUTRAL` | `VERSION_NEUTRAL` |
| `defaultVersion` | `default=` (one version) |
| (none) | `@deprecated(...)`, `report=True`, per-version OpenAPI documents |
