"""WebSocket messages follow Pydantic's JSON-mode rules, like JSON bodies (``test_strict_json_bodies.py``)."""

from __future__ import annotations

import dataclasses
import datetime as dt
import json
import logging
import uuid
from typing import Annotated, Any, Literal, Optional, Union

import pytest

from lauren import (
    Discriminated,
    InboundFrame,
    Json,
    JsonEnvelopeProtocol,
    LaurenFactory,
    WebSocket,
    module,
    on_message,
    ws_controller,
)
from lauren.testing import WsTestClient
from lauren.validation import ValidationPolicy

pydantic = pytest.importorskip("pydantic")
BaseModel, ConfigDict, Field = pydantic.BaseModel, pydantic.ConfigDict, pydantic.Field

ID = "00000000-0000-0000-0000-000000000007"
GOOD = {"day": "2026-01-02", "id": ID}


class Event(BaseModel):
    model_config = ConfigDict(strict=True)
    day: dt.date
    id: uuid.UUID
    count: int = 0


class Joined(BaseModel):
    model_config = ConfigDict(strict=True)
    kind: Literal["joined"]
    day: dt.date


class Left(BaseModel):
    model_config = ConfigDict(strict=True)
    kind: Literal["left"]
    day: dt.date


class Lax(BaseModel):
    day: dt.date


@dataclasses.dataclass
class Holder:
    event: Event


def _client(body_type: Any, *, protocol: Any = None, **options: Any) -> WsTestClient:
    async def handle(self: Any, ws: Any, body: Any) -> None:
        await ws.send_json({"got": repr(body)})

    handle.__annotations__.update(ws=WebSocket, body=body_type)
    arguments = {} if protocol is None else {"protocol": protocol}
    gateway = ws_controller("/ws", **arguments)(type("Gateway", (), {"handle": on_message("m")(handle)}))
    app = module(controllers=[gateway])(type("App", (), {}))
    return WsTestClient(LaurenFactory.create(app, **options))


async def _answer(client: WsTestClient, data: Any) -> Any:
    async with client.connect("/ws") as ws:
        await ws.send_json({"event": "m", "data": data})
        return await ws.receive_json()


@pytest.mark.parametrize(
    ("body_type", "data"),
    [
        (Json[Event], GOOD),
        (
            Json[Annotated[Union[Joined, Left], Field(discriminator="kind")]],
            {"kind": "left", "day": "2026-01-02"},
        ),
        (Json[Discriminated[Union[Joined, Left], "kind"]], {"kind": "left", "day": "2026-01-02"}),
        (Json[list[Event]], [GOOD]),
        (Json[Optional[Event]], GOOD),
        (Json[Holder], {"event": GOOD}),
    ],
    ids=["model", "pydantic union", "native union", "list", "optional", "dataclass"],
)
@pytest.mark.parametrize("policy", ["warn", "enforce"])
async def test_a_strict_message_takes_dates_and_uuids(
    body_type: Any, data: Any, policy: Any, caplog: pytest.LogCaptureFixture
) -> None:
    client = _client(body_type, validation=ValidationPolicy(stdlib_models=policy))
    with caplog.at_level(logging.WARNING):
        answer = await _answer(client, data)
    assert "got" in answer, answer
    assert "would reject" not in caplog.text
    if policy == "enforce":
        assert "datetime.date(2026, 1, 2)" in answer["got"]


async def test_a_strict_message_reports_only_what_json_refuses() -> None:
    answer = await _answer(_client(Json[Event]), {**GOOD, "id": "x", "count": "1"})
    issues = answer["error"]["detail"]["issues"]
    assert [(i["loc"], i["type"]) for i in issues] == [
        (["frame", "data", "id"], "uuid_parsing"),
        (["frame", "data", "count"], "int_type"),
    ]


async def test_a_lax_message_reports_what_it_did_before() -> None:
    answer = await _answer(_client(Json[Lax]), 5)
    (issue,) = answer["error"]["detail"]["issues"]
    assert (issue["type"], issue["msg"]) == (
        "model_type",
        "Input should be a valid dictionary or instance of Lax",
    )


async def test_a_protocol_may_decode_to_native_types() -> None:
    class Native(JsonEnvelopeProtocol):
        def decode(self, message: str | bytes) -> Any:
            frame = json.loads(message)
            data = {"day": dt.date.fromisoformat(frame["data"]["day"]), "id": uuid.UUID(frame["data"]["id"])}
            return InboundFrame(frame["event"], data)

    answer = await _answer(_client(Json[Event], protocol=Native()), GOOD)
    assert "datetime.date(2026, 1, 2)" in answer["got"]


async def test_channels_payloads() -> None:
    from lauren import Channels, ChannelsModule

    @ws_controller("/rooms")
    class Rooms:
        def __init__(self, channels: Channels) -> None:
            self.channels = channels

        @on_message("say")
        async def say(self, ws: WebSocket, body: Json[Event]) -> None:
            await self.channels.join(ws, "room")
            await self.channels.broadcast("room", body, event="said")

    Rooms.say.__annotations__.update(ws=WebSocket, body=Json[Event])
    Rooms.__init__.__annotations__["channels"] = Channels

    @module(controllers=[Rooms], imports=[ChannelsModule.for_root()])
    class App: ...

    async with WsTestClient(LaurenFactory.create(App)).connect("/rooms") as ws:
        await ws.send_json({"event": "say", "data": GOOD})
        said = await ws.receive_json()
        assert (said["event"], said["data"]) == ("said", {**GOOD, "count": 0})


async def test_socketio_arguments_are_never_validated() -> None:
    """They reach the handler as decoded, whatever it is annotated with, so there is nothing to refuse."""
    from lauren.socketio import SocketIOConnection, on_socketio_event, socketio_controller

    seen: list[Any] = []

    @socketio_controller("/socket.io")
    class Gateway:
        @on_socketio_event("add")
        async def add(self, conn: SocketIOConnection, body: Event) -> bool:
            seen.append(body)
            return True

    @module(controllers=[Gateway])
    class App: ...

    async with WsTestClient(LaurenFactory.create(App)).connect("/socket.io/") as ws:
        await ws.receive_text()  # Engine.IO OPEN
        await ws.receive_text()  # Socket.IO CONNECT
        await ws.send_text("421" + json.dumps(["add", GOOD]))
        assert await ws.receive_text() == "431[true]"
    assert seen == [GOOD]


async def test_strict_messagepack_bodies_need_native_types() -> None:
    """What the docs say about ``MsgpackCodec``."""
    msgspec = pytest.importorskip("msgspec")
    from lauren import controller, post
    from lauren.codecs import MsgpackCodec
    from lauren.testing import AsyncTestClient
    from lauren.types import ContentConfig

    class Sent(BaseModel):
        model_config = ConfigDict(strict=True)
        at: dt.datetime
        raw: bytes
        day: dt.date = Field(strict=False)

    async def handle(self: Any, body: Any) -> dict[str, Any]:
        return {"ok": True}

    handle.__annotations__["body"] = Json[Sent]
    route = post("/", consumes=["application/msgpack"])(handle)
    app = module(controllers=[controller("/")(type("Api", (), {"handle": route}))])(type("App", (), {}))
    client = AsyncTestClient(LaurenFactory.create(app, content=ContentConfig(codecs=[MsgpackCodec()])))
    good = {"at": dt.datetime(2026, 1, 2, tzinfo=dt.timezone.utc), "raw": b"\xff", "day": "2026-01-02"}
    for body, status in ((good, 200), ({**good, "at": "2026-01-02T00:00:00Z"}, 422)):
        response = await client.post(
            "/", content=msgspec.msgpack.encode(body), headers={"content-type": "application/msgpack"}
        )
        assert response.status_code == status, response.text
