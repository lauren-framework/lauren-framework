"""WebSocket messages and stream items get their value from Pydantic: recursive unions must not multiply its work."""

from __future__ import annotations

import dataclasses
import datetime
import json
import random
from typing import Annotated, Any, Literal, NamedTuple, Union

import pytest

pydantic = pytest.importorskip("pydantic")

from typing_extensions import TypedDict  # noqa: E402

import lauren._schema._pydantic_unions as unions  # noqa: E402
from lauren import (  # noqa: E402
    Json,
    LaurenFactory,
    Stream,
    ValidationPolicy,
    WebSocket,
    controller,
    module,
    on_message,
    post,
    ws_controller,
)
from lauren._json_rules import from_json  # noqa: E402
from lauren._schema._compiler import TypeCompiler  # noqa: E402
from lauren._schema._params import ItemFailure, ValidationRuntime, build_item_plan  # noqa: E402
from lauren.testing import TestClient  # noqa: E402

DEPTH = 13
READS = [0]


def _read(value: Any) -> Any:
    READS[0] += 1
    return value


Leaf = Annotated[int, pydantic.BeforeValidator(_read)]


@dataclasses.dataclass
class A:
    child: A | B | None = None
    a: Leaf = 0


@dataclasses.dataclass
class B:
    child: A | B | None = None
    b: Leaf = 0


class TA(TypedDict, total=False):
    child: TA | TB | None
    a: Leaf


class TB(TypedDict, total=False):
    child: list[TA | TB] | TA | TB | None
    b: Leaf


class NA(NamedTuple):
    a: Leaf
    child: NA | NB | A | None = None


class NB(NamedTuple):
    b: Leaf
    child: NA | NB | TB | None = None


def nested(depth: int, **leaf: Any) -> dict[str, Any]:
    body: dict[str, Any] = dict(leaf)
    for _ in range(depth):
        body = {"child": body, "a": 1}
    return body


BODIES = {"valid": {"b": 1}, "converted": {"b": "1"}, "invalid": {"a": "x", "b": "x"}}


def _reads_names_of_other_modules() -> bool:
    """Whether Pydantic resolves "A | B" in a dataclass when lauren builds the adapter, not this module."""
    return getattr(plan(A | B).legacy_adapter, "by_pydantic", False) is True


def plan(tp: Any, policy: str = "warn") -> Any:
    compiler = TypeCompiler(ValidationPolicy(stdlib_models=policy))
    return build_item_plan(tp, ValidationRuntime(compiler, include_input=False), route="test")


#: Otherwise such dataclasses never get to Pydantic (2.5 and older), so there is no work to bound.
by_pydantic = pytest.mark.skipif(
    not _reads_names_of_other_modules(), reason="this Pydantic cannot read recursive dataclasses of the app"
)


def test_these_tests_run_with_a_current_pydantic() -> None:
    version = tuple(int(part) for part in pydantic.VERSION.split(".")[:2])
    assert version < (2, 8) or _reads_names_of_other_modules()


@pytest.fixture(autouse=True)
def _no_reads() -> None:
    READS[0] = 0


@by_pydantic
@pytest.mark.parametrize("policy", ["legacy", "warn"])
@pytest.mark.parametrize("body", BODIES)
@pytest.mark.parametrize("tp", [A | B, TA | TB, Union[NA, NB], A, list[A | B]])
def test_the_work_does_not_double_with_each_level(tp: Any, body: str, policy: str) -> None:
    checked = plan(tp, policy)
    value: Any = nested(DEPTH, **BODIES[body])
    if tp == list[A | B]:
        value = [value]
    try:
        checked.validate(value)
    except ItemFailure as failure:
        assert body == "invalid"
        assert 1 <= len(failure.issues) <= 50 and 1 <= len(failure.errors) <= 50
    else:
        assert body != "invalid"
    assert READS[0] <= 20 * DEPTH**2  # 2 ** 14 without the limit


@by_pydantic
@pytest.mark.parametrize("policy", ["legacy", "warn"])
def test_messages_and_stream_items(policy: str) -> None:
    @controller("/")
    class Root:
        @post("/")
        async def read(self, body: Stream[A | B]) -> dict[str, int]:
            return {"items": len([item async for item in body])}

    @ws_controller("/ws")
    class Gateway:
        @on_message("add")
        async def add(self, ws: WebSocket, data: Json[A | B]) -> None:
            await ws.send_json({"got": type(data).__name__})

    @module(controllers=[Root, Gateway])
    class App: ...

    client = TestClient(LaurenFactory.create(App, validation=ValidationPolicy(stdlib_models=policy)))
    good, bad = nested(DEPTH, b=1), nested(DEPTH, a="x", b="x")
    assert client.post("/", content=json.dumps(good) + "\n").json() == {"items": 1}
    refused = client.post("/", content=json.dumps(bad) + "\n")
    assert refused.status_code == 422 and len(refused.content) < 200_000
    with client.websocket_connect("/ws") as ws:
        ws.send_json({"event": "add", "data": good})
        assert ws.receive_json() == {"got": "A"}
        ws.send_json({"event": "add", "data": bad})
        answer = ws.receive_json()["error"]
    assert answer["code"] == "websocket_validation_error"
    assert len(answer["detail"]["errors"]) <= 50
    assert READS[0] <= 80 * DEPTH**2


def _random(source: random.Random, depth: int) -> Any:
    if depth == 0 or source.random() < 0.15:
        return source.choice([None, 1, "1", "x", True, 1.5, {}, []])
    if source.random() < 0.15:
        return [_random(source, depth - 1) for _ in range(source.randint(0, 3))]
    body = {"child": _random(source, depth - 1)}
    for key in ("a", "b", "unknown"):
        if source.random() < 0.6:
            body[key] = source.choice([1, 1, 2, "1", "x", None, 2.0])
    return body


@by_pydantic
@pytest.mark.parametrize("tp", [A | B, B | A, TA | TB, Union[NA, NB], Union[NB, TA, A], A, list[TB | A]])
def test_the_choices_are_those_of_pydantic(tp: Any) -> None:
    """Types, conversions, defaults, unknown keys and order: asked part by part, Pydantic answers the same."""
    adapter = pydantic.TypeAdapter(tp)
    bounded = unions.bounded_unions(tp, None)
    assert bounded is not None
    source = random.Random(5)
    accepted = 0
    for _ in range(300):
        value = _random(source, source.randint(1, 5))
        try:
            expected = repr(adapter.validate_python(value))
        except pydantic.ValidationError:
            with pytest.raises(pydantic.ValidationError):
                bounded.validate(value)
        else:
            accepted += 1
            assert repr(bounded.validate(value)) == expected
    assert accepted > 2


@by_pydantic
def test_small_values_keep_the_whole_error_list() -> None:
    value = nested(3, a="x", b="x")
    with pytest.raises(pydantic.ValidationError) as expected:
        pydantic.TypeAdapter(A | B).validate_python(value)
    with pytest.raises(ItemFailure) as failed:
        plan(A | B).validate(value)
    assert failed.value.errors == expected.value.errors()


class _Model(pydantic.BaseModel):
    a: int


class _Next(pydantic.BaseModel):
    child: _Next | _Model | None = None


@dataclasses.dataclass
class _Plain:
    child: _Plain | None = None
    number: int | str = 0


@dataclasses.dataclass
class _Mixed:
    child: _Mixed | _Mixed2 | _Model | None = None


@dataclasses.dataclass
class _Mixed2:
    child: _Mixed | _Mixed2 | _Model | None = None


@dataclasses.dataclass
class _Message:
    """A Pydantic model beside the union, not in it."""

    author: _Model
    tree: A | B


@by_pydantic
def test_a_pydantic_model_elsewhere_in_the_type_changes_nothing() -> None:
    body = {"author": {"a": "1"}, "tree": nested(DEPTH, b=1)}
    message = plan(_Message).validate(body)
    assert READS[0] <= 20 * DEPTH**2
    assert message.author == _Model(a=1) and type(message.tree) is A


@dataclasses.dataclass
class _X:
    kind: Literal["x"]
    child: Annotated[_X | _Y, pydantic.Field(discriminator="kind")] | None = None
    tree: A | B | None = None
    n: Leaf = 0


@dataclasses.dataclass
class _Y:
    kind: Literal["y"]
    child: Annotated[_X | _Y, pydantic.Field(discriminator="kind")] | None = None
    tree: A | B | None = None
    n: Leaf = 0


@by_pydantic
def test_a_discriminator_bounds_the_work_of_pydantic_itself(monkeypatch: pytest.MonkeyPatch) -> None:
    body: dict[str, Any] = {"kind": "x"}
    for _ in range(40):
        body = {"kind": "y", "n": 1, "child": body}
    checked = plan(Annotated[_X | _Y, pydantic.Field(discriminator="kind")])
    monkeypatch.setattr(
        unions.PydanticUnions, "validate", lambda self, value: pytest.fail("decided part by part")
    )
    assert type(checked.validate(body)) is _Y
    assert READS[0] == 40


@pytest.mark.parametrize("tp", [_Next, _Next | _Model, _Plain, list[_Plain], int | str, dict[str, Any]])
def test_other_types_go_the_way_they_went(tp: Any) -> None:
    assert plan(tp).unions is None


@by_pydantic
def test_a_union_with_a_pydantic_model_in_it_is_not_refused_for_its_cost() -> None:
    checked = plan(_Mixed)
    value: Any = {}
    for _ in range(12):
        value = {"child": value}
    expected = pydantic.TypeAdapter(_Mixed).validate_python(value)
    assert checked.validate(value) == expected
    if checked.unions is not None:  # Pydantic counts fields
        assert checked.unions.beside_models


@by_pydantic
def test_large_values_that_are_not_nested_stay_in_one_piece(monkeypatch: pytest.MonkeyPatch) -> None:
    checked = plan(list[A | B])
    monkeypatch.setattr(checked.unions, "validate", lambda value: pytest.fail("decided part by part"))
    assert len(checked.validate([nested(2, b=1) for _ in range(3000)])) == 3000


@by_pydantic
def test_a_long_chain_is_accepted_and_too_much_work_refused(monkeypatch: pytest.MonkeyPatch) -> None:
    checked = plan(A | B)
    assert type(checked.validate(nested(100, b=1))) is A
    monkeypatch.setattr(unions, "MOST", 1000)
    monkeypatch.setattr(unions, "MOST_REPEATS", 1)
    READS[0] = 0
    with pytest.raises(ItemFailure) as failed:
        checked.validate(nested(100, b=1))
    assert [(issue.loc, issue.type, issue.msg) for issue in failed.value.issues] == [
        ((), "value_error", "the value is nested too deeply")
    ]
    assert READS[0] == 0


class _Strict(TypedDict, total=False):
    __pydantic_config__ = {"strict": True}  # type: ignore[misc]
    child: _Strict | _Strict2 | None
    a: int


class _Strict2(TypedDict, total=False):
    child: _Strict | _Strict2 | None
    b: int


class _Strict3(pydantic.BaseModel):
    model_config = pydantic.ConfigDict(strict=True)
    when: datetime.date


@dataclasses.dataclass
class _Comment:
    text: str
    replies: list[_Comment | _Removed] = dataclasses.field(default_factory=list)


@dataclasses.dataclass
class _Removed:
    reason: str
    replies: list[_Comment | _Removed] = dataclasses.field(default_factory=list)


@dataclasses.dataclass
class _Post:
    meta: _Strict3
    comments: _Comment | _Removed


@by_pydantic
def test_a_strict_model_beside_a_tree_does_not_refuse_an_ordinary_tree() -> None:
    @controller("/")
    class Posts:
        @post("/")
        async def add(self, items: Stream[_Post]) -> dict:
            return {"dates": [str(item.meta.when) async for item in items]}

    client = TestClient(LaurenFactory.create(module(controllers=[Posts])(type("App", (), {}))))
    comment: dict[str, Any] = {"text": "x", "replies": []}
    for _ in range(10):
        comment = {"text": "x", "replies": [comment, *({"text": "y", "replies": []} for _ in range(16))]}
    item: dict[str, Any] = {"meta": {"when": "2026-01-02"}, "comments": comment}

    def send() -> Any:
        return client.post(
            "/", content=json.dumps(item).encode() + b"\n", headers={"content-type": "application/x-ndjson"}
        )

    response = send()
    assert (response.status_code, response.json()) == (200, {"dates": ["2026-01-02"]})
    comment["replies"][3]["text"] = 5
    response = send()
    assert response.status_code == 422
    assert len(response.json()["error"]["detail"]["errors"]) <= 100  # not one for each way to read it


def test_strict_types_by_the_rules_of_json_are_validated_whole_or_not_at_all() -> None:
    checked = plan(_Strict | _Strict2)
    expected = pydantic.TypeAdapter(_Strict | _Strict2).validate_python(nested(8, b=1))
    assert checked.validate(nested(30, b=1))
    token = from_json.set(True)
    try:
        assert checked.validate(nested(8, b=1)) == expected
        many = [nested(5, b=1) for _ in range(2000)]
        assert len(plan(list[_Strict | _Strict2]).validate(many)) == 2000
        with pytest.raises(ItemFailure) as failed:
            checked.validate(nested(30, b=1))
    finally:
        from_json.reset(token)
    assert failed.value.issues[0].msg == "the value is nested too deeply"
