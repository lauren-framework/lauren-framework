"""Looking for the tuples of a request must cost an app nothing: no hang, no crash, no loading, no change of its objects.

Each of these stopped or broke an app with an earlier version of the fix, or let the client choose the status.
"""

from __future__ import annotations

import dataclasses
import itertools
import struct
import time
from collections.abc import Iterator, Mapping
from typing import Annotated, Any

import pytest

from lauren import (
    ByteStream,
    Bytes,
    Header,
    Json,
    LaurenFactory,
    OffsetPagination,
    Query,
    QueryField,
    UploadFile,
    controller,
    get,
    module,
    pipe,
    post,
)
from lauren._schema import _received
from lauren._schema._received import _LIMIT, _Types, _Walk, sets_status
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


def test_a_big_table_of_the_app_is_not_read(monkeypatch: pytest.MonkeyPatch) -> None:
    walk = _Walk(_LIMIT)
    walk.run(_Types(loose=False).node(Any, plain=True), [{"n": number} for number in range(100_000)])
    assert sum(map(len, walk.seen.values())) <= _LIMIT + 1


def test_but_a_client_cannot_hide_a_tuple_behind_many() -> None:
    def pairs(value: Any) -> Any:
        return [_split(item) for item in value]

    client = _app(Annotated[list[str], Json, pipe()(pairs)], lambda v: v[-1])
    response = client.post("/x", json=["b:1"] * 3 * _LIMIT + ["a:404"])
    assert (response.status_code, response.json()) == (200, PAIR)


def _numbers(value: str) -> Any:
    return [("a", int(number)) for number in value.split(",")]


def test_nor_in_a_header_a_file_or_a_stream() -> None:
    many = ",".join(["1"] * 3 * _LIMIT + ["404"])
    header = _app(Annotated[str, Header, pipe()(_numbers)], lambda v: v[-1], method=get)
    response = header.get("/x", headers={"v": many})
    assert (response.status_code, response.json()) == (200, PAIR)
    form = _app(Annotated[UploadFile, pipe()(_first_line)], lambda v: v[-1])
    response = form.post("/x", files={"v": ("f", many.encode())})
    assert (response.status_code, response.json()) == (200, PAIR)
    stream = _app(Annotated[ByteStream, pipe()(_drained)], lambda v: v[-1])
    response = stream.post("/x", content=many.encode())
    assert (response.status_code, response.json()) == (200, PAIR)


async def _drained(value: Any) -> Any:
    return _numbers(b"".join([chunk async for chunk in value]).decode())


async def _first_line(value: Any) -> Any:
    return _numbers((await value.read()).decode())


def test_a_big_table_of_the_declared_type_is_not_read() -> None:
    walk = _Walk(_LIMIT)
    walk.run(_Types(loose=False).node(list[Node]), [Node() for _ in range(3 * _LIMIT)])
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

CACHE: dict[str, Any] = {}
LAST: Any = None
MISSING = {"none": ({"error": "none"}, 404)}


class Answers:
    GONE = ({"error": "gone"}, 410)


def _cached(value: str) -> Any:
    return CACHE.setdefault(value, _split(value))


def _kept(value: str) -> Any:
    global LAST
    LAST = _split(value)
    return LAST


class Remembers:
    seen: dict[str, Any] = {}

    def transform(self, value: str) -> Any:
        return self.seen.setdefault(value, _split(value))


@pytest.mark.parametrize("make", [_cached, _kept, Remembers])
def test_a_tuple_that_a_pipe_keeps_is_no_constant(make: Any) -> None:
    client = _app(Annotated[str, Query, pipe()(make)], lambda v: v, method=get)
    for _ in range(2):
        response = client.get("/x?v=a:404")
        assert (response.status_code, response.json()) == (200, PAIR)


def test_a_pipe_made_after_the_start_of_another_app_does_not_trust_its_cache() -> None:
    CACHE.clear()
    first = _app(Annotated[str, Query, pipe()(_cached)], lambda v: v, method=get)
    assert first.get("/x?v=a:404").status_code == 200


@pytest.mark.parametrize(
    ("make", "status"), [(lambda value: MISSING["none"], 404), (lambda value: Answers.GONE, 410)]
)
def test_constants_keep_their_meaning(make: Any, status: int) -> None:
    assert _piped(make, lambda v: v).status_code == status


def test_a_constant_that_a_validator_returns() -> None:
    class Entry(pydantic.BaseModel):
        answer: Any = None

        @pydantic.field_validator("answer", mode="before")
        @classmethod
        def look_up(cls, value: Any) -> Any:
            return MISSING["none"] if value == "none" else tuple(value)

    client = _app(Json[Entry], lambda v: v.answer)
    assert client.post("/x", json={"answer": "none"}).status_code == 404
    assert client.post("/x", json={"answer": PAIR}).status_code == 200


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


def test_the_pipes_of_other_sources() -> None:
    unpacked = _app(Annotated[bytes, Bytes, pipe()(lambda value: struct.unpack("!HH", value))], lambda v: v)
    response = unpacked.post("/x", content=struct.pack("!HH", 1, 404))
    assert (response.status_code, response.json()) == (200, [1, 404])
    upload = _app(Annotated[UploadFile, pipe()(lambda value: _split(value.filename))], lambda v: v)
    response = upload.post("/x", files={"v": ("a:404", b"")})
    assert (response.status_code, response.json()) == (200, PAIR)


def test_the_pipe_of_a_pagination_parameter() -> None:
    @controller("/")
    class Pages:
        @get("/x")
        async def page(self, v: OffsetPagination = pipe()(lambda value: ("a", value.offset))) -> Any:  # type: ignore[assignment]
            return v

    @module(controllers=[Pages])
    class PagesModule: ...

    response = TestClient(LaurenFactory.create(PagesModule)).get("/x?offset=404")
    assert (response.status_code, response.json()) == (200, PAIR)


def test_a_default_in_a_field_descriptor() -> None:
    declared = Annotated[
        str,
        Query,
        QueryField(default=({"error": "missing"}, 404)),
        pipe()(lambda value: value if isinstance(value, tuple) else _split(value)),
    ]
    client = _app(declared, lambda v: v, method=get)
    assert client.get("/x").status_code == 404
    response = client.get("/x?v=a:404")
    assert (response.status_code, response.json()) == (200, PAIR)


def test_a_pipe_that_returns_the_declared_model() -> None:
    client = _app(Annotated[Node, Json, pipe()(lambda value: value)], lambda v: v.pair)
    assert client.post("/x", json={"pair": PAIR}).status_code == 200


# -- startup ---------------------------------------------------------------------------------


def test_an_unusual_annotation_does_not_stop_the_app(monkeypatch: pytest.MonkeyPatch) -> None:
    def fails(self: Any, tp: Any, env: Any) -> Any:
        raise RuntimeError("cannot read this type")

    monkeypatch.setattr(_Types, "_node", fails)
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
    assert not _Types(loose=False).node(Grows[int]).useful


def test_proxies_are_not_asked_at_startup(monkeypatch: pytest.MonkeyPatch) -> None:
    class Proxy:
        @property
        def __class__(self) -> Any:  # type: ignore[override]
            raise RuntimeError("outside of a request")

    monkeypatch.setitem(globals(), "PROXY", Proxy())
    monkeypatch.setitem(globals(), "TABLE", [Proxy(), {"a": Proxy()}])
    assert _piped(_split, lambda v: v).status_code == 200
    assert any(map(sets_status, _received._constants([_split]).values()))
