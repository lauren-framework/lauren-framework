"""A model inside a JSON body, frame or stream item is checked by its library in every place it can stand."""

from __future__ import annotations

import asyncio
import dataclasses
import json
import logging
from typing import Any, Literal, NamedTuple, Optional, TypedDict, Union

import pytest

from lauren import Discriminated, Json, LaurenFactory, Stream, controller, module, post
from lauren.testing import TestClient, WsTestClient
from lauren.validation import ValidationPolicy
from lauren.websockets import WebSocket, on_message, ws_controller

REFUSED = "refused"


def _pydantic_models() -> Any:
    pydantic = pytest.importorskip("pydantic")

    class Model(pydantic.BaseModel):
        text: str
        n: int = 1

    return Model


def _structs() -> Any:
    msgspec = pytest.importorskip("msgspec")

    class Model(msgspec.Struct):
        text: str
        n: int = 1

    return Model


@pytest.fixture(params=[_pydantic_models, _structs], ids=["pydantic", "msgspec"])
def model(request: pytest.FixtureRequest) -> Any:
    return request.param()


def _app(tp: Any, seen: list[Any], policy: str | None) -> Any:
    async def body(self: Any, value: Any) -> dict:
        seen.append(value)
        return {}

    async def items(self: Any, value: Any) -> dict:
        seen.extend([item async for item in value])
        return {}

    async def frame(self: Any, ws: WebSocket, value: Any) -> None:
        seen.append(value)
        await ws.send_json({})

    body.__annotations__ = {"value": Json[tp], "return": dict}
    items.__annotations__ = {"value": Stream[tp], "return": dict}
    frame.__annotations__ = {"ws": WebSocket, "value": Json[tp]}
    handlers = {"body": post("/body")(body), "items": post("/items")(items)}
    routes = controller("/")(type("Routes", (), handlers))
    gateway = ws_controller("/ws")(type("Gateway", (), {"frame": on_message("m")(frame)}))
    app_module = module(controllers=[routes, gateway])(type("AppModule", (), {}))
    options = {} if policy is None else {"validation": ValidationPolicy(stdlib_models=policy)}
    return LaurenFactory.create(app_module, **options)


def _body(tp: Any, sent: Any, policy: str | None = None) -> tuple[Any, list[Any]]:
    seen: list[Any] = []
    with TestClient(_app(tp, seen, policy)) as client:
        answer = client.post("/body", content=json.dumps(sent), headers={"content-type": "application/json"})
    if answer.status_code == 200:
        return seen[0], []
    assert answer.status_code == 422 and not seen
    return REFUSED, answer.json()["error"]["detail"]["issues"]


def _item(tp: Any, sent: Any, policy: str | None = None) -> tuple[Any, list[Any]]:
    seen: list[Any] = []
    with TestClient(_app(tp, seen, policy)) as client:
        answer = client.post(
            "/items", content=json.dumps(sent) + "\n", headers={"content-type": "application/x-ndjson"}
        )
    if answer.status_code == 200:
        return seen[0], []
    assert answer.status_code == 422 and not seen
    return REFUSED, answer.json()["error"]["detail"]["issues"]


def _frame(tp: Any, sent: Any, policy: str | None = None) -> tuple[Any, list[Any]]:
    seen: list[Any] = []

    async def exchange() -> Any:
        async with WsTestClient(_app(tp, seen, policy)).connect("/ws") as ws:
            await ws.send_json({"event": "m", "data": sent})
            return await ws.receive_json()

    answer = asyncio.run(exchange())
    if "error" not in answer:
        return seen[0], []
    assert answer["error"]["code"] == "websocket_validation_error" and not seen
    return REFUSED, answer["error"]["detail"]["issues"]


TRANSPORTS = pytest.mark.parametrize("transport", [_body, _item, _frame])

GOOD, BAD = {"text": "a"}, {"n": 2}


def _holder(model: Any) -> Any:
    many = dataclasses.field(default_factory=list)
    count = dataclasses.field(default=0)
    return dataclasses.make_dataclass(
        "Holder", [("item", model), ("many", list[model], many), ("count", int, count)]
    )


@dataclasses.dataclass
class _Tree:
    item: _Item  # noqa: F821 - set by the test
    children: list[_Tree] = dataclasses.field(default_factory=list)


def _typed_dict(model: Any) -> Any:
    return TypedDict("Where", {"item": model, "count": int})


def _named_tuple(model: Any) -> Any:
    return NamedTuple("Pair", [("item", model), ("count", int)])


SHAPES: dict[str, Any] = {
    "optional": (lambda m: Optional[m], lambda v: v),
    "pipe none": (lambda m: m | None, lambda v: v),
    "list": (lambda m: list[m], lambda v: [GOOD, v]),
    "tuple": (lambda m: tuple[m, ...], lambda v: [v]),
    "pair": (lambda m: tuple[int, m], lambda v: [1, v]),
    "dict": (lambda m: dict[str, m], lambda v: {"k": v}),
    "union": (lambda m: Union[m, int], lambda v: v),
    "list of optional": (lambda m: list[Optional[m]], lambda v: [None, v]),
    "optional list": (lambda m: Optional[list[m]], lambda v: [v]),
    "dict of lists": (lambda m: dict[str, list[m]], lambda v: {"k": [GOOD, v]}),
    "dataclass": (_holder, lambda v: {"item": v}),
    "dataclass list": (_holder, lambda v: {"item": GOOD, "many": [v]}),
    "list of dataclass": (lambda m: list[_holder(m)], lambda v: [{"item": v}]),
    "typed dict": (_typed_dict, lambda v: {"item": v, "count": 1}),
    "named tuple": (_named_tuple, lambda v: {"item": v, "count": 1}),
    "named tuple as array": (_named_tuple, lambda v: [v, 1]),
}


@TRANSPORTS
@pytest.mark.parametrize("policy", [None, "warn", "enforce"])
@pytest.mark.parametrize("shape", SHAPES)
def test_an_invalid_model_is_refused_wherever_it_stands(
    transport: Any, policy: Any, shape: str, model: Any
) -> None:
    make, wrap = SHAPES[shape]
    result, issues = transport(make(model), wrap(BAD), policy)
    assert result == REFUSED
    # The answer is the one of ``enforce``.
    assert issues == transport(make(model), wrap(BAD), "enforce")[1]


@pytest.mark.parametrize("shape", SHAPES)
def test_a_valid_body_reaches_the_handler_as_before(shape: str, model: Any) -> None:
    make, wrap = SHAPES[shape]
    tp, sent = make(model), wrap(GOOD)
    result, _ = _body(tp, sent)
    if dataclasses.is_dataclass(tp):
        result = {name: getattr(result, name) for name in sent}
    assert result == sent and type(result) is type(sent)


@TRANSPORTS
@pytest.mark.parametrize("make", [lambda m: list[m], lambda m: dict[str, m], lambda m: m | None])
@pytest.mark.parametrize("sent", ["x", 7, [None], {"k": 1}])
def test_something_else_in_place_of_the_models_is_refused(
    transport: Any, make: Any, sent: Any, model: Any
) -> None:
    assert transport(make(model), sent)[0] == REFUSED


@TRANSPORTS
def test_what_the_model_accepts_alone_it_accepts_in_a_list(transport: Any, model: Any) -> None:
    for sent in ({"text": "a", "n": "3"}, {"text": "a", "surplus": 1}, {"text": "a", "n": 2.0}, {"text": 1}):
        alone = transport(model, sent)[0]
        nested = transport(list[model], [sent])[0]
        assert alone == REFUSED or nested != REFUSED


def test_a_strict_model_keeps_the_json_rules() -> None:
    pydantic = pytest.importorskip("pydantic")
    import datetime as dt

    class Strict(pydantic.BaseModel):
        model_config = pydantic.ConfigDict(strict=True)
        day: dt.date
        n: int = 1

    good, bad = {"day": "2026-01-02"}, {"day": "2026-01-02", "n": "1"}
    for transport in (_body, _item, _frame):
        assert transport(Strict, good)[0] != REFUSED
        assert transport(list[Strict], [good])[0] != REFUSED
        assert transport(Strict, bad)[0] == REFUSED
        assert transport(list[Strict], [bad])[0] == REFUSED


def test_errors_outside_the_model_are_still_only_logged(caplog: pytest.LogCaptureFixture, model: Any) -> None:
    sent = {"item": GOOD, "count": "x"}
    with caplog.at_level(logging.WARNING, logger="lauren"):
        result, _ = _body(_holder(model), sent)
        assert (result.item, result.count) == (GOOD, "x")
        assert _body(_typed_dict(model), sent)[0] == sent
        assert _body(tuple[int, model], ["x", GOOD])[0] == ["x", GOOD]
        assert _body(dict[int, model], {"x": GOOD})[0] == {"x": GOOD}
    assert "would reject this request" in caplog.text
    # With an invalid model next to it, every issue is reported.
    result, issues = _body(_holder(model), {"item": BAD, "count": "x"})
    assert result == REFUSED
    assert {tuple(issue["loc"]) for issue in issues} == {("body", "item", "text"), ("body", "count")}


def test_an_invalid_model_is_found_behind_many_other_issues(model: Any) -> None:
    row = TypedDict("Row", {"count": int, "item": model})
    rows = [{"count": "x", "item": GOOD}] * 200
    assert _body(list[row], rows)[0] == rows
    assert _body(list[row], [*rows, {"count": 1, "item": BAD}])[0] == REFUSED


def test_types_without_a_model_stay_as_warn_documents() -> None:
    @dataclasses.dataclass
    class Plain:
        n: int

    assert _body(list[Plain], [{}])[0] == [{}]
    assert _body(Optional[int], "x")[0] == "x"


def test_a_tag_picks_the_variant_that_is_checked() -> None:
    pydantic = pytest.importorskip("pydantic")

    class Cat(pydantic.BaseModel):
        kind: Literal["cat"]
        lives: int

    @dataclasses.dataclass
    class Dog:
        kind: Literal["dog"]
        age: int

    pet = Discriminated[Union[Cat, Dog], "kind"]
    assert _body(list[pet], [{"kind": "cat", "lives": 9}])[0] == [{"kind": "cat", "lives": 9}]
    assert _body(list[pet], [{"kind": "cat"}])[0] == REFUSED
    assert _body(list[pet], [{"kind": "bird"}])[0] == REFUSED
    assert _body(list[pet], [{"kind": "dog", "age": "x"}])[0] == [{"kind": "dog", "age": "x"}]


def test_a_recursive_type_is_checked_at_every_level(model: Any, monkeypatch: pytest.MonkeyPatch) -> None:
    monkeypatch.setitem(globals(), "_Item", model)
    leaf = {"item": GOOD}
    assert _body(_Tree, {"item": GOOD, "children": [{"item": GOOD, "children": [leaf]}]})[0] != REFUSED
    leaf = {"item": BAD}
    assert _body(_Tree, {"item": GOOD, "children": [{"item": GOOD, "children": [leaf]}]})[0] == REFUSED


def test_a_validator_that_breaks_does_not_let_the_body_through() -> None:
    pydantic = pytest.importorskip("pydantic")

    class Broken(pydantic.BaseModel):
        text: str

        @pydantic.field_validator("text")
        @classmethod
        def _check(cls, value: str) -> str:
            raise RuntimeError("boom")

    for tp, sent in ((Broken, GOOD), (list[Broken], [GOOD])):
        seen: list[Any] = []
        with TestClient(_app(tp, seen, None), raise_server_exceptions=False) as client:
            assert client.post("/body", json=sent).status_code >= 400
        assert seen == []


def test_legacy_checks_nothing_inside_a_body(model: Any) -> None:
    assert _body(list[model], [BAD], "legacy")[0] == [BAD]
    assert _body(model | None, BAD, "legacy")[0] == BAD
    assert _body(model, BAD, "legacy")[0] == REFUSED
