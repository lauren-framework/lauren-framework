"""A typed read of the cache gives what was written, or nothing: never the defaults of a model or a masked secret."""

from __future__ import annotations

import dataclasses
import logging
import sys
from typing import Annotated, Any, Dict, Generic, Literal, NamedTuple, Optional, Sequence, TypeVar, Union

import pytest
from typing_extensions import TypedDict

from lauren.cache import Cache, JsonCacheCodec
from lauren.config import Secret
from lauren.serialization import MsgspecEncoder, PydanticEncoder, StdlibJSONEncoder
from lauren.stores import MemoryStore

pydantic = pytest.importorskip("pydantic")
msgspec = pytest.importorskip("msgspec")
pytest.importorskip("pydantic.dataclasses")

ENCODERS = pytest.mark.parametrize("encoder", [StdlibJSONEncoder, MsgspecEncoder, PydanticEncoder])


async def _again(tp: Any, value: Any, encoder: Any = StdlibJSONEncoder) -> Any:
    cache = Cache(MemoryStore(max_entries=10), codec=JsonCacheCodec(encoder()))
    await cache.set("k", value)
    return await cache.get("k", type=tp)


class Address(pydantic.BaseModel):
    zip_code: str = pydantic.Field("none", alias="zipCode")


class Person(pydantic.BaseModel):
    first: str = pydantic.Field("nobody", alias="firstName")
    home: Optional[Address] = None
    others: list[Address] = []
    named: dict[str, Address] = {}
    any_of: Union[int, Address, None] = None
    boss: Optional[Person] = None


class Choices(pydantic.BaseModel):
    name: str = pydantic.Field(
        "none", validation_alias=pydantic.AliasChoices(pydantic.AliasPath("x", 0), "a", "b")
    )


class Generated(pydantic.BaseModel):
    model_config = pydantic.ConfigDict(alias_generator=lambda name: name.upper())
    text: str = "none"


class Both(pydantic.BaseModel):
    text: str = pydantic.Field("none", validation_alias="in", serialization_alias="out")


class Row(msgspec.Struct, rename="camel"):
    first_name: str = "nobody"
    next_row: Optional[Row] = None


class Tagged(msgspec.Struct, tag="t", rename={"n": "number"}):
    n: int = 0


class Split(pydantic.BaseModel):
    """Two fields from one list, and one from an object inside another."""

    first: str = pydantic.Field("none", validation_alias=pydantic.AliasPath("names", 0))
    last: str = pydantic.Field("none", validation_alias=pydantic.AliasPath("names", 1))
    city: str = pydantic.Field("none", validation_alias=pydantic.AliasPath("home", "city"))


class ByRoom(pydantic.RootModel[dict[str, Address]]):
    pass


class Building(pydantic.BaseModel):
    rooms: ByRoom


class Cat(pydantic.BaseModel):
    kind: Literal["cat"] = "cat"
    name: str = pydantic.Field("none", alias="catName")


class Dog(pydantic.BaseModel):
    kind: Literal["dog"] = "dog"
    name: str = pydantic.Field("none", alias="dogName")


class Home(pydantic.BaseModel):
    pets: list[Union[Cat, Dog]] = []
    pet: Optional[Annotated[Union[Cat, Dog], pydantic.Field(discriminator="kind")]] = None


@pydantic.dataclasses.dataclass
class Point:
    x: int = pydantic.Field(0, alias="xValue")


class Line(pydantic.BaseModel):
    start: Point


T = TypeVar("T")


class Box(pydantic.BaseModel, Generic[T]):
    item: T


class Crate(msgspec.Struct, Generic[T]):
    item: T


class Shelf(msgspec.Struct):
    crate: Crate[Row]


HOME = Address(zipCode="1")
VALUES = [
    (
        Person,
        Person(
            firstName="a",
            home=HOME,
            others=[HOME],
            named={"x": HOME},
            any_of=HOME,
            boss=Person(firstName="b"),
        ),
    ),
    (list[Address], [HOME]),
    (dict[str, Address], {"a": HOME}),
    (Optional[Address], HOME),
    (Choices, Choices(a="x")),
    (Generated, Generated(TEXT="x")),
    (Both, Both(**{"in": "x"})),
    (Row, Row("a", Row("b"))),
    (list[Row], [Row("a")]),
    (Tagged, Tagged(3)),
    (Split, Split(names=["a", "b"], home={"city": "c"})),
    (ByRoom, ByRoom({"x": HOME})),
    (Point, Point(xValue=1)),
    (Line, Line(start=Point(xValue=1))),
    (Building, Building(rooms=ByRoom({"x": HOME}))),
    (Home, Home(pets=[Dog(dogName="d"), Cat(catName="c")], pet=Dog(dogName="d"))),
    (Box[Address], Box[Address](item=HOME)),
    (Shelf, Shelf(Crate(Row("a")))),
]


@ENCODERS
@pytest.mark.parametrize(("tp", "value"), VALUES)
async def test_a_model_with_aliases_comes_back(tp: Any, value: Any, encoder: Any) -> None:
    assert await _again(tp, value, encoder) == value


async def test_the_untyped_entry_stays_what_it_was() -> None:
    """Code that reads an entry without ``type=`` knows the fields by their names."""
    assert await _again(None, Address(zipCode="1")) == {"zip_code": "1"}


async def test_an_entry_of_an_older_version() -> None:
    """The bytes that 1.11.0, 1.16.5 and 1.17.0 store."""
    store = MemoryStore(max_entries=10)
    await store.set("val:k", b'\x01\x00\x00\x00\x0c{"w":1000.0}{"zip_code":"1"}')
    assert await Cache(store).get("k", type=Address) == HOME
    await Cache(store).set("new", HOME, ttl=None)
    assert (await store.get("val:new")).endswith(b'{"zip_code":"1"}')


async def test_an_entry_that_was_written_with_aliases() -> None:
    assert await _again(Address, {"zipCode": "1"}) == HOME


async def test_other_ways_to_name_a_field() -> None:
    class Swapped(pydantic.BaseModel):
        a: int = pydantic.Field(alias="b")
        b: int = pydantic.Field(alias="a")

    class ByAlias(pydantic.BaseModel):
        model_config = pydantic.ConfigDict(serialize_by_alias=True)
        text: str = pydantic.Field("none", validation_alias="in", serialization_alias="out")

    assert await _again(Swapped, Swapped(b=1, a=2)) == Swapped(b=1, a=2)
    assert await _again(ByAlias, ByAlias(**{"in": "x"})) == ByAlias(**{"in": "x"})


async def test_computed_fields() -> None:
    class Sized(pydantic.BaseModel, extra="forbid"):
        side: int

        @pydantic.computed_field
        def area(self) -> int:
            return self.side**2

    assert await _again(Sized, Sized(side=2)) == Sized(side=2)


class Login(pydantic.BaseModel):
    user: str
    password: pydantic.SecretStr
    keys: list[Annotated[pydantic.SecretBytes, "note"]] = []


class Account(pydantic.BaseModel):
    login: Optional[Login] = None


@pytest.mark.parametrize(
    ("tp", "value"),
    [
        (Login, Login(user="u", password="pw")),
        (list[Login], [Login(user="u", password="pw")]),
        (Account, Account(login=Login(user="u", password="pw"))),
        (Login, Login(user="u", password="", keys=[b"k"])),
    ],
)
async def test_a_masked_secret_is_a_miss(tp: Any, value: Any, caplog: pytest.LogCaptureFixture) -> None:
    caplog.set_level(logging.WARNING, "lauren")
    cache = Cache(MemoryStore(max_entries=10))
    for _ in range(3):
        assert await cache.get_or_set("k", lambda: value, type=tp) is value
    assert await cache.get("k", type=tp) is None
    told = [r.getMessage() for r in caplog.records if "secret" in r.getMessage()]
    assert len(told) == 1 and ("Login" in told[0] or "Account" in told[0])


async def test_a_model_without_its_secret_comes_back() -> None:
    assert await _again(Login, Login(user="u", password="")) == Login(user="u", password="")
    assert await _again(Account, Account()) == Account()


async def test_a_secret_that_is_written_in_full_comes_back() -> None:
    class Token(pydantic.BaseModel):
        value: pydantic.SecretStr = pydantic.Field(alias="token")

        @pydantic.field_serializer("value")
        def _plain(self, value: pydantic.SecretStr) -> str:
            return value.get_secret_value()

    assert await _again(Token, Token(token="t")) == Token(token="t")


async def test_an_excluded_field_has_its_default() -> None:
    """It is not in the entry; without a default the entry is a miss."""

    class Note(pydantic.BaseModel):
        text: str = pydantic.Field(alias="body")
        draft: str = pydantic.Field("none", exclude=True)

    class Strict(Note):
        draft: str = pydantic.Field(exclude=True)

    assert await _again(Note, Note(body="a", draft="b")) == Note(body="a")
    assert await _again(Strict, Strict(body="a", draft="b")) is None


async def test_a_union_keeps_the_model_without_aliases() -> None:
    """Nothing tells the two apart: what came back before still does."""

    class Plain(pydantic.BaseModel):
        zip_code: str = "none"

    class Letter(pydantic.BaseModel):
        to: Union[Address, Plain]

    # Pydantic 2.0 takes the first member then, whatever the entry says.
    expected = Letter.model_validate({"to": {"zip_code": "1"}})
    assert await _again(Letter, Letter(to=Plain(zip_code="1"))) == expected


async def test_a_type_without_a_hash() -> None:
    try:

        class Timer(pydantic.BaseModel):
            times: dict[str, Annotated[int, {"unit": "ms"}]] = pydantic.Field({}, alias="allTimes")

    except pydantic.errors.PydanticSchemaGenerationError:
        pytest.skip("Pydantic 2.0 refuses such metadata")

    assert await _again(Timer, Timer(allTimes={"a": 1})) == Timer(allTimes={"a": 1})


@pytest.mark.parametrize("option", ["populate_by_name", "validate_by_name"])
async def test_a_validator_still_finds_the_names(option: str) -> None:
    """A model that reads both names got the names of the fields before, and its validators may expect them."""

    class Named(pydantic.BaseModel):
        model_config = pydantic.ConfigDict(**{option: True})  # type: ignore[misc]
        first_name: str = pydantic.Field("none", alias="firstName")

        @pydantic.model_validator(mode="before")
        @classmethod
        def _strip(cls, data: Any) -> Any:
            return {**data, "first_name": data["first_name"].strip()}

    try:
        value = Named(first_name="a")
    except pydantic.ValidationError:  # pragma: no cover
        pytest.skip("this Pydantic has no such option")
    if value.first_name != "a":
        pytest.skip("this Pydantic has no such option")
    assert await _again(Named, value) == value


async def test_a_name_that_is_the_alias_of_another_field() -> None:
    class Chain(pydantic.BaseModel):
        model_config = pydantic.ConfigDict(populate_by_name=True)
        a: int = pydantic.Field(0, alias="b")
        b: int = pydantic.Field(0, alias="c")

    assert await _again(Chain, Chain(b=1, c=2)) == Chain(b=1, c=2)


class Swap(msgspec.Struct, rename={"a": "b", "b": "a"}):
    a: int = 0
    b: int = 0


class Short(msgspec.Struct, rename={"a": "b", "b": "c"}, omit_defaults=True):
    a: int = 0
    b: int = 0


@ENCODERS
async def test_a_struct_with_swapped_names(encoder: Any) -> None:
    assert await _again(Swap, Swap(1, 2), encoder) == Swap(1, 2)


async def test_a_struct_that_can_be_read_in_two_ways_is_a_miss() -> None:
    """``{"b": 1}`` is ``a`` from msgspec's encoder, and ``b`` from others."""
    assert await _again(Short, Short(1), MsgspecEncoder) is None


class Parcel(pydantic.BaseModel):
    zip_code: str
    weight: int


class ManyOf(pydantic.BaseModel):
    rows: Union[list[Address], list[Parcel], None] = None
    seen: Union[Sequence[Address], int, None] = None
    named: Union[dict[str, Address], dict[str, Parcel], None] = None
    plain: Union[Address, dict[str, str], None] = None
    one: Union[Address, Parcel, None] = None


@pytest.mark.parametrize(
    "value",
    [
        ManyOf(rows=[HOME]),
        ManyOf(rows=[Parcel(zip_code="1", weight=2)]),
        ManyOf(seen=[HOME]),
        ManyOf(named={"x": HOME}),
        ManyOf(named={"x": Parcel(zip_code="1", weight=2)}),
        ManyOf(plain={"zip_code": "1"}),
        ManyOf(one=HOME),
        ManyOf(one=Parcel(zip_code="1", weight=2)),
    ],
)
async def test_a_union_of_containers(value: Any) -> None:
    # Older versions of Pydantic take the first member that fits, whatever the entry says.
    if ManyOf.model_validate(value.model_dump(by_alias=True)) != value:
        pytest.skip("this Pydantic takes the first member that fits")
    assert await _again(ManyOf, value) == value


async def test_a_path_from_the_end_of_a_list_is_a_miss() -> None:
    class Ends(pydantic.BaseModel):
        first: int = pydantic.Field(0, validation_alias=pydantic.AliasPath("all", 0))
        last: int = pydantic.Field(0, validation_alias=pydantic.AliasPath("all", -1))

    assert await _again(Ends, Ends(all=[1, 2, 3])) is None


@pytest.mark.skipif(sys.version_info < (3, 12), reason="needs the type statement")
async def test_a_type_statement_with_parameters() -> None:
    scope: dict[str, Any] = {}
    exec("type Pair[K, V] = dict[str, tuple[V, K]]\ntype Page[T] = list[T]", scope)

    try:
        Report = pydantic.create_model(
            "Report", pages=(scope["Page"][Address], []), pairs=(scope["Pair"][int, Address], {})
        )
    except pydantic.errors.PydanticSchemaGenerationError:
        return pytest.skip("this Pydantic refuses a type statement with parameters")
    value = Report(pages=[HOME], pairs={"a": (HOME, 1)})
    assert await _again(Report, value) == value


class Pair(NamedTuple):
    home: Address
    count: int


class Holder(pydantic.BaseModel):
    pair: Pair
    pairs: list[Pair] = []
    either: Union[Pair, int, None] = None


PAIR = Pair(HOME, 1)


@ENCODERS
@pytest.mark.parametrize(
    "value",
    [
        Holder(pair=PAIR),
        Holder(pair=PAIR, pairs=[PAIR], either=PAIR),
    ],
)
async def test_models_in_named_tuples(value: Any, encoder: Any) -> None:
    assert await _again(Holder, value, encoder) == value


@ENCODERS
async def test_models_among_the_extra_values(encoder: Any) -> None:
    try:

        class Extras(pydantic.BaseModel, extra="allow"):
            __pydantic_extra__: Dict[str, Address]
            count: int = 0

    except pydantic.errors.PydanticSchemaGenerationError:
        pytest.skip("Pydantic 2.0 does not resolve this annotation")

    class More(Extras):
        note: str = ""

    for tp in (Extras, More):
        value = tp(count=1, x={"zipCode": "1"})
        assert await _again(tp, value, encoder) == value


@dataclasses.dataclass
class Key:
    name: str
    value: Optional[pydantic.SecretStr] = None
    home: Optional[Address] = None


class KeyDict(TypedDict):
    value: Secret


@pytest.mark.parametrize(
    ("tp", "value"),
    [
        (Key, Key("a", pydantic.SecretStr("pw"))),
        (Optional[Key], Key("a", pydantic.SecretStr("pw"))),
        (dict[str, Key], {"x": Key("a", pydantic.SecretStr("pw"))}),
        (KeyDict, {"value": Secret("pw")}),
        (pydantic.SecretStr, pydantic.SecretStr("pw")),
        (list[pydantic.SecretStr], [pydantic.SecretStr("pw")]),
        (list[Secret], [Secret("pw")]),
        (tuple[int, pydantic.SecretStr], (1, pydantic.SecretStr("pw"))),
        (Union[str, pydantic.SecretStr], pydantic.SecretStr("pw")),
        (Optional[Union[int, Secret]], Secret("pw")),
        (tuple[int, Key], (1, Key("a", pydantic.SecretStr("pw")))),
    ],
)
async def test_a_masked_secret_outside_a_model_is_a_miss(
    tp: Any, value: Any, caplog: pytest.LogCaptureFixture
) -> None:
    cache = Cache(MemoryStore(max_entries=10))
    await cache.set("k", value)
    with caplog.at_level(logging.WARNING, "lauren"):
        assert await cache.get("k", type=tp) is None
    assert len([r for r in caplog.records if "secret" in r.getMessage()]) == 1


async def test_a_dataclass_without_its_secret_is_as_before() -> None:
    """The names in it stay, as nothing in a dataclass is validated here."""
    entry = {"name": "a", "value": None, "home": {"zip_code": "1"}}
    assert await _again(Key, Key("a", None, HOME)) == Key(**entry)


async def test_a_generic_named_tuple() -> None:
    if sys.version_info < (3, 11):
        pytest.skip("needs generic named tuples")

    class Both(NamedTuple, Generic[T]):
        count: int
        item: T

    Model = pydantic.create_model("Model", both=(Both[Address], ...))
    value = Model(both=(1, HOME))
    assert await _again(Model, value) == value
