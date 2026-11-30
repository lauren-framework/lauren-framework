---
name: generating-lauren-clients
description: Call a Lauren API from Python with types instead of URL strings. Use lauren.client.ApiClient (in_process for tests, http for service-to-service, from_contract when the server cannot be imported, SyncApiClient for sync code) to call route handlers by reference and get the declared return type, Created/NoContent wrappers, streams and the server's own error classes back; build_contract / generate_python_client to ship a standalone typed httpx client package with a drift check; get_route_plan to read a route's wire plan. Prefer this over hand-written client.get(f"/users/{id}") calls, comma-joined list parameters and dict assertions.
---

# Typed Clients: calling a Lauren API by reference

Hand-written clients re-describe the contract: URL strings, `dict` results, one `except` for every
error. `lauren.client` reads the app's compiled plans instead, so what it sends is what the server's
extractors read back and what it returns is the declared type.

## Pick a client

| Situation | Use |
|---|---|
| Async test, same process | `async with ApiClient.in_process(app) as api:` |
| Sync test | `with ApiClient.sync_in_process(app) as api:` |
| Another service (you can import its app factory) | `ApiClient.http("https://users.internal", app=create_users_app())` |
| A consumer that must not import the server | `ApiClient.from_contract(contract_json, base_url=...)`, call by route name / `operationId` |
| Ship an SDK | `generate_python_client(app, package="users_client")` |
| Read what a route expects | `lauren.reflect.get_route_plan(app, UserController.get_user)` |

`ApiClient.http` needs `httpx` (`pip install "lauren[client]"`); the in-process clients need nothing extra.

## Call a handler

```python
from lauren import NotFoundError
from lauren.client import ApiClient

async with ApiClient.in_process(app) as api:
    user = await api.call(UserController.get_user, id=42)                  # -> UserOut
    created = await api.call(UserController.create, body=CreateUser(name="Ada"))
    assert created.location == f"/users/{created.value.id}"                # Created[UserOut]
    page = await api.call(MenuController.list, dietary=["vegan", "halal"])  # ?dietary=vegan&dietary=halal
    try:
        await api.call(UserController.get_user, id=999)
    except NotFoundError as exc:                                           # the class the server raised
        assert exc.code == "not_found"
```

- Parameters bind by **handler parameter name**; path, query, header, cookie, body, form fields and
  uploads (`("a.txt", b"...", "text/plain")`) are all passed as keyword arguments.
- A handler on several routes (stacked `@get`) needs `route="users.show"` or `route=("GET", "/users/{id}")`.
- Server-filled parameters (`Request`, `BackgroundTasks`, `Session`, DI) cannot be passed; unknown or
  missing names raise `TypeError` before anything is sent.
- `StreamingResponse[T]` routes return an `ApiStream` (`async for item in stream`); `EventStream` routes
  yield `ServerSentEvent`s. Close early with `async with`.
- `validate_params=True` validates arguments with the app's validators first (`ValidationFailed`).

## Errors

An error envelope (default, `rfc7807`, `rfc9457`) is re-raised as the server's class: the route's
`@raises` classes first, then every `HTTPError` subclass defined so far, then `errors=[MyError]`. A
validation 422 is an `ExtractorError` with `.issues`. An unknown `code` raises `ApiError(status, code,
message, detail)` — **not** a `LaurenError`. A success status the route does not declare raises
`ApiError(code="undeclared_status")`.

## Generate a standalone package and gate drift

```python
from lauren.client import generate_python_client

generated = generate_python_client(app, package="users_client", models="dataclass")  # or "pydantic"
generated.write("clients/users_client")            # models, errors, sync + async clients, py.typed
drift = generated.check("clients/users_client")    # in CI: fail when the committed copy is stale
if not drift.ok:
    raise SystemExit(drift.summary())
```

The package needs `httpx` only. Add `OpenAPIConfig(transformers=[lauren_extensions])` so operations carry
`x-lauren-route-name` / `x-lauren-controller`. Commit the output and run the check in CI. A TypeScript
generator belongs to `lauren-cli`; any OpenAPI 3.1 generator works on the same document.

## Do not

- Hand-write frontend or service types for a Lauren API, or build `f"/users/{id}"` URLs in tests.
- Join list parameters with commas on the client: `Query[list[T]]` reads repeated keys.
- Catch `Exception` around `api.call` to inspect `.status`: catch the server's error class (or
  `ApiError` for unknown codes).
- Drive one app with two independent test clients; share one with `ApiClient.in_process(app, client=...)`.

See `docs/guides/typed-clients.md` and the **Typed Clients** section of `llms-full.txt`.
