"""The work and the issues of a union must not double with every level of nesting (counted, not timed)."""

from __future__ import annotations

import dataclasses
import json
from typing import Annotated, Any, Literal, NamedTuple, Optional, TypedDict, Union

import pytest

from lauren import (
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
from lauren._schema._compiler import LAX
from lauren._schema._contract import build_projector
from lauren._schema._issues import _Invalid
from lauren._schema._nodes import ModelNode
from lauren.testing import TestClient
from lauren.types import Discriminated
from lauren.validation import Gt, TypeCompiler, ValidationFailed

DEPTH = 12  # without a memory the work is far above every limit here, and still ends


@dataclasses.dataclass
class A:
    child: A | B | None = None
    items: list[A | B] = dataclasses.field(default_factory=list)
    a: int = 0


@dataclasses.dataclass
class B:
    child: A | B | None = None
    items: list[A | B] = dataclasses.field(default_factory=list)
    b: int = 0


class TA(TypedDict):
    child: TA | TB | None
    a: int


class TB(TypedDict):
    child: TA | TB | None
    b: int


class NA(NamedTuple):
    child: NA | NB | None = None
    a: int = 0


class NB(NamedTuple):
    child: NA | NB | None = None
    b: int = 0


@dataclasses.dataclass
class X:
    kind: Literal["x"]
    child: Any = None
    leaf: int = 0


@dataclasses.dataclass
class Y:
    kind: Literal["y"]
    child: Any = None
    leaf: int = 0


Tagged = Discriminated[Union[X, Y], "kind"]
X.__annotations__["child"] = Y.__annotations__["child"] = Optional[Union[Tagged, A]]


def nested(leaf: dict[str, Any], depth: int, **extra: Any) -> dict[str, Any]:
    for _ in range(depth):
        leaf = {"child": leaf, **extra}
    return leaf


def listed(depth: int) -> dict[str, Any]:
    leaf: dict[str, Any] = {"a": "x", "b": "x"}
    for _ in range(depth):
        leaf = {"items": [leaf]}
    return leaf


CASES = {
    "dataclasses": (A | B, lambda d: nested({"a": "x", "b": "x"}, d)),
    "lists": (A | B, listed),
    "typed dicts": (TA | TB, lambda d: nested({"a": "x"}, d)),
    "valid typed dicts": (TA | TB, lambda d: nested({"child": None, "b": 1}, d, b=1)),
    "valid typed dicts, lax": (TA | TB, lambda d: nested({"child": None, "b": "1"}, d, b=1)),
    "named tuples": (NA | NB, lambda d: nested({"a": "x", "b": "x"}, d)),
    "tagged": (
        Union[Tagged, A],
        lambda d: nested({"kind": "x", "leaf": "x", "a": "x", "b": "x"}, d, kind="y"),
    ),
}


@pytest.fixture
def work(monkeypatch: pytest.MonkeyPatch) -> list[int]:
    """The number of times a model was read, as its only item."""
    count = [0]
    collect = ModelNode._collect

    def counted(self: ModelNode, value: Any) -> dict[str, Any]:
        count[0] += 1
        return collect(self, value)

    monkeypatch.setattr(ModelNode, "_collect", counted)
    return count


@pytest.mark.parametrize("mode", ["lax", "strict"])
@pytest.mark.parametrize("case", CASES)
def test_each_level_costs_the_same(case: str, mode: str, work: list[int]) -> None:
    tp, body = CASES[case]
    compiled = TypeCompiler().compile(tp, mode=mode)

    def cost(depth: int) -> int:
        work[0] = 0
        try:
            compiled.validate(body(depth))
        except ValidationFailed as exc:
            assert 1 <= len(exc.issues) <= 50
        return work[0]

    first, second, third = (cost(depth) for depth in (3, 6, 9))
    assert third - second == second - first
    assert cost(DEPTH) <= 32 * DEPTH


def test_a_chain_beside_the_union_is_walked_once(work: list[int]) -> None:
    @dataclasses.dataclass
    class Link:
        child: Link | None = None

    @dataclasses.dataclass
    class Left:
        child: Link | None = None

    @dataclasses.dataclass
    class Right:
        child: Left | Right | None = None

    Link.__annotations__["child"] = Left.__annotations__["child"] = Optional[Link]
    Right.__annotations__["child"] = Optional[Union[Left, Right]]
    TypeCompiler().compile(Left | Right).validate(nested({}, 40))
    assert work[0] <= 8 * 40


class _Counted(dict):  # type: ignore[type-arg]
    reads = 0

    def get(self, *args: Any) -> Any:
        type(self).reads += 1
        return super().get(*args)


@pytest.mark.parametrize("strict", [True, False])
@pytest.mark.parametrize("case", ["dataclasses", "typed dicts", "valid typed dicts", "named tuples"])
def test_response_contracts(case: str, strict: bool) -> None:
    tp, body = CASES[case]
    project = build_projector(TypeCompiler().compile(tp).node, strict=strict, limit=50)

    def counted(value: Any) -> Any:
        return _Counted((k, counted(v)) for k, v in value.items()) if isinstance(value, dict) else value

    _Counted.reads = 0
    try:
        project(counted(body(DEPTH)))
    except _Invalid as exc:
        assert len(exc.issues) <= 50
    assert _Counted.reads <= 16 * DEPTH


class DX(TypedDict):
    kind: Literal["x"]
    child: Any


class DY(TypedDict):
    kind: Literal["y"]
    child: Any


class Untagged(TypedDict):
    child: Any


TaggedDicts = Discriminated[Union[DX, DY], "kind"]
Anything = Union[TaggedDicts, Untagged, list[int], None]
for _part in (DX, DY, Untagged):
    _part.__annotations__["child"] = Anything


@pytest.mark.parametrize("strict", [False, True], ids=["filter", "strict"])
@pytest.mark.parametrize("wrong", ["text", ["text"], {"kind": "z"}], ids=str)
@pytest.mark.parametrize("tp", [TaggedDicts, Anything], ids=["tagged", "in a union"])
def test_responses_with_typed_dicts_picked_by_their_tag(tp: Any, wrong: Any, strict: bool) -> None:
    project = build_projector(TypeCompiler().compile(tp).node, strict=strict, limit=50)
    good = nested({"kind": "x", "child": [1]}, DEPTH, kind="y")
    assert project(good) == good

    value: Any = _Counted(kind="x", child=wrong)
    for _ in range(DEPTH):
        value = _Counted(kind="y", child=value)
    _Counted.reads = 0
    try:
        project(value)
    except _Invalid as exc:
        assert 1 <= len(exc.issues) <= 50
    else:
        assert wrong == ["text"] and not strict  # only "strict" looks at the items
    assert _Counted.reads <= 16 * DEPTH


def test_issues_keep_their_order_and_stop_at_the_limit() -> None:
    body = nested({"a": "x", "b": "x"}, 1)
    with pytest.raises(ValidationFailed) as all_of_them:
        TypeCompiler().compile(A | B).validate(body)
    issues = [(issue.loc, issue.type) for issue in all_of_them.value.issues]
    assert issues == [
        (("A", "child", "A", "a"), "int_parsing"),
        (("A", "child", "B", "b"), "int_parsing"),
        (("B", "child", "A", "a"), "int_parsing"),
        (("B", "child", "B", "b"), "int_parsing"),
    ]
    with pytest.raises(ValidationFailed) as few:
        TypeCompiler(ValidationPolicy(max_issues=3)).compile(A | B).validate(body)
    assert [(issue.loc, issue.type) for issue in few.value.issues] == issues[:3]


def test_nothing_is_remembered_between_validations() -> None:
    compiled = TypeCompiler().compile(A | B)
    body = {"child": {"a": 1}}
    first, second = compiled.validate(body), compiled.validate(body)
    assert first == second and first.child is not second.child
    body["child"].update(a="x", b="x")
    with pytest.raises(ValidationFailed):
        compiled.validate(body)


def _bad() -> dict[str, Any]:
    return nested({"a": "x", "b": "x"}, DEPTH)


@pytest.mark.parametrize("policy", ["legacy", "warn", "enforce"])
def test_bodies(policy: str, work: list[int]) -> None:
    @controller("/")
    class Root:
        @post("/union")
        async def union(self, body: Json[A | B]) -> dict[str, bool]:
            return {"ok": True}

        @post("/model")
        async def model(self, body: Json[A]) -> dict[str, bool]:
            return {"ok": True}

    @module(controllers=[Root])
    class App: ...

    client = TestClient(LaurenFactory.create(App, validation=ValidationPolicy(stdlib_models=policy)))
    for path in ("/union", "/model"):
        response = client.post(path, json=_bad())
        assert response.status_code == (422 if policy == "enforce" else 200)
    assert work[0] <= 64 * DEPTH


def test_stream_items_and_messages(work: list[int]) -> None:
    @controller("/")
    class Root:
        @post("/")
        async def read(self, body: Stream[A | B]) -> dict[str, int]:
            return {"items": len([item async for item in body])}

    @ws_controller("/ws")
    class Gateway:
        @on_message("add")
        async def add(self, ws: WebSocket, data: Json[A | B]) -> None:
            await ws.send_json({"ok": True})

    @module(controllers=[Root, Gateway])
    class App: ...

    client = TestClient(LaurenFactory.create(App, validation=ValidationPolicy(stdlib_models="enforce")))
    assert client.post("/", content=json.dumps(_bad()) + "\n").status_code == 422
    streamed = work[0]
    assert 0 < streamed <= 16 * DEPTH
    with client.websocket_connect("/ws") as ws:
        ws.send_json({"event": "add", "data": _bad()})
        answer = ws.receive_json()
    assert "ok" not in answer
    assert 0 < work[0] - streamed <= 16 * DEPTH


# -- wide lists and dicts ------------------------------------------------------------------


@dataclasses.dataclass
class Point:
    x: int = 0


def _wide(count: int, post_init: bool = False, container: str = "list") -> Any:
    """A union of ``count`` dataclasses with the same containers in each."""
    names = [f"Wide{index}" for index in range(count)]
    union = f"Union[{', '.join(names)}]"
    for name in names:
        body: dict[str, Any] = {
            "__annotations__": {
                "child": f"Optional[{union}]",
                "items": f"{container}[{union}]" if container == "list" else f"dict[str, {union}]",
                "points": "list[Point]",
                "number": "int",
            },
            "__module__": __name__,
            "child": None,
            "items": dataclasses.field(default_factory=list),
            "points": dataclasses.field(default_factory=list),
            "number": 0,
        }
        if post_init:
            body["__post_init__"] = lambda self: None
        globals()[name] = dataclasses.dataclass(type(name, (), body))
    return Union[tuple(globals()[name] for name in names)]


WIDE: dict[str, Any] = {
    "the last item is wrong": lambda size: {"items": [{} for _ in range(size)] + [{"number": "x"}]},
    "a field beside the list is wrong": lambda size: {"items": [{} for _ in range(size)], "number": "x"},
    "a list without a union": lambda size: {"points": [{} for _ in range(size)] + [{"x": "x"}]},
    "both": lambda size: {"items": [{"points": [{"x": 1}] * 9} for _ in range(size // 10)], "number": "x"},
}


@pytest.mark.parametrize("depth", [0, 1, 30])
@pytest.mark.parametrize("case", WIDE)
@pytest.mark.parametrize("post_init", [False, True])
def test_the_members_read_a_wide_value_once(case: str, post_init: bool, depth: int, work: list[int]) -> None:
    """Eight members read it like one; each, strictly and laxly, used to go through all items again."""
    node = TypeCompiler().compile(_wide(8, post_init)).node
    with pytest.raises(_Invalid):
        node.validate(nested(WIDE[case](500), depth))
    assert work[0] <= 3 * 500 + 150 * depth


def test_a_wide_dict_is_read_once(work: list[int]) -> None:
    node = TypeCompiler().compile(_wide(8, container="dict")).node
    with pytest.raises(_Invalid):
        node.validate({"items": {str(index): {} for index in range(500)}, "number": "x"})
    assert work[0] <= 3 * 500


@pytest.mark.parametrize("last", ["1", 1])
def test_equal_unions_share_what_pydantic_decides(last: Any, monkeypatch: pytest.MonkeyPatch) -> None:
    """Every member has its own copy of ``A | B`` in its ``list[A | B]``: one decision for all of them."""
    pydantic = pytest.importorskip("pydantic")
    from lauren._schema import _pydantic_unions

    calls = [0]
    named = _pydantic_unions._named

    def counted(member: str) -> Any:
        function = named(member)["function"]

        def count(result: Any) -> Any:
            calls[0] += 1
            return function(result)

        return {"type": "no-info", "function": count}

    monkeypatch.setattr(_pydantic_unions, "_named", counted)
    tp = _wide(8)
    unions = _pydantic_unions.bounded_unions(tp, TypeCompiler().compile(tp).node)
    if unions is None and tuple(int(part) for part in pydantic.VERSION.split(".")[:2]) < (2, 8):
        pytest.skip("this Pydantic cannot read recursive dataclasses of the app")
    assert unions is not None
    value = {"child": {"items": [{} for _ in range(300)], "number": last}}
    result = unions.validate(value)
    assert {type(part).__name__ for part in (result, result.child, *result.child.items)} == {"Wide0"}
    # Each member accepts ``{}``, and the two objects around the list.
    assert calls[0] <= 8 * 302


# -- the issues of members that lose -------------------------------------------------------


def _groups(depth: int, groups: int = 20) -> dict[str, Any]:
    """Every group has a ``"1"`` that no member takes strictly, ``depth`` levels down."""
    return {"items": [nested({"items": [{} for _ in range(8)], "number": "1"}, depth) for _ in range(groups)]}


@pytest.mark.parametrize("last", ["1", "x"])
def test_issues_nobody_reads_are_not_written(last: str, monkeypatch: pytest.MonkeyPatch) -> None:
    """The ``loc`` of up to 50 issues was written again for every member at every level, also of valid values."""
    from lauren._schema import _issues

    written = [0]

    class Counted(_issues.ValidationIssue):
        def __init__(self, *args: Any) -> None:
            written[0] += 1
            super().__init__(*args)

    node = TypeCompiler().compile(_wide(8)).node
    monkeypatch.setattr(_issues, "ValidationIssue", Counted)
    counts = []
    for depth in (5, 20):
        written[0] = 0
        try:
            node.validate({**_groups(depth), "number": last})
        except _Invalid as exc:
            assert last == "x"
            assert {issue.loc[-1] for issue in exc.issues} == {"number"}
        counts.append(written[0])
    # Eight members refuse each of the 20 numbers, strictly and in the end. Levels between them cost nothing.
    assert counts[1] <= counts[0] + 100 <= 1200


def test_short_lists_of_objects_are_read_once_too(work: list[int]) -> None:
    """A long list cut into lists of eight costs no more: each member used to read all of them, strictly and laxly."""
    node = TypeCompiler().compile(_wide(8)).node
    assert type(node.validate(_groups(0))).__name__ == "Wide0"
    assert work[0] <= 20 * (2 * 8 + 16) + 32


def test_an_optional_union_is_one_union() -> None:
    """``child: A | B | None`` in each member is judged once, not once for every member."""
    compiler = TypeCompiler()
    compiler.compile(_wide(4))
    unions = {
        id(field.node.inner)
        for node in compiler._cache.values()
        if isinstance(node, ModelNode)
        for field in node.fields
        if field.name == "child"
    }
    assert len(unions) == 2  # one lax, one strict
    for members in ((A, B), (B, A)):  # the order counts
        node = compiler._build_union((*members, type(None)), LAX)
        assert [member.label for member in node.inner.members] == [cls.__name__ for cls in members]


def test_gathered_issues_read_like_a_list() -> None:
    from lauren._schema._issues import Issues, make_issue

    inner, outer = Issues(), Issues()
    for name in "abc":
        inner.append(make_issue("missing", loc=(name,)))
    outer.add(inner, "x", "[key]", most=2)
    outer.append(make_issue("missing"))
    outer.add([make_issue("missing", loc=("d",))], 0)
    outer.add(Issues(), "nothing")
    top = Issues()
    top.add(outer, "top", most=3)
    assert [issue.loc for issue in outer] == [("x", "[key]", "a"), ("x", "[key]", "b"), (), (0, "d")]
    assert [issue.loc for issue in top] == [("top", "x", "[key]", "a"), ("top", "x", "[key]", "b"), ("top",)]
    assert (len(top), len(outer), top[-1].loc, bool(Issues())) == (3, 4, ("top",), False)


@dataclasses.dataclass
class NoLimit:
    n: int = 0


@dataclasses.dataclass
class WithLimit:
    items: list[Union[NoLimit, WithLimit]] = dataclasses.field(default_factory=list)
    amount: Annotated[int, Gt(0)] = 1


@pytest.mark.parametrize(
    ("first", "enforced"),
    [(None, True), (NoLimit, True), (WithLimit, False), (Optional[Union[NoLimit, WithLimit]], False)],
)
def test_sharing_equal_unions_does_not_change_what_is_enforced(first: Any, enforced: bool) -> None:
    """A type with a constraint gives objects under ``"warn"`` too, unless a type compiled before hides it: as in 1.17.2."""
    compiler = TypeCompiler()
    if first is not None:
        compiler.compile(first)
    assert compiler.compile(Union[NoLimit, WithLimit]).explicit is enforced
