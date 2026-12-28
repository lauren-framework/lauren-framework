"""What converting a body must not change: OpenAPI, the validators of the models, the status of a response."""

from __future__ import annotations

import dataclasses
import json
from typing import Any, NamedTuple, Optional, TypedDict, Union

import pytest

from lauren import (
    ContentConfig,
    Created,
    Discriminated,
    Json,
    LaurenFactory,
    Stream,
    controller,
    module,
    post,
)
from lauren.serialization import MsgspecEncoder, StdlibJSONEncoder
from lauren.testing import TestClient
from lauren.validation import ValidationPolicy

from .test_nested_model_bodies import REFUSED, TRANSPORTS, _body, _frame, _item

pydantic = pytest.importorskip("pydantic")
msgspec = pytest.importorskip("msgspec")

POLICIES = pytest.mark.parametrize("policy", [None, "enforce"])


class Item(pydantic.BaseModel):
    text: str
    n: int = 1


class Part(msgspec.Struct):
    text: str


class Cat(msgspec.Struct, tag="cat", tag_field="kind"):
    name: str


class Dog(msgspec.Struct, tag="dog", tag_field="kind"):
    name: str


@dataclasses.dataclass
class Order:
    items: list[Item]
    count: int = 0


# ---------------------------------------------------------------------------
# OpenAPI
# ---------------------------------------------------------------------------

ITEM, PART = {"$ref": "#/components/schemas/Item"}, {"$ref": "#/components/schemas/Part"}
CAT, DOG = {"$ref": "#/components/schemas/Cat"}, {"$ref": "#/components/schemas/Dog"}
ITEM_SCHEMA = {
    "properties": {
        "text": {"title": "Text", "type": "string"},
        "n": {"default": 1, "title": "N", "type": "integer"},
    },
    "required": ["text"],
    "title": "Item",
    "type": "object",
}

#: The type, and its schema in the document of lauren 1.16.4.
SCHEMAS = {
    "list": (list[Item], {"type": "array", "items": ITEM}),
    "optional": (Optional[Item], {"anyOf": [ITEM, {"type": "null"}]}),
    "dict": (dict[str, Item], {"type": "object", "additionalProperties": ITEM}),
    "tuple": (
        tuple[Item, int],
        {"type": "array", "prefixItems": [ITEM, {"type": "integer"}], "minItems": 2, "maxItems": 2},
    ),
    "union": (Union[Part, int], {"anyOf": [PART, {"type": "integer"}]}),
    "structs": (list[Part], {"type": "array", "items": PART}),
    "dataclass": (Order, {"$ref": "#/components/schemas/Order"}),
    "tagged": (
        Discriminated[Union[Cat, Dog], "kind"],
        {
            "oneOf": [CAT, DOG],
            "discriminator": {
                "propertyName": "kind",
                "mapping": {"cat": CAT["$ref"], "dog": DOG["$ref"]},
            },
        },
    ),
}


def _document(tp: Any, policy: str | None) -> dict[str, Any]:
    async def body(self: Any, value: Any) -> dict:
        return {}

    async def items(self: Any, value: Any) -> dict:
        return {}

    body.__annotations__ = {"value": Json[tp], "return": dict}
    items.__annotations__ = {"value": Stream[tp], "return": dict}
    routes = controller("/")(
        type("Routes", (), {"body": post("/body")(body), "items": post("/items")(items)})
    )
    app_module = module(controllers=[routes])(type("AppModule", (), {}))
    options = {} if policy is None else {"validation": ValidationPolicy(stdlib_models=policy)}
    return LaurenFactory.create(app_module, **options).openapi()


@POLICIES
@pytest.mark.parametrize("name", SCHEMAS)
def test_the_schema_of_a_body_is_that_of_its_type(name: str, policy: str | None) -> None:
    tp, expected = SCHEMAS[name]
    document = _document(tp, policy)
    contents = [document["paths"][path]["post"]["requestBody"]["content"] for path in ("/body", "/items")]
    assert contents[0]["application/json"]["schema"] == expected
    assert contents[1] and all(entry["schema"] == expected for entry in contents[1].values())
    if "Item" in str(expected) or name == "dataclass":
        assert document["components"]["schemas"]["Item"] == ITEM_SCHEMA


# ---------------------------------------------------------------------------
# A model sees its value once
# ---------------------------------------------------------------------------


class Renamed(pydantic.BaseModel):
    """Takes a key out of the value it gets, as many validators for old clients do."""

    note: str

    @pydantic.model_validator(mode="before")
    @classmethod
    def _old_name(cls, value: Any) -> Any:
        return {"note": value.pop("remark", "LOST")}


class Picky(pydantic.BaseModel):
    note: str

    @pydantic.model_validator(mode="before")
    @classmethod
    def _old_name(cls, value: Any) -> Any:
        value["note"] = value.pop("remark")
        return value


@TRANSPORTS
@pytest.mark.parametrize("cls", [Renamed, Picky])
@pytest.mark.parametrize("count", [1, "1", "1.0", True])
def test_a_validator_that_changes_its_value_runs_once(transport: Any, cls: Any, count: Any) -> None:
    holder = dataclasses.make_dataclass("Holder", [("items", list[cls]), ("count", int)])
    value, _ = transport(holder, {"items": [{"remark": "hi"}], "count": count})
    assert value == holder([cls(remark="hi")], 1)


@TRANSPORTS
def test_a_refused_value_is_validated_once(transport: Any) -> None:
    calls: list[Any] = []

    class Counted(pydantic.BaseModel):
        n: int

        @pydantic.field_validator("n")
        @classmethod
        def _count(cls, value: int) -> int:
            calls.append(value)
            return value

    holder = dataclasses.make_dataclass(
        "Holder", [("item", Counted), ("other", Optional[Part]), ("count", int)]
    )
    value, issues = transport(holder, {"item": {"n": 1}, "other": None, "count": "x"})
    assert value is REFUSED and issues[0]["type"] == "int_parsing" and calls == [1]


# ---------------------------------------------------------------------------
# Handing the body back
# ---------------------------------------------------------------------------


class Pair(NamedTuple):
    item: Item
    count: int


class Boxed(TypedDict):
    pair: tuple[Item, int]


def _echo(
    tp: Any, sent: Any, answer: Any = lambda value: value, declared: Any = None, **options: Any
) -> tuple[int, Any]:
    async def body(self: Any, value: Any) -> Any:
        return answer(value)

    body.__annotations__ = {"value": Json[tp], **({} if declared is None else {"return": declared})}
    routes = controller("/")(type("Routes", (), {"body": post("/body")(body)}))
    app_module = module(controllers=[routes])(type("AppModule", (), {}))
    with TestClient(LaurenFactory.create(app_module, **options), raise_server_exceptions=False) as client:
        response = client.post(
            "/body", content=json.dumps(sent), headers={"content-type": "application/json"}
        )
        return response.status_code, response.json()


SENT = [{"text": "a", "n": 2}, 404]


@pytest.mark.parametrize(
    ("tp", "sent"),
    [
        (tuple[Item, int], SENT),
        (tuple[Union[Item, int], ...], SENT),
        (tuple[Item, int, dict[str, str]], [*SENT, {"x-injected": "yes"}]),
        (Optional[tuple[Item, int]], SENT),
        (Union[tuple[Item, int], Item], SENT),
        (tuple[int, int], [1, 404]),
        (Pair, SENT),
    ],
)
def test_a_returned_body_does_not_set_the_status(tp: Any, sent: Any) -> None:
    assert _echo(tp, sent) == (200, sent)


def test_nor_does_a_part_of_it() -> None:
    assert _echo(Boxed, {"pair": SENT}, lambda value: value["pair"]) == (200, SENT)
    assert _echo(list[tuple[Item, int]], [SENT], lambda value: value[0]) == (200, SENT)


def test_with_a_declared_response_and_a_negotiated_one() -> None:
    assert _echo(tuple[Item, int], SENT, declared=tuple[Item, int]) == (200, SENT)
    content = ContentConfig(default_produces=("application/json",))
    assert _echo(tuple[Item, int], SENT, content=content) == (200, SENT)


def test_a_status_the_handler_chose_counts() -> None:
    assert _echo(tuple[Item, int], SENT, lambda value: (value, 201)) == (201, SENT)
    assert _echo(tuple[Item, int], SENT, Created) == (201, SENT)
    assert _echo(tuple[Item, int], SENT, lambda value: (value[0], value[1])) == (404, SENT[0])
    assert _echo(list[Item], [SENT[0]], lambda value: (value, 201)) == (201, [SENT[0]])


class Partial(msgspec.Struct):
    text: str
    note: Union[str, None, msgspec.UnsetType] = msgspec.UNSET


@pytest.mark.parametrize("encoder", [StdlibJSONEncoder, MsgspecEncoder])
@pytest.mark.parametrize(
    ("tp", "sent"),
    [
        (Partial, {"text": "a"}),
        (Partial, {"text": "a", "note": None}),
        (list[Partial], [{"text": "a"}, {"text": "b", "note": "c"}]),
    ],
)
def test_an_unset_field_of_a_struct_is_left_out(tp: Any, sent: Any, encoder: Any) -> None:
    assert _echo(tp, sent, json_encoder=encoder()) == (200, sent)


def test_an_unset_field_in_a_dataclass_and_an_untyped_value() -> None:
    holder = dataclasses.make_dataclass("Holder", [("part", Partial)])
    assert _echo(holder, {"part": {"text": "a"}}) == (200, {"part": {"text": "a"}})
    from lauren._schema._nodes import to_builtins

    assert to_builtins([Partial("a")]) == [{"text": "a"}]


# ---------------------------------------------------------------------------
# Nesting
# ---------------------------------------------------------------------------


@dataclasses.dataclass
class Nested:
    item: Optional[Item] = None
    child: Optional[Nested] = None


@dataclasses.dataclass
class Plain:
    child: Optional[Plain] = None


class Tree(pydantic.BaseModel):
    children: list[Tree] = []


@POLICIES
@pytest.mark.parametrize("depth", [900, 50_000])
@pytest.mark.parametrize("path", ["/body", "/items"])
@pytest.mark.parametrize(
    ("tp", "start", "end"),
    [
        (Nested, '{"child":', "}"),
        (Plain, '{"child":', "}"),
        (Tree, '{"children":[', "]}"),
        (Optional[Tree], '{"children":[', "]}"),
    ],
    ids=["dataclass with a model", "dataclass", "model", "optional model"],
)
def test_a_body_nested_too_deeply_is_refused(
    tp: Any, start: str, end: str, path: str, depth: int, policy: str | None
) -> None:
    async def body(self: Any, value: Any) -> dict:
        return {}

    async def items(self: Any, value: Any) -> dict:
        return {"n": [item async for item in value] and 1}

    body.__annotations__ = {"value": Json[tp], "return": dict}
    items.__annotations__ = {"value": Stream[tp], "return": dict}
    handlers = {"body": post("/body")(body), "items": post("/items")(items)}
    routes = controller("/")(type("Routes", (), handlers))
    app_module = module(controllers=[routes])(type("AppModule", (), {}))
    options = {} if policy is None else {"validation": ValidationPolicy(stdlib_models=policy)}
    middle = "null" if start.endswith(":") else ""
    media = "application/json" if path == "/body" else "application/x-ndjson"
    with TestClient(LaurenFactory.create(app_module, **options), raise_server_exceptions=False) as client:
        response = client.post(
            path, content=start * depth + middle + end * depth + "\n", headers={"content-type": media}
        )
    # Under the default policy a JSON body of stdlib types only is not converted, so it cannot fail there.
    expected = 200 if tp is Plain and policy is None and path == "/body" and depth == 900 else 422
    assert response.status_code == expected, response.text[:200]


@POLICIES
def test_a_frame_nested_too_deeply_is_refused(policy: str | None) -> None:
    sent: Any = {}
    for _ in range(400):
        sent = {"child": sent}
    assert _frame(Nested, sent, policy)[0] is REFUSED
    assert _body(Nested, sent, policy)[0] is REFUSED and _item(Nested, sent, policy)[0] is REFUSED
