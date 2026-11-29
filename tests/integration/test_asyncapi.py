"""The AsyncAPI 3.0 document built from compiled WebSocket gateways."""

from __future__ import annotations

import asyncio
import copy
import sys
from dataclasses import dataclass
from typing import Any, Literal, TypedDict

import pytest

from lauren import (
    Discriminated,
    Header,
    Json,
    Lauren,
    LaurenFactory,
    Query,
    WebSocket,
    WsLimits,
    WsReply,
    controller,
    emits,
    get,
    module,
    on_connect,
    on_message,
    openapi_security,
    use_guards,
    ws_controller,
)
from lauren._openapi._ui import DocsAssets
from lauren.asyncapi import AsyncAPIConfig
from lauren.exceptions import LifecycleViolationError, OpenAPISchemaError
from lauren.logging import InMemoryLogger, LogLevel
from lauren.reflect import get_all_ws_gateways, reflect_ws_messages
from lauren.testing import TestClient
from tests.fixtures.asyncapi import asyncapi_errors


@dataclass
class ChatMessage:
    text: str
    room: int = 0


@dataclass
class TokenUsage:
    model: str
    input_tokens: int


class Ping(TypedDict):
    seq: int


@dataclass
class Cat:
    kind: Literal["cat"]
    lives: int = 9


@dataclass
class Dog:
    kind: Literal["dog"]
    good: bool = True


Pet = Discriminated[Cat | Dog, "kind"]


@openapi_security({"bearer": []})
class BearerGuard:
    async def can_activate(self, ctx: Any) -> bool:
        return True


@openapi_security({"oauth": ["chat:write"]})
class ScopedGuard:
    async def can_activate(self, ctx: Any) -> bool:
        return True


SCHEMES = {
    "bearer": {"type": "http", "scheme": "bearer", "bearerFormat": "JWT"},
    "oauth": {
        "type": "oauth2",
        "flows": {
            "authorizationCode": {
                "authorizationUrl": "https://auth.example/authorize",
                "tokenUrl": "https://auth.example/token",
                "scopes": {"chat:write": "write chat"},
            }
        },
    },
    "key": {"type": "apiKey", "name": "x-api-key", "in": "header"},
}


@emits(TokenUsage, event="token_usage")
@use_guards(BearerGuard)
@ws_controller(
    "/chat/{room_id:int}",
    summary="Chat rooms",
    description="One socket per room.",
    tags=["chat"],
    limits=WsLimits(max_message_bytes=64_000, messages_per_second=20, burst=40, idle_timeout=120),
    heartbeat=30,
)
class ChatGateway:
    @on_connect
    async def joined(self, ws: WebSocket, token: Query[str], trace: Header[str] = "none") -> None: ...

    @on_message("chat.send", summary="Send a message", description="Posts to the room.")
    async def send(self, body: Json[ChatMessage], room_id: int) -> list[ChatMessage]:
        return []

    @on_message("typing", reply="never")
    async def typing(self, ws: WebSocket) -> None: ...

    @on_message("ping")
    async def ping(self, body: Json[Ping]) -> dict:
        return {}

    @on_message("pet")
    async def pet(self, body: Json[Pet]) -> None: ...

    @on_message("rename")
    async def rename(self) -> WsReply: ...

    @on_message("admin.kick")
    @use_guards(ScopedGuard)
    async def kick(self) -> None: ...

    @on_message("*")
    async def other(self) -> None: ...

    @on_message("__binary__")
    async def blob(self, data: bytes) -> None: ...


@controller("/api")
class Api:
    @get("/messages")
    async def messages(self) -> list[ChatMessage]:
        return []


@module(controllers=[ChatGateway, Api])
class AppModule: ...


def _create(config: AsyncAPIConfig | None = None, **kwargs: Any) -> Any:
    return LaurenFactory.create(
        AppModule,
        openapi_security_schemes=SCHEMES,
        asyncapi=config or AsyncAPIConfig(strict=True, info={"title": "Chat", "version": "3"}),
        **kwargs,
    )


@pytest.fixture(scope="module")
def document() -> dict[str, Any]:
    return _create().asyncapi()


# ---------------------------------------------------------------------------
# The document is valid AsyncAPI 3.0
# ---------------------------------------------------------------------------


def test_the_document_validates_against_the_asyncapi_3_schema(document: dict[str, Any]) -> None:
    assert asyncapi_errors(document) == []
    assert document["asyncapi"] == "3.0.0"
    assert document["info"] == {"title": "Chat", "version": "3"}


def test_an_empty_app_produces_a_valid_document() -> None:
    @module()
    class Empty: ...

    document = LaurenFactory.create(Empty).asyncapi()

    assert asyncapi_errors(document) == []
    assert document["channels"] == {} and document["operations"] == {}


def test_the_channel_describes_the_gateway(document: dict[str, Any]) -> None:
    channel = document["channels"]["ChatGateway"]

    assert channel["address"] == "/chat/{room_id}"  # the {room_id:int} converter is not part of an address
    assert channel["parameters"] == {"room_id": {}}
    assert (channel["summary"], channel["description"]) == ("Chat rooms", "One socket per room.")
    assert channel["tags"] == [{"name": "chat"}]
    assert channel["x-lauren-protocol"] == {"name": "lauren.json.v1", "subprotocols": ["lauren.json.v1"]}
    assert channel["x-lauren-limits"] == {
        "max_message_bytes": 64_000,
        "messages_per_second": 20,
        "burst": 40,
        "idle_timeout": 120,
        "heartbeat": 30,
    }


def test_handshake_query_and_headers_become_the_ws_binding(document: dict[str, Any]) -> None:
    binding = document["channels"]["ChatGateway"]["bindings"]["ws"]

    assert binding["bindingVersion"] == "0.1.0"
    assert binding["query"] == {
        "type": "object",
        "properties": {"token": {"type": "string"}},
        "required": ["token"],
    }
    assert binding["headers"] == {"type": "object", "properties": {"trace": {"type": "string"}}}


# ---------------------------------------------------------------------------
# Operations, messages and replies
# ---------------------------------------------------------------------------


def test_each_on_message_is_a_receive_operation_on_the_channel(document: dict[str, Any]) -> None:
    operation = document["operations"]["ChatGateway.chat.send"]

    assert operation["action"] == "receive"
    assert operation["channel"] == {"$ref": "#/channels/ChatGateway"}
    assert operation["messages"] == [{"$ref": "#/channels/ChatGateway/messages/chat.send"}]
    assert (operation["summary"], operation["description"]) == ("Send a message", "Posts to the room.")
    assert operation["tags"] == [{"name": "chat"}]


def test_the_message_payload_is_the_envelope_with_typed_data(document: dict[str, Any]) -> None:
    message = document["channels"]["ChatGateway"]["messages"]["chat.send"]

    assert message["name"] == "chat.send"
    assert message["contentType"] == "application/json"
    payload = message["payload"]
    assert payload["required"] == ["event", "data"]
    assert payload["properties"]["event"] == {"const": "chat.send"}
    assert payload["properties"]["data"] == {"$ref": "#/components/schemas/ChatMessage"}
    assert payload["properties"]["ref"]["maxLength"] == 64
    assert document["components"]["schemas"]["ChatMessage"]["properties"]["text"] == {"type": "string"}


def test_a_handler_without_a_json_parameter_has_no_data_member(document: dict[str, Any]) -> None:
    payload = document["channels"]["ChatGateway"]["messages"]["typing"]["payload"]

    assert payload["required"] == ["event"]
    assert "data" not in payload["properties"]


def test_the_return_annotation_types_the_reply(document: dict[str, Any]) -> None:
    operation = document["operations"]["ChatGateway.chat.send"]
    reply_message = document["channels"]["ChatGateway"]["messages"]["chat.send.reply"]

    assert operation["reply"] == {
        "channel": {"$ref": "#/channels/ChatGateway"},
        "messages": [{"$ref": "#/channels/ChatGateway/messages/chat.send.reply"}],
    }
    ok, failed = reply_message["payload"]["oneOf"]
    assert ok["properties"]["data"] == {
        "type": "array",
        "items": {"$ref": "#/components/schemas/ChatMessage"},
    }
    assert failed["properties"]["error"] == {"$ref": "#/components/schemas/WsError"}
    assert document["components"]["schemas"]["WsError"]["required"] == ["code", "message"]


def test_a_none_return_documents_an_acknowledgement(document: dict[str, Any]) -> None:
    ok = document["channels"]["ChatGateway"]["messages"]["pet.reply"]["payload"]["oneOf"][0]

    assert ok["properties"]["data"] == {"type": "null"}


def test_reply_never_has_no_reply_object(document: dict[str, Any]) -> None:
    assert "reply" not in document["operations"]["ChatGateway.typing"]
    assert "typing.reply" not in document["channels"]["ChatGateway"]["messages"]


def test_a_ws_reply_return_is_documented_as_any_data(document: dict[str, Any]) -> None:
    ok = document["channels"]["ChatGateway"]["messages"]["rename.reply"]["payload"]["oneOf"][0]

    assert ok["properties"]["data"] == {}


def test_typeddict_dataclass_and_discriminated_payloads_are_described(document: dict[str, Any]) -> None:
    messages = document["channels"]["ChatGateway"]["messages"]
    schemas = document["components"]["schemas"]

    assert messages["ping"]["payload"]["properties"]["data"] == {"$ref": "#/components/schemas/Ping"}
    assert schemas["Ping"]["properties"]["seq"] == {"type": "integer"}
    pet = messages["pet"]["payload"]["properties"]["data"]
    assert pet["discriminator"] if "discriminator" in pet else pet["oneOf"] or pet["anyOf"]
    assert {"Cat", "Dog"} <= set(schemas)


def test_wildcard_and_binary_handlers_are_documented(document: dict[str, Any]) -> None:
    messages = document["channels"]["ChatGateway"]["messages"]

    assert messages["wildcard"]["name"] == "*"
    assert messages["wildcard"]["payload"]["properties"]["event"] == {"type": "string"}
    assert messages["binary"]["contentType"] == "application/octet-stream"
    assert messages["binary"]["payload"] == {"type": "string", "contentEncoding": "base64"}
    assert "reply" not in document["operations"]["ChatGateway.binary"]


def test_emits_become_send_operations(document: dict[str, Any]) -> None:
    operation = document["operations"]["ChatGateway.token_usage"]
    message = document["channels"]["ChatGateway"]["messages"]["token_usage"]

    assert operation["action"] == "send"
    assert operation["messages"] == [{"$ref": "#/channels/ChatGateway/messages/token_usage"}]
    assert message["payload"]["required"] == ["event", "data"]
    assert message["payload"]["properties"]["data"] == {"$ref": "#/components/schemas/TokenUsage"}
    assert "reply" not in operation


def test_a_server_event_and_a_client_event_may_share_a_name() -> None:
    @emits(ChatMessage, event="chat.send")
    @ws_controller("/clash")
    class Clash:
        @on_message("chat.send")
        async def send(self, body: Json[ChatMessage]) -> None: ...

    @module(controllers=[Clash])
    class Root: ...

    document = LaurenFactory.create(Root, asyncapi=AsyncAPIConfig(strict=True)).asyncapi()

    assert asyncapi_errors(document) == []
    assert sorted(document["channels"]["Clash"]["messages"]) == [
        "chat.send",
        "chat.send.reply",
        "chat.send_2",
    ]
    assert {op["action"] for op in document["operations"].values()} == {"send", "receive"}


# ---------------------------------------------------------------------------
# Security
# ---------------------------------------------------------------------------


def test_security_schemes_come_from_the_openapi_input_in_asyncapi_terms(document: dict[str, Any]) -> None:
    schemes = document["components"]["securitySchemes"]

    assert schemes["bearer"] == {"type": "http", "scheme": "bearer", "bearerFormat": "JWT"}
    assert schemes["key"] == {"type": "httpApiKey", "name": "x-api-key", "in": "header"}
    flow = schemes["oauth"]["flows"]["authorizationCode"]
    assert flow["availableScopes"] == {"chat:write": "write chat"}
    assert "scopes" not in flow


def test_guard_security_applies_to_the_operations_it_protects(document: dict[str, Any]) -> None:
    operations = document["operations"]

    assert operations["ChatGateway.chat.send"]["security"] == [
        {"$ref": "#/components/securitySchemes/bearer"}
    ]
    assert operations["ChatGateway.token_usage"]["security"] == [
        {"$ref": "#/components/securitySchemes/bearer"}
    ]
    kick = operations["ChatGateway.admin.kick"]["security"]
    assert {"$ref": "#/components/securitySchemes/bearer"} in kick
    scoped = next(entry for entry in kick if "type" in entry)
    assert scoped["type"] == "oauth2" and scoped["scopes"] == ["chat:write"]


def test_asyncapi_security_schemes_override_the_openapi_input() -> None:
    own = {"bearer": {"type": "http", "scheme": "basic"}, "oauth": SCHEMES["oauth"]}

    document = _create(AsyncAPIConfig(strict=True, security_schemes=own)).asyncapi()

    assert document["components"]["securitySchemes"]["bearer"] == {"type": "http", "scheme": "basic"}
    assert asyncapi_errors(document) == []


def test_mutual_tls_schemes_are_converted() -> None:
    document = LaurenFactory.create(
        AppModule,
        openapi_security_schemes={**SCHEMES, "mtls": {"type": "mutualTLS", "description": "client cert"}},
        asyncapi=AsyncAPIConfig(strict=True),
    ).asyncapi()

    assert document["components"]["securitySchemes"]["mtls"] == {"type": "X509", "description": "client cert"}
    assert asyncapi_errors(document) == []


def test_a_guard_naming_an_undefined_scheme_is_an_issue() -> None:
    @openapi_security({"nowhere": []})
    class Orphan:
        async def can_activate(self, ctx: Any) -> bool:
            return True

    @use_guards(Orphan)
    @ws_controller("/orphan")
    class Gateway:
        @on_message("x")
        async def x(self) -> None: ...

    @module(controllers=[Gateway])
    class Root: ...

    with pytest.raises(OpenAPISchemaError) as caught:
        LaurenFactory.create(Root, asyncapi=AsyncAPIConfig(strict=True))

    assert {issue["reason"] for issue in caught.value.detail["issues"]} == {"unknown_security_scheme"}


# ---------------------------------------------------------------------------
# Shared components with the OpenAPI document
# ---------------------------------------------------------------------------


def test_a_model_used_over_http_and_websocket_has_one_component_with_the_same_name() -> None:
    app = _create()

    asyncapi = app.asyncapi()
    openapi = app.openapi()

    assert [name for name in asyncapi["components"]["schemas"] if name == "ChatMessage"] == ["ChatMessage"]
    assert asyncapi["components"]["schemas"]["ChatMessage"] == openapi["components"]["schemas"]["ChatMessage"]


def test_models_with_the_same_name_in_two_modules_are_qualified_apart() -> None:
    def build(suffix: str) -> type:
        @dataclass
        class Event:
            n: int

        Event.__qualname__ = f"{suffix}.Event"
        Event.__module__ = f"pkg_{suffix}"
        return Event

    first, second = build("a"), build("b")

    @ws_controller("/dup")
    class Gateway:
        @on_message("one")
        async def one(self, body: Json[first]) -> None: ...  # type: ignore[valid-type]

        @on_message("two")
        async def two(self, body: Json[second]) -> None: ...  # type: ignore[valid-type]

    @module(controllers=[Gateway])
    class Root: ...

    document = LaurenFactory.create(Root, asyncapi=AsyncAPIConfig(strict=True)).asyncapi()

    assert len(set(document["components"]["schemas"]) - {"WsError"}) == 2
    refs = {
        document["channels"]["Gateway"]["messages"][event]["payload"]["properties"]["data"]["$ref"]
        for event in ("one", "two")
    }
    assert len(refs) == 2
    assert asyncapi_errors(document) == []


def test_component_names_follow_the_config() -> None:
    document = _create(AsyncAPIConfig(component_names="qualified")).asyncapi()

    assert any(name.endswith("ChatMessage") and "__" in name for name in document["components"]["schemas"])


# ---------------------------------------------------------------------------
# Building: cache, strictness, config
# ---------------------------------------------------------------------------


def test_the_document_is_built_once_and_served_as_independent_copies(monkeypatch: pytest.MonkeyPatch) -> None:
    app = _create()
    mutated = app.asyncapi()
    mutated["info"]["title"] = "changed"

    def forbidden(*args: Any, **kwargs: Any) -> None:
        raise AssertionError("startup already built the document")

    monkeypatch.setattr("lauren._asyncapi._builder.generate_asyncapi", forbidden)

    assert app.asyncapi()["info"]["title"] == "Chat"
    assert app.asyncapi() == app.asyncapi()


def test_a_disabled_document_builds_lazily_on_the_first_call(monkeypatch: pytest.MonkeyPatch) -> None:
    calls: list[int] = []
    real = __import__("lauren._asyncapi._builder", fromlist=["generate_asyncapi"]).generate_asyncapi

    def counting(app: Any, *, config: Any) -> Any:
        calls.append(1)
        return real(app, config=config)

    app = LaurenFactory.create(AppModule, openapi_security_schemes=SCHEMES)
    monkeypatch.setattr("lauren._asyncapi._builder.generate_asyncapi", counting)

    app.asyncapi()
    app.asyncapi()

    assert calls == [1]
    assert asyncapi_errors(app.asyncapi()) == []


def test_build_startup_builds_during_create(monkeypatch: pytest.MonkeyPatch) -> None:
    calls: list[int] = []
    real = __import__("lauren._asyncapi._builder", fromlist=["generate_asyncapi"]).generate_asyncapi

    def counting(app: Any, *, config: Any) -> Any:
        calls.append(1)
        return real(app, config=config)

    monkeypatch.setattr("lauren._asyncapi._builder.generate_asyncapi", counting)

    LaurenFactory.create(
        AppModule,
        openapi_security_schemes=SCHEMES,
        asyncapi=AsyncAPIConfig(url=None, docs_url=None, build="startup"),
    )

    assert calls == [1]


class Unsupported:
    pass


def _unsupported_app(config: AsyncAPIConfig, **kwargs: Any) -> Any:
    @ws_controller("/bad")
    class Gateway:
        @on_message("x")
        async def x(self, body: Json[Unsupported]) -> Unsupported: ...  # type: ignore[valid-type]

    @module(controllers=[Gateway])
    class Root: ...

    return LaurenFactory.create(Root, asyncapi=config, **kwargs)


def test_strict_mode_fails_create_for_a_gateway_it_cannot_describe() -> None:
    with pytest.raises(OpenAPISchemaError) as caught:
        _unsupported_app(AsyncAPIConfig(strict=True))

    issues = caught.value.detail["issues"]
    assert issues
    assert {issue["route"] for issue in issues} == {"/bad"}
    assert {issue["method"] for issue in issues} == {"WEBSOCKET"}
    assert any("message x" in issue["location"] for issue in issues)


def test_lenient_mode_logs_and_keeps_the_issues() -> None:
    log = InMemoryLogger(level=LogLevel.VERBOSE)

    app = _unsupported_app(AsyncAPIConfig(), logger=log)

    assert app.asyncapi_issues
    assert any(r.context == "AsyncAPI" and r.level == LogLevel.WARN for r in log.records)
    assert app.asyncapi()["channels"]["Gateway"]["address"] == "/bad"


def test_transformers_may_edit_the_finished_document() -> None:
    def add_server(doc: dict[str, Any], ctx: Any) -> None:
        doc["info"]["x-seen"] = [gateway.controller_cls.__name__ for gateway in ctx.gateways]

    document = _create(AsyncAPIConfig(strict=True, transformers=[add_server])).asyncapi()

    assert document["info"]["x-seen"] == ["ChatGateway"]


def test_a_transformer_that_returns_something_or_raises_is_an_issue() -> None:
    def returns(doc: dict[str, Any], ctx: Any) -> Any:
        return doc

    def raises(doc: dict[str, Any], ctx: Any) -> None:
        raise RuntimeError("nope")

    app = _create(AsyncAPIConfig(transformers=[returns, raises]))

    assert {issue.reason for issue in app.asyncapi_issues} == {"invalid_transformer", "transformer_error"}


def test_servers_are_included_and_checked() -> None:
    servers = {"prod": {"host": "chat.example.com", "protocol": "wss", "pathname": "/"}}

    document = _create(AsyncAPIConfig(strict=True, servers=servers)).asyncapi()

    assert document["servers"] == servers
    assert asyncapi_errors(document) == []
    with pytest.raises(OpenAPISchemaError) as caught:
        _create(AsyncAPIConfig(strict=True, servers={"bad": {"host": "x"}}))
    assert caught.value.detail["issues"][0]["reason"] == "invalid_server"


def test_a_host_routed_gateway_names_its_host() -> None:
    @ws_controller("/h", host="{tenant}.example.com")
    class Hosted:
        @on_message("x")
        async def x(self) -> None: ...

    @module(controllers=[Hosted])
    class Root: ...

    document = LaurenFactory.create(Root, asyncapi=AsyncAPIConfig(strict=True)).asyncapi()

    assert document["channels"]["Hosted"]["x-lauren-host"] == "{tenant}.example.com"


def test_gateways_with_the_same_class_name_get_distinct_channel_keys() -> None:
    def build(path: str) -> type:
        @ws_controller(path)
        class Same:
            @on_message("x")
            async def x(self) -> None: ...

        return Same

    first, second = build("/one"), build("/two")

    @module(controllers=[first, second])
    class Root: ...

    document = LaurenFactory.create(Root, asyncapi=AsyncAPIConfig(strict=True)).asyncapi()

    assert sorted(document["channels"]) == ["Same", "Same_2"]
    assert {channel["address"] for channel in document["channels"].values()} == {"/one", "/two"}
    assert asyncapi_errors(document) == []


def test_non_json_protocols_are_documented_as_raw_text() -> None:
    from lauren import RawTextProtocol

    @ws_controller("/raw", protocol=RawTextProtocol())
    class Raw:
        @on_message("*")
        async def any(self) -> None: ...

    @module(controllers=[Raw])
    class Root: ...

    document = LaurenFactory.create(Root, asyncapi=AsyncAPIConfig(strict=True)).asyncapi()

    assert document["channels"]["Raw"]["messages"]["wildcard"]["contentType"] == "text/plain"
    assert document["channels"]["Raw"]["messages"]["wildcard"]["payload"] == {"type": "string"}
    assert document["channels"]["Raw"]["x-lauren-protocol"] == {"name": "lauren.raw.v1"}
    assert "reply" not in document["operations"]["Raw.wildcard"]  # no ref on the wire, so no correlated reply
    assert "components" not in document
    assert asyncapi_errors(document) == []


async def test_the_imperative_app_accepts_the_asyncapi_and_limit_options() -> None:
    app = Lauren(
        asyncapi=AsyncAPIConfig(info={"title": "Imperative", "version": "1"}, strict=True),
        ws_limits=WsLimits(idle_timeout=9),
        security_schemes=SCHEMES,
    )
    app.include_module(AppModule)

    with pytest.raises(LifecycleViolationError):
        app.asyncapi()
    await app.startup()
    document = app.asyncapi()

    assert document["info"]["title"] == "Imperative"
    assert asyncapi_errors(document) == []
    assert app._compiled._ws_gateways["/chat/{room_id:int}"].limits == WsLimits(
        max_message_bytes=64_000, messages_per_second=20, burst=40, idle_timeout=120
    )


async def test_the_imperative_app_forwards_the_shortcut_kwargs() -> None:
    @ws_controller("/p")
    class Plain: ...

    @module(controllers=[Plain])
    class PlainModule: ...

    app = Lauren(asyncapi_url="/spec.json", asyncapi_docs_url="/spec", ws_limits=WsLimits(idle_timeout=9))
    app.include_module(PlainModule)
    await app.startup()

    assert (app._compiled._asyncapi_config.url, app._compiled._asyncapi_config.docs_url) == (
        "/spec.json",
        "/spec",
    )
    assert app._compiled._ws_gateways["/p"].limits == WsLimits(idle_timeout=9)


# ---------------------------------------------------------------------------
# Config validation
# ---------------------------------------------------------------------------


@pytest.mark.parametrize(
    "kwargs",
    [
        {"url": "asyncapi.json"},
        {"url": "/a?b=1"},
        {"docs_url": "/{x}"},
        {"url": None, "docs_url": "/docs"},
        {"url": "/same", "docs_url": "/same"},
        {"strict": 1},
        {"component_names": "nope"},
        {"build": "never"},
        {"assets": "cdn"},
        {"assets": DocsAssets.self_hosted("/assets", "/tmp")},
        {"info": "title"},
        {"security_schemes": []},
        {"servers": {"a": "b"}},
        {"servers": []},
        {"transformers": "x"},
        {"transformers": [1]},
    ],
)
def test_invalid_config_is_rejected(kwargs: dict[str, Any]) -> None:
    with pytest.raises(OpenAPISchemaError) as caught:
        AsyncAPIConfig(**kwargs)

    assert caught.value.detail["reason"] in {"invalid_config", "duplicate_document_url"}


def test_config_snapshots_its_mappings() -> None:
    info = {"title": "T", "version": "1"}
    servers = {"s": {"host": "h", "protocol": "ws"}}
    config = AsyncAPIConfig(info=info, servers=servers)
    info["title"] = "changed"
    servers["s"]["host"] = "changed"

    assert config.info == {"title": "T", "version": "1"}
    assert config.servers == {"s": {"host": "h", "protocol": "ws"}}


# ---------------------------------------------------------------------------
# Serving the document and the docs page
# ---------------------------------------------------------------------------


def test_the_document_endpoint_serves_cached_bytes_with_an_etag() -> None:
    app = _create(AsyncAPIConfig(strict=True))

    with TestClient(app) as client:
        first = client.get("/asyncapi.json")
        again = client.get("/asyncapi.json", headers={"if-none-match": first.headers["etag"]})

    assert first.status_code == 200
    assert first.headers["content-type"].startswith("application/json")
    assert first.json() == app.asyncapi()
    assert (again.status_code, again.body) == (304, b"")


def test_the_docs_page_has_no_inline_script_and_points_at_the_document() -> None:
    app = _create(AsyncAPIConfig(strict=True))

    with TestClient(app) as client:
        page = client.get("/asyncapi")
        layout = client.get("/asyncapi/style.css")

    html = page.text
    assert page.status_code == 200
    assert page.headers["content-type"].startswith("text/html")
    assert '<asyncapi-component schemaUrl="/asyncapi.json"' in html
    assert "cssImportPath=" in html
    assert "<script>" not in html and "style=" not in html
    assert '<script id="docs-ui-bundle" src="https://cdn.jsdelivr.net/npm/@asyncapi/web-component@' in html
    assert layout.status_code == 200 and "asyncapi-component" in layout.text


def test_the_docs_page_honours_explicit_asset_urls_without_a_stylesheet() -> None:
    config = AsyncAPIConfig(assets=DocsAssets.urls(js="/static/asyncapi.js"), info={"title": "Chat <&>"})
    app = _create(config)

    with TestClient(app) as client:
        html = client.get("/asyncapi").text

    assert 'src="/static/asyncapi.js"' in html
    assert "cssImportPath" not in html
    assert "Chat &lt;&amp;&gt; — AsyncAPI" in html


def test_the_shortcut_kwargs_serve_the_document_and_page() -> None:
    app = LaurenFactory.create(AppModule, asyncapi_url="/spec/chat.json", asyncapi_docs_url="/spec/chat")

    with TestClient(app) as client:
        document = client.get("/spec/chat.json")
        page = client.get("/spec/chat")

    assert document.status_code == 200 and document.json()["asyncapi"] == "3.0.0"
    assert 'schemaUrl="/spec/chat.json"' in page.text


def test_a_docs_url_alone_serves_the_document_at_the_default_path() -> None:
    app = LaurenFactory.create(AppModule, asyncapi_docs_url="/ws-docs")

    with TestClient(app) as client:
        assert client.get("/asyncapi.json").status_code == 200
        assert client.get("/ws-docs").status_code == 200


def test_the_document_without_a_docs_page() -> None:
    app = LaurenFactory.create(AppModule, asyncapi=AsyncAPIConfig(docs_url=None))

    with TestClient(app) as client:
        assert client.get("/asyncapi.json").status_code == 200
        assert client.get("/asyncapi").status_code == 404


def test_docs_routes_stay_out_of_the_openapi_document() -> None:
    app = _create()

    assert not any("asyncapi" in path for path in app.openapi()["paths"])


def test_two_apps_keep_their_own_documents() -> None:
    one = _create(AsyncAPIConfig(info={"title": "One", "version": "1"}))
    two = _create(AsyncAPIConfig(info={"title": "Two", "version": "1"}))

    assert (one.asyncapi()["info"]["title"], two.asyncapi()["info"]["title"]) == ("One", "Two")


def test_the_url_may_collide_with_neither_openapi_nor_user_routes() -> None:
    @controller("/asyncapi.json")
    class Squatter:
        @get("/")
        async def x(self) -> str:
            return "x"

    @module(controllers=[Squatter, ChatGateway])
    class Root: ...

    from lauren.exceptions import RouterConflictError

    with pytest.raises(RouterConflictError):
        LaurenFactory.create(Root, asyncapi=AsyncAPIConfig())


# ---------------------------------------------------------------------------
# Reflection reports real types
# ---------------------------------------------------------------------------


def test_reflect_ws_messages_reports_payload_and_reply_models() -> None:
    messages = {message.event: message for message in reflect_ws_messages(ChatGateway)}

    assert messages["chat.send"].payload_model is ChatMessage
    assert messages["chat.send"].reply_model == list[ChatMessage]
    assert messages["typing"].payload_model is None
    assert (messages["typing"].reply, messages["chat.send"].reply) == ("never", "auto")
    assert messages["admin.kick"].guards == (ScopedGuard,)
    assert messages["ping"].payload_model is Ping


def test_get_all_ws_gateways_reports_the_compiled_contract() -> None:
    app = _create()

    with TestClient(app):
        gateways = get_all_ws_gateways(app)

    assert len(gateways) == 1
    gateway = gateways[0]
    by_event = {message.event: message for message in gateway.messages}
    assert by_event["chat.send"].payload_model is ChatMessage
    assert by_event["chat.send"].reply_model == list[ChatMessage]
    assert by_event["admin.kick"].guards == (ScopedGuard,)
    assert [emit.event for emit in gateway.emits] == ["token_usage"]
    assert gateway.protocol.name == "lauren.json.v1"
    assert gateway.limits == WsLimits(
        max_message_bytes=64_000, messages_per_second=20, burst=40, idle_timeout=120
    )


# ---------------------------------------------------------------------------
# Without pydantic installed
# ---------------------------------------------------------------------------


@pytest.fixture
def block_pydantic(monkeypatch: pytest.MonkeyPatch, _preload_lauren: None) -> None:
    import lauren.streaming

    monkeypatch.setitem(sys.modules, "pydantic", None)  # type: ignore[arg-type]
    monkeypatch.setattr(lauren.streaming, "_PYDANTIC_AVAILABLE", False)


def test_the_document_builds_and_validates_without_pydantic(block_pydantic: None) -> None:
    document = _create().asyncapi()

    assert asyncapi_errors(document) == []
    assert document["components"]["schemas"]["ChatMessage"]["properties"]["room"]["default"] == 0


def test_pydantic_models_are_described_when_pydantic_is_installed() -> None:
    pydantic = pytest.importorskip("pydantic")

    class Account(pydantic.BaseModel):
        owner: str
        balance: float = 0.0

    @emits(Account, event="account")
    @ws_controller("/pyd")
    class Gateway:
        @on_message("open")
        async def open(self, body: Json[Account]) -> Account: ...

    @module(controllers=[Gateway])
    class Root: ...

    document = LaurenFactory.create(Root, asyncapi=AsyncAPIConfig(strict=True)).asyncapi()

    assert asyncapi_errors(document) == []
    assert document["components"]["schemas"]["Account"]["required"] == ["owner"]
    assert document["channels"]["Gateway"]["messages"]["account"]["payload"]["properties"]["data"] == {
        "$ref": "#/components/schemas/Account"
    }


def test_msgspec_structs_are_described_when_msgspec_is_installed() -> None:
    msgspec = pytest.importorskip("msgspec")

    class Order(msgspec.Struct):
        sku: str
        qty: int = 1

    @ws_controller("/ms")
    class Gateway:
        @on_message("order")
        async def order(self, body: Json[Order]) -> Order: ...

    @module(controllers=[Gateway])
    class Root: ...

    document = LaurenFactory.create(Root, asyncapi=AsyncAPIConfig(strict=True)).asyncapi()

    assert asyncapi_errors(document) == []
    assert "sku" in document["components"]["schemas"]["Order"]["properties"]


def test_the_vendored_schema_rejects_a_broken_document(document: dict[str, Any]) -> None:
    broken = copy.deepcopy(document)
    broken["operations"]["ChatGateway.typing"]["action"] = "publish"

    assert asyncapi_errors(broken)


async def test_the_served_document_matches_what_a_websocket_client_sees() -> None:
    # The envelope the document promises is the one the runtime speaks.
    from lauren.testing import WsTestClient

    app = _create(AsyncAPIConfig(strict=True))
    message = app.asyncapi()["channels"]["ChatGateway"]["messages"]["ping"]["payload"]
    assert message["properties"]["event"] == {"const": "ping"}

    @ws_controller("/echo")
    class Echo:
        @on_message("ping")
        async def ping(self, body: Json[Ping]) -> dict:
            return {"seq": body["seq"]}

    @module(controllers=[Echo])
    class Root: ...

    live = LaurenFactory.create(Root)
    async with WsTestClient(live).connect("/echo") as ws:
        await ws.send_event("ping", {"seq": 3}, ref="r")
        reply = await asyncio.wait_for(ws.receive_json(), 2)

    assert set(reply) == {"event", "ref", "ok", "data"}
