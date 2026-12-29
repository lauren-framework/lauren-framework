"""``Json[...]`` parameters of Socket.IO event handlers are validated; other parameters are not."""

from __future__ import annotations

import dataclasses
import datetime as dt
import json
import sys
from typing import Annotated, Any, Literal, Optional, TypedDict, Union

import pytest

from lauren import Discriminated, Json, LaurenFactory, Path, module, openapi_security, use_guards
from lauren.asyncapi import AsyncAPIConfig
from lauren.exceptions import StartupError, UnresolvableParameterError
from lauren.extractors import FieldDescriptor
from lauren.socketio import SocketIOConnection, on_socketio_event, socketio_controller
from lauren.testing import WsTestClient
from lauren.validation import ValidationPolicy
from tests.fixtures.asyncapi import asyncapi_errors


@dataclasses.dataclass
class Say:
    text: str
    times: int = 1


@dataclasses.dataclass
class Cat:
    kind: Literal["cat"]
    lives: int


@dataclasses.dataclass
class Dog:
    kind: Literal["dog"]
    name: str


class Where(TypedDict):
    room: str


@dataclasses.dataclass
class File:
    name: str
    data: bytes


Pet = Discriminated[Union[Cat, Dog], "kind"]


def _gateway(annotations: dict[str, Any], defaults: tuple[Any, ...] = (), *, namespace: str = "/") -> type:
    """A gateway whose ``"e"`` handler takes ``annotations`` and answers with the ``repr`` of what it got."""

    calls: list[Any] = []

    async def a0(self: Any, conn: Any) -> Any:
        return repr(())

    async def a1(self: Any, conn: Any, a: Any) -> Any:
        calls.append(a)
        return repr((a,))

    async def a2(self: Any, conn: Any, a: Any, b: Any) -> Any:
        calls.append((a, b))
        return repr((a, b))

    handle = (a0, a1, a2)[len(annotations)]
    handle.__annotations__ = {"conn": SocketIOConnection, "return": str, **annotations}
    handle.__defaults__ = defaults
    gateway = type("Gateway", (), {"handle": on_socketio_event("e")(handle), "calls": calls})
    return socketio_controller("/socket.io/", namespace=namespace)(gateway)


def _client(gateway: type, **options: Any) -> WsTestClient:
    return WsTestClient(LaurenFactory.create(module(controllers=[gateway])(type("App", (), {})), **options))


async def _emit(gateway: type, *args: Any, **options: Any) -> Any:
    """What the acknowledgement of ``emit("e", *args)`` holds."""
    async with _client(gateway, **options).connect("/socket.io/") as ws:
        await ws.receive_text()  # Engine.IO OPEN
        await ws.receive_text()  # Socket.IO CONNECT
        await ws.send_text("421" + json.dumps(["e", *args]))
        text = await ws.receive_text()
        assert text.startswith("431["), text
        (answer,) = json.loads(text[3:])
        if isinstance(answer, dict):  # refused: like any failed event, it is also an "error" event
            event, error = json.loads((await ws.receive_text())[2:])
            assert event == "error"
            assert answer == {"error": error["message"], "code": error["code"], "detail": error["detail"]}
        return answer


def _issues(answer: Any) -> list[tuple[Any, ...]]:
    assert answer["error"] == "validation error"
    assert answer["code"] == "websocket_validation_error"
    assert answer["detail"]["event"] == "e"
    return [(*issue["loc"], issue["type"]) for issue in answer["detail"]["issues"]]


POLICIES = ["legacy", "warn", "enforce"]


@pytest.fixture(params=["as installed", "without pydantic"])
def library(request: pytest.FixtureRequest, monkeypatch: pytest.MonkeyPatch) -> None:
    """The outcome must not depend on Pydantic, which most test environments have."""
    if request.param == "without pydantic":
        monkeypatch.setitem(sys.modules, "pydantic", None)


@pytest.mark.usefixtures("library")
@pytest.mark.parametrize("policy", POLICIES)
@pytest.mark.parametrize(
    ("annotation", "sent", "received"),
    [
        (Json[Say], {"text": "hi"}, Say("hi", 1)),
        (Json[Pet], {"kind": "dog", "name": "rex"}, Dog("dog", "rex")),
        (Json[Where], {"room": "lobby"}, {"room": "lobby"}),
        (Json[Optional[Say]], None, None),
        (Json[Say] | None, None, None),
        (Json[Say] | None, {"text": "hi"}, Say("hi", 1)),
        (Json[list[Say]], [{"text": "a"}, {"text": "b"}], [Say("a", 1), Say("b", 1)]),
    ],
)
async def test_a_marked_argument_is_validated(annotation: Any, sent: Any, received: Any, policy: str) -> None:
    gateway = _gateway({"a": annotation})
    assert await _emit(gateway, sent, validation=ValidationPolicy(stdlib_models=policy)) == repr((received,))


@pytest.mark.usefixtures("library")
@pytest.mark.parametrize("policy", POLICIES)
@pytest.mark.parametrize(
    ("annotation", "sent"),
    [
        (Json[Say], {"times": 2}),
        (Json[Say], "text"),
        (Json[Say], None),
        (Json[Pet], {"kind": "bird"}),
        (Json[Optional[Say]], {}),
        (Json[Say] | None, {}),
    ],
)
async def test_a_refused_event_does_not_reach_the_handler(annotation: Any, sent: Any, policy: str) -> None:
    gateway = _gateway({"a": annotation})
    issues = _issues(await _emit(gateway, sent, validation=ValidationPolicy(stdlib_models=policy)))
    assert issues and all(issue[:2] == ("args", 0) for issue in issues)
    assert gateway.calls == []


async def test_without_the_marker_arguments_arrive_as_sent() -> None:
    assert await _emit(_gateway({"a": Say}), {"times": "x"}) == repr(({"times": "x"},))
    assert await _emit(_gateway({"a": int}), "x", "more") == repr(("x",))
    assert await _emit(_gateway({"a": Say, "b": int}, (7,)), 1) == repr((1, None))


async def test_every_refused_argument_is_reported_at_its_position() -> None:
    answer = await _emit(_gateway({"a": Json[Say], "b": Json[Say]}), {}, {"text": "b", "times": []})
    assert {issue[:3] for issue in _issues(answer)} == {("args", 0, "text"), ("args", 1, "times")}


async def test_marked_and_other_arguments_mix() -> None:
    gateway = _gateway({"a": Say, "b": Json[Say]})
    assert await _emit(gateway, {"raw": 1}, {"text": "b"}) == repr(({"raw": 1}, Say("b", 1)))
    assert _issues(await _emit(gateway, {"raw": 1})) == [("args", 1, "missing")]


async def test_missing_and_surplus_arguments() -> None:
    assert _issues(await _emit(_gateway({"a": Json[Say], "b": Json[Say]}))) == [
        ("args", 0, "missing"),
        ("args", 1, "missing"),
    ]
    assert await _emit(_gateway({"a": Json[Say]}, (Say("default"),))) == repr((Say("default"),))
    assert _issues(await _emit(_gateway({"a": Json[Say]}, (Say("default"),)), None))  # null is a value
    assert await _emit(_gateway({"a": Json[Optional[Say]]})) == repr((None,))
    assert await _emit(_gateway({"a": Json[Say] | None})) == repr((None,))
    assert await _emit(_gateway({"a": Json[Say]}), {"text": "a"}, "surplus") == repr((Say("a"),))


@pytest.mark.usefixtures("library")
@pytest.mark.parametrize("policy", POLICIES)
@pytest.mark.parametrize(
    ("annotation", "sent", "where"),
    [
        (Json[Say], {"text": "a", "times": "x"}, ("times",)),
        (Json[Say], {"text": "a", "times": True}, ("times",)),
        (Json[list[Say]], [{"text": "a"}, {}], (1, "text")),
        (Json[Where], {"room": []}, ("room",)),
        (Json[int], "x", ()),
        (Json[list[int]], ["x"], (0,)),
    ],
)
async def test_no_policy_lets_an_invalid_value_through(
    annotation: Any, sent: Any, where: tuple[Any, ...], policy: str
) -> None:
    gateway = _gateway({"a": annotation})
    issues = _issues(await _emit(gateway, sent, validation=ValidationPolicy(stdlib_models=policy)))
    assert [issue[:-1] for issue in issues] == [("args", 0, *where)]
    assert gateway.calls == []


async def test_without_an_acknowledgement_only_the_error_event_is_sent() -> None:
    gateway = _gateway({"a": Json[Say]})
    async with _client(gateway).connect("/socket.io/") as ws:
        await ws.receive_text()
        await ws.receive_text()
        await ws.send_text('42["e",{}]')
        event, error = json.loads((await ws.receive_text())[2:])
        assert (event, error["code"]) == ("error", "websocket_validation_error")
        await ws.send_text('427["e",{"text":"still connected"}]')
        assert (await ws.receive_text()).startswith("437[")
    assert gateway.calls == [Say("still connected")]


async def test_on_a_namespace() -> None:
    async with _client(_gateway({"a": Json[Say]}, namespace="/chat")).connect("/socket.io/") as ws:
        await ws.receive_text()
        await ws.send_text("40/chat,")
        await ws.receive_text()
        await ws.send_text('42/chat,1["e",{}]')
        assert (await ws.receive_text()).startswith('43/chat,1[{"error":"validation error","code":')
        assert (await ws.receive_text()).startswith('42/chat,["error",')


async def _emit_binary(gateway: type, head: str, *attachments: bytes, **options: Any) -> Any:
    async with _client(gateway, **options).connect("/socket.io/") as ws:
        await ws.receive_text()
        await ws.receive_text()
        await ws.send_text(f"45{len(attachments)}-1{head}")
        for attachment in attachments:
            await ws.send_bytes(attachment)
        return await ws.receive_text(), ws


@pytest.mark.parametrize("policy", POLICIES)
async def test_binary_attachments(policy: str) -> None:
    options = {"validation": ValidationPolicy(stdlib_models=policy)}
    placeholder = '{"_placeholder":true,"num":0}'
    gateway = _gateway({"a": Json[File]})
    text, _ = await _emit_binary(
        gateway, f'["e",{{"name":"f","data":{placeholder}}}]', b"\x00\xff", **options
    )
    assert json.loads(text[3:]) == [repr((File("f", b"\x00\xff"),))]
    gateway = _gateway({"a": Json[bytes]})
    text, _ = await _emit_binary(gateway, f'["e",{placeholder}]', b"\x00\xff", **options)
    assert json.loads(text[3:]) == [repr((b"\x00\xff",))]


@pytest.mark.parametrize("debug", [False, True])
async def test_a_refused_attachment_is_reported(debug: bool) -> None:
    gateway = _gateway({"a": Json[Say]})
    async with _client(gateway, debug=debug).connect("/socket.io/") as ws:
        await ws.receive_text()
        await ws.receive_text()
        await ws.send_text('451-["e",{"text":"a","times":{"_placeholder":true,"num":0}}]')
        await ws.send_bytes(b"\x00\xffsecret")
        event, error = json.loads((await ws.receive_text())[2:])
    assert (event, error["code"]) == ("error", "websocket_validation_error")
    assert ("secret" in json.dumps(error)) is debug  # the client's own input, as in plain gateways


async def test_a_validator_that_breaks_does_not_say_why(caplog: pytest.LogCaptureFixture) -> None:
    pydantic = pytest.importorskip("pydantic")

    def broken(value: Any) -> Any:
        raise RuntimeError("password=hunter2")

    model = pydantic.create_model("M", n=(Annotated[int, pydantic.AfterValidator(broken)], ...))
    gateway = _gateway({"a": Json[model]})
    async with _client(gateway).connect("/socket.io/") as ws:
        await ws.receive_text()
        await ws.receive_text()
        await ws.send_text('421["e",{"n":1}]')
        ack, error = await ws.receive_text(), await ws.receive_text()
    assert ack == '431[{"error":"internal error"}]'
    assert "hunter2" not in error
    assert "hunter2" in caplog.text


# -- Pydantic ----------------------------------------------------------------------------------------


async def test_pydantic_models_and_strict_rules() -> None:
    pydantic = pytest.importorskip("pydantic")
    strict = pydantic.create_model(
        "Strict", __config__=pydantic.ConfigDict(strict=True), day=(dt.date, ...), n=(int, 0)
    )
    gateway = _gateway({"a": Json[strict], "b": Json[Optional[strict]]})
    good = {"day": "2026-01-02"}
    assert await _emit(gateway, good, good) == repr((strict(day=dt.date(2026, 1, 2)),) * 2)
    answer = await _emit(gateway, {"day": "x", "n": "1"}, None)
    assert [issue[:3] for issue in _issues(answer)] == [("args", 0, "day"), ("args", 0, "n")]


async def test_a_strict_model_next_to_and_around_binary_data() -> None:
    """JSON has no form for binary data, so an argument that holds some follows the rules for Python values."""
    pydantic = pytest.importorskip("pydantic")
    config = pydantic.ConfigDict(strict=True)
    meta = pydantic.create_model("Meta", __config__=config, day=(dt.date, ...))
    placeholder = '{"_placeholder":true,"num":0}'
    gateway = _gateway({"a": Json[meta], "b": Json[bytes]})
    text, _ = await _emit_binary(gateway, f'["e",{{"day":"2026-01-02"}},{placeholder}]', b"\xff")
    assert json.loads(text[3:]) == [repr((meta(day=dt.date(2026, 1, 2)), b"\xff"))]

    both = pydantic.create_model("Both", __config__=config, day=(dt.date, ...), data=(bytes, ...))
    head = f'["e",{{"day":"2026-01-02","data":{placeholder}}}]'
    text, _ = await _emit_binary(_gateway({"a": Json[both]}), head, b"\xff")
    assert [issue[:3] for issue in _issues(json.loads(text[3:])[0])] == [("args", 0, "day")]


# -- Startup -----------------------------------------------------------------------------------------


@pytest.mark.parametrize("event", ["connect", "disconnect"])
def test_connect_and_disconnect_have_no_arguments_to_validate(event: str) -> None:
    async def handle(self: Any, conn: Any, a: Any = None) -> None: ...

    handle.__annotations__ = {"a": Json[Say]}
    gateway = socketio_controller("/s")(type("Gateway", (), {"handle": on_socketio_event(event)(handle)}))
    with pytest.raises(StartupError, match=event):
        _client(gateway)


def test_a_marker_that_would_do_nothing_is_refused() -> None:
    async def rest(self: Any, conn: Any, *a: Any) -> None: ...

    async def keyword(self: Any, conn: Any, *, a: Any) -> None: ...

    async def unresolved(self: Any, conn: Any, a: Json[Missing]) -> None: ...  # type: ignore[name-defined]  # noqa: F821

    async def unresolved_type(self: Any, conn: Any, a: Any) -> None: ...

    unresolved_type.__annotations__ = {"a": Json["Missing"]}  # type: ignore[name-defined]  # noqa: F821

    for handle in (rest, keyword, unresolved, unresolved_type):
        if handle in (rest, keyword):
            handle.__annotations__ = {"a": Json[Say]}
        gateway = socketio_controller("/s")(type("Gateway", (), {"handle": on_socketio_event("e")(handle)}))
        with pytest.raises(UnresolvableParameterError, match="'a'"):
            _client(gateway)
    with pytest.raises(UnresolvableParameterError, match="'a'"):
        _client(_gateway({"a": Annotated[Json[int], FieldDescriptor(ge=1)]}))


def test_other_extractors_are_ignored_as_before() -> None:
    _client(_gateway({"a": Path[int]}))


# -- AsyncAPI ----------------------------------------------------------------------------------------


def _document(gateway: type) -> dict[str, Any]:
    app = LaurenFactory.create(
        module(controllers=[gateway])(type("App", (), {})), asyncapi=AsyncAPIConfig(url="/asyncapi.json")
    )
    return app.asyncapi()


def test_asyncapi_shows_the_types() -> None:
    document = _document(_gateway({"a": Json[Say], "b": Json[Optional[Pet]]}))
    assert asyncapi_errors(document) == []
    (channel,) = document["channels"].values()
    message = channel["messages"]["e"]
    assert message["contentType"] == "application/json"
    payload = message["payload"]
    name, first, second = payload["prefixItems"]
    assert name == {"const": "e"}
    assert first["$ref"].endswith("/Say") and "Say" in document["components"]["schemas"]
    assert "Dog" in json.dumps(second)
    assert payload["minItems"] == 2
    assert any(
        operation["action"] == "receive" and operation["messages"][0]["$ref"].endswith("/messages/e")
        for operation in document["operations"].values()
    )


@openapi_security({"token": []})
class TokenGuard:
    async def can_activate(self, context: Any) -> bool:
        return True


def test_asyncapi_says_who_may_send_a_validated_event_and_what_it_is_for() -> None:
    @use_guards(TokenGuard)
    @socketio_controller("/socket.io/")
    class Gateway:
        @on_socketio_event("say", summary="Say something")
        async def say(self, conn: SocketIOConnection, a: Json[Say]) -> None: ...

    app = LaurenFactory.create(
        module(controllers=[Gateway])(type("App", (), {})),
        asyncapi=AsyncAPIConfig(url="/asyncapi.json"),
        openapi_security_schemes={"token": {"type": "http", "scheme": "bearer"}},
    )
    document = app.asyncapi()
    assert asyncapi_errors(document) == []
    (channel,) = document["channels"].values()
    assert channel["messages"]["say"]["summary"] == "Say something"
    (operation,) = [
        operation
        for operation in document["operations"].values()
        if operation["messages"][0]["$ref"].endswith("/messages/say")
    ]
    assert operation["summary"] == "Say something"
    assert operation["security"] == [{"$ref": "#/components/securitySchemes/token"}]


def test_asyncapi_is_unchanged_without_the_marker() -> None:
    (channel,) = _document(_gateway({"a": Say}))["channels"].values()
    assert list(channel["messages"]) == ["wildcard"]
