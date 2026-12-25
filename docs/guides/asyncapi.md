# AsyncAPI for WebSocket Gateways

> OpenAPI describes your HTTP routes; `app.asyncapi()` describes your **WebSocket gateways** — the
> channel, every event a client may send with its payload schema and reply, and every event the
> server pushes. Like the OpenAPI document it is built **once at startup** from the compiled
> plans, cached, and served as bytes.

## Enable it

<!-- docs-contract: run -->
```python
from dataclasses import dataclass

from lauren import AsyncAPIConfig, Json, LaurenFactory, emits, module, on_message, ws_controller
from lauren.testing import TestClient


@dataclass
class ChatMessage:
    text: str
    room: int = 0


@dataclass
class TokenUsage:
    model: str
    input_tokens: int
    output_tokens: int


@emits(TokenUsage, event="token_usage")
@ws_controller("/chat/{room_id}", summary="Chat rooms", tags=["chat"])
class ChatGateway:
    @on_message("chat.send", summary="Send a message")
    async def send(self, body: Json[ChatMessage], room_id: str) -> list[ChatMessage]:
        return []

    @on_message("typing", reply="never")
    async def typing(self) -> None: ...


@module(controllers=[ChatGateway])
class ChatModule: ...


app = LaurenFactory.create(
    ChatModule,
    asyncapi=AsyncAPIConfig(info={"title": "Chat", "version": "1.0.0"}, strict=True),
)

document = app.asyncapi()                       # an independent copy of the cached document
assert document["asyncapi"] == "3.0.0"
assert document["channels"]["ChatGateway"]["address"] == "/chat/{room_id}"
assert document["operations"]["ChatGateway.chat.send"]["action"] == "receive"
assert document["operations"]["ChatGateway.token_usage"]["action"] == "send"
assert "reply" not in document["operations"]["ChatGateway.typing"]      # reply="never"
assert "ChatMessage" in document["components"]["schemas"]

with TestClient(app) as client:
    assert client.get("/asyncapi.json").json() == document      # served from cached bytes, with an ETag
    assert client.get("/asyncapi").status_code == 200           # the docs page
```

`asyncapi=AsyncAPIConfig(...)` is the full form. The two shortcuts
`LaurenFactory.create(..., asyncapi_url="/asyncapi.json", asyncapi_docs_url="/asyncapi")`
build the same config (a docs page alone serves the document at `/asyncapi.json`);
passing a config **and** a shortcut raises `OpenAPISchemaError`
(`detail.reason="conflicting_config"`). `Lauren(...)` takes the same options. With
neither, nothing is served, but `app.asyncapi()` still builds the document on its
first call.

| Field | Default | Meaning |
|---|---|---|
| `info` | the OpenAPI `info` | `info` block (`title`, `version`, `description`). |
| `url` | `"/asyncapi.json"` | JSON endpoint (`ETag`, `If-None-Match` → 304); `None` disables it. |
| `docs_url` | `"/asyncapi"` | Docs page rendered by the AsyncAPI web component; `None` disables it. |
| `strict` | `False` | Raise `OpenAPISchemaError` at startup when a gateway cannot be described. Otherwise issues are logged and kept on `app.asyncapi_issues`. Use `strict=True` in CI. |
| `servers` | none | AsyncAPI's `{name: {"host": ..., "protocol": "wss", ...}}` map. |
| `security_schemes` | the OpenAPI schemes | Scheme definitions guards refer to (OpenAPI-style input; converted). |
| `component_names` | `"short"` | `"qualified"`, or a callable taking the type — same rules as OpenAPI. |
| `assets` | `DocsAssets.cdn()` | Where the web component loads from: `DocsAssets.cdn()` or `DocsAssets.urls(js=..., css=...)`. |
| `transformers` | empty | Callables `(document, AsyncAPIContext) -> None` run once at build time. |
| `build` | `None` | `"startup"` or `"lazy"`; default builds at startup whenever the document or page is served. |

## What the document reflects

| Lauren | AsyncAPI 3.0 |
|---|---|
| `@ws_controller("/chat/{room_id}", summary=, description=, tags=)` | a **channel**: `address` (path converters dropped), `parameters`, `x-lauren-protocol` (name and subprotocols), `x-lauren-limits` (`WsLimits` and `heartbeat=`), `x-lauren-host` |
| `Query[...]` / `Header[...]` parameters of `@on_connect` | the channel's `bindings.ws` `query` / `headers` |
| `@on_message("chat.send")` + `body: Json[ChatMessage]` | a `receive` **operation**; the message payload is the wire envelope — `{"event": {"const": "chat.send"}, "ref": ..., "data": <ChatMessage>}` — so the document describes the frame, not just the model |
| the handler's return annotation, unless `reply="never"` | the operation's `reply`: a `<event>.reply` message whose payload is `ok: true` with `data` typed by the annotation (`null` for `-> None`, any for an unannotated handler or `WsReply`) **or** `ok: false` with the shared `WsError` component |
| `@emits(TokenUsage, event="token_usage")` | a `send` operation and its message (`data` is the serialisation schema) |
| `@on_message("*")`, `"__binary__"` | messages named `wildcard` / `binary` (base64 payload, `application/octet-stream`) |
| `@on_socketio_event("chat")` with `Json[...]` arguments | a `receive` operation; the payload is the array `[{"const": "chat"}, <argument>, ...]` ([Socket.IO](socketio.md#validated-arguments)) |
| guards decorated with `@openapi_security(...)` | operation `security`: class-level and global WebSocket guards protect every operation, a method-level guard only its own |
| a protocol other than the JSON envelope | `text/plain` messages carrying the protocol's data schema |

Schemas come from the **same type compiler and component registry as the OpenAPI
document**, so dataclasses, `TypedDict`, Pydantic models, `msgspec.Struct` and
`Discriminated` unions are described without Pydantic installed, and a model used
by an HTTP route and a gateway is **one component with the same name in both
documents**. Discriminated unions use AsyncAPI's string `discriminator`.

Security schemes keep their OpenAPI input and are converted to AsyncAPI scheme
types: `apiKey` becomes `httpApiKey`, `mutualTLS` becomes `X509`, and an OAuth 2
flow's `scopes` become `availableScopes`. A guard that needs scopes yields an
inline scheme with `scopes: [...]`; several schemes on one operation are
alternatives (AsyncAPI security is "one of").

## Validate it in CI

```python
from lauren import AsyncAPIConfig, LaurenFactory

# Raises OpenAPISchemaError — with detail["issues"] naming the channel, the message
# and the type — when anything cannot be described faithfully.
LaurenFactory.create(AppModule, asyncapi=AsyncAPIConfig(strict=True))
```

The generated document validates against the official AsyncAPI 3.0.0 JSON Schema;
Lauren's own tests do exactly that for every payload backend. The docs page is
CSP-friendly like the OpenAPI pages: it carries no inline script or style, and the
bundle URL comes from `assets`.

## Reflection

`reflect_ws_messages(cls)` and `get_all_ws_gateways(app)` report the same types
the document is built from: `ReflectedWsMessage.payload_model` is the `Json[...]`
type, `.reply_model` the return annotation, plus `.reply`, `.guards` and
`.interceptors`; `ReflectedWsGateway` adds `emits`, `protocol` and `limits`.

## See also

* [WebSockets](websockets.md) — replies, `@emits`, protocols, limits and concurrency.
* [OpenAPI Contracts & Docs UIs](openapi.md) — the HTTP counterpart.
* [OpenAPI Security from Guards](openapi-security.md) — `@openapi_security`.
