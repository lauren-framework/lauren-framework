# Typed API Clients

> `lauren.client.ApiClient` calls a Lauren app's route handlers **by reference** and gives you the
> declared return type back: models, `Created` / `NoContent` wrappers, streams of items, and the
> server's own error classes. It reads the same compiled route and response plans the server
> dispatches with, so what it sends is exactly what the server's extractors read.

## Why

A hand-written client re-describes the contract in another place: URL strings, comma-joined lists,
`dict` results, one `except Exception` for every error. Any of those drifts silently. A typed client
turns "call `GET /users/{id}`" into "call `UserController.get_user` with `id=42`", so a renamed
prefix, parameter or response type is a refactor your editor follows instead of a failure at run time.

## Call handlers in tests

`ApiClient.in_process(app)` drives the app through ASGI on the **current event loop** — no sockets,
the lifespan runs on `async with`.

<!-- docs-contract: run -->
```python
from dataclasses import dataclass

from lauren import (
    Created,
    LaurenFactory,
    NoContent,
    NotFoundError,
    Query,
    controller,
    delete,
    get,
    module,
    post,
    raises,
)
from lauren.client import ApiClient


@dataclass
class UserOut:
    id: int
    name: str


@dataclass
class CreateUser:
    name: str


class UserNotFound(NotFoundError):
    code = "user_not_found"


@controller("/users")
class UserController:
    @get("/{id}")
    @raises(UserNotFound)
    async def get_user(self, id: int) -> UserOut:
        if id == 999:
            raise UserNotFound("no such user", detail={"id": id})
        return UserOut(id, "Ada")

    @post("/")
    async def create(self, body: CreateUser) -> Created[UserOut]:
        return Created(UserOut(7, body.name), location="/users/7")

    @get("/")
    async def search(self, tags: Query[list[str]], limit: int = 10) -> list[UserOut]:
        return [UserOut(i, tag) for i, tag in enumerate(tags)][:limit]

    @delete("/{id}")
    async def remove(self, id: int) -> NoContent:
        return NoContent()


@module(controllers=[UserController])
class AppModule:
    pass


app = LaurenFactory.create(AppModule)

async with ApiClient.in_process(app) as api:
    user = await api.call(UserController.get_user, id=42)
    assert user == UserOut(42, "Ada")                      # the declared type, not a dict

    created = await api.call(UserController.create, body=CreateUser(name="Grace"))
    assert isinstance(created, Created) and created.location == "/users/7"
    assert created.value == UserOut(7, "Grace")

    found = await api.call(UserController.search, tags=["a,b", "c"])   # ?tags=a%2Cb&tags=c
    assert [u.name for u in found] == ["a,b", "c"]
    assert await api.call(UserController.remove, id=1) == NoContent()

    try:
        await api.call(UserController.get_user, id=999)
    except UserNotFound as exc:                            # the class the server raised
        assert exc.code == "user_not_found" and exc.detail == {"id": 999}
```

### What a call does

- **Binding.** `api.call(handler, /, *, route=None, headers=None, timeout=None, **params)` binds `params`
  by **handler parameter name** through the compiled extraction plan: path values are percent-encoded
  by the route's URL template, `Query[list[T]]` repeats its key, headers and cookies use their wire
  names (aliases, `_` becomes `-`), a model body is projected onto its declared type (extra
  attributes are never sent) and encoded with the app's encoder, forms and uploads become
  `application/x-www-form-urlencoded` / `multipart/form-data`, and pagination parameters are
  plain `limit` / `offset` / `page` / `cursor` query values.
- **Rejected before sending.** `Request`, `ExecutionContext`, `BackgroundTasks`, `Session`, injected
  dependencies and state are filled by the server: passing one, an unknown name or omitting a required
  parameter raises `TypeError` naming the accepted parameters. A handler bound to several routes
  (stacked `@get`) needs `route=` — an F10 route name or `(method, path_template)` — otherwise
  `LookupError` lists the candidates. A handler parameter literally named `route`, `headers` or
  `timeout` cannot be passed through `call`.
- **Decoding.** The status picks the declared result (F01): `Created(value, location=...)`
  keeps the `Location` header, `Accepted`, `Ok` and `NoContent()` are rebuilt, and the body is
  validated into the declared type with the app's own type compiler (F02) — dataclasses, `TypedDict`,
  pydantic and msgspec models alike. A success status the route does not declare raises
  `ApiError(code="undeclared_status")`; a body that does not fit its type raises
  `ApiError(code="response_decode_error")` with the validation `issues`.
  `-> str` / `-> bytes` routes return text / bytes, `-> Response` routes a `lauren.Response`,
  paginated routes (`Page[T]`) the envelope as JSON data.
- **Errors.** An error envelope (default, `rfc7807` or `rfc9457`) is re-raised as the **same class the
  server raised**: the route's `@raises` classes first, then every `HTTPError` class defined so far
  (`error_catalog()`), then classes you pass as `ApiClient(..., errors=[MyError])`. The instance is
  rebuilt with `LaurenError.from_payload(...)` — `message`, `detail`, `MethodNotAllowedError.allow`,
  `retry_after`, `ExtractorError.issues`, headers — without calling your `__init__`. A code the client
  does not know raises `ApiError(status, code, message, detail)`, deliberately **not** a
  `LaurenError`: it means "the remote answered something we cannot rebuild".
- **Opt-in checking.** `ApiClient(..., validate_params=True)` validates arguments with the app's
  validators (constraints included) before sending, raising `lauren.validation.ValidationFailed`:
  useful to tell a client bug from a server bug in a test.

## Streams and uploads

A `StreamingResponse[T]` route returns an `ApiStream` of decoded `T` items (NDJSON on the wire); an
`EventStream` route yields `ServerSentEvent`s. Leave the loop early or use `async with` and the
connection closes, which the server sees as a disconnect.

```python
stream = await api.call(TickController.ticks, count=3)      # ApiStream[Tick]
async for tick in stream:
    ...

await api.call(FileController.upload, file=("a.txt", b"hello", "text/plain"), title="T")
```

Uploads accept raw `bytes`, `(filename, bytes)`, `(filename, bytes, content_type)` or a `lauren.UploadFile`.

## Between services, over HTTP

`ApiClient.http(base_url, app=...)` sends the same calls over `httpx`. `app` is the **remote
service's** app imported but never started — its compiled routes are the contract — so a monorepo
can build a client for another service by importing that service's app factory. `httpx` is an
optional dependency: install `lauren[client]`; a missing install raises an `ImportError` that says so.

```python
from users_service import create_users_app
from lauren.client import ApiClient

async with ApiClient.http("https://users.internal", app=create_users_app()) as api:
    user = await api.call(UserController.get_user, id=42)
```

Pass your own `httpx.AsyncClient` (`client=`) for auth, proxies, retries or an `httpx.ASGITransport`;
transport errors (`httpx.HTTPError`) propagate unchanged. Retries, circuit breaking and caching are
deliberately not built in — a `Transport` is one method (`send(RawRequest) -> RawResponse`), so a wrapper
is a few lines.

## Without importing the server

A consumer that must not import the server package builds a **contract** once and loads it anywhere:

<!-- docs-contract: run -->
```python
from lauren.client import ApiClient, ClientContract, InProcessTransport, build_contract

app = LaurenFactory.create(AppModule)               # an app serves one lifespan: build a fresh one per client
contract = build_contract(app)                      # plain JSON data + a stable SHA-256
saved = contract.to_json()
assert ClientContract.from_json(saved).sha256 == contract.sha256

async with InProcessTransport(app) as transport:    # any Transport works; HTTP: base_url=...
    remote = ApiClient.from_contract(saved, transport=transport)
    user = await remote.call("UserController_get_user", id=7)   # route name or operationId
    assert user == {"id": 7, "name": "Ada"}                     # plain JSON: no server types
```

Contract clients call operations by **string** (the F10 route name or the `operationId`), decode bodies
to plain JSON data, and raise `ApiError` for error codes outside the built-in catalog (pass
`errors=[...]` to map your own).

## Synchronous clients

`ApiClient.sync_in_process(app)` returns a `SyncApiClient` on `TestClient`'s persistent event-loop
thread, so synchronous tests get the same typed calls; `SyncApiClient.http(...)` uses `httpx.Client`.
Streaming routes return iterators.

<!-- docs-contract: run -->
```python
from lauren.client import ApiClient

app = LaurenFactory.create(AppModule)
with ApiClient.sync_in_process(app) as sync:
    assert sync.call(UserController.get_user, id=3).name == "Ada"
    assert sync.plan(UserController.get_user).path_template == "/users/{id}"
```

An app already driven by a `TestClient` / `AsyncTestClient` cannot be driven by a second client:
share it with `ApiClient.in_process(app, client=existing)` (or `SyncApiClient.in_process(app, client=...)`).

## Route plans

The client is built on `lauren.reflect.get_route_plan(app, handler, route=None)`, a read-only
`RoutePlan` that works before startup: method, path template, F10 name, client-facing `ParamPlan`s
(source, wire name, array, required), the `BodyPlan` (json / form / multipart / bytes / stream), the
declared `ResultPlan`s with their typed wrappers, `@raises` classes and server-filled parameters. Use it
for your own tooling instead of reading private attributes.

<!-- docs-contract: run -->
```python
from lauren.reflect import get_route_plan

plan = get_route_plan(app, UserController.search)
assert (plan.method, plan.path_template) == ("GET", "/users")
assert [(p.name, p.source, p.wire_name, p.array) for p in plan.params] == [
    ("tags", "query", "tags", True),
    ("limit", "query", "limit", False),
]
```

## Generate a standalone Python client

For consumers that cannot import the server at all, `generate_python_client` writes a typed package
from the OpenAPI document (F06): `dataclass` models (or `pydantic` with `models="pydantic"`), one error
class per documented error `code`, keyword-only typed methods, and a sync and an async client over
`httpx` — the package needs `httpx` only, never `lauren`, and passes `mypy --strict`.

<!-- docs-contract: run -->
```python
import tempfile

from lauren.client import generate_python_client

generated = generate_python_client(app, package="users_client")
assert "def get_user(self, *, id: int) -> UserOut:" in generated.files["client.py"]
assert "class UserNotFoundError(ApiError)" in generated.files["errors.py"]   # from @raises(UserNotFound)

with tempfile.TemporaryDirectory() as directory:
    generated.write(directory)                      # users_client/ with py.typed and .lauren-client.json
    assert generated.check(directory).ok            # the committed copy matches the contract
    app_changed = generate_python_client({**app.openapi(), "info": {"title": "v2", "version": "2"}}, package="users_client")
    assert not app_changed.check(directory).ok      # drift: the document changed
```

Add `lauren_extensions` to the app's `OpenAPIConfig(transformers=[...])` and the document carries
`x-lauren-route-name` and `x-lauren-controller` on every operation (error responses already list
`x-lauren-error-codes` for each `@raises`), which generators use for stable names.

### Keep committed clients honest

`.lauren-client.json` stores `contract_sha256` (SHA-256 of the canonical OpenAPI document) plus a
digest per operation and schema. `GeneratedClient.check(directory)` returns a `ClientDrift` whose
`summary()` lists missing, changed and unexpected files and the operations and schemas that changed:

```python
drift = generate_python_client(create_app(), package="users_client").check("clients/users_client")
if not drift.ok:
    raise SystemExit(drift.summary())   # a CI gate, in the spirit of `nox -s llms_check`
```

## TypeScript and other languages

The same OpenAPI 3.1 document works with off-the-shelf generators (openapi-typescript, hey-api,
orval, openapi-generator): F06 pins `operationId`s, `style` / `explode` for list parameters, per-status
responses and error codes. A first-party TypeScript generator belongs to `lauren-cli`
(`lauren generate client`, planned); everything it needs — the document, `ClientContract`, route plans —
is the public surface described here.

## Limits

- Parameter types are checked at run time (`validate_params=True`), not statically: handler
  signatures contain server-injected parameters, which a `ParamSpec` cannot exclude. Generated clients
  give fully static parameters.
- `Stream[T]` request bodies accept a list or iterable (sent as NDJSON), not an async iterator.
- A `str` path value containing `/` cannot be routed (the router decodes `%2F` first); wildcards
  (`{*path}`) keep their separators.
- Cookie values must fit RFC 6265 cookie-octets and header values cannot contain control characters;
  the client raises `ValueError` instead of sending something the server would read differently.
- WebSocket clients, retries, caching and framework bindings are out of scope.
