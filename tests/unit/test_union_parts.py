"""Unions that Pydantic decides part by part: its own choice, and each part read once per member."""

from __future__ import annotations

import dataclasses
import json
import random
from typing import Annotated, Any, Optional, Union

import pytest

pydantic = pytest.importorskip("pydantic")

from lauren import Json, LaurenFactory, Stream, WebSocket, controller, module, on_message, post, ws_controller  # noqa: E402
from lauren._schema import _union_parts  # noqa: E402
from lauren._schema._params import ValidationRuntime, build_item_plan  # noqa: E402
from lauren._schema._pydantic_unions import PydanticUnions, bounded_unions  # noqa: E402
from lauren.testing import TestClient  # noqa: E402
from lauren.validation import TypeCompiler, ValidationPolicy  # noqa: E402

pytestmark = pytest.mark.skipif(
    not _union_parts._compares(), reason="this version of Pydantic does not count fields"
)

BUILT = [0]


def _built() -> int:
    BUILT[0] += 1
    return 0


@dataclasses.dataclass
class Point:
    x: int = 0


@dataclasses.dataclass
class Spot:
    x: float = 0
    y: str = ""


@dataclasses.dataclass
class Big:
    child: Optional[Union[Big, Small, Third, int]] = None
    items: list[Union[Big, Small, Third]] = dataclasses.field(default_factory=list)
    by_name: dict[str, Union[Big, Small, Third]] = dataclasses.field(default_factory=dict)
    place: Union[Point, Spot, None] = None
    number: int = 0
    built: int = dataclasses.field(default_factory=_built, repr=False)


@dataclasses.dataclass
class Small:
    child: Optional[Union[Big, Small, Third, int]] = None
    items: list[Union[Big, Small, Third]] = dataclasses.field(default_factory=list)
    number: float = 0


@dataclasses.dataclass
class Third:
    items: list[Optional[Union[Big, Small, Third]]] = dataclasses.field(default_factory=list)
    place: Union[Spot, Point, None] = None
    text: str = ""


ALL = Union[Big, Small, Third]


def _value(rng: random.Random, depth: int) -> Any:
    made: dict[str, Any] = {}
    if depth:
        if rng.random() < 0.6:
            made["child"] = _value(rng, depth - 1) if rng.random() < 0.95 else 5
        if rng.random() < 0.5:
            made["items"] = [_value(rng, depth - 1) for _ in range(rng.randint(0, 3))]
            if rng.random() < 0.1:
                made["items"].append("bad")
        if rng.random() < 0.2:
            made["by_name"] = {"a": _value(rng, depth - 1)}
    if rng.random() < 0.3:
        made["place"] = rng.choice([{"x": 1}, {"x": 1.5}, {"x": "1", "y": "a"}, {}])
    if rng.random() < 0.5:
        made["number"] = rng.choice([1, 1, 1.5, "1", "x"])
    if rng.random() < 0.3:
        made["text"] = "a"
    return made


def _result(validate: Any, value: Any) -> str:
    try:
        return repr(validate(value))
    except pydantic.ValidationError:
        return "refused"


@pytest.mark.parametrize(
    ("tp", "around"),
    [
        (ALL, lambda value: value),
        (list[ALL], lambda value: [value, {}]),
        (dict[str, ALL], lambda value: {"a": value}),
    ],
    ids=["itself", "list", "dict"],
)
def test_the_choice_is_that_of_pydantic(tp: Any, around: Any) -> None:
    adapter = pydantic.TypeAdapter(tp)
    unions = PydanticUnions(adapter.core_schema)
    assert unions.parts is not None
    results = set()
    for seed in range(400):
        rng = random.Random(seed)
        value = _value(rng, rng.randint(1, 4))
        sent = around(value)
        unions.parts.decide(sent)  # does not fall back
        expected = _result(adapter.validate_python, sent)
        assert _result(unions.validate, sent) == expected
        results.add(expected == "refused")
    assert results == {True, False}


@pytest.mark.parametrize("depth", [1, 8, 16])
@pytest.mark.parametrize("policy", ["warn", "legacy"])
@pytest.mark.parametrize("last", [{}, "bad"])
def test_the_work_does_not_grow_with_the_depth(depth: int, policy: Any, last: Any) -> None:
    @controller("/")
    class Items:
        @post("/")
        async def add(self, items: Stream[ALL]) -> dict:
            return {"count": len([item async for item in items])}

    @ws_controller("/ws")
    class Gateway:
        @on_message("add")
        async def add(self, ws: WebSocket, data: Json[ALL]) -> None:
            await ws.send_json({"ok": True})

    app = module(controllers=[Items, Gateway])(type("App", (), {}))
    client = TestClient(LaurenFactory.create(app, validation=ValidationPolicy(stdlib_models=policy)))
    value: Any = {"items": [{"number": index} for index in range(1000)]}
    for _ in range(depth):
        value = {"child": value}
    value["items"] = [last]
    BUILT[0] = 0
    answer = client.post("/", content=json.dumps(value) + "\n")
    assert answer.status_code == (200 if last == {} else 422)
    assert BUILT[0] <= 8 * 1000 + 20 * depth
    BUILT[0] = 0
    with client.websocket_connect("/ws") as ws:
        ws.send_json({"event": "add", "data": value})
        assert ("ok" in ws.receive_json()) is (last == {})
    assert BUILT[0] <= 8 * 1000 + 20 * depth


class _Code:
    """What a constructor of the app can do with what it gets."""

    child: Any
    meta: Any
    a: int

    def back(self) -> None:
        if self.child is not None:
            self.child.parent = self

    def takes(self) -> None:
        if isinstance(self.meta, dict):
            self.a += self.meta.pop("n", 0)

    def changes(self) -> None:
        if self.child is not None:
            self.child.a += 1

    def keeps(self) -> None:
        if isinstance(self.meta, dict):
            self.meta.setdefault("of", []).append(type(self).__name__)

    def refuses(self) -> None:
        if self.a > 2:
            raise ValueError("too many")


#: Names the two classes that a test makes.
PAIR = "Optional[Union[First, Second]]"
CODE = ["back", "takes", "changes", "keeps", "refuses"]


def _with_code(name: str) -> Any:
    """Two dataclasses in a union that contains itself, with code in ``__post_init__``."""
    space: dict[str, Any] = {}
    union = PAIR
    for title in ("First", "Second"):
        body: dict[str, Any] = {
            "__annotations__": {"child": union, "meta": Any, "a": int},
            "__module__": __name__,
            "child": None,
            "meta": None,
            "a": 0,
        }
        body["__post_init__"] = getattr(_Code, name)
        space[title] = globals()[title] = dataclasses.dataclass(type(title, (), body))
    first, second = space.values()
    return Union[first, second]


@pytest.mark.parametrize("name", CODE)
def test_code_of_the_app_runs_as_before(name: str) -> None:
    """It could change, keep or count what it gets. ``back`` made a circle that was followed forever."""
    tp = _with_code(name)
    plan = build_item_plan(
        tp,
        ValidationRuntime(TypeCompiler(ValidationPolicy(stdlib_models="legacy")), include_input=False),
        route="test",
    )
    adapter = pydantic.TypeAdapter(tp)
    assert plan.unions is not None and plan.unions.parts is None

    def value() -> Any:
        made: Any = {"a": 1, "meta": {"n": 1}}
        for _ in range(7):
            made = {"child": made, "a": 1, "meta": {"n": 1}}
        return made

    def shown(item: Any) -> list[Any]:
        found = []
        while item is not None:
            found.append((type(item).__name__, item.a, item.meta, getattr(item, "parent", None) is None))
            item = item.child
        return found

    assert shown(plan.validate(value())) == shown(adapter.validate_python(value()))


def test_code_in_a_validator_or_new_counts_too() -> None:
    def seen(value: Any) -> Any:
        return value

    class Made:
        def __new__(cls) -> Any:
            return super().__new__(cls)

    for bases, meta in (((), Annotated[Any, pydantic.AfterValidator(seen)]), ((Made,), Any), ((), Any)):
        for title in ("First", "Second"):
            body = {
                "__annotations__": {"child": PAIR, "meta": meta},
                "__module__": __name__,
                "child": None,
                "meta": None,
            }
            globals()[title] = dataclasses.dataclass(type(title, bases, body))
        first, second = globals()["First"], globals()["Second"]
        tp = Union[first, second]
        parts = PydanticUnions(pydantic.TypeAdapter(tp).core_schema).parts
        assert (parts is None) is (bases != () or meta is not Any)


@dataclasses.dataclass
class Move:
    amount: Annotated[int, pydantic.Field(gt=0)] = 1
    then: Optional[Union[Move, Note]] = None


@dataclasses.dataclass
class Note:
    text: str
    then: Optional[Union[Move, Note]] = None


@pytest.mark.parametrize("tp", [Union[Move, Note], list[Union[Move, Note]], Optional[Union[Move, Note]]])
def test_constraints_hold_in_a_union_that_contains_itself(tp: Any) -> None:
    """The union in the members was built first and taken for the outer one, without its constraints."""

    async def add(self: Any, body: Any) -> dict:
        return {"got": repr(body)}

    add.__annotations__ = {"body": Json[tp], "return": dict}
    routes = controller("/")(type("Routes", (), {"add": post("/")(add)}))
    client = TestClient(LaurenFactory.create(module(controllers=[routes])(type("App", (), {}))))
    for amount, status in ((5, 200), (-5, 422)):
        sent = {"then": {"text": "x"}, "amount": amount}
        answer = client.post("/", json=[sent] if tp == list[Union[Move, Note]] else sent)
        assert answer.status_code == status
        assert status == 422 or "Move(amount=5, " in answer.json()["got"]


def test_the_same_object_at_two_depths() -> None:
    adapter = pydantic.TypeAdapter(ALL)
    shared = {"items": [{"number": 1}]}
    value = {"child": {"child": shared, "items": [shared]}, "items": [shared]}
    assert _result(PydanticUnions(adapter.core_schema).validate, value) == _result(
        adapter.validate_python, value
    )


class Model(pydantic.BaseModel):
    a: int = 0


class Checked(pydantic.BaseModel):
    a: int = 0

    @pydantic.model_validator(mode="after")
    def check(self) -> Any:
        return self


@dataclasses.dataclass
class WithChecked:
    child: Union[WithChecked, WithCheckedToo, None] = None
    model: Optional[Checked] = None


@dataclasses.dataclass
class WithCheckedToo:
    child: Union[WithChecked, WithCheckedToo, None] = None
    model: Optional[Checked] = None


def test_what_is_not_known_is_left_to_pydantic() -> None:
    adapter = pydantic.TypeAdapter(Union[WithChecked, WithCheckedToo])
    unions = PydanticUnions(adapter.core_schema)
    assert unions.parts is None
    assert not unions.count({"child": {"model": {"a": 1}}}).costs_too_much()


@dataclasses.dataclass
class Message:
    """The model is beside the unions, so they can be decided."""

    author: Model
    tree: Union[ALL, None] = None


def test_a_model_beside_the_unions() -> None:
    adapter = pydantic.TypeAdapter(list[Message])
    unions = PydanticUnions(adapter.core_schema)
    assert unions.parts is not None
    for seed in range(100):
        rng = random.Random(seed)
        value = [{"author": {"a": rng.choice([1, "1"])}, "tree": _value(rng, 3)}]
        unions.parts.decide(value)
        assert _result(unions.validate, value) == _result(adapter.validate_python, value)


class Outer(pydantic.BaseModel):
    inner: Optional[Model] = None
    models: list[Model] = []
    outer: Optional[Outer] = None


@dataclasses.dataclass
class Holds:
    child: Union[Holds, HoldsToo, None] = None
    items: list[Union[Holds, HoldsToo]] = dataclasses.field(default_factory=list)
    model: Optional[Model] = None
    outer: Union[Outer, None] = None
    number: int = 0
    built: int = dataclasses.field(default_factory=_built, repr=False)


@dataclasses.dataclass
class HoldsToo:
    child: Union[Holds, HoldsToo, None] = None
    model: Optional[Model] = None
    outer: Optional[Outer] = None
    number: str = ""


def _with_models(rng: random.Random, depth: int) -> Any:
    made: dict[str, Any] = {}
    if rng.random() < 0.6:
        made["model"] = rng.choice([{}, {"a": 1}, {"a": "1"}, {"a": "x"}, {"b": 1}])
    if rng.random() < 0.4:
        made["outer"] = rng.choice(
            [{"inner": {"a": 1}}, {"models": [{"a": 1}, {"a": "1"}, {}]}, {"outer": {"inner": {}}}, {}]
        )
    if rng.random() < 0.5:
        made["number"] = rng.choice([1, "1", "x"])
    if depth and rng.random() < 0.8:
        made["child"] = _with_models(rng, depth - 1)
    if depth and rng.random() < 0.3:
        made["items"] = [_with_models(rng, depth - 1) for _ in range(rng.randint(0, 3))]
    return made


@pytest.mark.parametrize("tp", [Union[Holds, HoldsToo], Union[Holds, HoldsToo, Model]])
def test_a_model_in_the_members(tp: Any) -> None:
    adapter = pydantic.TypeAdapter(tp)
    unions = PydanticUnions(adapter.core_schema)
    assert unions.parts is not None
    results = set()
    for seed in range(400):
        rng = random.Random(seed)
        value = _with_models(rng, rng.randint(1, 4))
        expected = _result(adapter.validate_python, value)
        assert _result(unions.validate, value) == expected
        results.add(expected == "refused")
    assert False in results


@pytest.mark.parametrize("policy", ["warn", "legacy"])
@pytest.mark.parametrize("model", [{"a": 1}, {"a": "x"}])
def test_a_model_in_the_members_does_not_double_the_work(policy: Any, model: Any) -> None:
    @controller("/")
    class Items:
        @post("/")
        async def add(self, items: Stream[Union[Holds, HoldsToo]]) -> dict:
            return {"count": len([item async for item in items])}

    @ws_controller("/ws")
    class Gateway:
        @on_message("add")
        async def add(self, ws: WebSocket, data: Json[Union[Holds, HoldsToo]]) -> None:
            await ws.send_json({"ok": True})

    app = module(controllers=[Items, Gateway])(type("App", (), {}))
    client = TestClient(LaurenFactory.create(app, validation=ValidationPolicy(stdlib_models=policy)))
    value: Any = {"model": model}
    for _ in range(14):
        value = {"child": value}
    BUILT[0] = 0
    answer = client.post("/", content=json.dumps(value) + "\n")
    assert answer.status_code == (200 if model == {"a": 1} else 422)
    with client.websocket_connect("/ws") as ws:
        ws.send_json({"event": "add", "data": value})
        assert ("ok" in ws.receive_json()) is (model == {"a": 1})
    assert BUILT[0] < 500


def test_models_beside_the_unions_are_never_refused_for_their_cost() -> None:
    unions = PydanticUnions(pydantic.TypeAdapter(Union[Holds, HoldsToo]).core_schema)
    value: Any = {"items": [{"number": 1}]}
    for _ in range(90):  # Pydantic itself goes 99 levels deep on Windows
        value = {"child": value, "items": [{"number": index} for index in range(100)]}
    assert unions.validate(value).child is not None


@dataclasses.dataclass
class Named:
    child: Annotated[Union[Named, Other, None], pydantic.Field(alias="kid")] = None
    number: Annotated[int, pydantic.Field(validation_alias="no")] = 0


@dataclasses.dataclass
class Other:
    child: Union[Named, Other, None] = None
    number: Annotated[float, pydantic.Field(alias="no")] = 0


def test_fields_with_an_alias() -> None:
    adapter = pydantic.TypeAdapter(Union[Named, Other])
    unions = PydanticUnions(adapter.core_schema)
    assert unions.parts is not None
    for seed in range(300):
        rng = random.Random(seed)
        value: Any = {}
        for _ in range(rng.randint(1, 5)):
            value = {rng.choice(["child", "kid"]): value}
            if rng.random() < 0.5:
                value["child"] = {"no": rng.choice([1, 1.5, "x"])}
            if rng.random() < 0.6:
                value[rng.choice(["no", "number"])] = rng.choice([1, 1.5, "1", "x"])
        unions.parts.decide(value)
        assert _result(unions.validate, value) == _result(adapter.validate_python, value)


@dataclasses.dataclass
class Node:
    child: Union[Node, Reader, None] = None


@dataclasses.dataclass
class Reader:
    child: Union[Node, Reader, None] = None


def test_names_that_lauren_has_as_well() -> None:
    """Pydantic before 2.10 took those of the module that asked it, so there was no limit for these types."""
    tp = Union[Node, Reader]
    assert bounded_unions(tp, TypeCompiler().compile(tp).node) is not None
