"""Shortcuts from a handler's value to JSON write exactly the bytes of the general path."""

from __future__ import annotations

import dataclasses
import datetime as dt
import decimal
import enum
import json
import sys
import uuid
from collections import OrderedDict, defaultdict, namedtuple
from typing import Any, Literal, Optional, Union

import pytest

from lauren._asgi import _coerce_to_response
from lauren.serialization import (
    MsgspecEncoder,
    OrjsonEncoder,
    PydanticEncoder,
    StdlibJSONEncoder,
    dataclass_dict,
)


def _encoders() -> list[Any]:
    found = []
    for make in (StdlibJSONEncoder, OrjsonEncoder, MsgspecEncoder, PydanticEncoder):
        try:
            found.append(make())
        except RuntimeError:  # the library is not installed
            pass
    return found


ENCODERS = _encoders()


@pytest.fixture(params=ENCODERS, ids=lambda encoder: encoder.name)
def encoder(request: pytest.FixtureRequest) -> Any:
    return request.param


# -- Pydantic models ---------------------------------------------------------------------------------


@pytest.fixture
def pydantic() -> Any:
    return pytest.importorskip("pydantic")


@pytest.fixture
def written(monkeypatch: pytest.MonkeyPatch) -> list[bool]:
    """Whether each coerced model took the short way."""
    import lauren._asgi as asgi

    ways: list[bool] = []
    real = asgi.model_json

    def spy(value: Any) -> bytes | None:
        body = real(value)
        ways.append(body is not None)
        return body

    monkeypatch.setattr(asgi, "model_json", spy)
    return ways


class Color(str, enum.Enum):
    RED = "red"


class Weight(enum.Enum):
    HALF = 0.5


def _version(pydantic: Any) -> tuple[int, ...]:
    return tuple(int(part) for part in pydantic.VERSION.split(".")[:2])


def _models(pydantic: Any) -> dict[str, tuple[Any, bool]]:
    """Name -> (instance, may be written directly)."""

    class Inner(pydantic.BaseModel):
        name: str
        note: Optional[str] = None

    class InnerExtra(Inner):
        secret: str = "kept back by the declared type"

    class Plain(pydantic.BaseModel):
        model_config = pydantic.ConfigDict(arbitrary_types_allowed=True)
        id: int
        text: str
        when: dt.datetime
        day: dt.date
        took: dt.timedelta
        key: uuid.UUID
        amount: decimal.Decimal
        flag: bool
        inner: Inner
        many: list[Inner]
        by_id: dict[int, str]
        tags: set[str]
        pair: tuple[int, str]
        mode: Literal["a", "b"]
        either: Union[int, str]
        alias: str = pydantic.Field(alias="wireName")

    plain = Plain(
        id=2**80,
        text='é "quoted" \\ / \u2028 \x00\x1f\x7f 😀\n',
        when=dt.datetime(2026, 1, 2, 3, 4, 5, 6, tzinfo=dt.timezone.utc),
        day=dt.date(2026, 1, 2),
        took=dt.timedelta(days=1, seconds=2, microseconds=3),
        key=uuid.UUID(int=7),
        amount=decimal.Decimal("1.10"),
        flag=True,
        inner=InnerExtra(name="n"),
        many=[Inner(name="a"), Inner(name="b", note="x")],
        by_id={1: "one"},
        tags={"t"},
        pair=(1, "x"),
        mode="a",
        either="x",
        wireName="alias",
    )

    class Checked(pydantic.BaseModel):
        n: int

        @pydantic.field_validator("n")
        @classmethod
        def positive(cls, value: int) -> int:
            return abs(value)

    class Price(pydantic.BaseModel):
        price: float
        note: Optional[str] = None

    class Holder(pydantic.BaseModel):
        # Fields named like keys of a core schema must be looked at too.
        default: Price
        metadata: int = 1

    class Anything(pydantic.BaseModel):
        value: Any

    class Open(pydantic.BaseModel):
        model_config = pydantic.ConfigDict(extra="allow")
        n: int = 1

    class Masked(pydantic.BaseModel):
        n: int

        @pydantic.field_serializer("n")
        def mask(self, value: int) -> Any:
            return 1e30

    class Computed(pydantic.BaseModel):
        n: int

        @pydantic.computed_field  # type: ignore[prop-decorator]
        @property
        def half(self) -> float:
            return self.n / 1e9

    class Overridden(pydantic.BaseModel):
        n: int
        gone: Optional[int] = None

        def model_dump(self, **options: Any) -> dict[str, Any]:
            return super().model_dump(**{**options, "exclude_none": True})

    class Weighted(pydantic.BaseModel):
        weight: Weight

    class Timed(pydantic.BaseModel):
        model_config = pydantic.ConfigDict(ser_json_timedelta="float")
        took: dt.timedelta

    class Colored(pydantic.BaseModel):
        color: Color

    class Token(pydantic.BaseModel):
        value: pydantic.SecretStr

    return {
        "plain": (plain, True),
        "validator": (Checked(n=-1), True),
        "nan": (Price(price=float("nan")), False),
        "infinity": (Price(price=float("-inf"), note="x"), False),
        "large float": (Price(price=1e16), False),
        "small float": (Price(price=1.2e-05), False),
        "nested float": (Holder(default=Price(price=1e-7)), False),
        "any": (Anything(value=[float("inf"), {"a": 1e22}]), False),
        "extra": (Open(n=1, x=1e22), False),
        "field serializer": (Masked(n=1), False),
        "computed": (Computed(n=1), False),
        "overridden model_dump": (Overridden(n=1), False),
        "float enum": (Weighted(weight=Weight.HALF), False),
        "timedelta as float": (Timed(took=dt.timedelta(microseconds=1)), False),
        "enum": (Colored(color=Color.RED), None),  # its schema depends on the pydantic version
        "secret": (Token(value="hidden"), False),
    }


MODEL_NAMES = [
    "plain", "validator", "nan", "infinity", "large float", "small float", "nested float", "any", "extra",
    "field serializer", "computed", "overridden model_dump", "float enum", "timedelta as float", "enum",
    "secret",
]  # fmt: skip


@pytest.mark.parametrize("name", MODEL_NAMES)
def test_a_model_is_written_like_its_json_mode_dump(
    name: str, encoder: Any, pydantic: Any, written: list[bool]
) -> None:
    model, direct = _models(pydantic)[name]
    try:
        expected = encoder.encode_compact(model.model_dump(mode="json"))
    except TypeError:
        # orjson refuses integers beyond 64 bits, which made the response a 500.
        assert name == "plain" and encoder.name == "orjson"
        expected = StdlibJSONEncoder().encode_compact(model.model_dump(mode="json"))

    response = _coerce_to_response(model, encoder=encoder)

    assert response.body == expected
    assert (response.status, response.headers.get("content-type")) == (200, "application/json")
    if direct is False or (direct and _version(pydantic) >= (2, 11)):
        # Older versions describe some of these types in ways that take the general path.
        assert written == [direct]


def test_a_list_of_models_is_written_like_a_list_of_dumps(encoder: Any, pydantic: Any) -> None:
    models = _models(pydantic)
    some = [models[name][0] for name in ("validator", "enum", "validator")]
    same = [models["plain"][0]] * 2 if encoder.name != "orjson" else [models["validator"][0]] * 2
    for values in (some, same, [*some, models["small float"][0]], [models["overridden model_dump"][0]]):
        expected = encoder.encode_compact([value.model_dump(mode="json") for value in values])
        assert _coerce_to_response(values, encoder=encoder).body == expected


def test_status_tuples_keep_their_status_and_headers(encoder: Any, pydantic: Any) -> None:
    model = _models(pydantic)["validator"][0]
    response = _coerce_to_response((model, 201, {"x-a": "b"}), encoder=encoder)
    assert (response.status, response.headers.get("x-a"), response.body) == (201, "b", b'{"n":1}')


def test_an_encoder_of_the_application_still_sees_every_value(pydantic: Any) -> None:
    seen: list[Any] = []

    class Mine(StdlibJSONEncoder):
        def encode_compact(self, value: Any) -> bytes:
            seen.append(value)
            return super().encode_compact({"wrapped": value})

    model = _models(pydantic)["validator"][0]
    assert _coerce_to_response(model, encoder=Mine()).body == b'{"wrapped":{"n":1}}'
    assert _coerce_to_response([model], encoder=Mine()).body == b'{"wrapped":[{"n":1}]}'
    assert seen == [{"n": 1}, [{"n": 1}]]


def test_a_rebuilt_model_is_judged_again(pydantic: Any, written: list[bool]) -> None:
    class Later(pydantic.BaseModel):
        size: int

    class Shape(pydantic.BaseModel):
        size: float

    _coerce_to_response(Later(size=1), encoder=StdlibJSONEncoder())
    # What ``model_rebuild()`` does to a class, without depending on how each version finds the new types.
    for name in ("__pydantic_core_schema__", "__pydantic_validator__", "__pydantic_serializer__"):
        setattr(Later, name, getattr(Shape, name))

    response = _coerce_to_response(Later.model_construct(size=1e16), encoder=StdlibJSONEncoder())
    assert written == [_version(pydantic) >= (2, 7), False] and response.body == b'{"size":1e+16}'


@pytest.mark.filterwarnings("ignore:Pydantic serializer warnings")
@pytest.mark.parametrize("wrong", [1.2e-06, 1e16, float("nan"), "x", [1e-07], None], ids=repr)
def test_a_value_that_is_not_of_its_fields_type_is_written_as_before(
    wrong: Any, encoder: Any, pydantic: Any
) -> None:
    class Count(pydantic.BaseModel):
        n: int

    value = Count(n=1)
    value.n = wrong
    expected = encoder.encode_compact(value.model_dump(mode="json"))
    assert _coerce_to_response(value, encoder=encoder).body == expected
    assert _coerce_to_response([value], encoder=encoder).body == encoder.encode_compact(
        [value.model_dump(mode="json")]
    )
    project = _filter(pydantic, Count)
    written = getattr(project, "to_json", lambda _: None)(value)
    assert written in (None, encoder.encode_compact(project(value)))


def test_a_model_that_cannot_be_dumped_fails_as_before(pydantic: Any) -> None:
    class Blob(pydantic.BaseModel):
        data: bytes

    with pytest.raises(ValueError, match="utf-8"):
        _coerce_to_response(Blob(data=b"\xff"), encoder=StdlibJSONEncoder())


# -- Response contracts ------------------------------------------------------------------------------


def _filter(pydantic: Any, declared: Any) -> Any:
    from lauren._schema._compiler import TypeCompiler
    from lauren._schema._contract import build_projector

    return build_projector(TypeCompiler().compile(declared).node, strict=False, limit=50)


def test_a_contract_writes_the_bytes_of_its_projection(encoder: Any, pydantic: Any) -> None:
    class Out(pydantic.BaseModel):
        n: int = pydantic.Field(alias="num")

    class Stored(Out):
        password: str = "x"

    class Priced(pydantic.BaseModel):
        price: float

    project = _filter(pydantic, Out)
    value = Stored(num=1)
    if _version(pydantic) < (2, 7):
        assert not hasattr(project, "to_json")
        return
    assert project.to_json(value) == encoder.encode_compact(project(value)) == b'{"num":1}'
    assert project.to_json({"n": 1}) is None  # not an instance: converted and checked by ``project``
    assert not hasattr(_filter(pydantic, Priced), "to_json")


async def test_a_contract_on_a_root_model_answers_as_before(pydantic: Any) -> None:
    from lauren import LaurenFactory, controller, get, module
    from lauren.testing import AsyncTestClient

    Text, Numbers = pydantic.RootModel[str], pydantic.RootModel[list[int]]

    @controller("/")
    class Api:
        @get("/text")
        async def text(self) -> Text:  # type: ignore[valid-type]
            return Text("x")

        @get("/numbers")
        async def numbers(self) -> Numbers:  # type: ignore[valid-type]
            return Numbers([1, 2])

    Api.text.__annotations__["return"], Api.numbers.__annotations__["return"] = Text, Numbers

    @module(controllers=[Api])
    class App: ...

    client = AsyncTestClient(LaurenFactory.create(App, response_validation="filter"))
    for path, media, body in (
        ("/text", "text/plain; charset=utf-8", "x"),
        ("/numbers", "application/json", "[1,2]"),
    ):
        response = await client.get(path)
        assert (response.headers["content-type"], response.text) == (media, body)


# -- Dataclasses and structs -------------------------------------------------------------------------


@dataclasses.dataclass
class Leaf:
    n: int
    hidden: dataclasses.InitVar[int] = 0
    made: list[int] = dataclasses.field(init=False, default_factory=lambda: [1])


@dataclasses.dataclass
class Sub(Leaf):
    extra: Any = None


Point = namedtuple("Point", "x y")


class Texts(list):  # type: ignore[type-arg]
    pass


@pytest.mark.parametrize(
    "extra",
    [
        None, 1.5, "x", b"b", [], [1, "a", [Leaf(2)]], {"a": Leaf(3), 1: [Leaf(4)]}, (Leaf(5), [Leaf(6)]),
        Point(Leaf(7), 2), Texts([Leaf(8)]), OrderedDict(a=Leaf(9)),
        pytest.param(
            defaultdict(list, a=[Leaf(1)]),
            marks=pytest.mark.skipif(sys.version_info < (3, 12), reason="asdict() itself fails on 3.11"),
        ),
        {(1, 2): Leaf(3)}, {Color.RED: 1}, {1, 2}, Color.RED, dt.date(2026, 1, 2), Leaf, Sub(1, extra=Leaf(2)),
    ],
    ids=repr,
)  # fmt: skip
def test_a_dataclass_becomes_what_asdict_makes_of_it(extra: Any) -> None:
    value = Sub(1, extra=extra)
    expected = dataclasses.asdict(value)
    got = dataclass_dict(value)

    def shape(item: Any) -> Any:
        if isinstance(item, dict):
            return type(item), [(shape(key), shape(sub)) for key, sub in item.items()]
        if isinstance(item, (list, tuple)):
            return type(item), [shape(sub) for sub in item]
        return type(item), item

    assert got == expected and shape(got) == shape(expected)
    assert got["made"] is not value.made


def test_dataclasses_are_encoded_like_asdict(encoder: Any) -> None:
    value = Sub(1, extra=[Leaf(2), {"when": dt.date(2026, 1, 2)}])
    expected = encoder.encode_compact(dataclasses.asdict(value))
    assert _coerce_to_response(value, encoder=encoder).body == expected
    nested = json.loads(_coerce_to_response({"a": [value]}, encoder=encoder).body)
    assert nested["a"][0]["n"] == 1 and nested["a"][0]["made"] == [1]


def test_structs_keep_their_field_names_with_encoders_that_do_not_know_them() -> None:
    msgspec = pytest.importorskip("msgspec")

    class Inner(msgspec.Struct, rename="camel", tag="t"):
        some_name: int
        when: dt.date

    class Outer(msgspec.Struct, omit_defaults=True):
        inner: list[Inner]
        note: Optional[str] = None

    body = _coerce_to_response(Outer([Inner(1, dt.date(2026, 1, 2))]), encoder=StdlibJSONEncoder()).body
    assert body == b'{"inner":[{"some_name":1,"when":"2026-01-02"}],"note":null}'


# -- Request bodies ----------------------------------------------------------------------------------


async def test_untyped_and_dataclass_bodies_answer_as_before() -> None:
    from lauren import Json, LaurenFactory, controller, module, post
    from lauren.testing import AsyncTestClient

    @dataclasses.dataclass
    class Item:
        n: int
        name: str = "x"

    @controller("/")
    class Api:
        @post("/dict")
        async def untyped(self, body: Json[dict]) -> Any:
            return {"got": body}

        @post("/item")
        async def item(self, body: Json[Item]) -> Any:
            return body

    @module(controllers=[Api])
    class App: ...

    client = AsyncTestClient(LaurenFactory.create(App))
    # The default policy accepts what the engine would refuse, and only logs it.
    for sent in ({"a": 1}, [1, 2], 3):
        assert (await client.post("/dict", json=sent)).json() == {"got": sent}
    assert (await client.post("/item", json={"n": "1", "unknown": 2})).json() == {"n": "1", "name": "x"}

    missing = await client.post("/item", json={"name": "y"})
    assert missing.status_code == 422
    error = missing.json()["error"]
    assert [(i["loc"], i["type"]) for i in error["detail"]["issues"]] == [(["body", "n"], "missing")]
    assert "missing 1 required positional argument: 'n'" in error["detail"]["errors"][0]

    wrong_shape = await client.post("/item", json=[1])
    assert wrong_shape.status_code == 422
    assert wrong_shape.json()["error"]["detail"]["issues"][0]["type"] == "model_type"
