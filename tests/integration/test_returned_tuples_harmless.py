"""Looking for the tuples of a request must cost an app nothing: no hang, no crash, no loading, no change of its objects.

Each of these stopped or broke an app with an earlier version of the fix, or let the client choose the status.
"""

from __future__ import annotations

import dataclasses
import itertools
import time
from collections.abc import Iterator, Mapping
from typing import Annotated, Any

import pytest

from lauren import (
    Json,
    LaurenFactory,
    Query,
    controller,
    get,
    module,
    pipe,
    post,
)
from lauren._schema import _received
from lauren._schema._received import _LIMIT, Types, _Walk
from lauren.responses import _sets_status
from lauren.testing import TestClient
from lauren.validation import ValidationPolicy

pydantic = pytest.importorskip("pydantic")

PAIR = ["a", 404]
Pair = tuple[str, int]


def _app(tp: Any, answer: Any, *, method: Any = post, **options: Any) -> Any:
    async def handler(self: Any, v: Any) -> Any:
        return answer(v)

    handler.__annotations__ = {"v": tp}
    routes = controller("/")(type("Routes", (), {"handler": method("/x")(handler)}))
    app = module(controllers=[routes])(type("AppModule", (), {}))
    return TestClient(LaurenFactory.create(app, **options), raise_server_exceptions=False)


def _piped(make: Any, answer: Any) -> Any:
    return _app(Annotated[str, Query, pipe()(make)], answer, method=get).get("/x?v=a:404")


def _split(value: str) -> tuple[str, int]:
    name, _, number = value.partition(":")
    return name, int(number)


# -- cycles and large graphs -----------------------------------------------------------------


class Node(pydantic.BaseModel):
    name: str = "n"
    pair: Pair = ("x", 1)
    children: list[Node] = pydantic.Field(default_factory=list)
    parent: Any = None

    @pydantic.model_validator(mode="after")
    def link(self) -> Any:
        for child in self.children:
            child.parent = self
        return self


@pytest.mark.parametrize("children", [1, 2, 200])
def test_children_that_know_their_parent(children: int) -> None:
    client = _app(Json[Node], lambda v: v.children[-1].pair)
    response = client.post("/x", json={"children": [{"pair": PAIR}] * children})
    assert (response.status_code, response.json()) == (200, PAIR)


@dataclasses.dataclass
class Linked:
    pair: Pair
    children: list[Linked] = dataclasses.field(default_factory=list)
    parent: Linked | None = None

    def __post_init__(self) -> None:
        for child in self.children:
            child.parent = self


def test_the_same_with_dataclasses() -> None:
    client = _app(
        Json[Linked], lambda v: v.children[1].pair, validation=ValidationPolicy(stdlib_models="enforce")
    )
    body = {"pair": PAIR, "children": [{"pair": PAIR}] * 3}
    response = client.post("/x", json=body)
    assert (response.status_code, response.json()) == (200, PAIR)


def test_a_graph_of_the_app_is_looked_at_once() -> None:
    graph: dict[int, Any] = {number: {} for number in range(300)}
    for entry in graph.values():
        entry["near"] = list(graph.values())
    started = time.process_time()
    assert _piped(lambda value: graph[0], lambda v: {"n": len(v["near"])}).json() == {"n": 300}
    assert time.process_time() - started < 5  # it did not end before


def test_a_big_table_of_the_declared_type_is_not_read() -> None:
    walk = _Walk(_LIMIT)
    types = Types()
    node = types.node(list[Node])
    walk.run(node, [Node() for _ in range(3 * _LIMIT)], types.ways(node))
    assert max(map(len, walk.seen.values())) <= _LIMIT


# -- objects of the app ----------------------------------------------------------------------


class Loads:
    """As the attribute of an ORM: reading it loads data, or fails without a session."""

    def __set_name__(self, owner: Any, name: str) -> None:
        self.name = name

    def __get__(self, instance: Any, owner: Any = None) -> Any:
        if instance is None:
            return self
        raise RuntimeError("loaded " + self.name)

    def __set__(self, instance: Any, value: Any) -> None:
        pass


@dataclasses.dataclass
class Entity:
    id: int
    posts: Any = None


Entity.posts = Loads()  # type: ignore[assignment]
Entity.posts.__set_name__(Entity, "posts")


class LazyMapping(Mapping[str, Any]):
    def __getitem__(self, key: str) -> Any:
        raise RuntimeError("loaded " + key)

    def __iter__(self) -> Iterator[str]:
        raise RuntimeError("listed")

    def __len__(self) -> int:
        return 1


class Guarded:
    def __getattribute__(self, name: str) -> Any:
        if name == "__class__":  # lauren has always asked for that
            return object.__getattribute__(self, name)
        raise RuntimeError("read " + name)


class LazyList(list):
    def __iter__(self) -> Any:
        raise RuntimeError("iterated")


@pytest.mark.parametrize(
    "make",
    [
        lambda: Entity(1),
        LazyMapping,
        Guarded,
        lambda: LazyList([1]),
        lambda: [Entity(1), LazyMapping(), Guarded(), {"k": Guarded()}],
    ],
)
def test_nothing_of_the_app_is_read(make: Any) -> None:
    assert _piped(lambda _: make(), lambda v: {"ok": 1}).json() == {"ok": 1}


def test_a_declared_dataclass_is_read_without_its_descriptors() -> None:
    client = _app(Annotated[Entity, Json, pipe()(lambda value: Entity(1))], lambda v: {"id": v.id})
    assert client.post("/x", json={"id": 1, "posts": None}).json() == {"id": 1}


@dataclasses.dataclass
class Registry:
    ids: Iterator[int] = dataclasses.field(default_factory=lambda: itertools.count(1))


def test_iterators_are_neither_replaced_nor_advanced() -> None:
    registry, table = Registry(), {"ids": itertools.count(1)}

    def client_for(shared: Any, read: Any) -> Any:
        find = pipe()(lambda value: shared)
        return _app(Annotated[str, Query, find], lambda v: {"id": next(read(v))}, method=get)

    for shared, read in ((registry, lambda v: v.ids), (table, lambda v: v["ids"])):
        ids = read(shared)
        client = client_for(shared, read)
        assert [client.get("/x?v=1").json()["id"] for _ in range(5)] == [1, 2, 3, 4, 5]
        assert read(shared) is ids


# -- which tuple is whose --------------------------------------------------------------------

LATER: dict[str, Any] = {}
MISSING = ({"error": "none"}, 404)


@pytest.mark.parametrize(
    "make",
    [
        lambda value: ({"error": "denied"}, 404),
        lambda value: MISSING,
        lambda value: LATER.setdefault(value, ({"error": "made"}, 404)),
    ],
)
def test_the_answer_of_a_pipe_keeps_its_status(make: Any) -> None:
    client = _app(Annotated[str, Query, pipe()(make)], lambda v: v, method=get)
    assert [client.get("/x?v=1").status_code for _ in range(2)] == [404, 404]


def test_the_answer_of_a_validator_keeps_its_status() -> None:
    class Entry(pydantic.BaseModel):
        id: int
        answer: Any = None

        @pydantic.model_validator(mode="after")
        def check(self) -> Any:
            if self.id < 0:
                self.answer = ({"error": "negative"}, 403)
            return self

    client = _app(Json[Entry], lambda v: v.answer or {"ok": 1})
    assert client.post("/x", json={"id": -1}).status_code == 403


def test_a_default_factory_runs_once_for_each_request() -> None:
    calls = []

    @dataclasses.dataclass
    class Entry:
        id: int = 0
        pair: Pair = dataclasses.field(default_factory=lambda: calls.append(1) or ("made", 409))  # type: ignore[func-returns-value]

    client = _app(Json[Entry], lambda v: v.pair, validation=ValidationPolicy(stdlib_models="enforce"))
    assert client.post("/x", json={"id": 1}).json() == ["made", 409]
    assert len(calls) == 1


@dataclasses.dataclass
class Uncompared:
    name: str = "n"
    pair: Pair = dataclasses.field(default=("z", 200), compare=False)


def test_a_default_that_only_compares_equal() -> None:
    class Outer(pydantic.BaseModel):
        inner: Uncompared = Uncompared()

    @pydantic.dataclasses.dataclass
    class Data:
        inner: Uncompared = dataclasses.field(default_factory=Uncompared)

    for tp in (Outer, Data):
        client = _app(Json[tp], lambda v: v.inner.pair, validation=ValidationPolicy(stdlib_models="enforce"))
        response = client.post("/x", json={"inner": {"pair": PAIR}})
        assert (response.status_code, response.json()) == (200, PAIR)


def test_a_pipe_that_returns_the_declared_model() -> None:
    client = _app(Annotated[Node, Json, pipe()(lambda value: value)], lambda v: v.pair)
    assert client.post("/x", json={"pair": PAIR}).status_code == 200


# -- startup ---------------------------------------------------------------------------------


def test_an_unusual_annotation_does_not_stop_the_app(monkeypatch: pytest.MonkeyPatch) -> None:
    def fails(self: Any, tp: Any, env: Any) -> Any:
        raise RuntimeError("cannot read this type")

    monkeypatch.setattr(Types, "_node", fails)
    response = _app(Json[Pair], lambda v: v).post("/x", json=PAIR)
    assert (response.status_code, response.json()) == (200, PAIR)


def test_a_type_that_grows_for_ever_ends() -> None:
    from typing import Generic, TypeVar

    T = TypeVar("T")

    @dataclasses.dataclass
    class Grows(Generic[T]):
        value: Any
        next: Any

    Grows.__annotations__.update(value=T, next=Grows[list[T]])
    assert not Types().node(Grows[int]).useful


class Proxy:
    """As ``current_user`` of a web framework: it has no class outside of a request."""

    @property
    def __class__(self) -> Any:  # type: ignore[override]
        raise RuntimeError("outside of a request")


LAZY = ("current user", Proxy())


def test_a_lazy_proxy_is_not_asked_for_its_class() -> None:
    assert _piped(lambda value: value, lambda v: {"v": v}).json() == {"v": "a:404"}
    assert not _sets_status(LAZY)
    received = _received.Received([[LAZY]])
    assert received.as_data(LAZY) is LAZY
