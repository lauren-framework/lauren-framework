"""Validation of ``OpenAPIConfig`` and its value objects, and the document validator."""

from __future__ import annotations

from dataclasses import dataclass
from typing import Any

import pytest

from lauren import LaurenFactory, OpenAPIConfig, controller, get, module
from lauren.exceptions import OpenAPISchemaError
from lauren.openapi import OpenAPIDocument, WebhookSpec


def _reason(factory: Any, **kwargs: Any) -> tuple[str, str | None]:
    with pytest.raises(OpenAPISchemaError) as caught:
        factory(**kwargs)
    detail = caught.value.detail
    return detail["reason"], detail.get("field")


@pytest.mark.parametrize(
    ("kwargs", "field"),
    [
        ({"url": "docs"}, "openapi.url"),
        ({"strict": 1}, "strict"),
        ({"include_500": "yes"}, "include_500"),
        ({"operation_ids": "x"}, "operation_ids"),
        ({"component_names": "x"}, "component_names"),
        ({"error_responses": "x"}, "error_responses"),
        ({"build": "x"}, "build"),
        ({"assets": 1}, "assets"),
        ({"info": [1]}, "info"),
        ({"security_schemes": 1}, "security_schemes"),
        ({"ui": "swagger"}, "ui"),
        ({"webhooks": [1]}, "webhooks"),
        ({"documents": [1]}, "documents"),
        ({"transformers": [1]}, "transformers"),
        ({"servers": ["x"]}, "servers"),
        ({"url": None}, "url"),
    ],
)
def test_config_rejects_invalid_values(kwargs: dict[str, Any], field: str) -> None:
    assert _reason(OpenAPIConfig, **kwargs) == ("invalid_config", field)


def test_config_rejects_duplicate_urls() -> None:
    assert _reason(OpenAPIConfig, url="/docs") == ("duplicate_document_url", None)


def test_config_snapshots_its_mappings_and_sequences() -> None:
    info = {"title": "T", "version": "1"}
    config = OpenAPIConfig(info=info, servers=[{"url": "/api"}], tags=[{"name": "a"}])
    info["title"] = "changed"

    assert config.info["title"] == "T"
    assert isinstance(config.servers, tuple) and config.servers[0]["url"] == "/api"
    with pytest.raises(TypeError):
        config.info["title"] = "again"  # type: ignore[index]


@pytest.mark.parametrize(
    ("kwargs", "field"),
    [
        ({"name": ""}, "name"),
        ({"name": "x", "method": "BAD"}, "method"),
        ({"name": "x", "responses": [1]}, "responses"),
    ],
)
def test_webhook_spec_rejects_invalid_values(kwargs: dict[str, Any], field: str) -> None:
    assert _reason(WebhookSpec, payload=int, **kwargs) == ("invalid_config", field)


@pytest.mark.parametrize(
    ("kwargs", "field"),
    [
        ({"url": "x"}, "document.url"),
        ({"url": "/x", "include": 1}, "include"),
        ({"url": "/x", "info": 1}, "info"),
        ({"url": "/x", "tags": "a"}, "tags"),
        ({"url": "/x", "modules": [1]}, "modules"),
    ],
)
def test_document_rejects_invalid_values(kwargs: dict[str, Any], field: str) -> None:
    assert _reason(OpenAPIDocument, **kwargs) == ("invalid_config", field)


def test_webhook_method_is_normalised() -> None:
    assert WebhookSpec("x", int, method="put").method == "PUT"


@dataclass
class Thing:
    id: int


@controller("/things")
class ThingController:
    @get("/{id}")
    async def show(self, id: int) -> Thing:
        return Thing(id)


@module(controllers=[ThingController])
class ThingModule:
    pass


def _corrupt(doc: dict[str, Any], context: Any) -> None:
    doc["openapi"] = "3.0.0"
    doc["info"] = {"title": "", "version": 1}
    doc["webhooks"] = []
    paths = doc["paths"]
    paths["no-slash"] = {"get": {"operationId": "a", "responses": {"200": {"description": "ok"}}}}
    paths["/bad-item"] = 1
    operation = paths["/things/{id}"]["get"]
    paths["/dup"] = {
        "get": {"operationId": operation["operationId"], "responses": {"200": {"description": "ok"}}},
        "put": 1,
        "post": {"operationId": " ", "responses": {}},
        "patch": {
            "operationId": "p",
            "responses": {
                "20": {"description": "bad status"},
                "204": {"description": "empty", "content": {"application/json": {}}},
                "default": {},
                "200": {"description": "ok"},
            },
            "parameters": [
                1,
                {"$ref": "#/components/parameters/x"},
                {"name": "", "in": "query"},
                {"name": "a", "in": "query"},
                {"name": "a", "in": "query"},
                {"name": "p", "in": "path"},
            ],
        },
        "delete": {"operationId": "d", "responses": {"200": {"description": "ok"}}, "parameters": 1},
    }
    doc["components"]["schemas"]["Bad"] = {
        "type": "object",
        "nullable": True,
        "properties": {"nullable": {"type": "string"}},
        "example": {"nullable": True},
        "allOf": [{"$ref": "#/components/schemas/Missing"}],
    }


def test_document_validator_reports_every_contract_violation() -> None:
    config = OpenAPIConfig(transformers=[_corrupt])

    app = LaurenFactory.create(ThingModule, openapi=config)

    reasons = {issue.reason for issue in app.openapi_issues}
    assert reasons >= {
        "invalid_document",
        "invalid_operation",
        "invalid_operation_id",
        "duplicate_operation_id",
        "invalid_response",
        "invalid_response_status",
        "body_not_allowed",
        "invalid_parameter",
        "duplicate_parameter",
        "unresolved_reference",
        "invalid_nullability",
    }
    assert all(issue.to_dict()["reason"] == issue.reason for issue in app.openapi_issues)


def test_strict_mode_raises_with_the_collected_issues() -> None:
    config = OpenAPIConfig(strict=True, transformers=[_corrupt])

    with pytest.raises(OpenAPISchemaError) as caught:
        LaurenFactory.create(ThingModule, openapi=config)

    assert caught.value.detail["issues"]


def test_transformer_contract_violations_become_issues() -> None:
    def returns_value(doc: dict[str, Any], context: Any) -> Any:
        return {"replaced": True}

    def explodes(doc: dict[str, Any], context: Any) -> None:
        raise RuntimeError("boom")

    app = LaurenFactory.create(ThingModule, openapi=OpenAPIConfig(transformers=[returns_value, explodes]))

    by_reason = {issue.reason: issue for issue in app.openapi_issues}
    assert set(by_reason) >= {"invalid_transformer", "transformer_error"}
    assert "boom" in by_reason["transformer_error"].message
