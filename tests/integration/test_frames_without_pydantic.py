"""WebSocket frames and stream items refuse the same values with and without pydantic."""

from __future__ import annotations

import asyncio
import dataclasses
import datetime as dt
import enum
import json
import logging
import sys
import uuid
from typing import Any, Literal, NamedTuple, Optional, TypedDict, Union

import pytest

from lauren import Discriminated, Json, LaurenFactory, Stream, controller, module, post
from lauren.testing import TestClient, WsTestClient
from lauren.validation import ValidationPolicy
from lauren.websockets import WebSocket, on_message, ws_controller


@dataclasses.dataclass
class Item:
    text: str
    n: int = 1


@dataclasses.dataclass
class Order:
    item: Item
    more: list[Item]
    due: dt.date | None = None


class Where(TypedDict):
    n: int


class Point(NamedTuple):
    x: int
    y: int = 0


class Color(enum.Enum):
    RED = "red"


UID = "6f1c6e1e-3d0a-4b8e-9a52-1b9c1a1d2e27"
REFUSED = "refused"


@pytest.fixture(params=["with pydantic", "without pydantic"])
def library(request: pytest.FixtureRequest, monkeypatch: pytest.MonkeyPatch) -> None:
    if request.param == "with pydantic":
        pytest.importorskip("pydantic")
    else:
        _hide_pydantic(monkeypatch)


def _hide_pydantic(monkeypatch: pytest.MonkeyPatch) -> None:
    import lauren.streaming

    monkeypatch.setitem(sys.modules, "pydantic", None)
    monkeypatch.setattr(lauren.streaming, "_PYDANTIC_AVAILABLE", False)


def _app(tp: Any, seen: list[Any], policy: ValidationPolicy | None) -> Any:
    async def frame(self: Any, ws: WebSocket, body: Any) -> None:
        seen.append(body)
        await ws.send_json({"ok": True})

    async def items(self: Any, body: Any) -> dict:
        seen.extend([item async for item in body])
        return {"ok": True}

    frame.__annotations__ = {"ws": WebSocket, "body": Json[tp]}
    items.__annotations__ = {"body": Stream[tp], "return": dict}
    gateway = ws_controller("/ws")(type("Gateway", (), {"frame": on_message("m")(frame)}))
    routes = controller("/")(type("Routes", (), {"items": post("/items")(items)}))
    app_module = module(controllers=[routes, gateway])(type("AppModule", (), {}))
    return LaurenFactory.create(app_module, **({} if policy is None else {"validation": policy}))


def _frame(tp: Any, sent: Any, policy: ValidationPolicy | None = None) -> Any:
    seen: list[Any] = []

    async def exchange() -> Any:
        async with WsTestClient(_app(tp, seen, policy)).connect("/ws") as ws:
            await ws.send_json({"event": "m", "data": sent})
            return await ws.receive_json()

    answer = asyncio.run(exchange())
    if "error" in answer:
        assert answer["error"]["code"] == "websocket_validation_error"
        assert answer["error"]["detail"]["issues"][0]["loc"][:2] == ["frame", "data"]
        assert not seen
        return REFUSED
    return seen[0]


def _item(tp: Any, sent: Any, policy: ValidationPolicy | None = None) -> Any:
    seen: list[Any] = []
    with TestClient(_app(tp, seen, policy)) as client:
        answer = client.post(
            "/items", content=json.dumps(sent) + "\n", headers={"content-type": "application/x-ndjson"}
        )
    if answer.status_code != 200:
        assert answer.status_code == 422 and not seen
        return REFUSED
    return seen[0]


@pytest.mark.usefixtures("library")
@pytest.mark.parametrize("transport", [_frame, _item])
@pytest.mark.parametrize("policy", [None, "warn", "enforce"])
@pytest.mark.parametrize(
    ("tp", "sent", "received"),
    [
        (Item, {"text": "a", "n": "2"}, Item("a", 2)),
        (Item, {"text": "a", "n": "x"}, REFUSED),
        (Item, {}, REFUSED),
        (Item | None, None, None),
        (Optional[Item], None, None),
        (Item | None, {"text": "a"}, Item("a")),
        (Item | None, {}, REFUSED),
        (list[Item], [{"text": "a"}], [Item("a")]),
        (list[Item], [{}], REFUSED),
        (dict[str, Item], {"k": {"text": "a"}}, {"k": Item("a")}),
        (
            Order,
            {"item": {"text": "a"}, "more": [{"text": "b"}], "due": "2026-01-02"},
            Order(Item("a"), [Item("b")], dt.date(2026, 1, 2)),
        ),
        (Where, {"n": "1"}, {"n": 1}),
        (Where, {"n": "x"}, REFUSED),
        (Point, [1, 2], Point(1, 2)),
        (Point, ["x"], REFUSED),
        (Color, "red", Color.RED),
        (Color, "blue", REFUSED),
        (dt.date, "2026-01-02", dt.date(2026, 1, 2)),
        (dt.date, "x", REFUSED),
        (uuid.UUID, UID, uuid.UUID(UID)),
        (uuid.UUID, "x", REFUSED),
        (Literal["a"], "b", REFUSED),
        (int, "3", 3),
        (int, "x", REFUSED),
        (Optional[int], None, None),
        (list[int], ["1"], [1]),
        (list[int], ["x"], REFUSED),
        (dict, [1], REFUSED),
    ],
)
def test_the_same_values_are_refused(transport: Any, policy: Any, tp: Any, sent: Any, received: Any) -> None:
    options = None if policy is None else ValidationPolicy(stdlib_models=policy)
    got = transport(tp, sent, options)
    if policy != "enforce" and received != REFUSED:
        # Refusing must not change a valid value: it is what "legacy" makes of it, converted by Pydantic or not.
        received = transport(tp, sent, ValidationPolicy(stdlib_models="legacy"))
        assert received != REFUSED
    assert got == received and type(got) is type(received)


@pytest.mark.parametrize("transport", [_frame, _item])
def test_a_valid_value_is_not_converted_without_pydantic(
    transport: Any, monkeypatch: pytest.MonkeyPatch
) -> None:
    _hide_pydantic(monkeypatch)
    assert transport(list[Item], [{"text": "a"}]) == [{"text": "a"}]
    assert transport(Item, {"text": "a", "n": "2"}) == Item("a", "2")  # type: ignore[arg-type]
    assert transport(dt.date, "2026-01-02") == "2026-01-02"
    assert transport(Color, "red") == "red"


@pytest.mark.parametrize("transport", [_frame, _item])
def test_legacy_without_pydantic_keeps_the_shallow_behaviour(
    transport: Any, monkeypatch: pytest.MonkeyPatch, caplog: pytest.LogCaptureFixture
) -> None:
    """The way back for an app that relies on unconverted values."""
    _hide_pydantic(monkeypatch)
    legacy = ValidationPolicy(stdlib_models="legacy")
    with caplog.at_level(logging.WARNING, logger="lauren"):
        assert transport(Item, {"text": "a", "n": "x"}, legacy) == Item("a", "x")  # type: ignore[arg-type]
        assert transport(list[Item], [{"text": "a"}], legacy) == [{"text": "a"}]
        assert transport(int, "x", legacy) == "x"
        assert transport(Item, {}, legacy) == REFUSED
        assert transport(Item | None, None, legacy) is None
        assert transport(Optional[Item], None, legacy) is None
    assert "would reject" not in caplog.text


@dataclasses.dataclass
class Cat:
    kind: Literal["cat"]
    lives: int = 9
    item: Item | None = None
    born: dt.date | None = None


class Dog(TypedDict):
    kind: Literal["dog"]
    age: int


@pytest.mark.usefixtures("library")
@pytest.mark.parametrize("transport", [_frame, _item])
@pytest.mark.parametrize(
    "sent",
    [
        {"kind": "cat", "lives": "x"},
        {"kind": "cat", "item": {"text": "a", "n": "x"}},
        {"kind": "cat", "born": "tomorrow"},
        {"kind": "dog", "age": None},
    ],
)
def test_the_fields_of_a_tagged_variant_are_checked(transport: Any, sent: Any) -> None:
    assert transport(Discriminated[Union[Cat, Dog], "kind"], sent) == REFUSED


@pytest.mark.usefixtures("library")
@pytest.mark.parametrize("transport", [_frame, _item])
def test_a_valid_tagged_variant_is_not_converted(transport: Any) -> None:
    pet = Discriminated[Union[Cat, Dog], "kind"]
    sent = {"kind": "cat", "lives": "3", "item": {"text": "a"}, "born": "2026-01-02"}
    assert transport(pet, sent) == Cat("cat", "3", {"text": "a"}, "2026-01-02")  # type: ignore[arg-type]
    assert transport(pet, {"kind": "dog", "age": "3"}) == {"kind": "dog", "age": "3"}
