"""Builder edge cases: callbacks that fail, parameter styles, error modes, odd documents."""

from __future__ import annotations

from dataclasses import dataclass
from typing import Any

import pytest

from lauren import (
    LaurenFactory,
    OpenAPIConfig,
    OpenAPISchemaError,
    Query,
    QueryField,
    controller,
    get,
    module,
    post,
)
from lauren.openapi import OpenAPIDocument, RouteInfo, WebhookSpec


def _build(*controllers: type, config: OpenAPIConfig | None = None) -> Any:
    @module(controllers=list(controllers))
    class Root:
        pass

    return LaurenFactory.create(Root, openapi=config or OpenAPIConfig(ui=[]))


def _reasons(app: Any) -> set[str]:
    return {issue.reason for issue in app.openapi_issues}


@controller("/things", tags=["things"])
class Things:
    @get("/")
    async def list_things(self) -> list[str]:
        return []

    @get("/hidden", include_in_schema=False)
    async def hidden(self) -> str:
        return "x"


def test_a_failing_document_filter_is_reported_and_drops_the_route() -> None:
    def explode(info: RouteInfo) -> bool:
        raise RuntimeError("filter blew up")

    app = _build(
        Things, config=OpenAPIConfig(ui=[], documents=[OpenAPIDocument("/things.json", include=explode)])
    )

    assert "document_filter_error" in _reasons(app)
    assert app.openapi("/things.json")["paths"] == {}


def test_a_filter_selecting_a_hidden_route_is_reported() -> None:
    app = _build(
        Things, config=OpenAPIConfig(ui=[], documents=[OpenAPIDocument("/all.json", include=lambda i: True)])
    )

    assert "hidden_route_in_document" in _reasons(app)
    assert "/things/hidden" not in app.openapi("/all.json")["paths"]


def test_operation_id_callables_may_fail_or_return_nonsense() -> None:
    def explode(info: RouteInfo) -> str:
        raise RuntimeError("no id for you")

    failing = _build(Things, config=OpenAPIConfig(ui=[], operation_ids=explode))
    blank = _build(Things, config=OpenAPIConfig(ui=[], operation_ids=lambda info: "  "))
    constant = _build(Things, config=OpenAPIConfig(ui=[], operation_ids=lambda info: "same"))

    assert {"operation_id_error", "invalid_operation_id"} <= _reasons(failing)
    assert "invalid_operation_id" in _reasons(blank)
    assert failing.openapi()["paths"]["/things"]["get"]["operationId"].startswith("operation_")
    assert constant.openapi()["paths"]["/things"]["get"]["operationId"] == "same"


def test_strict_mode_turns_builder_issues_into_a_startup_error() -> None:
    with pytest.raises(OpenAPISchemaError) as caught:
        _build(Things, config=OpenAPIConfig(ui=[], strict=True, operation_ids=lambda info: ""))

    assert caught.value.detail["issues"][0]["reason"] == "invalid_operation_id"


@dataclass
class Paging:
    page: int = 1


@controller("/params")
class Params:
    @get("/")
    async def search(
        self,
        ids: Query[list[int]],
        tag: Query[str] = QueryField(default="x", examples=["a", "b"]),
        mode: Query[str] = QueryField(default="fast", example="fast"),
        page: Query[int] = QueryField(default=1),
        model: Query[Paging] = QueryField(),  # type: ignore[assignment]
    ) -> str:
        return "ok"


def test_array_query_parameters_are_form_exploded_and_examples_documented() -> None:
    parameters = {
        (p["in"], p["name"]): p for p in _build(Params).openapi()["paths"]["/params"]["get"]["parameters"]
    }

    assert parameters[("query", "ids")]["style"] == "form" and parameters[("query", "ids")]["explode"] is True
    assert parameters[("query", "tag")]["schema"]["examples"] == ["a", "b"]
    assert parameters[("query", "mode")]["example"] == "fast"


def test_a_parameter_declared_twice_is_reported_once() -> None:
    app = _build(Params)

    assert "duplicate_parameter" in _reasons(app)
    names = [p["name"] for p in app.openapi()["paths"]["/params"]["get"]["parameters"]]
    assert names.count("page") == 1


@controller("/extra")
class Extra:
    @get("/", openapi_extra={"responses": {"200": {"x-audit": True}}, "x-owner": "platform"})
    async def show(self) -> str:
        return "ok"

    @post("/", status_code=201)
    async def create(self) -> str:
        return "ok"


def test_openapi_extra_is_deep_merged_into_the_operation() -> None:
    operation = _build(Extra).openapi()["paths"]["/extra"]["get"]

    assert operation["x-owner"] == "platform"
    assert operation["responses"]["200"]["x-audit"] is True
    assert operation["responses"]["200"]["description"]


def test_include_500_documents_a_server_error_on_every_operation() -> None:
    document = _build(Extra, config=OpenAPIConfig(ui=[], include_500=True)).openapi()

    assert all("500" in op["responses"] for item in document["paths"].values() for op in item.values())


def test_webhook_descriptions_and_custom_responses_reach_the_document() -> None:
    hook = WebhookSpec(
        "order.created",
        Paging,
        description="Sent when an order is placed.",
        responses={"202": {"description": "Queued"}},
    )

    document = _build(Extra, config=OpenAPIConfig(ui=[], webhooks=[hook])).openapi()

    operation = document["webhooks"]["order.created"]["post"]
    assert operation["description"] == "Sent when an order is placed."
    assert list(operation["responses"]) == ["202"]


def test_path_items_may_carry_non_operation_keys() -> None:
    def decorate(document: dict[str, Any], context: Any) -> None:
        document["paths"]["/extra"]["summary"] = "path level"

    app = _build(Extra, config=OpenAPIConfig(ui=[], transformers=[decorate]))

    assert app.openapi_issues == ()
    assert app.openapi()["paths"]["/extra"]["summary"] == "path level"


def test_a_cyclic_document_is_reported_and_cannot_be_served() -> None:
    def cycle(document: dict[str, Any], context: Any) -> None:
        loop: dict[str, Any] = {}
        loop["self"] = loop
        document["x-loop"] = loop

    with pytest.raises(OpenAPISchemaError, match="not JSON serializable"):
        _build(Extra, config=OpenAPIConfig(ui=[], transformers=[cycle]))
