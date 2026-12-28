"""Where tuples of the request hide, and which tuples in the arguments of a handler are the app's own."""

from __future__ import annotations

import dataclasses
import functools
import json
import subprocess
import sys
import typing
from collections.abc import Callable, Iterable
from typing import Annotated, Any, Generic, NamedTuple, Optional, TypeVar

import pytest
import typing_extensions

from lauren import (
    ContentConfig,
    Json,
    LaurenFactory,
    MsgpackCodec,
    Query,
    Stream,
    controller,
    exception_handler,
    get,
    interceptor,
    module,
    pipe,
    post,
    use_exception_handlers,
    use_interceptors,
)
from lauren._schema._received import Types, _Entries, _Node, _Walk
from lauren.testing import TestClient
from lauren.validation import ValidationPolicy

pydantic = pytest.importorskip("pydantic")
msgspec = pytest.importorskip("msgspec")

P = tuple[str, int]
PAIR: list[Any] = ["a", 404]
SENT: dict[str, Any] = {"pair": PAIR}
NOT_FOUND = ({"error": "none"}, 404)
B = TypeVar("B", bound=P)
C = TypeVar("C", P, tuple[int, int])
D = typing_extensions.TypeVar("D", default=P)
T = TypeVar("T")
Alias = typing_extensions.TypeAliasType("Alias", dict[str, T], type_params=(T,))

JSON = {"content-type": "application/json"}


def _app(
    tp: Any, answer: Callable[[Any], Any], *, method: Any = post, returns: Any = Any, **options: Any
) -> Any:
    async def handler(self: Any, v: Any) -> Any:
        result = answer(v)
        return await result if hasattr(result, "__await__") else result

    handler.__annotations__ = {"v": tp, "return": returns}
    handler.__defaults__ = options.pop("defaults", None)
    routes = controller("/")(type("Routes", (), {"handler": method("/x")(handler)}))
    app_module = module(controllers=[routes])(type("AppModule", (), {}))
    return TestClient(LaurenFactory.create(app_module, **options), raise_server_exceptions=False)


def _send(tp: Any, sent: Any, answer: Callable[[Any], Any], **options: Any) -> tuple[int, Any]:
    response = _app(tp, answer, **options).post("/x", content=json.dumps(sent).encode(), headers=JSON)
    return response.status_code, response.json() if response.content else None


# ---------------------------------------------------------------------------
# The client's
# ---------------------------------------------------------------------------


class Extended(typing_extensions.TypedDict):
    pair: P


class After(pydantic.BaseModel):
    pair: Annotated[list[Any], pydantic.AfterValidator(tuple)]


class Before(pydantic.BaseModel):
    pair: Annotated[Any, pydantic.BeforeValidator(tuple)]


class Plain(pydantic.BaseModel):
    pair: Annotated[Any, pydantic.PlainValidator(tuple)]


class Wrap(pydantic.BaseModel):
    pair: Annotated[Any, pydantic.WrapValidator(lambda v, handler: tuple(handler(v)))]


class FieldValidator(pydantic.BaseModel):
    pair: list[Any]

    @pydantic.field_validator("pair", mode="after")
    @classmethod
    def _make(cls, value: Any) -> Any:
        return tuple(value)


class ModelValidator(pydantic.BaseModel):
    pair: list[Any]
    copy_: Any = None

    @pydantic.model_validator(mode="after")
    def _make(self) -> Any:
        self.copy_ = tuple(self.pair)
        return self


class PostInit(pydantic.BaseModel):
    pair: list[Any]
    _made: Any = pydantic.PrivateAttr(default=None)

    def model_post_init(self, context: Any) -> None:
        self._made = tuple(self.pair)


class FromData(pydantic.BaseModel):
    pair: list[Any]
    made: Any = pydantic.Field(default_factory=lambda data: tuple(data["pair"]))


class Bound(pydantic.BaseModel, Generic[B]):
    pair: B


class Constrained(pydantic.BaseModel, Generic[C]):
    pair: C


class Defaulted(pydantic.BaseModel, Generic[D]):
    pair: D


class Aliased(pydantic.BaseModel):
    pairs: Alias[P]


#: What old versions of Pydantic do not have is not tested with them.
PYDANTIC = tuple(map(int, pydantic.VERSION.split(".")[:2]))


def needs(*version: int) -> Any:
    return pytest.mark.skipif(PYDANTIC < version, reason=f"needs Pydantic {version}")


class Hidden(pydantic.BaseModel):
    pair: pydantic.Secret[P] if PYDANTIC >= (2, 8) else P


class NamedLikeOurs(pydantic.BaseModel):
    _received: Any = pydantic.PrivateAttr(default=None)
    pair: P


if PYDANTIC >= (2, 8):

    class Extra(pydantic.BaseModel):
        model_config = pydantic.ConfigDict(extra="allow")
        __pydantic_extra__: dict[str, P]
else:
    Extra = None  # type: ignore[assignment, misc]


class OwnSchema:
    def __init__(self, pair: Any) -> None:
        self.pair = pair

    @classmethod
    def __get_pydantic_core_schema__(cls, source: Any, handler: Any) -> Any:
        from pydantic_core import core_schema

        return core_schema.no_info_after_validator_function(cls, handler(P))


@dataclasses.dataclass
class WithPostInit:
    pair: list[Any]
    source: dataclasses.InitVar[Any] = None

    def __post_init__(self, source: Any) -> None:
        self.made = tuple(self.pair)


class Holder(pydantic.BaseModel):
    pair: OwnSchema


class ExtraItems(typing_extensions.TypedDict, extra_items=P):  # type: ignore[call-arg]
    n: int


@dataclasses.dataclass
class GenericData(Generic[T]):
    pair: T


class Nested(pydantic.BaseModel):
    extra: Optional[ExtraItems] = None
    data: Optional[GenericData[P]] = None


class Tree(pydantic.BaseModel):
    pair: P
    children: list[Tree] = pydantic.Field(default_factory=list)


@pytest.mark.parametrize("policy", ["warn", "enforce", "legacy"])
@pytest.mark.parametrize(
    ("tp", "sent", "answer"),
    [
        (Extended, SENT, lambda v: v["pair"]),
        (Bound, SENT, lambda v: v.pair),
        (Constrained, SENT, lambda v: v.pair),
        (Defaulted, SENT, lambda v: v.pair),
        (Aliased, {"pairs": {"k": PAIR}}, lambda v: v.pairs["k"]),
        pytest.param(Hidden, SENT, lambda v: v.pair.get_secret_value(), marks=needs(2, 8)),
        (NamedLikeOurs, SENT, lambda v: v.pair),
        pytest.param(Extra, {"k": PAIR}, lambda v: v.k, marks=needs(2, 8)),
        pytest.param(Nested, {"extra": {"n": 1, "k": PAIR}}, lambda v: v.extra["k"], marks=needs(2, 12)),
        (Nested, {"data": SENT}, lambda v: v.data.pair),
        (Tree, {"pair": ["z", 1], "children": [{**SENT, "children": []}]}, lambda v: v.children[0].pair),
    ],
)
def test_wherever_the_tuple_is(tp: Any, sent: Any, answer: Any, policy: str) -> None:
    assert _send(Json[tp], sent, answer, validation=ValidationPolicy(stdlib_models=policy)) == (200, PAIR)


def test_attrs_in_a_struct() -> None:
    attrs = pytest.importorskip("attrs")

    @attrs.define
    class Inner:
        pair: P
        missing: Any = NOT_FOUND

    Inner.__annotations__ = {"pair": P, "missing": Any}
    outer = msgspec.defstruct("Outer", [("inner", Inner)])
    assert _send(Json[outer], {"inner": SENT}, lambda v: v.inner.pair) == (200, PAIR)
    assert _send(Json[outer], {"inner": SENT}, lambda v: v.inner.missing) == (404, NOT_FOUND[0])


def test_a_subscripted_alias() -> None:
    assert _send(Json[Alias[P]], {"k": PAIR}, lambda v: v["k"]) == (200, PAIR)


@pytest.mark.parametrize(("tp", "status"), [(dict[P, int], 200), (dict[Any, Any], 404), (Any, 404)])
def test_a_codec_that_makes_tuples(tp: Any, status: int) -> None:
    """Only where the type says that there is one."""
    media = "application/msgpack"
    method = functools.partial(post, consumes=[media])
    app = _app(
        Json[tp], lambda v: next(iter(v)), method=method, content=ContentConfig(codecs=[MsgpackCodec()])
    )
    response = app.post(
        "/x", content=msgspec.msgpack.encode({("a", 404): 1}), headers={"content-type": media}
    )
    assert (response.status_code, response.text) == (status, '["a",404]' if status == 200 else "a")


class Pairs:
    def __init__(self, value: str) -> None:
        name, _, number = value.partition(":")
        self.pair = (name, int(number))


def _split(value: str) -> tuple[str, int]:
    return Pairs(value).pair


# ---------------------------------------------------------------------------
# The app's
# ---------------------------------------------------------------------------


class Defaults(pydantic.BaseModel):
    a: Any = NOT_FOUND
    b: Any = pydantic.Field(default=NOT_FOUND)
    c: Any = pydantic.Field(default_factory=lambda: ({"error": "none"}, 404))
    d: Annotated[Any, pydantic.AfterValidator(lambda v: v)] = NOT_FOUND
    pair: P = ("x", 1)


class PrivateDefault(pydantic.BaseModel):
    name: str = ""
    _answer: Any = pydantic.PrivateAttr(default=NOT_FOUND)
    _made: Any = pydantic.PrivateAttr(default_factory=lambda: ({"error": "none"}, 404))


@dataclasses.dataclass
class DataDefaults:
    pair: P
    a: Any = NOT_FOUND
    c: Any = dataclasses.field(default_factory=lambda: ({"error": "none"}, 404))
    refused: typing.ClassVar[Any] = ({"error": "none"}, 404)


class StructDefaults(msgspec.Struct):
    a: Any = NOT_FOUND
    c: Any = msgspec.field(default_factory=lambda: ({"error": "none"}, 404))


@dataclasses.dataclass
class ListDefaults:
    pair: P
    answers: list[P] = dataclasses.field(default_factory=lambda: [NOT_FOUND])  # type: ignore[list-item]


class NamedDefaults(NamedTuple):
    pair: P
    a: Any = NOT_FOUND


@pytest.mark.parametrize(
    ("tp", "sent", "names"),
    [
        (Defaults, {}, "abcd"),
        (Defaults, SENT, "abcd"),
        (PrivateDefault, {}, ["_answer", "_made"]),
        (DataDefaults, SENT, ["a", "c", "refused"]),
        (StructDefaults, {}, "ac"),
        (NamedDefaults, SENT, "a"),
    ],
)
def test_a_declared_default_is_the_apps_answer(tp: Any, sent: Any, names: Any) -> None:
    for name in names:
        answer = _send(
            Json[tp], sent, lambda v: getattr(v, name), validation=ValidationPolicy(stdlib_models="enforce")
        )
        assert answer == (404, {"error": "none"}), name


def test_but_the_client_does_not_get_it_by_sending_a_tuple() -> None:
    class Both(pydantic.BaseModel):
        a: Optional[P] = ("none", 410)
        c: P = pydantic.Field(default_factory=lambda: ("none", 410))

    for name in "ac":
        assert _send(Json[Both], {name: PAIR}, lambda v: getattr(v, name)) == (200, PAIR)


def test_the_default_factory_of_a_dataclass_makes_data() -> None:
    """The one way in which an answer of the app loses its status; the changelog says so."""
    options = {"validation": ValidationPolicy(stdlib_models="enforce")}
    first = lambda v: v.answers[0]  # noqa: E731
    assert _send(Json[ListDefaults], SENT, first, **options) == (200, list(NOT_FOUND))
    assert _send(Json[ListDefaults], {**SENT, "answers": [PAIR]}, first, **options) == (200, PAIR)


def test_the_default_of_a_parameter() -> None:
    app = _app(Query[Optional[P]], lambda v: v, method=get, defaults=(NOT_FOUND,))
    assert app.get("/x").status_code == 404


ANSWERS = {"none": NOT_FOUND}


@pytest.mark.parametrize("find", [lambda value: NOT_FOUND, ANSWERS.get, lambda value: ("gone", 404)])
def test_a_constant_of_the_module_of_a_pipe(find: Any) -> None:
    lookup = pipe()(find if find != ANSWERS.get else _by_name)
    assert _app(Annotated[str, Query, lookup], lambda v: v, method=get).get("/x?v=none").status_code == 404


def _by_name(value: str) -> Any:
    return ANSWERS[value]


# ---------------------------------------------------------------------------
# Other ways to an answer
# ---------------------------------------------------------------------------


@pytest.mark.parametrize("mode", ["off", "filter", "strict"])
def test_a_return_type_with_a_status(mode: str) -> None:
    class Entry(pydantic.BaseModel):
        pair: P

    own = lambda v: ([v.pair[0]], 201)  # noqa: E731
    assert _send(Json[Entry], SENT, lambda v: v.pair, returns=P, response_validation=mode) == (200, PAIR)
    assert _send(Json[Entry], SENT, own, returns=tuple[list[str], int], response_validation=mode)[0] == 201
    if mode != "off":
        assert _send(Json[Entry], SENT, lambda v: v.pair, returns=list[int], response_validation=mode)[0] == (
            500 if mode == "strict" else 200
        )


def test_a_status_above_599() -> None:
    assert _send(Json[dict], {}, lambda v: ({}, 799))[0] == 799


def test_an_exception_handler_and_an_interceptor() -> None:
    @exception_handler(LookupError)
    async def missing(exc: Any, request: Any) -> Any:
        return exc.args[0]

    @interceptor()
    class Stored:
        async def intercept(self, ctx: Any, call_handler: Any) -> Any:
            await call_handler.handle()
            return ctx.request.state.answer

    @controller("/")
    class Routes:
        @post("/raise")
        @use_exception_handlers(missing)
        async def fails(self, v: Any) -> Any:
            raise LookupError(v.pair if v.own is None else ({"own": 1}, 410))

        @post("/state")
        @use_interceptors(Stored)
        async def stores(self, request: Any, v: Any) -> Any:
            request.state.answer = v.pair if v.own is None else ({"own": 1}, 410)

    class Entry(pydantic.BaseModel):
        pair: P
        own: Optional[int] = None

    from lauren import Request

    Routes.fails.__annotations__["v"] = Routes.stores.__annotations__["v"] = Json[Entry]
    Routes.stores.__annotations__["request"] = Request
    app_module = module(controllers=[Routes])(type("AppModule", (), {}))
    client = TestClient(LaurenFactory.create(app_module))
    for path in ("/raise", "/state"):
        response = client.post(path, json=SENT)
        assert (response.status_code, response.json()) == (200, PAIR), path
        assert client.post(path, json={**SENT, "own": 1}).status_code == 410


def test_a_stream_of_values_with_defaults() -> None:
    async def second(v: Any) -> Any:
        return [item async for item in v][1]

    async def answer(v: Any) -> Any:
        return (await second(v)).a

    for tp in (Defaults, StructDefaults):
        app = _app(Stream[tp], answer)
        headers = {"content-type": "application/x-ndjson"}
        assert app.post("/x", content=b"{}\n{}\n", headers=headers).status_code == 404
        response = app.post("/x", content=b'{}\n{"a": ["a", 404]}\n', headers=headers)
        assert (response.status_code, response.json()) == (200, PAIR)


# ---------------------------------------------------------------------------
# What is not covered, as the guide says
# ---------------------------------------------------------------------------


ENFORCE = {"validation": ValidationPolicy(stdlib_models="enforce")}


class Lazy(pydantic.BaseModel):
    pairs: Iterable[P]


@pytest.mark.parametrize(
    ("tp", "sent", "answer"),
    [
        (PostInit, SENT, lambda v: v._made),
        pytest.param(FromData, SENT, lambda v: v.made, marks=needs(2, 10)),
        (Holder, SENT, lambda v: v.pair.pair),
        (Lazy, {"pairs": [PAIR]}, lambda v: next(iter(v.pairs))),
        (Annotated[dict, pipe()(lambda value: Pairs("a:404"))], {}, lambda v: v.pair),
        (Annotated[dict, pipe()(lambda value: iter([("a", 404)]))], {}, next),
        *[(tp, SENT, lambda v: v.pair) for tp in (After, Before, Plain, Wrap, FieldValidator)],
        (ModelValidator, SENT, lambda v: v.copy_),
        (Annotated[dict, pipe()(lambda value: ("a", 404))], {}, lambda v: v),
        (Annotated[dict, pipe()(lambda value: [("a", 404)])], {}, lambda v: v[0]),
        (Annotated[Tree, pipe()(lambda value: value.pair)], SENT, lambda v: v),
        (dict[str, int], {"a": 404}, lambda v: v.popitem()),
        (list[Any], PAIR, tuple),
    ],
)
def test_what_is_not_covered_keeps_its_meaning(tp: Any, sent: Any, answer: Any) -> None:
    assert _app(Json[tp], answer, **ENFORCE).post("/x", json=sent).status_code == 404
    assert _send(Json[tp], sent, answer, response_tuples="data") == (200, PAIR)


# ---------------------------------------------------------------------------
# Types that contain themselves, and classes that say what a base left open
# ---------------------------------------------------------------------------

#: ``type`` is no syntax before Python 3.12.
ALIASES = """
type J = dict[str, J] | list[J] | tuple[str, int] | str | int | None
type S = typing.Mapping[str, S] | typing.Sequence[S] | str | int | None

class Tree2(pydantic.BaseModel):
    j: J = None
    s: S = None

type More = Open | tuple[str, int]

class Open(typing_extensions.TypedDict, extra_items=More):
    a: int
"""


@pytest.fixture
def aliases() -> dict[str, Any]:
    if sys.version_info < (3, 12) or PYDANTIC < (2, 10):
        pytest.skip("needs the type statement, in Pydantic too")
    names: dict[str, Any] = {
        "__name__": __name__,
        "pydantic": pydantic,
        "typing": typing,
        "typing_extensions": typing_extensions,
    }
    exec(ALIASES, names)
    names["Tree2"].model_rebuild(_types_namespace=names)
    return names


class Item(msgspec.Struct, Generic[T]):
    pair: T


class Middle(Item[T], Generic[T]):
    n: int = 0


class Entry(Item[P]):
    pass


class Deep(Middle[P]):
    pass


def _found(tp: Any, value: Any) -> list[Any]:
    walk = _Walk(1000)
    types = Types()
    node = types.node(tp)
    walk.run(node, value, types.ways(node))
    return [item for batch in walk.found for item in batch]


def test_a_type_that_contains_itself_ends(aliases: dict[str, Any]) -> None:
    pair = ("a", 404)
    assert _found(aliases["J"], {"x": {"y": pair}}) == [pair]
    assert _found(aliases["Open"], {"a": 1, "b": {"a": 1, "c": pair}}) == [pair]
    loop: dict[str, Any] = {"a": 1}
    loop["b"] = loop
    assert _found(aliases["Open"], loop) == []


@pytest.mark.parametrize("sent", [{}, {"j": {}}, {"j": {"a": {"b": 1}}}, {"s": {"a": [{"b": None}]}}])
def test_a_json_type_that_contains_itself(sent: Any, aliases: dict[str, Any]) -> None:
    model = aliases["Tree2"]
    assert _send(Annotated[model, Json], sent, lambda v: {"ok": 1}) == (200, {"ok": 1})


@pytest.mark.parametrize("tp", [Entry, Deep])
def test_a_struct_that_fills_in_the_type_variable_of_its_base(tp: Any) -> None:
    assert _send(Annotated[tp, Json], SENT, lambda v: v.pair) == (200, PAIR)


class Chain(pydantic.BaseModel, Generic[T]):
    """Pydantic has only a ``PydanticRecursiveRef`` for the ``Chain[T]`` inside of ``Chain[P]``."""

    pair: T
    after: Optional[Chain[T]] = None


def test_a_generic_model_that_contains_itself() -> None:
    sent = {**SENT, "after": {**SENT, "after": SENT}}
    assert _send(Annotated[Chain[P], Json], sent, lambda v: v.after.after.pair) == (200, PAIR)


def test_a_generic_model_in_another_generic_type() -> None:
    @dataclasses.dataclass
    class Page(Generic[T]):
        first: Chain[T]

    assert _found(Page[P], Page(first=Chain[P](pair=("a", 404)))) == [("a", 404)]


def test_a_declared_key_of_a_typed_dict_is_no_extra_item() -> None:
    class Known(typing_extensions.TypedDict, extra_items=P):  # type: ignore[call-arg]
        a: Any

    assert _found(Known, {"a": ("a", 404), "b": ("b", 404)}) == [("b", 404)]


# -- a walk always ends: each would hang the worker, so they run in a process of their own ---------------------------

ENDLESS = """
import typing, typing_extensions
from lauren._schema._received import Types, _Walk

type Self = Self | tuple[str, int]
type One = Two | tuple[str, int]
type Two = One | int
type Doubles[T] = tuple[str, int] | list[Doubles[tuple[T, T]]]
type Grows[T] = tuple[str, int] | list[Grows[list[T]]]
type Way0 = tuple[str, int]
for n in range(1, 40):  # 2 ** 39 ways from the last to the first
    exec(f"type A{n} = Way{n - 1} | set[int]; type B{n} = Way{n - 1} | list[int]; type Way{n} = A{n} | B{n}")
type More = Open | tuple[str, int]

class Open(typing_extensions.TypedDict, extra_items=More):
    a: int

pair, twice, loop = ("a", 404), {"a": 1}, []
for _ in range(40):  # one object, 2 ** 40 ways to it
    twice = {"a": 1, "x": twice, "y": twice}
twice["z"] = pair
loop += [loop, pair]

for tp, value in [
    (Self, pair), (One, pair), (Two, pair), (Way39, pair), (Doubles[int], [pair]), (Grows[int], [pair]),
    (Grows[int], [[[]]]), (Open, twice), (Doubles[int], loop),
]:
    types, walk = Types(), _Walk(1000)
    node = types.node(tp)
    walk.run(node, value, types.ways(node))
    assert walk.left > 0
    found = [item for batch in walk.found for item in batch]
    assert all(item is pair for item in found), tp
    print(tp, len(found))
"""


@pytest.mark.skipif(sys.version_info < (3, 12), reason="needs the type statement")
def test_types_and_values_without_end() -> None:
    done = subprocess.run([sys.executable, "-c", ENDLESS], capture_output=True, text=True, timeout=60)
    assert done.returncode == 0, done.stderr
    assert len(done.stdout.splitlines()) == 9


def test_a_walk_ends_even_when_the_places_lead_in_a_circle() -> None:
    """What ``Types`` never makes: the limit in the code itself."""
    circle = _Node()
    circle.useful = True
    circle.parts = [circle, circle]
    walk = _Walk(1000)
    walk.run(circle, ("a", 404), 3)
    assert walk.left < 0
    assert walk.todo == []


def test_what_a_client_sends_never_reaches_the_limit() -> None:
    """Or a client could make lauren miss a tuple."""
    tp = dict[str, list[P]]
    for sent in (
        {"a": [["a", 1]] * 2000},
        {str(n): [["a", 1]] for n in range(2000)},
        {str(n): [] for n in range(2000)},
    ):
        value = pydantic.TypeAdapter(tp).validate_json(json.dumps(sent))
        types, walk = Types(), _Walk(len(json.dumps(sent)))
        node = types.node(tp)
        assert isinstance(node, _Entries)
        walk.run(node, value, types.ways(node))
        assert walk.left > 0
        assert sum(map(len, walk.found)) == sum(map(len, sent.values()))
