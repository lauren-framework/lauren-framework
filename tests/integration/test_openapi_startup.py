"""OpenAPI is a startup-built contract, not a request-time reflection pass."""

from __future__ import annotations

from dataclasses import dataclass

from lauren import Created, Form, LaurenFactory, Query, controller, get, module, post
from lauren.openapi import DocsUI, OpenAPIConfig
from lauren.testing import TestClient


@dataclass
class Filters:
    query: str
    limit: int = 10


@dataclass
class Item:
    id: int
    note: str | None = None


@controller("/contract")
class Contract:
    @get("/items")
    async def items(self, filters: Query[Filters]) -> list[Item]:
        return [Item(1)]

    @get("/text")
    async def text(self) -> str:
        return "hello"

    @post("/items")
    async def create(self, body: Form[Item]) -> Created[Item]:
        return Created(body)


@module(controllers=[Contract])
class Root:
    pass


def test_openapi_is_cached_and_exposed_only_as_independent_copies() -> None:
    app = LaurenFactory.create(Root, openapi=OpenAPIConfig(strict=True, ui=[]))
    document = app.openapi()
    document["info"]["title"] = "modified"
    assert app.openapi()["info"]["title"] != "modified"
    with TestClient(app) as client:
        response = client.get("/openapi.json")
        unchanged = client.get("/openapi.json", headers={"if-none-match": response.headers["etag"]})
    assert response.status_code == 200
    assert unchanged.status_code == 304 and unchanged.body == b""


def test_compiled_parameter_shapes_and_runtime_response_media_are_documented() -> None:
    app = LaurenFactory.create(Root, openapi=OpenAPIConfig(strict=True, ui=[]))
    paths = app.openapi()["paths"]
    parameters = paths["/contract/items"]["get"]["parameters"]
    assert [parameter["name"] for parameter in parameters] == ["query", "limit"]
    assert "text/plain" in paths["/contract/text"]["get"]["responses"]["200"]["content"]
    assert "201" in paths["/contract/items"]["post"]["responses"]
    assert paths["/contract/items"]["get"]["operationId"] == "Contract_items"


def test_configured_scalar_docs_use_external_bootstrap_scripts() -> None:
    app = LaurenFactory.create(Root, openapi=OpenAPIConfig(ui=[DocsUI("scalar", path="/reference")]))
    with TestClient(app) as client:
        response = client.get("/reference")
        bootstrap = client.get("/reference/init.js")
    assert response.status_code == 200
    assert "<script>" not in response.text
    assert bootstrap.status_code == 200
