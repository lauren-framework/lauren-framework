"""Semantic OpenAPI contracts use the same plans as HTTP dispatch."""

from __future__ import annotations

from dataclasses import dataclass
from typing import Annotated

import pytest

from lauren import (
    ContentConfig,
    EventStream,
    Json,
    Lauren,
    LaurenFactory,
    NoContent,
    NotFoundError,
    OpenAPIConfig,
    OpenAPISchemaError,
    Query,
    QueryField,
    Response,
    controller,
    get,
    module,
    post,
    raises,
    use_guards,
)
from lauren.logging import InMemoryLogger, LogLevel
from lauren.openapi import OpenAPIDocument, WebhookSpec
from lauren.testing import TestClient


def _app(*controllers, config=None, **kwargs):
    @module(controllers=list(controllers))
    class Root:
        pass

    return LaurenFactory.create(Root, openapi=config or OpenAPIConfig(strict=True, ui=[]), **kwargs)


def _valid(document):
    validator = pytest.importorskip("openapi_spec_validator")
    validator.validate(document)


@dataclass
class Payload:
    value: int


@controller("/responses")
class Responses:
    @get("/empty")
    async def empty(self) -> NoContent:
        return NoContent()

    @get("/raw")
    async def raw(self) -> bytes:
        return b"bytes"

    @get("/events")
    async def events(self) -> EventStream:
        async def values():
            yield "hello"

        return EventStream(values())

    @get("/html")
    async def html(self) -> Response:
        return Response(b"<h1>hello</h1>", media_type="text/html")


def test_response_media_and_no_content_are_structurally_valid() -> None:
    document = _app(Responses).openapi()
    paths = document["paths"]
    assert "content" not in paths["/responses/empty"]["get"]["responses"]["204"]
    assert "application/octet-stream" in paths["/responses/raw"]["get"]["responses"]["200"]["content"]
    assert "text/event-stream" in paths["/responses/events"]["get"]["responses"]["200"]["content"]
    assert paths["/responses/events"]["get"]["x-streaming"] is True
    assert "content" not in paths["/responses/html"]["get"]["responses"]["200"]
    _valid(document)


@pytest.mark.parametrize("legacy", ["docs_url", "openapi_url", "openapi_info"])
def test_legacy_factory_options_cannot_mix_with_config_even_as_none(legacy) -> None:
    with pytest.raises(OpenAPISchemaError) as caught:
        _app(Responses, **{legacy: None})
    assert caught.value.detail["reason"] == "conflicting_config"


def test_imperative_config_passthrough_and_stable_method_ids() -> None:
    app = Lauren(openapi=OpenAPIConfig(strict=True, ui=[]))

    @app.get("/value")
    async def value() -> int:
        return 1

    with TestClient(app) as client:
        response = client.get("/openapi.json")
    assert response.status_code == 200
    assert response.json()["paths"]["/value"]["get"]["operationId"] == "value"
    with pytest.raises(OpenAPISchemaError):
        Lauren(openapi=OpenAPIConfig(), title="custom")


def test_document_and_ui_state_is_owned_by_each_app() -> None:
    one = _app(Responses, config=OpenAPIConfig(info={"title": "One"}, ui=[]))
    two = _app(Responses, config=OpenAPIConfig(info={"title": "Two"}, ui=[]))
    with TestClient(one) as first, TestClient(two) as second:
        first_response = first.get("/openapi.json")
        second_response = second.get("/openapi.json")
        again = first.get("/openapi.json")
    assert first_response.json()["info"]["title"] == again.json()["info"]["title"] == "One"
    assert second_response.json()["info"]["title"] == "Two"


def test_serving_documents_never_reenters_the_builder(monkeypatch) -> None:
    app = _app(Responses)

    def forbidden(*args, **kwargs):
        raise AssertionError("startup already built the document")

    monkeypatch.setattr("lauren._asgi._openapi.generate_openapi", forbidden)
    with TestClient(app) as client:
        first = client.get("/openapi.json")
        second = client.get("/openapi.json", headers={"if-none-match": "W/" + first.headers["etag"]})
    assert first.status_code == 200 and second.status_code == 304


def test_strict_schema_errors_are_contextual_and_lenient_errors_are_observable() -> None:
    class Unsupported:
        pass

    @controller("/unsupported")
    class UnsupportedController:
        @get("/")
        async def value(self) -> Unsupported:
            return Unsupported()

    with pytest.raises(OpenAPISchemaError) as caught:
        _app(UnsupportedController)
    issue = caught.value.detail["issues"][0]
    assert (issue["route"], issue["method"], issue["location"]) == ("/unsupported", "GET", "response")
    log = InMemoryLogger(level=LogLevel.VERBOSE)
    app = _app(UnsupportedController, config=OpenAPIConfig(strict=False, ui=[]), logger=log)
    assert app.openapi_issues
    assert any(record.context == "OpenAPI" and record.level == LogLevel.WARN for record in log.records)


def test_duplicate_explicit_operation_ids_fail_at_startup() -> None:
    @controller("/duplicates")
    class Duplicate:
        @get("/one", operation_id="duplicate")
        async def one(self) -> int:
            return 1

        @get("/two", operation_id="duplicate")
        async def two(self) -> int:
            return 2

    with pytest.raises(OpenAPISchemaError) as caught:
        _app(Duplicate)
    assert any(issue["reason"] == "duplicate_operation_id" for issue in caught.value.detail["issues"])


def test_controller_visibility_document_filters_and_transformers() -> None:
    @controller("/public", tags=["public"])
    class Public:
        @get("/", openapi_extra={"x-codeSamples": [{"lang": "python", "source": "pass"}]})
        async def value(self) -> Payload:
            return Payload(1)

    @controller("/private", include_in_schema=False)
    class Private:
        @get("/")
        async def value(self) -> int:
            return 1

    calls = []

    def transform(document, context):
        calls.append(context.routes)
        document["x-transformed"] = True

    config = OpenAPIConfig(
        strict=True,
        ui=[],
        documents=[OpenAPIDocument("/public.json", tags=["public"])],
        transformers=[transform],
    )
    app = _app(Public, Private, config=config)
    document = app.openapi("/public.json")
    assert list(document["paths"]) == ["/public"]
    assert document["x-transformed"] is True
    assert "x-codeSamples" in document["paths"]["/public"]["get"]
    assert len(calls) == 2
    _valid(document)


def test_query_model_and_scalar_descriptor_examples_and_deprecation() -> None:
    @dataclass
    class Filters:
        count: Annotated[int, QueryField(deprecated=True, examples={"basic": {"value": 1}})] = 1

    @controller("/metadata")
    class Metadata:
        @get("/")
        async def value(
            self,
            model: Query[Filters],
            query: Query[str] = QueryField(default="x", deprecated=True, examples={"basic": {"value": "x"}}),
        ) -> str:
            return query

    document = _app(Metadata).openapi()
    parameters = document["paths"]["/metadata"]["get"]["parameters"]
    assert parameters[0]["schema"]["examples"] == [1]
    assert parameters[0].get("deprecated", parameters[0]["schema"].get("deprecated")) is True
    assert parameters[1]["deprecated"] is True
    assert parameters[1]["examples"]["basic"]["value"] == "x"
    _valid(document)


@pytest.mark.parametrize("format", ["default", "rfc9457"])
@pytest.mark.parametrize("mode", ["auto", "declared", "none"])
def test_error_surfaces_follow_config_and_error_format(format, mode) -> None:
    class Guard:
        async def can_activate(self, ctx):
            return True

    @controller("/errors")
    class Errors:
        @post("/")
        @use_guards(Guard)
        @raises(NotFoundError)
        async def value(self, body: Json[Payload]) -> Payload:
            return body

    app = _app(
        Errors,
        config=OpenAPIConfig(strict=True, ui=[], error_responses=mode),
        content=ContentConfig(strict_content_type=True),
        error_format=format,
    )
    document = app.openapi()
    responses = document["paths"]["/errors"]["post"]["responses"]
    expected = (
        {"200", "403", "404", "413", "415", "422"}
        if mode == "auto"
        else {"200", "404"}
        if mode == "declared"
        else {"200"}
    )
    assert set(responses) == expected
    if mode != "none":
        media = "application/json" if format == "default" else "application/problem+json"
        assert media in responses["404"]["content"]
        assert responses["404"]["content"][media]["schema"]["allOf"][1]["properties"]
    _valid(document)


def test_webhooks_and_request_examples_are_valid_contract_objects() -> None:
    @controller("/examples")
    class Examples:
        @post("/", examples={"basic": {"value": {"value": 1}}})
        async def value(self, body: Json[Payload]) -> Payload:
            return body

    document = _app(
        Examples, config=OpenAPIConfig(strict=True, ui=[], webhooks=[WebhookSpec("value.created", Payload)])
    ).openapi()
    assert document["paths"]["/examples"]["post"]["requestBody"]["content"]["application/json"]["examples"][
        "basic"
    ]["value"] == {"value": 1}
    assert "value.created" in document["webhooks"]
    _valid(document)
