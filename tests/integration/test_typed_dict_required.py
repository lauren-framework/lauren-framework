"""Which keys of a ``TypedDict`` are required, with its annotations as strings (this file's future import)."""

from __future__ import annotations

import gc
import sys
import weakref
from typing import Annotated, Any, NotRequired, Required, TypedDict
from urllib.parse import urlencode

import pytest

from lauren import Form, Json, LaurenFactory, MergePatch, controller, module, post
from lauren._validation import typed_dict_required_keys
from lauren.testing import TestClient
from lauren.validation import TypeCompiler, ValidationFailed, ValidationPolicy


class Item(TypedDict):
    name: str
    note: NotRequired[str]
    size: Annotated[NotRequired[int], "cm"]
    tags: NotRequired[Annotated[list[str], "short"]]


class Partial(TypedDict, total=False):
    name: Required[str]
    note: str


class TotalOverPartial(Partial):
    size: int
    tags: NotRequired[list[str]]


class PartialOverTotal(Item, total=False):
    color: str


class Mixed(TotalOverPartial, total=False):
    color: Required[str]


class Quoted(TypedDict):
    name: "str"
    note: "NotRequired[str]"
    color: Annotated["NotRequired[str]", "css"]


REQUIRED: dict[Any, set[str]] = {
    Item: {"name"},
    Partial: {"name"},
    TotalOverPartial: {"name", "size"},
    PartialOverTotal: {"name"},
    Mixed: {"name", "size", "color"},
    Quoted: {"name"},
}
try:
    import typing_extensions
except ImportError:  # it comes with pydantic
    pass
else:

    class Frozen(typing_extensions.TypedDict):
        name: typing_extensions.ReadOnly[str]
        note: typing_extensions.ReadOnly[NotRequired[str]]
        color: Annotated[typing_extensions.ReadOnly[Annotated[NotRequired[str], "css"]], "x"]

    REQUIRED[Frozen] = {"name"}
#: The other tests need no pydantic for these: lauren reads them itself.
NEEDS_PYDANTIC_2_11 = {"Item", "PartialOverTotal", "Quoted", "Frozen"}
VALUES = {"name": "a", "note": "b", "size": 1, "tags": ["c"], "color": "red"}


def _client(model: Any, policy: str | None, body: Any = Json) -> TestClient:
    async def create(self: Any, body: Any) -> Any:
        return body

    create.__annotations__["body"] = body[model]
    routes = controller("/")(type("Routes", (), {"create": post("/")(create)}))

    @module(controllers=[routes])
    class App: ...

    options = {} if policy is None else {"validation": ValidationPolicy(stdlib_models=policy)}  # type: ignore[arg-type]
    return TestClient(LaurenFactory.create(App, openapi_url="/openapi.json", **options))


def _documented(client: TestClient) -> set[str]:
    """The required keys of the body in the OpenAPI document."""
    document = client.get("/openapi.json").json()
    (content, *_) = document["paths"]["/"]["post"]["requestBody"]["content"].values()
    schema = content["schema"]
    if "$ref" in schema:
        schema = document["components"]["schemas"][schema["$ref"].rpartition("/")[2]]
    return set(schema.get("required", ()))


@pytest.mark.parametrize("policy", [None, "legacy", "warn", "enforce"])
@pytest.mark.parametrize("kind", [Json, Form])
@pytest.mark.parametrize("model", REQUIRED)
def test_a_body_needs_the_required_keys_and_no_others(model: Any, kind: Any, policy: str | None) -> None:
    client, root = _client(model, policy, kind), "body" if kind is Json else "form"
    assert _documented(client) == REQUIRED[model]

    def send(body: dict[str, Any]) -> Any:
        if kind is Json:
            return client.post("/", json=body)
        media_type = {"content-type": "application/x-www-form-urlencoded"}
        return client.post("/", content=urlencode(body).encode(), headers=media_type)

    body = {key: VALUES[key] for key in REQUIRED[model]}
    response = send(body)
    assert (response.status_code, response.json()) == (200, body)
    for key in body:
        response = send({"other": "x", **{k: v for k, v in body.items() if k != key}})
        assert response.status_code == 422
        assert [issue["loc"] for issue in response.json()["error"]["detail"]["issues"]] == [[root, key]]


def test_qualifiers_that_were_imported_in_a_function_are_known() -> None:
    """The module does not have the names that the annotation strings use."""
    import typing as t

    class Local(t.TypedDict):
        name: str
        note: t.NotRequired[Unknown]  # type: ignore[name-defined]  # noqa: F821

    class LocalPartial(t.TypedDict, total=False):
        name: t.Required[str]
        note: str

    assert typed_dict_required_keys(Local) == {"name"}
    assert typed_dict_required_keys(LocalPartial) == {"name"}


def test_looking_at_a_class_does_not_keep_it_alive() -> None:
    def look() -> weakref.ref[Any]:
        model = TypedDict("model", {"name": str})  # type: ignore[misc]
        assert typed_dict_required_keys(model) == {"name"}
        assert typed_dict_required_keys(model) is typed_dict_required_keys(model)
        return weakref.ref(model)

    seen = look()
    gc.collect()
    assert seen() is None


needs_pydantic_support = pytest.mark.skipif(
    sys.version_info < (3, 12), reason="pydantic takes typing.TypedDict from Python 3.12 on"
)


@needs_pydantic_support
@pytest.mark.parametrize("model", REQUIRED)
def test_the_compiled_type_and_its_schema_agree_with_pydantic(model: Any) -> None:
    pydantic = pytest.importorskip("pydantic")
    if model.__name__ in NEEDS_PYDANTIC_2_11 and tuple(map(int, pydantic.VERSION.split(".")[:2])) < (2, 11):
        pytest.skip("pydantic before 2.11 refuses ReadOnly, and NotRequired inside Annotated")
    compiled = TypeCompiler().compile(model)
    with pytest.raises(ValidationFailed) as info:
        compiled.validate({})
    with pytest.raises(pydantic.ValidationError) as expected:
        pydantic.TypeAdapter(model).validate_python({})
    missing = {issue.loc[-1] for issue in info.value.issues}
    assert missing == {error["loc"][-1] for error in expected.value.errors()} == REQUIRED[model]
    schema = compiled.json_schema()
    schema = schema["$defs"][model.__name__] if "$ref" in schema else schema
    assert set(schema["required"]) == REQUIRED[model]


@needs_pydantic_support
def test_a_patch_recognises_a_value_without_its_optional_keys() -> None:
    pydantic = pytest.importorskip("pydantic")
    title = Annotated[str, pydantic.Field(alias="carTitle")]
    car = TypedDict("car", {"title": title, "color": "NotRequired[str]"})  # type: ignore[misc]
    order = pydantic.create_model("Order", what=(Partial | car, ...))

    async def change(self: Any, changes: Any) -> Any:
        return changes.apply(order(what={"carTitle": "a"})).model_dump()

    change.__annotations__["changes"] = MergePatch[order]
    routes = controller("/")(type("Routes", (), {"change": post("/")(change)}))

    @module(controllers=[routes])
    class App: ...

    response = TestClient(LaurenFactory.create(App)).post("/", json={"what": {"color": "red"}})
    assert (response.status_code, response.json()) == (200, {"what": {"title": "a", "color": "red"}})


def test_a_key_whose_type_is_local_to_a_function_stays_optional() -> None:
    class Size(TypedDict):
        cm: int

    class Box(TypedDict):
        name: str
        size: NotRequired[Size]

    client = _client(Box, "legacy")
    assert client.post("/", json={"name": "a"}).status_code == 200
    assert client.post("/", json={}).status_code == 422
