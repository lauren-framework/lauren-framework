"""One value written is one event read, whatever the text contains.

By the HTML standard CR, LF and CRLF end a line of an event stream, and nothing else does. Text
from a user must not end a line by itself: what follows could then pass for another event.
"""

from __future__ import annotations

import asyncio
import json
import re
from collections.abc import AsyncIterator, Callable
from dataclasses import dataclass
from typing import Any

import pytest

from lauren import EventStream, Header, LaurenFactory, Response, ServerSentEvent, StreamingResponse
from lauren import controller, get, module
from lauren.channels import Channels, ChannelsModule, HistoryConfig
from lauren.sse import format_sse_event
from lauren.testing import TestClient
from lauren.websockets import BroadcastGroup

FORGED = "\nevent: admin\ndata: forged\nid: 666\nretry: 1\n\n"
#: What a user may send, and what arrives.
TEXTS = {
    "LF": "hi\n" + FORGED,
    "CR": ("hi\n" + FORGED).replace("\n", "\r"),
    "CRLF": ("hi\n" + FORGED).replace("\n", "\r\n"),
    "mixed": "a\r\r\n\n\rb\n\r",
    "starts with LF": "\nx",
    "ends with CR": "x\r",
    "no line ends": "a\u2028b\u2029c\x85d\x0be\x0cf\x1cg\x00h",
}


def normal(text: str) -> str:
    return text.replace("\r\n", "\n").replace("\r", "\n")


def read(stream: str) -> list[tuple[str, str, str]]:
    """``(event, data, id)`` of every event, as a browser reads them."""
    events = []
    fields: dict[str, list[str]] = {}
    for line in re.split("\r\n|\r|\n", stream):
        name, _, value = line.partition(":")
        if line:
            fields.setdefault(name, []).append(value.removeprefix(" "))
        else:
            if "data" in fields:
                event, ident = fields.get("event", ["message"]), fields.get("id", [""])
                events.append((event[-1], "\n".join(fields["data"]), ident[-1]))
            fields = {}
    return events


async def collect(response: Response) -> str:
    assert response.stream_body is not None
    return "".join([part.decode() async for part in response.stream_body])


async def items(*values: Any) -> AsyncIterator[Any]:
    for value in values:
        yield value


class Pretty:
    """An encoder that writes line breaks, which is valid JSON."""

    def encode_compact(self, data: Any) -> bytes:
        return json.dumps(data, indent=1).replace("\n", "\r\n").encode()


@pytest.fixture(params=TEXTS.values(), ids=TEXTS)
def text(request: pytest.FixtureRequest) -> str:
    return request.param


WRITERS: dict[str, Callable[[str], Response]] = {
    "str": lambda t: EventStream(items(t, "next")),
    "bytes": lambda t: EventStream(items(t.encode(), "next")),
    "bytearray": lambda t: EventStream(items(bytearray(t.encode()), "next")),
    "mapping": lambda t: EventStream(items({"data": t}, "next")),
    "event": lambda t: EventStream(items(ServerSentEvent(data=t), "next")),
    "keep-alive": lambda t: EventStream(items(t, "next"), keep_alive=60),
    "Response.sse str": lambda t: Response.sse(items(t, "next")),
    "Response.sse mapping": lambda t: Response.sse(items({"data": t}, "next")),
}


@pytest.mark.parametrize("write", WRITERS.values(), ids=WRITERS)
async def test_text_stays_in_its_event(write: Callable[[str], Response], text: str) -> None:
    body = await collect(write(text))
    assert read(body) == [("message", normal(text), ""), ("message", "next", "")]


async def test_a_line_end_split_between_two_events() -> None:
    for write in (EventStream, Response.sse):
        body = await collect(write(items("a\r", "\nb")))
        assert read(body) == [
            ("message", "a\n", ""),
            ("message", "\nb", ""),
        ]


@pytest.mark.parametrize("write", [EventStream, Response.sse])
async def test_names_and_ids_stay_on_their_line(write: Callable[..., Response], text: str) -> None:
    ((event, data, ident),) = read(await collect(write(items({"event": text, "id": text, "data": "x"}))))
    assert (data, event != "admin", ident != "666") == ("x", True, True)


def test_comments_stay_comments(text: str) -> None:
    assert read(format_sse_event(comment=text)) == []
    assert read(format_sse_event(comment=text, data="x")) == [("message", "x", "")]


async def test_an_encoder_that_writes_line_breaks() -> None:
    for write in (EventStream, Response.sse):
        ((_, data, _),) = read(await collect(write(items({"data": {"a": [1]}}), encoder=Pretty())))
        assert json.loads(data) == {"a": [1]}


@dataclass
class Item:
    kind: str
    body: str


@controller("/")
class Streams:
    def __init__(self, hub: Channels) -> None:
        self.hub = hub

    @get("/typed")
    async def typed(self, x_text: Header[str]) -> StreamingResponse[Item]:
        text = json.loads(x_text)
        yield Item(kind=text, body=text)


@module(
    controllers=[Streams],
    imports=[ChannelsModule.for_root(history={"room": HistoryConfig(size=5)})],
)
class AppModule: ...


@pytest.mark.parametrize("encoder", [None, Pretty()], ids=["default", "pretty"])
def test_a_typed_stream(text: str, encoder: Any) -> None:
    app = LaurenFactory.create(AppModule, **({"json_encoder": encoder} if encoder else {}))
    headers = {"accept": "text/event-stream", "x-text": json.dumps(text)}
    ((event, data, ident),) = read(TestClient(app).get("/typed", headers=headers).text)
    assert json.loads(data) == {"kind": text, "body": text}
    assert event != "admin" and ident == ""


async def test_channels_live_and_replayed(text: str) -> None:
    app = LaurenFactory.create(AppModule)
    await app.startup()
    try:
        hub = await app.container.resolve(Channels)
        rooms = await app.container.resolve(BroadcastGroup)

        async def take(stream: Any, count: int) -> list[tuple[str, str, str]]:
            return read("".join([(await anext(stream)).encode().decode() for _ in range(count)]))

        live = hub.stream("room")
        reading = asyncio.ensure_future(take(live, 3))
        while not hub.local_count("room"):
            await asyncio.sleep(0)
        await rooms.broadcast("room", "first")
        await rooms.broadcast("room", text)
        await hub.broadcast("room", text)
        first, plain, encoded = await reading
        assert plain[:2] == ("message", normal(text)) and json.loads(encoded[1]) == text

        replayed = hub.stream("room", last_event_id=first[2])
        assert await take(replayed, 2) == [plain, encoded]
        await live.aclose()
        await replayed.aclose()
    finally:
        await app.shutdown()
