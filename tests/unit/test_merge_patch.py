"""The RFC 7396 merge function, and applying a patch to instances of every model kind."""

from __future__ import annotations

import copy
import dataclasses
import datetime
import enum
import uuid
from typing import Annotated, Any, Literal, NamedTuple, NewType, NotRequired, TypedDict

import pytest

pytest.importorskip("pydantic")
import pydantic
import typing_extensions

from lauren import Discriminated, ExtractorError, MergePatch
from lauren._schema._compiler import CompileError, TypeCompiler
from lauren._schema._jsonschema import SchemaContext
from lauren._schema._merge_patch import MAX_PATCH_DEPTH, PatchCompiler, exceeds_depth, merge_patch
from lauren.validation import Alias, Ge, ValidationPolicy, validation_config

try:
    import msgspec
except ImportError:  # an optional extra: only its own cases are skipped without it
    msgspec = None  # type: ignore[assignment]

needs_msgspec = pytest.mark.skipif(msgspec is None, reason="msgspec is not installed")

#: RFC 7396, appendix A: (original, patch, result).
RFC_CASES: list[tuple[Any, Any, Any]] = [
    ({"a": "b"}, {"a": "c"}, {"a": "c"}),
    ({"a": "b"}, {"b": "c"}, {"a": "b", "b": "c"}),
    ({"a": "b"}, {"a": None}, {}),
    ({"a": "b", "b": "c"}, {"a": None}, {"b": "c"}),
    ({"a": ["b"]}, {"a": "c"}, {"a": "c"}),
    ({"a": "c"}, {"a": ["b"]}, {"a": ["b"]}),
    ({"a": {"b": "c"}}, {"a": {"b": "d", "c": None}}, {"a": {"b": "d"}}),
    ({"a": [{"b": "c"}]}, {"a": [1]}, {"a": [1]}),
    (["a", "b"], ["c", "d"], ["c", "d"]),
    ({"a": "b"}, ["c"], ["c"]),
    ({"a": "foo"}, None, None),
    ({"a": "foo"}, "bar", "bar"),
    ({"e": None}, {"a": 1}, {"e": None, "a": 1}),
    ([1, 2], {"a": "b", "c": None}, {"a": "b"}),
    ({}, {"a": {"bb": {"ccc": None}}}, {"a": {"bb": {}}}),
]


@pytest.mark.parametrize(("original", "patch", "result"), RFC_CASES)
def test_rfc_7396_appendix_a(original: Any, patch: Any, result: Any) -> None:
    before = copy.deepcopy((original, patch))
    assert merge_patch(original, patch) == result
    assert (original, patch) == before


def _patch(tp: Any, document: dict[str, Any], **policy: Any) -> MergePatch[Any]:
    target, node = PatchCompiler(TypeCompiler(ValidationPolicy(**policy))).target(tp)
    return MergePatch(node.validate(document), target)


def _issues(tp: Any, current: Any, document: dict[str, Any], **policy: Any) -> list[tuple[list[Any], str]]:
    with pytest.raises(ExtractorError) as info:
        _patch(tp, document, **policy).apply(current)
    assert info.value.status_code == 422
    return [(issue["loc"], issue["type"]) for issue in info.value.detail["issues"]]


@dataclasses.dataclass
class Holder:
    value: Any


@pytest.mark.parametrize(("original", "patch", "result"), [case for case in RFC_CASES if case[1] is not None])
def test_the_appendix_cases_hold_inside_a_model(original: Any, patch: Any, result: Any) -> None:
    current = Holder(copy.deepcopy(original))
    assert _patch(Holder, {"value": patch}).apply(current) == Holder(result)
    assert current == Holder(original)


# -- every model kind --------------------------------------------------------


@dataclasses.dataclass
class DcAddress:
    city: str
    zip: str | None = None


@dataclasses.dataclass
class DcUser:
    name: str
    age: Annotated[int, Ge(0)] = 18
    address: DcAddress | None = None
    tags: list[str] = dataclasses.field(default_factory=list)


class PdAddress(pydantic.BaseModel):
    city: str
    zip: str | None = None


class PdUser(pydantic.BaseModel):
    name: str
    age: int = pydantic.Field(18, ge=0)
    address: PdAddress | None = None
    tags: list[str] = []


if msgspec is None:
    MsAddress = MsUser = MsAliased = ArrayPoint = None
else:

    class MsAddress(msgspec.Struct):
        city: str
        zip: str | None = None

    class MsUser(msgspec.Struct):
        name: str
        age: Annotated[int, msgspec.Meta(ge=0)] = 18
        address: MsAddress | None = None
        tags: list[str] = []

    class MsAliased(msgspec.Struct, rename="camel", tag="user", forbid_unknown_fields=True):
        first_name: str
        last_name: str = ""

    class ArrayPoint(msgspec.Struct, array_like=True):
        x: int


class TdAddress(TypedDict):
    city: str
    zip: NotRequired[str | None]


class TdUser(TypedDict):
    name: str
    age: NotRequired[Annotated[int, Ge(0)]]
    address: NotRequired[TdAddress | None]
    tags: NotRequired[list[str]]


@pydantic.dataclasses.dataclass
class PdcUser:
    name: str
    age: int = pydantic.Field(18, ge=0)
    address: PdAddress | None = None
    tags: list[str] = pydantic.Field(default_factory=list)


KINDS = [
    pytest.param(DcUser, DcAddress, id="dataclass"),
    pytest.param(PdUser, PdAddress, id="pydantic"),
    pytest.param(MsUser, MsAddress, id="msgspec", marks=needs_msgspec),
    pytest.param(TdUser, TdAddress, id="typeddict"),
    pytest.param(PdcUser, PdAddress, id="pydantic-dataclass"),
]


def _user(user: Any, address: Any) -> Any:
    return user(name="Ada", age=36, address=address(city="Turin", zip="10100"), tags=["a", "b"])


def _get(value: Any, name: str) -> Any:
    return value.get(name) if isinstance(value, dict) else getattr(value, name)


@pytest.mark.parametrize(("user", "address"), KINDS)
def test_apply_merges_validates_and_leaves_the_original(user: Any, address: Any) -> None:
    current = _user(user, address)
    before = copy.deepcopy(current)
    changes = _patch(user, {"age": 37, "address": {"zip": None}, "tags": ["c"]})
    new = changes.apply(current)
    assert type(new) is type(current) and new is not current
    assert (_get(new, "name"), _get(new, "age"), _get(new, "tags")) == ("Ada", 37, ["c"])
    assert _get(_get(new, "address"), "city") == "Turin"
    assert _get(_get(new, "address"), "zip") is None
    assert current == before
    assert changes.fields_set == {"age", "address", "tags"} and changes.fields_removed == frozenset()


@pytest.mark.parametrize(("user", "address"), KINDS)
def test_null_removes_and_an_absent_member_stays(user: Any, address: Any) -> None:
    changes = _patch(user, {"age": None, "address": None})
    assert changes.fields_set == changes.fields_removed == {"age", "address"}
    new = changes.apply(_user(user, address))
    assert _get(new, "name") == "Ada" and _get(new, "tags") == ["a", "b"]
    if user is TdUser:
        assert "age" not in new and "address" not in new
    else:
        assert new.age == 18 and new.address is None


@pytest.mark.parametrize(("user", "address"), KINDS)
def test_an_object_patch_on_an_absent_member_creates_it(user: Any, address: Any) -> None:
    new = _patch(user, {"address": {"city": "Rome", "zip": None}}).apply(user(name="Ada", address=None))
    assert _get(_get(new, "address"), "city") == "Rome"


@pytest.mark.parametrize(("user", "address"), KINDS)
def test_failures_have_the_locations_of_a_json_body(user: Any, address: Any) -> None:
    current = _user(user, address)
    assert _issues(user, current, {"name": None}) == [(["body", "name"], "missing")]
    assert _issues(user, current, {"address": {"city": None}}) == [(["body", "address", "city"], "missing")]
    ((loc, _),) = _issues(user, current, {"age": -1})
    assert loc == ["body", "age"]
    ((loc, _),) = _issues(user, current, {"tags": ["ok", 5]})
    assert loc == ["body", "tags", 1]


@pytest.mark.parametrize(("user", "address"), KINDS)
def test_an_empty_patch_gives_an_equal_new_instance(user: Any, address: Any) -> None:
    current = _user(user, address)
    new = _patch(user, {}).apply(current)
    assert new == current and new is not current


@pytest.mark.parametrize("user", [DcUser, PdUser, pytest.param(MsUser, marks=needs_msgspec), TdUser])
def test_apply_refuses_another_type(user: Any) -> None:
    with pytest.raises(TypeError, match=rf"takes a {user.__name__}, got int"):
        _patch(user, {}).apply(5)


def test_the_result_is_the_declared_model_for_a_subclass_instance() -> None:
    class Stored(PdUser):
        password_hash: str

    new = _patch(PdUser, {"age": 1}).apply(Stored(name="Ada", password_hash="x"))
    assert type(new) is PdUser


# -- values that a JSON round trip would damage --------------------------------


class Account(pydantic.BaseModel):
    id: uuid.UUID = pydantic.Field(default_factory=uuid.uuid4)
    password: pydantic.SecretStr
    note: str = pydantic.Field("", exclude=True)
    seen: datetime.datetime | None = None

    @pydantic.computed_field  # type: ignore[prop-decorator]
    @property
    def label(self) -> str:
        return "x"


def test_untouched_values_survive_even_when_a_dump_would_lose_them() -> None:
    current = Account(password=pydantic.SecretStr("s3cret"), note="kept", seen=datetime.datetime(2026, 1, 2))
    new = _patch(Account, {"seen": None}).apply(current)
    assert new.password.get_secret_value() == "s3cret"
    assert (new.note, new.id, new.seen) == ("kept", current.id, None)


def test_errors_never_echo_stored_values() -> None:
    with pytest.raises(ExtractorError) as info:
        _patch(Account, {"seen": "nope"}).apply(Account(password="s3cret", note="internal"))
    assert "input" not in info.value.detail["issues"][0]


class Color(enum.Enum):
    RED = "red"


@pytest.mark.parametrize("base", ["dataclass", "pydantic", pytest.param("msgspec", marks=needs_msgspec)])
def test_typed_mapping_keys_match_their_json_form(base: str) -> None:
    key = uuid.UUID(int=1)
    annotations = {
        "by_id": dict[uuid.UUID, int],
        "by_n": dict[int, dict[str, int]],
        "by_color": dict[Color, int],
    }
    if base == "dataclass":
        model: Any = dataclasses.make_dataclass("M", list(annotations.items()))
    elif base == "pydantic":
        model = pydantic.create_model("M", **{k: (v, ...) for k, v in annotations.items()})  # type: ignore[call-overload]
    else:
        model = msgspec.defstruct("M", list(annotations.items()))
    current = model(by_id={key: 1}, by_n={1: {"a": 1, "b": 2}, 2: {}}, by_color={Color.RED: 1})
    document = {
        "by_id": {str(key): 5},
        "by_n": {"1": {"a": None}, "2": None, "3": {"c": 3}},
        "by_color": {"red": 2},
    }
    new = _patch(model, document).apply(current)
    assert new.by_id == {key: 5}
    assert new.by_n == {1: {"b": 2}, 3: {"c": 3}}
    assert new.by_color == {Color.RED: 2}


class StrictEvent(pydantic.BaseModel):
    model_config = pydantic.ConfigDict(strict=True)
    day: datetime.date
    ids: set[int] = set()
    count: int = 0


def test_strict_pydantic_models_read_json_values_with_json_rules() -> None:
    current = StrictEvent(day=datetime.date(2026, 1, 1), ids={1})
    new = _patch(StrictEvent, {"day": "2026-02-03", "ids": [2, 3]}).apply(current)
    assert new.day == datetime.date(2026, 2, 3) and new.ids == {2, 3}
    assert _issues(StrictEvent, current, {"count": "5"}) == [(["body", "count"], "int_type")]


# -- aliases -------------------------------------------------------------------


@validation_config(rename="camel")
@dataclasses.dataclass
class CamelInner:
    zip_code: str
    street_name: str = "x"


@validation_config(rename="camel")
@dataclasses.dataclass
class CamelUser:
    first_name: str
    home_address: CamelInner
    nick: Annotated[str | None, Alias("nickName")] = None


def test_native_aliases_are_the_member_names() -> None:
    current = CamelUser("Ada", CamelInner("1", "s"), "a")
    changes = _patch(CamelUser, {"nickName": None, "homeAddress": {"zipCode": "2"}, "first_name": "ignored"})
    assert changes.fields_set == {"nick", "home_address"} and changes.fields_removed == {"nick"}
    assert changes.apply(current) == CamelUser("Ada", CamelInner("2", "s"), None)
    assert _issues(CamelUser, current, {"firstName": 5}) == [(["body", "firstName"], "string_type")]


class AliasedItem(TypedDict):
    unit_price: Annotated[int, Alias("unitPrice")]


class AliasedCart(TypedDict):
    items: list[AliasedItem]
    main: AliasedItem
    note: NotRequired[str]


def test_untouched_nested_typed_dicts_are_renamed_for_the_validator() -> None:
    current: AliasedCart = {"items": [{"unit_price": 1}], "main": {"unit_price": 2}}
    new = _patch(AliasedCart, {"note": "hi", "main": {"unitPrice": 3}}).apply(current)
    assert new == {"items": [{"unit_price": 1}], "main": {"unit_price": 3}, "note": "hi"}


class PdAliased(pydantic.BaseModel):
    first_name: str = pydantic.Field(alias="firstName")
    zip_code: str = pydantic.Field(
        "0", validation_alias=pydantic.AliasChoices("zip", "postcode"), serialization_alias="z"
    )


class PdByName(PdAliased):
    model_config = pydantic.ConfigDict(populate_by_name=True)


def test_pydantic_validation_aliases_are_the_member_names() -> None:
    current = PdAliased(firstName="Ada", zip="1")
    changes = _patch(PdAliased, {"firstName": "Bob", "postcode": "2", "first_name": "no", "z": "no"})
    assert changes.fields_set == {"first_name", "zip_code"}
    new = changes.apply(current)
    assert (new.first_name, new.zip_code) == ("Bob", "2")
    assert _issues(PdAliased, current, {"firstName": None}) == [(["body", "firstName"], "missing")]
    by_name = _patch(PdByName, {"first_name": "Cy", "zip": None, "postcode": "3"})
    assert by_name.apply(PdByName(firstName="Ada")).model_dump() == {"first_name": "Cy", "zip_code": "3"}


@needs_msgspec
def test_msgspec_renames_and_tags() -> None:
    current = MsAliased("Ada", "L")
    assert _patch(MsAliased, {"firstName": "Bob"}).apply(current) == MsAliased("Bob", "L")
    assert _issues(MsAliased, current, {"first_name": "x"}) == [(["body", "first_name"], "extra_forbidden")]


def test_an_alias_path_alone_cannot_be_patched() -> None:
    class Deep(pydantic.BaseModel):
        x: int = pydantic.Field(validation_alias=pydantic.AliasPath("a", 0))

    with pytest.raises(CompileError, match="AliasPath"):
        _patch(Deep, {})


# -- unknown members -------------------------------------------------------------


def test_unknown_members_follow_the_model() -> None:
    class Open(pydantic.BaseModel):
        model_config = pydantic.ConfigDict(extra="allow")
        a: int = 0

    class Closed(pydantic.BaseModel):
        model_config = pydantic.ConfigDict(extra="forbid")
        a: int = 0

    new = _patch(Open, {"meta": {"x": None, "y": 1}, "old": None}).apply(Open(meta={"x": 1, "z": 2}, old=1))
    assert new.model_extra == {"meta": {"z": 2, "y": 1}}
    assert _issues(Closed, Closed(), {"b": 1}) == [(["body", "b"], "extra_forbidden")]
    assert _patch(Closed, {"b": None}).apply(Closed(a=2)).a == 2  # removing what is not there is no change
    assert _patch(DcUser, {"b": 1}).apply(DcUser("Ada")) == DcUser("Ada")
    assert _issues(DcUser, DcUser("Ada"), {"b": 1}, extra="forbid") == [(["body", "b"], "extra_forbidden")]


# -- unions, recursion, other shapes -------------------------------------------------


@dataclasses.dataclass
class Card:
    number: str
    cvc: str = "0"


@dataclasses.dataclass
class Cash:
    amount: int


@dataclasses.dataclass
class Wire:
    kind: Literal["wire"]
    iban: str
    memo: str = ""


@dataclasses.dataclass
class Coin:
    kind: Literal["coin"]
    amount: int


@dataclasses.dataclass
class Order:
    pay: Discriminated[Wire | Coin, "kind"]  # noqa: F821
    note: str = ""


@dataclasses.dataclass
class Either:
    pay: Card | Cash


@dataclasses.dataclass
class Tree:
    name: str
    left: Tree | None = None
    all: list[Tree] = dataclasses.field(default_factory=list)


def test_plain_unions_merge_into_the_current_member() -> None:
    assert _patch(Either, {"pay": {"cvc": "9"}}).apply(Either(Card("1"))) == Either(Card("1", "9"))
    assert _patch(Either, {"pay": {"amount": 9}}).apply(Either(Cash(1))) == Either(Cash(9))


def test_native_discriminated_unions() -> None:
    order = Order(Wire("wire", "IT1", "m"))
    assert _patch(Order, {"note": "n"}).apply(order) == Order(Wire("wire", "IT1", "m"), "n")
    assert _patch(Order, {"pay": {"memo": None}}).apply(order) == Order(Wire("wire", "IT1"))
    assert _patch(Order, {"pay": {"kind": "coin", "amount": 3}}).apply(order) == Order(Coin("coin", 3))
    assert _issues(Order, order, {"pay": {"iban": 1}}) == [(["body", "pay", "wire", "iban"], "string_type")]


def test_recursive_models() -> None:
    current = Tree("a", Tree("b", Tree("c")), [Tree("d")])
    new = _patch(Tree, {"left": {"left": {"name": "z"}}}).apply(current)
    assert new == Tree("a", Tree("b", Tree("z")), [Tree("d")])


class PdCat(pydantic.BaseModel):
    kind: Literal["cat"] = "cat"
    lives: int = 9


class PdDog(pydantic.BaseModel):
    kind: Literal["dog"] = "dog"
    name: str = "Rex"


class PdOwner(pydantic.BaseModel):
    pet: Annotated[PdCat | PdDog, pydantic.Field(discriminator="kind")]
    scores: pydantic.RootModel[dict[str, int]] = pydantic.RootModel[dict[str, int]]({})


def test_pydantic_tagged_unions_and_root_models() -> None:
    owner = PdOwner(pet=PdCat(lives=3), scores={"a": 1})
    new = _patch(PdOwner, {"pet": {"lives": 2}, "scores": {"a": None, "b": 2}}).apply(owner)
    assert new.pet == PdCat(lives=2) and new.scores.root == {"b": 2}
    assert _patch(PdOwner, {"pet": {"kind": "dog"}}).apply(owner).pet == PdDog()


class Point(NamedTuple):
    x: int
    y: int = 0


@dataclasses.dataclass
class Shape:
    at: Point
    size: tuple[int, int] = (1, 1)


def test_named_tuples_merge_and_tuples_are_replaced() -> None:
    new = _patch(Shape, {"at": {"y": 5}, "size": [2, 3]}).apply(Shape(Point(1, 2)))
    assert new == Shape(Point(1, 5), (2, 3))


@pytest.mark.parametrize(
    "tp",
    [
        int,
        dict[str, int],
        list[DcUser],
        DcUser | None,
        DcUser | Card,
        pytest.param(ArrayPoint, marks=needs_msgspec),
    ],
)
def test_only_one_object_model_can_be_the_target(tp: Any) -> None:
    with pytest.raises(CompileError) as info:
        _patch(tp, {})
    assert info.value.reason == "unsupported_type"


def test_a_required_init_var_is_refused() -> None:
    @dataclasses.dataclass
    class Seeded:
        seed: dataclasses.InitVar[int]
        value: int = 0

    with pytest.raises(CompileError, match="InitVar"):
        _patch(Seeded, {})


def test_depth_is_bounded() -> None:
    def nested(levels: int) -> Any:
        value: Any = 1
        for i in range(levels):
            value = {"a": value} if i % 2 else [value]
        return value

    assert not exceeds_depth(nested(MAX_PATCH_DEPTH), MAX_PATCH_DEPTH)
    assert exceeds_depth(nested(MAX_PATCH_DEPTH + 1), MAX_PATCH_DEPTH)


# -- plain classes that pydantic validates, and less common annotations -------


@dataclasses.dataclass
class PlainSpot:
    city: str
    zip_code: Annotated[str, pydantic.Field(alias="zip")] = "0"


class PlainPrefs(typing_extensions.TypedDict):  # what pydantic takes before Python 3.12
    theme: str
    font_size: NotRequired[Annotated[int, pydantic.Field(alias="fontSize")]]


class PdHolder(pydantic.BaseModel):
    spot: PlainSpot
    prefs: PlainPrefs
    spots: list[PlainSpot] = []


def test_plain_classes_inside_a_pydantic_model_merge_by_the_names_pydantic_reads() -> None:
    # Pydantic 2.0 ignores the alias of a stdlib dataclass field (not of a TypedDict one).
    zip_code = "zip_code" if pydantic.VERSION.startswith("2.0.") else "zip"
    current = PdHolder.model_validate(
        {
            "spot": {"city": "Turin", zip_code: "1"},
            "prefs": {"theme": "dark", "fontSize": 12},
            "spots": [{"city": "Rome", zip_code: "2"}],
        }
    )
    new = _patch(PdHolder, {"spot": {"city": "Pisa"}, "prefs": {"theme": "light"}}).apply(current)
    assert (new.spot.city, new.spot.zip_code) == ("Pisa", "1")  # the untouched member survives
    assert new.prefs == {"theme": "light", "font_size": 12}
    assert [(spot.city, spot.zip_code) for spot in new.spots] == [("Rome", "2")]
    assert _patch(PdHolder, {"spot": {zip_code: "9"}}).apply(current).spot.zip_code == "9"
    assert _patch(PdHolder, {"spot": {zip_code: None}}).apply(current).spot.zip_code == "0"


@dataclasses.dataclass
class Circle:
    kind = "circle"  # a class attribute, not a field
    radius: int


@dataclasses.dataclass
class Square:
    kind = "square"
    side: int


@dataclasses.dataclass
class Drawing:
    main: Discriminated[Circle | Square, "kind"]  # noqa: F821
    note: str = ""


def test_a_tag_that_is_not_a_field_is_kept_or_replaced() -> None:
    current = Drawing(Square(2))
    assert _patch(Drawing, {"note": "x"}).apply(current) == Drawing(Square(2), "x")
    assert _patch(Drawing, {"main": {"side": 3}}).apply(current) == Drawing(Square(3))
    switched = _patch(Drawing, {"main": {"kind": "circle", "side": None, "radius": 1}}).apply(current)
    assert switched == Drawing(Circle(1))


UserId = NewType("UserId", int)


@dataclasses.dataclass
class Mixed:
    owner: UserId
    pair: tuple[DcAddress, int]
    either: DcAddress | dict[str, DcAddress] | None = None
    scratch: dataclasses.InitVar[int] = 0


def test_new_types_fixed_tuples_and_mixed_unions() -> None:
    current = Mixed(UserId(1), (DcAddress("Turin", "1"), 2), {"home": DcAddress("Rome", "2")})
    new = _patch(Mixed, {"owner": 7}).apply(current)
    assert (new.owner, new.pair, new.either) == (7, current.pair, current.either)
    new = _patch(Mixed, {"either": {"home": {"zip": "3"}}}).apply(current)
    assert new.either == {"home": DcAddress("Rome", "3")}


class StrictInner(pydantic.BaseModel):
    model_config = pydantic.ConfigDict(strict=True)
    on: datetime.date
    n: int = 0


class StrictOuter(pydantic.BaseModel):
    model_config = pydantic.ConfigDict(strict=True)
    inner: StrictInner | None = None
    only: StrictInner


def test_a_strict_model_takes_new_nested_models_in_their_json_form() -> None:
    day = datetime.date(2026, 1, 2)
    current = StrictOuter(only=StrictInner(on=day))
    new = _patch(StrictOuter, {"inner": {"on": "2026-01-03"}, "only": {"n": 2}}).apply(current)
    assert new.inner == StrictInner(on=datetime.date(2026, 1, 3))
    assert new.only == StrictInner(on=day, n=2)


@dataclasses.dataclass
class Directory:
    people: dict[str, DcAddress]


def test_the_schema_of_a_mapping_lets_null_remove_an_entry() -> None:
    _, node = PatchCompiler(TypeCompiler(ValidationPolicy())).target(Directory)
    context = SchemaContext("#/$defs/{model}")
    node.schema(context)
    people = context.defs["DirectoryPatch"]["properties"]["people"]
    (values,) = [
        option["additionalProperties"]
        for option in people.get("anyOf", [people])
        if "additionalProperties" in option
    ]
    assert values == {"anyOf": [{"$ref": "#/$defs/DcAddressPatch"}, {"type": "null"}]}
