"""A Pydantic model's schema is generated once when input and output are certainly equal.

The models below cover what makes the two differ. For each one, a schema that counts as
equal has to *be* equal, and the documents have to be the same with and without the shortcut.
"""

from __future__ import annotations

import enum
import json
import random
import warnings
from datetime import date, datetime, timedelta
from decimal import Decimal
from pathlib import Path
from typing import Annotated, Any, Generic, List, Literal, Optional, TypeVar, Union
from uuid import UUID

import pytest

pydantic = pytest.importorskip("pydantic")

from pydantic import BaseModel, ConfigDict, Field, RootModel, TypeAdapter, create_model  # noqa: E402
from typing_extensions import TypedDict  # noqa: E402

from lauren import Json, LaurenFactory, controller, module, post  # noqa: E402
from lauren._schema import _modeless  # noqa: E402

T = TypeVar("T")
VERSION = tuple(int(part) for part in pydantic.VERSION.split(".")[:2])
verified = pytest.mark.skipif(
    not _modeless.VERIFIED[0] <= VERSION <= _modeless.VERIFIED[1],
    reason="both modes are always generated with this Pydantic",
)


class Color(enum.Enum):
    RED = "red"
    BLUE = "blue"


class Plain(BaseModel):
    """Has a description."""

    id: int
    name: str = "x"


class Computed(BaseModel):
    side: int

    @pydantic.computed_field
    @property
    def area(self) -> int:
        return self.side**2


class FieldSerializer(BaseModel):
    when: int

    @pydantic.field_serializer("when")
    def _when(self, value: int) -> str:
        return str(value)


class ModelSerializer(BaseModel):
    value: int

    @pydantic.model_serializer
    def _dump(self) -> dict[str, str]:
        return {"value": str(self.value)}


class Validators(BaseModel):
    before: int
    after: int
    plain: int
    wrap: int

    @pydantic.field_validator("before", mode="before")
    @classmethod
    def _before(cls, value: Any) -> Any:
        return value

    @pydantic.field_validator("after")
    @classmethod
    def _after(cls, value: int) -> int:
        return value

    @pydantic.field_validator("plain", mode="plain")
    @classmethod
    def _plain(cls, value: Any) -> int:
        return int(value)

    @pydantic.field_validator("wrap", mode="wrap")
    @classmethod
    def _wrap(cls, value: Any, handler: Any) -> int:
        return handler(value)


class ModelValidators(BaseModel):
    value: int

    @pydantic.model_validator(mode="before")
    @classmethod
    def _before(cls, value: Any) -> Any:
        return value

    @pydantic.model_validator(mode="after")
    def _after(self) -> Any:
        return self


class Hook(BaseModel):
    """Its schema names the mode."""

    value: int

    @classmethod
    def __get_pydantic_json_schema__(cls, core_schema: Any, handler: Any) -> Any:
        schema = handler(core_schema)
        handler.resolve_ref_schema(schema)["x-mode"] = handler.mode
        return schema


class OwnGenerator(BaseModel):
    value: int

    @classmethod
    def model_json_schema(cls, *args: Any, **kwargs: Any) -> dict[str, Any]:
        return {**super().model_json_schema(*args, **kwargs), "x-mode": kwargs["mode"]}


class ModeType:
    """A type of the user's that is described differently per mode."""

    @classmethod
    def __get_pydantic_core_schema__(cls, source: Any, handler: Any) -> Any:
        return handler(int)

    @classmethod
    def __get_pydantic_json_schema__(cls, core_schema: Any, handler: Any) -> Any:
        return {"type": "integer", "x-mode": handler.mode}


class Tree(BaseModel):
    value: int
    children: List[Tree] = []


class DefaultingTree(BaseModel):
    value: Decimal = Decimal("1.5")
    child: Optional[DefaultingTree] = None


class Box(BaseModel, Generic[T]):
    item: T
    label: str = ""


class Cat(BaseModel):
    kind: Literal["cat"]
    lives: int = 9


class Dog(BaseModel):
    kind: Literal["dog"]
    good: bool = True


class AliasedCat(BaseModel):
    kind: Literal["cat"] = Field(validation_alias="in", serialization_alias="out")


class AliasedDog(BaseModel):
    kind: Literal["dog"] = Field(validation_alias="in", serialization_alias="out")


class Movie(TypedDict, total=False):
    title: str


@pydantic.dataclasses.dataclass
class Point:
    x: int
    y: int = 0


class Ints(RootModel[List[int]]):
    pass


class RootExtra(RootModel[int]):
    # Before Pydantic 2.5 a field takes only a dict here.
    root: int = Field(
        json_schema_extra=(lambda schema: schema.update({"x-extra": 1}))
        if VERSION >= (2, 5)
        else {"x-extra": 1}
    )


CONFIGS: dict[str, dict[str, Any]] = {
    "none": {},
    "extra": {"extra": "forbid", "title": "Named", "frozen": True},
    "example": {"json_schema_extra": {"examples": [{"type": "model", "pydantic_js_functions": 5}]}},
    "function": {"json_schema_extra": lambda schema: schema.update({"x-extra": 1})},
    "alias": {"alias_generator": lambda name: name.upper(), "populate_by_name": True},
    "required": {"json_schema_serialization_defaults_required": True},
    "timedelta": {"ser_json_timedelta": "float"},
    "enum": {"use_enum_values": True},
}

FIELDS: list[tuple[Any, Any]] = [
    (int, ...),
    (int, 3),
    (str, "text"),
    (bool, False),
    (Optional[int], None),
    (float, 0.5),
    (Annotated[int, Field(ge=1, le=9, description="n")], ...),
    (Annotated[str, Field(pattern="^a", max_length=9)], "a"),
    (int, Field(3, examples=[1], json_schema_extra={"x-a": 1})),
    (int, Field(alias="both")),
    (int, Field(validation_alias="in")),
    (int, Field(serialization_alias="out")),
    (int, Field(validation_alias=pydantic.AliasChoices("one", "two"))),
    (int, Field(1, exclude=True)),
    (List[int], Field(default_factory=list)),
    (List[str], ["a"]),
    (List[Any], [{"type": "model", "cls": 1}]),
    (dict[str, int], {"type": 1, "serialization": 2}),
    (Union[int, str], ...),
    (tuple[int, str], (1, "a")),
    (set[int], {2, 1}),
    (Literal["a", "b"], "a"),
    (Color, ...),
    (Color, Color.RED),
    (date, ...),
    (datetime, datetime(2026, 1, 2)),
    (timedelta, timedelta(seconds=3)),
    (UUID, ...),
    (Decimal, ...),
    (Decimal, Decimal("1.5")),
    (bytes, b"x"),
    (Path, ...),
    (Any, None),
    (pydantic.AnyUrl, ...),
    (pydantic.SecretStr, ...),
    (pydantic.Json[List[int]], ...),
    (Annotated[int, pydantic.PlainSerializer(lambda v: str(v), return_type=str)], 1),
    (Annotated[int, pydantic.WrapSerializer(lambda v, h: str(h(v)), return_type=str)], ...),
    (Annotated[int, pydantic.BeforeValidator(lambda v: v)], ...),
    (Annotated[int, pydantic.PlainValidator(lambda v: int(v))], ...),
    (Annotated[int, pydantic.WithJsonSchema({"type": "string"}, mode="serialization")], ...),
    (Annotated[int, pydantic.WithJsonSchema({"type": "string"})], ...),
    (ModeType, ...),
    (Plain, ...),
    (Plain, Plain(id=1)),
    (Optional[Plain], None),
    (Computed, ...),
    (List[Computed], []),
    (FieldSerializer, ...),
    (ModelSerializer, ...),
    (Validators, ...),
    (ModelValidators, ...),
    (Hook, ...),
    (OwnGenerator, ...),
    (Tree, ...),
    (DefaultingTree, ...),
    (Box[int], ...),
    (Box[Plain], ...),
    (Box[Decimal], ...),
    (Annotated[Union[Cat, Dog], Field(discriminator="kind")], ...),
    (Annotated[Union[AliasedCat, AliasedDog], Field(discriminator="kind")], ...),
    (Movie, ...),
    (Point, ...),
    (Ints, ...),
    (RootExtra, ...),
]
if VERSION >= (2, 5):
    FIELDS.append((int, Field(3, json_schema_extra=lambda schema: schema.update({"x-a": 1}))))
# Names that are also keys of a core schema: a field must not be taken for one.
NAMES = ("a", "type", "cls", "ref", "default", "metadata", "schema_", "serialization", "computed_fields", "b")


def _models() -> list[Any]:
    choose = random.Random(425)
    models: list[Any] = [
        Plain, Computed, FieldSerializer, ModelSerializer, Validators, ModelValidators, Hook, OwnGenerator,
        Tree, DefaultingTree, Box[int], Box[Plain], Box[Computed], Box[Box[Decimal]], Cat, AliasedCat, Ints, RootExtra,
        RootModel[Plain], RootModel[List[Computed]], RootModel[Tree],
    ]  # fmt: skip
    for index, (annotation, default) in enumerate(FIELDS):
        models.append(create_model(f"One{index}", a=(annotation, default)))
    for index in range(240):
        config = choose.choice([CONFIGS["none"], *CONFIGS.values()])
        # Mostly simple fields, or nearly every model would hold one that makes the modes differ.
        pool = FIELDS[:8] if index % 3 == 0 else FIELDS
        fields = {name: choose.choice(pool) for name in choose.sample(NAMES, choose.randint(1, 4))}
        model = create_model(f"Many{index}", __config__=ConfigDict(**config), **fields)
        models.append(model)
        if index % 4 == 0:
            models.append(create_model(f"Outer{index}", inner=(model, ...), more=(List[model], [])))
    return models


@pytest.fixture(scope="module")
def models() -> list[Any]:
    with warnings.catch_warnings():
        warnings.simplefilter("ignore")
        return _models()


def _core_schema(model: Any) -> Any:
    return model.__pydantic_core_schema__


def _is_modeless(model: Any) -> bool:
    return _modeless.inspect_core_schema(_core_schema(model))[1] and _modeless.is_pydantics_own(
        model.model_json_schema
    )


@pytest.mark.filterwarnings("ignore")
@verified
def test_schemas_that_count_as_equal_are_equal(models):
    equal = 0
    for model in models:
        if _is_modeless(model):
            equal += 1
            accepted, written = (
                json.dumps(model.model_json_schema(mode=mode)) for mode in ("validation", "serialization")
            )
            assert accepted == written, model
    assert equal > 60  # of about 380: the comparison above is not empty


def _document(models: list[Any]) -> str:
    """Models as body and answer, alone and in a list, in an order that mixes both modes."""

    def make(index: int, model: Any) -> Any:
        async def both(self: Any, body: Any) -> Any: ...

        async def many(self: Any, body: Any) -> Any: ...

        both.__annotations__ = {"body": Json[model], "return": model}
        many.__annotations__ = {"body": Json[List[model]], "return": List[model]}
        return controller(f"/m{index}")(
            type(f"C{index}", (), {"both": post("/both")(both), "many": post("/many")(many)})
        )

    @module(controllers=[make(index, model) for index, model in enumerate(models)])
    class App: ...

    return json.dumps(LaurenFactory.create(App, openapi_url="/openapi.json").openapi())


@pytest.mark.filterwarnings("ignore")
def test_documents_are_the_same_byte_for_byte(models, monkeypatch):
    once = _document(models)
    assert len(json.loads(once)["components"]["schemas"]) > len(models)
    monkeypatch.setattr(_modeless, "VERIFIED", ((0, 0), (0, 0)))
    assert once == _document(models)


def _modes(monkeypatch: pytest.MonkeyPatch, *models: Any) -> list[str]:
    from pydantic.json_schema import GenerateJsonSchema

    modes: list[str] = []
    generate = GenerateJsonSchema.generate

    def counted(self: Any, schema: Any, mode: Any = "validation") -> Any:
        modes.append(mode)
        return generate(self, schema, mode)

    monkeypatch.setattr(GenerateJsonSchema, "generate", counted)
    _document(list(models))
    return modes


@verified
def test_an_equal_schema_is_generated_once(monkeypatch):
    assert len(_modes(monkeypatch, Plain)) == 1


@pytest.mark.parametrize("model", [Computed, FieldSerializer, Hook, OwnGenerator, DefaultingTree])
def test_any_other_schema_is_generated_for_both_modes(model, monkeypatch):
    modes = _modes(monkeypatch, model)
    assert modes.count("validation") == modes.count("serialization") > 0


def test_a_type_adapter_counts_as_pydantics_own_generator():
    class Adapter(TypeAdapter):
        def json_schema(self, **kwargs: Any) -> Any:
            return super().json_schema(**kwargs)

    assert _modeless.is_pydantics_own(TypeAdapter(List[int]).json_schema)
    assert not _modeless.is_pydantics_own(Adapter(List[int]).json_schema)


def test_an_unknown_pydantic_version_gets_both(monkeypatch):
    monkeypatch.setattr(pydantic, "VERSION", "2.99.0")
    assert not _is_modeless(Plain)
