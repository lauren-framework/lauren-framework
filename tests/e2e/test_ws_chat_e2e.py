"""End to end: a chat gateway driven by two concurrent clients, and the AsyncAPI document it publishes.

History request/reply, fire-and-forget typing, a moderator-only kick (per-message guard), token
streaming with cancellation and typed outbound events — then the same app's AsyncAPI document must
describe, and validate, the frames the server really sent ("the document cannot lie").
"""

from __future__ import annotations

import asyncio
from dataclasses import dataclass
from typing import Any

import pytest

from lauren import (
    BroadcastGroup,
    Json,
    LaurenFactory,
    WebSocket,
    WsConcurrency,
    WsLimits,
    emits,
    injectable,
    module,
    on_connect,
    on_disconnect,
    on_message,
    openapi_security,
    use_guards,
    ws_controller,
)
from lauren.asyncapi import AsyncAPIConfig
from lauren.testing import WsReplyError, WsTestClient
from tests.fixtures.asyncapi import asyncapi_errors


@dataclass
class HistoryQuery:
    limit: int = 10


@dataclass
class ChatMessage:
    user: str
    text: str


@dataclass
class Kick:
    user: str


@dataclass
class Prompt:
    text: str


@dataclass
class TokenUsage:
    model: str
    input_tokens: int
    output_tokens: int


@injectable()
class ChatRepository:
    def __init__(self) -> None:
        self.rows: list[ChatMessage] = []


@openapi_security({"bearer": []})
class ModeratorOnly:
    async def can_activate(self, ctx: Any) -> bool:
        return ctx.connection.headers.get("x-role") == "moderator"


@injectable(provides=[BroadcastGroup])
class Rooms(BroadcastGroup): ...


STARTED: list[str] = []
CANCELLED: list[str] = []


@emits(TokenUsage, event="token_usage")
@ws_controller(
    "/chat/{room_id}",
    summary="A chat room",
    tags=["chat"],
    limits=WsLimits(max_message_bytes=64_000),
    concurrency=WsConcurrency(max_in_flight=4),
)
class ChatGateway:
    def __init__(self, repo: ChatRepository, rooms: BroadcastGroup) -> None:
        self.repo = repo
        self.rooms = rooms

    @on_connect
    async def joined(self, ws: WebSocket) -> None:
        await ws.accept()
        await self.rooms.subscribe(ws.path_params["room_id"], ws)

    @on_message("history.get", summary="Last messages of the room")
    async def history(self, body: Json[HistoryQuery]) -> list[ChatMessage]:
        return self.repo.rows[-body.limit :]

    @on_message("chat.send")
    async def send(self, ws: WebSocket, body: Json[ChatMessage], room_id: str) -> None:
        self.repo.rows.append(body)
        await self.rooms.broadcast(
            room_id, {"event": "chat.recv", "data": {"user": body.user, "text": body.text}}, exclude=ws
        )

    @on_message("typing", reply="never")
    async def typing(self, ws: WebSocket, room_id: str) -> None:
        await self.rooms.broadcast(room_id, {"event": "typing", "data": {}}, exclude=ws)

    @on_message("room.kick")
    @use_guards(ModeratorOnly)
    async def kick(self, body: Json[Kick]) -> dict:
        return {"kicked": body.user}

    @on_message("generate")
    async def generate(self, ws: WebSocket, body: Json[Prompt]) -> dict:
        STARTED.append(body.text)
        try:
            for word in body.text.split():
                await ws.emit("token", {"text": word})
                await asyncio.sleep(0)
            await ws.emit(TokenUsage(model="m", input_tokens=len(body.text), output_tokens=1))
            await asyncio.Event().wait()  # the model keeps thinking until cancelled
        except asyncio.CancelledError:
            CANCELLED.append(body.text)
            raise
        return {"text": body.text}

    @on_disconnect
    async def left(self, ws: WebSocket) -> None:
        await self.rooms.unsubscribe_all(ws)


@module(controllers=[ChatGateway], providers=[ChatRepository, Rooms])
class ChatModule: ...


SCHEMES = {"bearer": {"type": "http", "scheme": "bearer"}}


@pytest.fixture
def app() -> Any:
    STARTED.clear()
    CANCELLED.clear()
    return LaurenFactory.create(
        ChatModule,
        openapi_security_schemes=SCHEMES,
        asyncapi=AsyncAPIConfig(strict=True, info={"title": "Chat", "version": "1"}),
    )


async def test_two_clients_chat_and_read_history(app: Any) -> None:
    client = WsTestClient(app)
    async with client.connect("/chat/r1") as alice, client.connect("/chat/r1") as bob:
        assert await alice.request("history.get", {}) == []

        assert await alice.request("chat.send", {"user": "alice", "text": "hi"}) is None
        pushed = await bob.expect_event("chat.recv")
        assert pushed == {"user": "alice", "text": "hi"}  # the sender is excluded from the broadcast

        assert await bob.request("history.get", {"limit": 5}) == [{"user": "alice", "text": "hi"}]


async def test_typing_is_fire_and_forget(app: Any) -> None:
    client = WsTestClient(app)
    async with client.connect("/chat/r1") as alice, client.connect("/chat/r1") as bob:
        await alice.send_event("typing", ref="ignored")  # reply="never": even with a ref

        assert await bob.expect_event("typing") == {}
        assert (
            await alice.request("history.get", {}) == []
        )  # alice's next frame is her own reply, not a typing ack


async def test_only_a_moderator_may_kick_and_a_denial_keeps_the_socket_open(app: Any) -> None:
    client = WsTestClient(app)
    async with (
        client.connect("/chat/r1") as guest,
        client.connect("/chat/r1", headers={"x-role": "moderator"}) as mod,
    ):
        with pytest.raises(WsReplyError) as denied:
            await guest.request("room.kick", {"user": "bob"})
        kicked = await mod.request("room.kick", {"user": "bob"})
        still_open = await guest.request("history.get", {})

    assert denied.value.code == "forbidden"
    assert kicked == {"kicked": "bob"}
    assert still_open == []


async def test_a_generation_streams_tokens_and_can_be_cancelled(app: Any) -> None:
    async with WsTestClient(app).connect("/chat/r1") as ws:
        generating = asyncio.ensure_future(ws.request("generate", {"text": "one two three"}, ref="17"))
        tokens = [await ws.expect_event("token") for _ in range(3)]
        usage = await ws.expect_event("token_usage")
        assert await ws.request("history.get", {}) == []  # the connection is not blocked by the generation
        await ws.cancel("17")
        with pytest.raises(WsReplyError) as cancelled:
            await generating

    assert [token["text"] for token in tokens] == ["one", "two", "three"]
    assert usage == {"model": "m", "input_tokens": 13, "output_tokens": 1}
    assert cancelled.value.code == "cancelled"
    assert CANCELLED == ["one two three"]


async def test_disconnecting_cancels_a_running_generation(app: Any) -> None:
    async with WsTestClient(app).connect("/chat/r1") as ws:
        await ws.send_event("generate", {"text": "never ends"}, ref="1")
        await ws.expect_event("token")

    assert CANCELLED == ["never ends"]


async def test_the_published_document_describes_the_frames_the_server_really_sends(app: Any) -> None:
    jsonschema = pytest.importorskip("jsonschema")
    document = app.asyncapi()
    assert asyncapi_errors(document) == []
    channel = document["channels"]["ChatGateway"]

    def validator(payload: dict[str, Any]) -> Any:
        return jsonschema.Draft7Validator({**payload, "components": document["components"]})

    async with WsTestClient(app).connect("/chat/r1") as ws:
        await ws.send_text('{"event": "chat.send", "data": {"user": "a", "text": "t"}, "ref": "1"}')
        ack = await ws.receive_json()
        await ws.send_text('{"event": "history.get", "data": {"limit": 1}, "ref": "2"}')
        history = await ws.receive_json()
        await ws.send_text('{"event": "room.kick", "data": {"user": "x"}, "ref": "3"}')
        denied = await ws.receive_json()
        await ws.send_text('{"event": "generate", "data": {"text": "w"}, "ref": "4"}')
        token = await ws.receive_json()
        usage = await ws.receive_json()

    for frame, message in (
        (ack, "chat.send.reply"),
        (history, "history.get.reply"),
        (denied, "room.kick.reply"),
        (token, None),
        (usage, "token_usage"),
    ):
        if message is None:
            assert frame == {"event": "token", "data": {"text": "w"}}  # an undeclared, untyped push
            continue
        validator(channel["messages"][message]["payload"]).validate(frame)

    # And the requests the document describes are accepted by the runtime it describes.
    send = channel["messages"]["chat.send"]["payload"]
    validator(send).validate({"event": "chat.send", "ref": "1", "data": {"user": "a", "text": "t"}})
    with pytest.raises(jsonschema.ValidationError):
        validator(send).validate({"event": "chat.send", "ref": "1", "data": {"user": "a"}})


async def test_the_document_matches_the_runtime_surface(app: Any) -> None:
    document = app.asyncapi()
    channel = document["channels"]["ChatGateway"]
    compiled = next(iter(app._ws_gateways.values()))

    received = {
        operation["messages"][0]["$ref"].rsplit("/", 1)[-1]
        for operation in document["operations"].values()
        if operation["action"] == "receive"
    }
    assert received == {event.replace("*", "wildcard") for event in compiled.messages}
    assert [op for op in document["operations"].values() if op["action"] == "send"][0]["messages"] == [
        {"$ref": "#/channels/ChatGateway/messages/token_usage"}
    ]
    assert channel["x-lauren-limits"] == {"max_message_bytes": 64_000}
    # the moderator-only handler (and only it) carries the guard's security requirement
    secured = {name for name, op in document["operations"].items() if op.get("security")}
    assert secured == {"ChatGateway.room.kick"}
