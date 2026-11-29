"""The document cannot lie: every documented operation is exercised and checked.

For each operation in the generated OpenAPI document a request is built from the
documented parameters and body schema, sent through ``TestClient``, and the
response must use a documented status whose body validates against the
documented schema.
"""

from __future__ import annotations

import re
from dataclasses import dataclass
from typing import Any, TypedDict

import pytest

from lauren import (
    Created,
    Json,
    LaurenFactory,
    NoContent,
    NotFoundError,
    OpenAPIConfig,
    Query,
    controller,
    delete,
    get,
    module,
    post,
    raises,
)
from lauren.testing import TestClient

jsonschema = pytest.importorskip("jsonschema")
spec_validator = pytest.importorskip("openapi_spec_validator")


@dataclass
class Item:
    id: int
    name: str
    price: float | None = None


@dataclass
class ItemIn:
    name: str
    price: float | None = None


class Summary(TypedDict):
    count: int
    names: list[str]


@dataclass
class Filters:
    q: str | None = None
    limit: int = 10


ITEMS = {1: Item(1, "ada", 2.5)}


@controller("/items", tags=["items"])
class ItemController:
    @get("/")
    async def list_items(self, filters: Query[Filters]) -> list[Item]:
        return [item for item in ITEMS.values() if filters.q is None or filters.q in item.name][
            : filters.limit
        ]

    @get("/summary")
    async def summary(self) -> Summary:
        return {"count": len(ITEMS), "names": [item.name for item in ITEMS.values()]}

    @get("/{id}")
    @raises(NotFoundError)
    async def show(self, id: int) -> Item:
        if id not in ITEMS:
            raise NotFoundError(f"no item {id}")
        return ITEMS[id]

    @post("/")
    async def create(self, body: Json[ItemIn]) -> Created[Item]:
        item = Item(len(ITEMS) + 1, body.name, body.price)
        return Created(item, location=f"/items/{item.id}")

    @delete("/{id}")
    async def remove(self, id: int) -> NoContent:
        return NoContent()


@module(controllers=[ItemController])
class ItemModule:
    pass


def _resolve(schema: dict[str, Any], document: dict[str, Any]) -> dict[str, Any]:
    return {**schema, "components": document["components"]}


def _example(schema: dict[str, Any], document: dict[str, Any]) -> Any:
    """A minimal value for the documented schema (required fields only)."""
    if "$ref" in schema:
        return _example(document["components"]["schemas"][schema["$ref"].rsplit("/", 1)[-1]], document)
    if "anyOf" in schema:
        return _example(schema["anyOf"][0], document)
    kind = schema.get("type")
    if isinstance(kind, list):
        kind = next(item for item in kind if item != "null")
    if kind == "object":
        properties = schema.get("properties", {})
        return {name: _example(properties[name], document) for name in schema.get("required", [])}
    return {"string": "x", "integer": 1, "number": 1.5, "boolean": True, "array": []}.get(kind)


def _operations(document: dict[str, Any]):
    for path, item in document["paths"].items():
        for method, operation in item.items():
            yield path, method, operation


@pytest.fixture(scope="module")
def app():
    return LaurenFactory.create(ItemModule, openapi=OpenAPIConfig(strict=True, ui=[]))


def test_the_document_is_a_valid_openapi_3_1_document(app) -> None:
    document = app.openapi()

    spec_validator.validate(document)
    assert document["openapi"] == "3.1.0"
    assert "nullable" not in str(document)


def test_every_documented_operation_answers_with_a_documented_status_and_schema(app) -> None:
    document = app.openapi()
    client = TestClient(app)
    checked = 0

    for path, method, operation in _operations(document):
        url = re.sub(r"\{[^}]+\}", "1", path)
        kwargs: dict[str, Any] = {}
        if "requestBody" in operation:
            media, body = next(iter(operation["requestBody"]["content"].items()))
            assert media == "application/json"
            kwargs["json"] = _example(body["schema"], document)
        response = getattr(client, method)(url, **kwargs)

        documented = operation["responses"]
        assert str(response.status_code) in documented, (
            method,
            path,
            response.status_code,
            sorted(documented),
        )
        content = documented[str(response.status_code)].get("content")
        if content:
            media_type = response.header("content-type").split(";")[0]
            assert media_type in content, (method, path, media_type, sorted(content))
            schema = content[media_type]["schema"]
            jsonschema.Draft202012Validator(_resolve(schema, document)).validate(response.json())
        else:
            assert response.content == b""
        checked += 1

    assert checked == 5


def test_undocumented_inputs_are_rejected_with_the_documented_validation_status(app) -> None:
    document = app.openapi()
    client = TestClient(app)

    assert "422" in document["paths"]["/items/{id}"]["get"]["responses"]
    assert client.get("/items/not-a-number").status_code == 422
    assert client.get("/items/404").status_code == 404
    assert "404" in document["paths"]["/items/{id}"]["get"]["responses"]
