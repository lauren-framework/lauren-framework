# OpenAPI Contracts and Docs UIs

> `OpenAPIConfig` builds the OpenAPI 3.1 document **once at startup** from the same compiled
> plans the router dispatches with, caches the bytes, and serves them (and the docs UIs)
> without touching your handlers.

## Configure

Pass one `OpenAPIConfig` as `openapi=` to `LaurenFactory.create` or `Lauren(...)`. The
older `openapi_info=` / `docs_url=` / `title=` options keep working, but cannot be mixed
with `openapi=` (a `OpenAPISchemaError` with `reason="conflicting_config"` is raised).

<!-- docs-contract: run -->
```python
from dataclasses import dataclass

from lauren import LaurenFactory, OpenAPIConfig, controller, get, module
from lauren.openapi import DocsUI, OpenAPIDocument, WebhookSpec
from lauren.testing import TestClient


@dataclass
class Pet:
    id: int
    name: str


@controller("/pets", tags=["pets"])
class PetController:
    @get("/{id}")
    async def show(self, id: int) -> Pet:
        return Pet(id, "Rex")


@module(controllers=[PetController])
class PetModule:
    pass


config = OpenAPIConfig(
    info={"title": "Pets", "version": "2.0.0"},
    strict=True,                                  # fail startup on a type that cannot be described
    ui=(DocsUI("swagger", path="/docs"), DocsUI("redoc", path="/redoc")),
    webhooks=(WebhookSpec("pet.created", Pet),),
    documents=(OpenAPIDocument("/pets.json", include=lambda route: "pets" in route.tags),),
)
app = LaurenFactory.create(PetModule, openapi=config)

spec = app.openapi()
assert spec["openapi"] == "3.1.0" and spec["info"]["title"] == "Pets"
assert "pet.created" in spec["webhooks"]
assert set(spec["paths"]["/pets/{id}"]["get"]["responses"]) == {"200", "422"}
assert list(app.openapi("/pets.json")["paths"]) == ["/pets/{id}"]
assert app.openapi_issues == ()

client = TestClient(app)
assert client.get("/openapi.json").json() == spec            # served from cached bytes
assert client.get("/docs/init.js").status_code == 200        # no inline script: CSP-safe
```

| Field | Default | Meaning |
|---|---|---|
| `info` | `None` | `info` block (`title`, `version`, `description`). |
| `url` | `"/openapi.json"` | JSON endpoint; `None` disables it. |
| `strict` | `False` | Raise `OpenAPISchemaError` at startup when a type cannot be described. Otherwise issues are logged and kept on `app.openapi_issues`. Use `strict=True` in CI. |
| `operation_ids` | `"controller_method"` | `"method"`, or a callable taking a `RouteInfo`. |
| `component_names` | `"short"` | `"qualified"`, or a callable taking the type. |
| `error_responses` | `"auto"` | `"auto"` adds `422`/`401`/`403`/`413`/`415`/`406` from the compiled plan, `"declared"` only `@raises`, `"none"` nothing. |
| `include_500` | `False` | Document a `500` on every operation. |
| `servers`, `tags`, `security_schemes` | empty | Passed through to the document. |
| `ui` | Swagger at `/docs` | A sequence of `DocsUI(kind, path=..., document=..., options=...)`; `kind` is `swagger`, `redoc`, `scalar` or `elements`. |
| `assets` | `DocsAssets.cdn()` | Where UI bundles load from; use `DocsAssets.urls(...)` or self-hosted files. |
| `webhooks` | empty | `WebhookSpec(name, payload)` entries for the `webhooks` section. |
| `documents` | empty | Extra `OpenAPIDocument(url, include=..., tags=..., modules=..., versions=...)` filtered views. |
| `transformers` | empty | Callables `(document, OpenAPIContext) -> None` run once at build time. |
| `build` | `None` | `"startup"` or `"lazy"`; default builds at startup whenever a document or UI is enabled. |

## What the document reflects

* Schemas come from the framework's own type compiler (dataclasses, Pydantic, msgspec,
  `TypedDict`, `Discriminated[...]`), emitted as OpenAPI 3.1 / JSON Schema 2020-12:
  `Optional[int]` is `type: [integer, null]`, unions are `anyOf`, `bytes` is
  `contentMediaType`, `Literal` is `const` / `enum`.
* Typed inputs (path, query, header, body) add the automatic `422` validation response.
* Routes accept `openapi_extra=` and `examples=`; controllers and routes honour
  `include_in_schema=`.

## CSP-safe documentation pages

The UI pages contain **no inline script**: the HTML carries `data-*` attributes and loads
`<ui path>/init.js` (served by the app) plus the UI bundle. A strict
`Content-Security-Policy: script-src 'self' <cdn>` therefore works; set `DocsAssets` to
self-host the bundles when no CDN is allowed.

`strict` stays `False` by default in 1.x; lauren 2.0 will flip it.
