"""AsyncAPI builder details: scheme conversion, handshake bindings, document self-checks, routes."""

from __future__ import annotations

from dataclasses import dataclass
from typing import Any

import pytest

from lauren import (
    AsyncAPIConfig,
    Json,
    LaurenFactory,
    Query,
    WebSocket,
    emits,
    module,
    on_connect,
    on_message,
    openapi_security,
    use_guards,
    ws_controller,
)
from lauren._asyncapi._builder import _convert_scheme
from lauren._asyncapi._routes import register_asyncapi_routes
from lauren._openapi._runtime import encode_document
from lauren.exceptions import OpenAPISchemaError
from lauren.reflect import reflect_ws_messages
from tests.fixtures.asyncapi import asyncapi_errors


@dataclass
class Filters:
    room: str
    limit: int = 10


@dataclass
class Note:
    text: str


def _document(gateway: type, config: AsyncAPIConfig | None = None, **kwargs: Any) -> dict[str, Any]:
    @module(controllers=[gateway])
    class Root: ...

    return LaurenFactory.create(Root, asyncapi=config or AsyncAPIConfig(strict=True), **kwargs).asyncapi()


# ---------------------------------------------------------------------------
# Security scheme conversion
# ---------------------------------------------------------------------------


@pytest.mark.parametrize(
    ("scheme", "expected"),
    [
        ({"type": "apiKey", "name": "k", "in": "query"}, {"type": "httpApiKey", "name": "k", "in": "query"}),
        ({"type": "mutualTLS"}, {"type": "X509"}),
        ({"type": "http", "scheme": "basic"}, {"type": "http", "scheme": "basic"}),
        ({"type": "oauth2"}, {"type": "oauth2"}),
        (
            {"type": "oauth2", "flows": {"implicit": "not a flow"}},
            {"type": "oauth2", "flows": {"implicit": "not a flow"}},
        ),
        (
            {
                "type": "oauth2",
                "flows": {"password": {"tokenUrl": "https://t", "scopes": {"a": "b"}}, "x": {}},
            },
            {
                "type": "oauth2",
                "flows": {"password": {"tokenUrl": "https://t", "availableScopes": {"a": "b"}}, "x": {}},
            },
        ),
        ({"type": "userPassword"}, {"type": "userPassword"}),
    ],
)
def test_convert_scheme(scheme: dict[str, Any], expected: dict[str, Any]) -> None:
    original = {k: (dict(v) if isinstance(v, dict) else v) for k, v in scheme.items()}

    assert _convert_scheme(scheme) == expected
    assert scheme == original  # the input is never edited


# ---------------------------------------------------------------------------
# Handshake bindings
# ---------------------------------------------------------------------------


def test_a_query_model_is_the_binding_schema() -> None:
    @ws_controller("/room")
    class Gateway:
        @on_connect
        async def joined(self, ws: WebSocket, filters: Query[Filters]) -> None: ...

    document = _document(Gateway)

    assert document["channels"]["Gateway"]["bindings"]["ws"]["query"] == {
        "type": "object",
        "allOf": [{"$ref": "#/components/schemas/Filters"}],
    }
    assert document["components"]["schemas"]["Filters"]["properties"]["room"] == {"type": "string"}
    assert asyncapi_errors(document) == []


def test_a_query_model_and_plain_parameters_combine() -> None:
    @ws_controller("/room")
    class Gateway:
        @on_connect
        async def joined(self, ws: WebSocket, filters: Query[Filters], token: Query[str]) -> None: ...

    query = _document(Gateway)["channels"]["Gateway"]["bindings"]["ws"]["query"]

    assert query["type"] == "object"
    assert query["allOf"] == [
        {"$ref": "#/components/schemas/Filters"},
        {"type": "object", "properties": {"token": {"type": "string"}}, "required": ["token"]},
    ]


# ---------------------------------------------------------------------------
# Descriptions and security de-duplication
# ---------------------------------------------------------------------------


def test_emits_carry_their_summary_and_description() -> None:
    @emits(Note, event="note", summary="A note", description="Pushed when a note is added.")
    @ws_controller("/notes")
    class Gateway: ...

    document = _document(Gateway)

    assert document["channels"]["Gateway"]["messages"]["note"]["summary"] == "A note"
    assert document["operations"]["Gateway.note"]["description"] == "Pushed when a note is added."
    assert asyncapi_errors(document) == []


def test_the_same_scheme_from_several_guards_is_listed_once() -> None:
    @openapi_security({"bearer": []})
    class First:
        async def can_activate(self, ctx: Any) -> bool:
            return True

    @openapi_security({"bearer": []})
    class Second:
        async def can_activate(self, ctx: Any) -> bool:
            return True

    @use_guards(First)
    @ws_controller("/secure")
    class Gateway:
        @on_message("x")
        @use_guards(Second)
        async def x(self, body: Json[Note]) -> None: ...

    document = _document(Gateway, openapi_security_schemes={"bearer": {"type": "http", "scheme": "bearer"}})

    assert document["operations"]["Gateway.x"]["security"] == [
        {"$ref": "#/components/securitySchemes/bearer"}
    ]


# ---------------------------------------------------------------------------
# The document checks itself (a broken transformer is reported, not shipped silently)
# ---------------------------------------------------------------------------


def _reasons(gateway: type, transformer: Any, **config: Any) -> set[str]:
    @module(controllers=[gateway])
    class Root: ...

    app = LaurenFactory.create(Root, asyncapi=AsyncAPIConfig(transformers=[transformer], **config))
    return {issue.reason for issue in app.asyncapi_issues}


@ws_controller("/x")
class _Plain:
    @on_message("x")
    async def x(self) -> None: ...


def test_an_invalid_info_block_is_an_issue() -> None:
    def break_info(document: dict[str, Any], context: Any) -> None:
        document["info"]["title"] = 3

    assert _reasons(_Plain, break_info) == {"invalid_document"}


def test_an_invalid_operation_action_is_an_issue() -> None:
    def break_action(document: dict[str, Any], context: Any) -> None:
        next(iter(document["operations"].values()))["action"] = "publish"

    assert _reasons(_Plain, break_action) == {"invalid_operation"}


def test_a_channel_without_an_address_is_an_issue() -> None:
    def break_channel(document: dict[str, Any], context: Any) -> None:
        next(iter(document["channels"].values()))["address"] = 5

    assert _reasons(_Plain, break_channel) == {"invalid_channel"}


def test_dangling_references_are_issues() -> None:
    def dangle(document: dict[str, Any], context: Any) -> None:
        operation = next(iter(document["operations"].values()))
        operation["channel"] = {"$ref": "https://elsewhere/channel"}
        operation["messages"] = [{"$ref": "#/channels/Plain/messages/nope"}]
        document["channels"]["_Plain"]["x-broken"] = {"$ref": "#/components/missing"}

    assert _reasons(_Plain, dangle) == {"unresolved_reference"}


def test_a_document_json_cannot_carry_fails_instead_of_shipping() -> None:
    with pytest.raises(OpenAPISchemaError) as caught:
        encode_document({"x": float("nan")}, kind="AsyncAPI")

    assert caught.value.detail == {"reason": "invalid_document"}
    assert "AsyncAPI document is not JSON serializable" in str(caught.value)

    def poison(document: dict[str, Any], context: Any) -> None:
        document["info"]["x-bad"] = float("nan")

    @module(controllers=[_Plain])
    class Root: ...

    with pytest.raises(OpenAPISchemaError, match="not JSON serializable"):
        LaurenFactory.create(Root, asyncapi=AsyncAPIConfig(transformers=[poison]))


def test_docs_routes_that_overlap_are_rejected() -> None:
    config = AsyncAPIConfig(url="/asyncapi/style.css", docs_url="/asyncapi")

    with pytest.raises(OpenAPISchemaError) as caught:
        register_asyncapi_routes(object(), {}, config)

    assert caught.value.detail == {"reason": "duplicate_document_url", "path": "/asyncapi/style.css"}


def test_no_routes_are_mounted_when_nothing_is_served() -> None:
    controller, bind = register_asyncapi_routes(object(), {}, AsyncAPIConfig(url=None, docs_url=None))

    assert controller is None
    bind(object())


# ---------------------------------------------------------------------------
# Reflection falls back quietly
# ---------------------------------------------------------------------------


def test_reflect_ws_messages_tolerates_unresolvable_annotations() -> None:
    def build() -> type:
        @ws_controller("/broken")
        class Broken:
            @on_message("x")
            async def x(self, body: Json[NotDefinedAnywhere]) -> NotDefinedEither:  # type: ignore[name-defined]  # noqa: F821
                return None

        return Broken

    (message,) = reflect_ws_messages(build())

    assert (message.event, message.payload_model, message.reply_model) == ("x", None, None)


def test_reflect_ws_messages_tolerates_handlers_without_annotations_at_all() -> None:
    from lauren.websockets import WsMessageMeta

    class Odd:
        """A callable object, not a function: ``resolve_type_hints`` cannot read it."""

        __lauren_ws_on_message__ = [WsMessageMeta(event="odd")]

        async def __call__(self) -> None: ...

    @ws_controller("/odd")
    class Gateway:
        odd = Odd()

    (message,) = reflect_ws_messages(Gateway)

    assert (message.event, message.payload_model, message.reply_model) == ("odd", None, None)
