"""Where tuples of the request hide, and which tuples in the arguments of a handler are the app's own."""

from __future__ import annotations

import collections
import dataclasses
import functools
import json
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


class Hidden(pydantic.BaseModel):
    pair: pydantic.Secret[P]


class NamedLikeOurs(pydantic.BaseModel):
    _received: Any = pydantic.PrivateAttr(default=None)
    pair: P


class Extra(pydantic.BaseModel):
    model_config = pydantic.ConfigDict(extra="allow")
    __pydantic_extra__: dict[str, P]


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
        (After, SENT, lambda v: v.pair),
        (Before, SENT, lambda v: v.pair),
        (Plain, SENT, lambda v: v.pair),
        (Wrap, SENT, lambda v: v.pair),
        (FieldValidator, SENT, lambda v: v.pair),
        (ModelValidator, SENT, lambda v: v.copy_),
        (Bound, SENT, lambda v: v.pair),
        (Constrained, SENT, lambda v: v.pair),
        (Defaulted, SENT, lambda v: v.pair),
        (Aliased, {"pairs": {"k": PAIR}}, lambda v: v.pairs["k"]),
        (Hidden, SENT, lambda v: v.pair.get_secret_value()),
        (NamedLikeOurs, SENT, lambda v: v.pair),
        (Extra, {"k": PAIR}, lambda v: v.k),
        (Nested, {"extra": {"n": 1, "k": PAIR}}, lambda v: v.extra["k"]),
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


@pytest.mark.parametrize("tp", [dict[Any, Any], Any, dict[P, int]])
def test_a_codec_that_makes_tuples(tp: Any) -> None:
    media = "application/msgpack"
    method = functools.partial(post, consumes=[media])
    app = _app(
        Json[tp], lambda v: next(iter(v)), method=method, content=ContentConfig(codecs=[MsgpackCodec()])
    )
    response = app.post(
        "/x", content=msgspec.msgpack.encode({("a", 404): 1}), headers={"content-type": media}
    )
    assert (response.status_code, response.json()) == (200, PAIR)


class Pairs:
    def __init__(self, value: str) -> None:
        name, _, number = value.partition(":")
        self.pair = (name, int(number))


def _split(value: str) -> tuple[str, int]:
    return Pairs(value).pair


@pytest.mark.parametrize(
    ("make", "answer"),
    [
        (lambda value: [_split(value)], lambda v: v.pop()),
        (lambda value: collections.OrderedDict(k=_split(value)), lambda v: v["k"]),
        (lambda value: ({"k": [_split(value)]},), lambda v: v[0]["k"][0]),
    ],
)
def test_what_a_pipe_makes_of_the_value(make: Any, answer: Any) -> None:
    @pipe()
    def convert(value: str) -> Any:
        return make(value)

    response = _app(Annotated[str, Query, convert], answer, method=get).get("/x?v=a:404")
    assert (response.status_code, response.json()) == (200, PAIR)


def test_a_value_that_contains_itself() -> None:
    @pipe()
    def convert(value: str) -> Any:
        ring: list[Any] = [_split(value)]
        ring += [ring, {"ring": ring}, ring]
        return ring

    response = _app(Annotated[str, Query, convert], lambda v: v[1][0], method=get).get("/x?v=a:404")
    assert (response.status_code, response.json()) == (200, PAIR)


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


def test_a_default_in_a_container() -> None:
    options = {"validation": ValidationPolicy(stdlib_models="enforce")}
    first = lambda v: v.answers[0]  # noqa: E731
    assert _send(Json[ListDefaults], SENT, first, **options) == (404, NOT_FOUND[0])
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
        (FromData, SENT, lambda v: v.made),
        (Holder, SENT, lambda v: v.pair.pair),
        (Lazy, {"pairs": [PAIR]}, lambda v: next(iter(v.pairs))),
        (Annotated[dict, pipe()(lambda value: Pairs("a:404"))], {}, lambda v: v.pair),
        (Annotated[dict, pipe()(lambda value: iter([("a", 404)]))], {}, next),
        (dict[str, int], {"a": 404}, lambda v: v.popitem()),
        (list[Any], PAIR, tuple),
    ],
)
def test_what_is_not_covered_keeps_its_meaning(tp: Any, sent: Any, answer: Any) -> None:
    assert _app(Json[tp], answer, **ENFORCE).post("/x", json=sent).status_code == 404
    assert _send(Json[tp], sent, answer, response_tuples="data") == (200, PAIR)
