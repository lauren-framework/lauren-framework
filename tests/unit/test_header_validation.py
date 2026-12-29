"""No header that a server would refuse, or a lax one would split, gets into a response."""

from __future__ import annotations

from typing import Any

import pytest

from lauren import (
    EventStream,
    Headers,
    LaurenFactory,
    MutableHeaders,
    Request,
    Response,
    controller,
    get,
    module,
)
from lauren.testing import TestClient
from lauren.websockets import WebSocket

BAD_VALUES = ["a\r\nx-evil: 1", "a\nb", "a\rb", "a\x00b", "a\x01b", "a\x7fb", "\u4e2d", "\n"]
BAD_NAMES = ["", "x y", "x:y", "x\r\ny", "x\n", "x\x00", "é", ":status"]


async def _events() -> Any:
    yield "x"


SETTERS: dict[str, Any] = {
    "Headers": lambda k, v: Response(b"", headers=Headers([("x-ok", "1"), (k, v)])),
    "MutableHeaders": lambda k, v: MutableHeaders([(k, v)]),
    "set": lambda k, v: MutableHeaders().set(k, v),
    "append": lambda k, v: MutableHeaders().append(k, v),
    "headers.set": lambda k, v: Response(b"").headers.set(k, v),
    "with_header": lambda k, v: Response(b"").with_header(k, v),
    "with_headers": lambda k, v: Response(b"").with_headers({k: v}),
    "json": lambda k, v: Response.json({}, headers=Headers([(k, v)])),
    "stream": lambda k, v: Response.stream(_events(), headers=Headers([(k, v)])),
    "EventStream": lambda k, v: EventStream(_events(), extra_headers={k: v}),
}

VALUE_SETTERS: dict[str, Any] = {
    "created": lambda v: Response.created(location=v),
    "media_type": lambda v: Response(b"", media_type=v),
    "media_type and headers": lambda v: Response(b"", media_type=v, headers=Headers([("x-a", "1")])),
    "with_media_type": lambda v: Response(b"").with_media_type(v),
    "cookie value": lambda v: Response(b"").with_cookie("a", v),
    "cookie path": lambda v: Response(b"").with_cookie("a", "b", path=v),
    "cookie domain": lambda v: Response(b"").with_cookie("a", "b", domain=v),
    "incoming headers": lambda v: (
        Response(b"", headers=Headers._from_asgi([(b"x-echo", v.encode("latin-1", "replace"))]))
        if v != "\u4e2d"
        else Response.created(location=v)
    ),
}


@pytest.mark.parametrize("setter", SETTERS)
@pytest.mark.parametrize("value", BAD_VALUES)
def test_an_invalid_value_is_refused(setter: str, value: str) -> None:
    with pytest.raises(ValueError, match="'x-a'") as info:
        SETTERS[setter]("X-A", value)
    assert value not in str(info.value) or value == "\n"  # it may be a secret


@pytest.mark.parametrize("setter", SETTERS)
@pytest.mark.parametrize("name", BAD_NAMES)
def test_an_invalid_name_is_refused(setter: str, name: str) -> None:
    with pytest.raises(ValueError, match="header name"):
        SETTERS[setter](name, "1")


@pytest.mark.parametrize("setter", VALUE_SETTERS)
@pytest.mark.parametrize("value", BAD_VALUES)
def test_every_builder_refuses_an_invalid_value(setter: str, value: str) -> None:
    with pytest.raises(ValueError, match="header '"):
        VALUE_SETTERS[setter](value)


@pytest.mark.parametrize("value", [value for value in BAD_VALUES if value.isascii()])
def test_a_redirect_refuses_control_characters(value: str) -> None:
    with pytest.raises(ValueError, match="header 'location'"):
        Response.redirect(value)


@pytest.mark.parametrize("value", ["", "a b", "a\tb", "caf\xe9", "a\xa0b", "\xad", "\x80", '"q"; a=%0d%0a'])
def test_valid_values_are_kept_as_written(value: str) -> None:
    response = Response(b"", headers=Headers([("X-A", value)])).with_header("x-b", value)
    assert response.headers.raw() == [("x-a", value), ("x-b", value)]


@pytest.mark.parametrize("pair", [("x-a", 5), ("x-a", None), ("x-a", b"1"), (b"x-a", "1")])
def test_only_strings_are_headers(pair: Any) -> None:
    with pytest.raises(TypeError, match="must be str"):
        MutableHeaders([pair])
    with pytest.raises(TypeError, match="must be str"):
        Response(b"").with_header(*pair)


def test_request_headers_are_not_checked() -> None:
    received = Headers([(":authority", "a"), ("x-a", "a\nb")])
    assert received.mutable_copy().raw() == received.raw()
    with pytest.raises(ValueError, match="header name"):
        Response(b"", headers=received)


def _websocket(sent: list[Any]) -> WebSocket:
    async def receive() -> dict[str, Any]:
        return {"type": "websocket.connect"}

    async def send(message: dict[str, Any]) -> None:
        sent.append(message)

    return WebSocket(
        scope={"type": "websocket", "path": "/", "headers": []},
        receive=receive,
        send=send,
        path_template="/",
        path_params={},
    )


@pytest.mark.parametrize(
    "arguments",
    [
        {"headers": [("x-a", "a\r\nx-evil: 1")]},
        {"headers": [("x\n", "1")]},
        {"subprotocol": "chat\r\nx-evil: 1"},
    ],
)
async def test_a_websocket_accept_refuses_them_and_can_be_repeated(arguments: Any) -> None:
    sent: list[Any] = []
    websocket = _websocket(sent)
    with pytest.raises(ValueError):
        await websocket.accept(**arguments)
    assert sent == []
    await websocket.accept(subprotocol="chat.v1", headers=[("X-A", "1")])
    assert sent == [{"type": "websocket.accept", "subprotocol": "chat.v1", "headers": [(b"x-a", b"1")]}]


def test_the_client_gets_a_500_and_nothing_of_the_value() -> None:
    @controller("/")
    class Pages:
        @get("/")
        async def index(self, request: Request) -> Response:
            return Response.redirect("/" + request.query_params["next"][0])

    @module(controllers=[Pages])
    class App: ...

    with TestClient(LaurenFactory.create(App)) as client:
        assert client.get("/?next=home").header("location") == "/home"
        response = client.get("/?next=a%0d%0aset-cookie:%20evil=1")
    assert response.status_code == 500
    assert response.header("location") is None and response.header("set-cookie") is None
    assert "evil" not in response.text
