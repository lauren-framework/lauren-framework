"""Which keys of a ``TypedDict`` are required, with its annotations as strings (this file's future import)."""

from __future__ import annotations

import sys
from typing import Annotated, Any, NotRequired, Required, TypedDict

import pytest

from lauren import Json, LaurenFactory, MergePatch, controller, module, post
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


REQUIRED: dict[Any, set[str]] = {
    Item: {"name"},
    Partial: {"name"},
    TotalOverPartial: {"name", "size"},
    PartialOverTotal: {"name"},
    Mixed: {"name", "size", "color"},
}
VALUES = {"name": "a", "note": "b", "size": 1, "tags": ["c"], "color": "red"}


def _client(model: Any, policy: str | None) -> TestClient:
    async def create(self: Any, body: Any) -> Any:
        return body

    create.__annotations__["body"] = Json[model]
    routes = controller("/")(type("Routes", (), {"create": post("/")(create)}))

    @module(controllers=[routes])
    class App: ...

    options = {} if policy is None else {"validation": ValidationPolicy(stdlib_models=policy)}  # type: ignore[arg-type]
    return TestClient(LaurenFactory.create(App, **options))


@pytest.mark.parametrize("policy", [None, "legacy", "warn", "enforce"])
@pytest.mark.parametrize("model", REQUIRED)
def test_a_body_needs_the_required_keys_and_no_others(model: Any, policy: str | None) -> None:
    client = _client(model, policy)
    body = {key: VALUES[key] for key in REQUIRED[model]}
    response = client.post("/", json=body)
    assert (response.status_code, response.json()) == (200, body)
    for key in body:
        response = client.post("/", json={k: v for k, v in body.items() if k != key})
        assert response.status_code == 422
        assert [issue["loc"] for issue in response.json()["error"]["detail"]["issues"]] == [["body", key]]


needs_pydantic_support = pytest.mark.skipif(
    sys.version_info < (3, 12), reason="pydantic takes typing.TypedDict from Python 3.12 on"
)


@needs_pydantic_support
@pytest.mark.parametrize("model", REQUIRED)
def test_the_compiled_type_and_its_schema_agree_with_pydantic(model: Any) -> None:
    pydantic = pytest.importorskip("pydantic")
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
    order = pydantic.create_model("Order", what=(Item | car, ...))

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
