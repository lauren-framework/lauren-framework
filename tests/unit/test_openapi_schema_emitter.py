"""OpenAPI 3.1 schemas come from F02 nodes, not a second type translator."""

from __future__ import annotations

import dataclasses
import enum
from typing import Annotated, Any, Literal, Optional, TypedDict

import pytest

from lauren import Discriminated, OpenAPISchemaError
from lauren._openapi._schema import _SchemaRegistry
from lauren._schema._jsonschema import SchemaContext
from lauren._validation import json_schema_for
from lauren.extractors import FieldDescriptor, QueryField
from lauren.validation import Alias, Ge, TypeCompiler, ValidationPolicy, validation_config


@dataclasses.dataclass
class Item:
    id: int
    note: str | None = None


class ItemDict(TypedDict):
    id: int
    note: str | None


@dataclasses.dataclass
class Tree:
    value: int
    children: list[Tree] = dataclasses.field(default_factory=list)


class Role(enum.Enum):
    ADMIN = "admin"
    USER = "user"


@dataclasses.dataclass
class Cat:
    kind: Literal["cat"]
    lives: int


@dataclasses.dataclass
class Dog:
    kind: Literal["dog"]
    good: bool


def _emit(tp: Any, *, mode: str = "validation", node: Any = None) -> tuple[dict, dict]:
    registry = _SchemaRegistry(TypeCompiler())
    schema = registry.schema(tp, node=node, mode=mode)
    document = {"schema": schema, "components": {"schemas": registry.schemas}}
    registry.finalize(document)
    _assert_reachable(document)
    return document["schema"], document["components"]["schemas"]


def _assert_reachable(document: dict) -> None:
    def visit(value: Any) -> None:
        if isinstance(value, dict):
            assert "nullable" not in value
            for key, sub in value.items():
                if key == "$ref":
                    target: Any = document
                    assert sub.startswith("#/components/schemas/")
                    for segment in sub[2:].split("/"):
                        target = target[segment]
                    assert target
                elif key not in ("default", "example", "examples", "const", "enum"):
                    visit(sub)
        elif isinstance(value, list):
            for sub in value:
                visit(sub)

    visit(document)


@pytest.mark.parametrize("tp", [str | None, Optional[str]])
def test_scalar_nullability_uses_json_schema_types(tp: Any) -> None:
    schema, components = _emit(tp)

    assert schema == {"type": ["string", "null"]}
    assert components == {}


@pytest.mark.parametrize("tp", [Item | None, Optional[Item]])
def test_model_nullability_keeps_a_nullable_reference(tp: Any) -> None:
    schema, components = _emit(tp)

    assert schema == {"anyOf": [{"$ref": "#/components/schemas/Item"}, {"type": "null"}]}
    assert components["Item"] == {
        "type": "object",
        "title": "Item",
        "properties": {
            "id": {"type": "integer"},
            "note": {"type": ["string", "null"], "default": None},
        },
        "required": ["id"],
    }


def test_nullable_scalar_reference_keeps_anyof_even_with_a_type_sibling() -> None:
    from lauren._schema._nodes import Node

    class _ScalarRef(Node):
        def schema(self, ctx: Any) -> dict[str, Any]:
            reference = ctx.define(Role, {"type": "string", "enum": ["admin", "user"]})
            return {"anyOf": [{**reference, "type": "string"}, {"type": "null"}]}

    schema, _ = _emit(Role | None, node=_ScalarRef())

    assert schema == {
        "anyOf": [{"$ref": "#/components/schemas/Role", "type": "string"}, {"type": "null"}],
    }


@pytest.mark.parametrize("tp", [Item, ItemDict])
def test_pep604_is_emitted_inside_native_model_fields(tp: Any) -> None:
    _, components = _emit(tp)

    note = components[tp.__name__]["properties"]["note"]
    assert note["type"] == ["string", "null"]


def test_recursive_native_model_references_the_actual_root() -> None:
    schema, components = _emit(Tree)

    assert schema == {"$ref": "#/components/schemas/Tree"}
    assert components["Tree"]["properties"]["children"] == {
        "type": "array",
        "items": schema,
    }
    jsonschema = pytest.importorskip("jsonschema")
    jsonschema.Draft202012Validator({**schema, "components": {"schemas": components}}).validate(
        {"value": 1, "children": [{"value": 2, "children": []}]}
    )


@pytest.mark.parametrize(
    ("tp", "expected"),
    [
        (Literal["x"], {"const": "x", "type": "string"}),
        (Literal[1, 2], {"enum": [1, 2], "type": "integer"}),
        (Literal[False], {"const": False, "type": "boolean"}),
        (Literal[None], {"const": None, "type": "null"}),
        (Literal["x"] | None, {"anyOf": [{"const": "x", "type": "string"}, {"type": "null"}]}),
        (int | str, {"anyOf": [{"type": "integer"}, {"type": "string"}]}),
        (bytes, {"type": "string", "contentMediaType": "application/octet-stream"}),
        (Annotated[int | None, Ge(1)], {"type": ["integer", "null"], "minimum": 1}),
        (list[str | None], {"type": "array", "items": {"type": ["string", "null"]}}),
        (dict[str, int], {"type": "object", "additionalProperties": {"type": "integer"}}),
        (
            tuple[int, str],
            {
                "type": "array",
                "prefixItems": [{"type": "integer"}, {"type": "string"}],
                "minItems": 2,
                "maxItems": 2,
            },
        ),
    ],
)
def test_native_literal_union_and_container_nodes_are_authoritative(tp: Any, expected: dict) -> None:
    schema, _ = _emit(tp)

    assert schema == expected


def test_repeated_enum_uses_one_named_component() -> None:
    registry = _SchemaRegistry(TypeCompiler())
    document = {"a": registry.schema(Role), "b": registry.schema(list[Role])}
    registry.finalize(document)

    assert document["a"] == {"$ref": "#/components/schemas/Role"}
    assert document["b"] == {"type": "array", "items": document["a"]}
    assert document["components"]["schemas"] == {
        "Role": {"title": "Role", "enum": ["admin", "user"], "type": "string"},
    }


def test_native_discriminator_mapping_survives_component_relocation() -> None:
    schema, components = _emit(Discriminated[Cat | Dog, "kind"])

    assert schema == {
        "oneOf": [{"$ref": "#/components/schemas/Cat"}, {"$ref": "#/components/schemas/Dog"}],
        "discriminator": {
            "propertyName": "kind",
            "mapping": {"cat": "#/components/schemas/Cat", "dog": "#/components/schemas/Dog"},
        },
    }
    assert set(components) == {"Cat", "Dog"}


def test_compiled_node_keeps_string_flavor_and_field_constraints() -> None:
    from lauren._schema._compiler import STRING

    compiler = TypeCompiler()
    tp = Annotated[int | None, Ge(2)]
    schema, _ = _emit(tp, node=compiler.node(tp, STRING))

    assert schema == {"type": ["integer", "null"], "minimum": 2}


def test_compatibility_schema_wrapper_uses_f02_aliases_and_constraints() -> None:
    @validation_config(extra="forbid")
    @dataclasses.dataclass
    class Model:
        number: Annotated[int, Alias("value"), Ge(1)]
        note: str | None = None

    schema = json_schema_for(Model)

    assert schema["properties"]["value"] == {"type": "integer", "minimum": 1}
    assert schema["properties"]["note"] == {
        "anyOf": [{"type": "string"}, {"type": "null"}],
        "default": None,
    }
    assert schema["additionalProperties"] is False


def test_unknown_type_reports_issue_with_operation_location() -> None:
    issues = []
    registry = _SchemaRegistry(TypeCompiler(), on_issue=lambda *issue: issues.append(issue))
    where = {"route": "/items", "method": "GET", "location": "response"}

    assert registry.schema(type("Unknown", (), {}), where=where) == {}
    assert issues[0][0] == "unsupported_type"
    assert issues[0][2] == where
    assert "Unknown" in issues[0][3]


def test_missing_issue_callback_never_silently_falls_back() -> None:
    registry = _SchemaRegistry(TypeCompiler())

    with pytest.raises(OpenAPISchemaError, match="cannot compile"):
        registry.schema(type("Unknown", (), {}))


def test_bad_backend_json_schema_reports_issue_and_no_partial_components() -> None:
    pydantic = pytest.importorskip("pydantic")

    class Broken(pydantic.BaseModel):
        value: int

        @classmethod
        def __get_pydantic_json_schema__(cls, *args: Any) -> dict:
            raise ValueError("cannot describe the backend")

    issues = []
    registry = _SchemaRegistry(TypeCompiler(), on_issue=lambda *issue: issues.append(issue))

    assert registry.schema(Broken, where={"location": "body"}) == {}
    assert issues[0][0] == "schema_generation_failed"
    assert "cannot describe the backend" in issues[0][3]
    assert registry.schemas == {}


def test_legacy_schema_context_still_accepts_external_components() -> None:
    components = {"Item": {"type": "object", "description": "external"}}
    ctx = SchemaContext("#/components/schemas/{model}", components)

    assert TypeCompiler().compile(Item).node.schema(ctx) == {"$ref": "#/components/schemas/Item"}
    assert components["Item"]["description"] == "external"


def test_bad_modes_are_rejected_before_emission() -> None:
    registry = _SchemaRegistry(TypeCompiler())

    with pytest.raises(ValueError, match="schema mode"):
        registry.schema(Item, mode="not-a-mode")


def test_registry_is_owned_by_the_document_not_a_global_cache() -> None:
    first, second = _SchemaRegistry(TypeCompiler()), _SchemaRegistry(TypeCompiler())
    first.schema(Item)
    document = {"schema": second.schema(str)}
    second.finalize(document)

    assert first.schemas
    assert second.schemas == {}
    assert "components" not in document


@pytest.mark.parametrize("kind", ["dataclass", "typeddict"])
def test_native_query_model_fields_keep_deprecation_and_named_examples(kind: str) -> None:
    field_type = Annotated[
        str | None,
        QueryField(
            deprecated=True,
            examples={
                "inline": {"summary": "Inline value", "value": "old"},
                "null": {"value": None},
                "external": {"externalValue": "https://example.invalid/example.json"},
                "reference": {"$ref": "#/components/examples/Old"},
                "description_only": {"description": "No inline value"},
            },
        ),
    ]
    if kind == "dataclass":
        model = dataclasses.make_dataclass("Filters", [("query", field_type)])
    else:
        model = TypedDict("Filters", {"query": field_type})
    from lauren._schema._compiler import STRING

    compiler = TypeCompiler()
    schema, components = _emit(model, node=compiler.node(model, STRING))

    assert schema == {"$ref": "#/components/schemas/Filters"}
    assert components["Filters"]["properties"]["query"] == {
        "type": ["string", "null"],
        "deprecated": True,
        "examples": ["old", None],
    }


def test_nested_native_models_preserve_field_docs_without_changing_validation() -> None:
    class Inner(TypedDict):
        count: Annotated[int, QueryField(deprecated=True, examples=[1, 2])]

    @dataclasses.dataclass
    class Outer:
        inner: Inner

    compiler = TypeCompiler()
    compiled = compiler.compile(Outer)
    schema, components = _emit(Outer, node=compiled.node)

    assert components["Inner"]["properties"]["count"] == {
        "type": "integer",
        "deprecated": True,
        "examples": [1, 2],
    }
    assert schema == {"$ref": "#/components/schemas/Outer"}
    assert compiled.explicit is False
    assert compiled.validate({"inner": {"count": "2"}}) == Outer(inner={"count": 2})
    assert compiled.project(Outer(inner={"count": 2})) == {"inner": {"count": 2}}


@pytest.mark.parametrize("examples", [[{"id": 1}, None, "one"], ({"id": 1}, None, "one")])
def test_sequence_examples_are_direct_json_values(examples: Any) -> None:
    schema, _ = _emit(Annotated[Any, QueryField(examples=examples)])

    assert schema == {"examples": [{"id": 1}, None, "one"]}


def test_named_examples_extract_inline_value_even_when_it_is_false_or_empty() -> None:
    schema, _ = _emit(
        Annotated[
            Any,
            QueryField(
                examples={
                    "false": {"value": False},
                    "empty": {"value": {}},
                    "inline": {"value": "local", "externalValue": "https://example.invalid/remote"},
                }
            ),
        ]
    )

    assert schema == {"examples": [False, {}, "local"]}


def test_documentation_metadata_is_snapshotted_at_compilation() -> None:
    values = [{"value": "before"}]
    compiled = TypeCompiler().compile(Annotated[str, QueryField(examples=values)])
    values[0]["value"] = "after"

    assert compiled.json_schema() == {"type": "string", "examples": [{"value": "before"}]}


def test_default_deprecated_false_keeps_existing_schema_shape() -> None:
    compiled = TypeCompiler().compile(Annotated[str, QueryField()])

    assert compiled.json_schema() == {"type": "string"}
    assert compiled.explicit is False


def test_metadata_wrapped_string_union_keeps_empty_query_string() -> None:
    from lauren._schema._compiler import STRING

    tp = Annotated[str | int, QueryField(deprecated=True)] | None
    compiled = TypeCompiler().node(tp, STRING)

    assert compiled.validate("") == ""


@pytest.mark.parametrize("kind", ["dataclass", "typeddict"])
@pytest.mark.parametrize(
    "metadata",
    [
        {"deprecated": "yes"},
        {"deprecated": 1},
        {"deprecated": None},
        {"examples": "one"},
        {"examples": b"one"},
        {"examples": 1},
        {"examples": {"named": "not-an-ExampleObject"}},
        {"examples": {1: {"value": "not-a-named-key"}}},
        {"examples": [object()]},
        {"examples": [float("nan")]},
    ],
)
def test_invalid_native_field_docs_fail_with_actionable_field(kind: str, metadata: dict[str, Any]) -> None:
    from lauren._schema._compiler import LAX, CompileError

    annotation = Annotated[str, FieldDescriptor(**metadata)]
    model = (
        dataclasses.make_dataclass("Filters", [("query", annotation)])
        if kind == "dataclass"
        else TypedDict("Filters", {"query": annotation})
    )

    with pytest.raises(CompileError) as caught:
        TypeCompiler().node(model, LAX)

    assert caught.value.reason == "bad_constraint"
    assert caught.value.field == "Filters.query"
    assert "FieldDescriptor." in caught.value.message


@pytest.mark.parametrize("policy", ["legacy", "warn", "enforce"])
def test_bad_documentation_metadata_never_uses_lenient_validation_fallback(policy: str) -> None:
    from lauren import UnresolvableParameterError

    @dataclasses.dataclass
    class Filters:
        query: Annotated[str, QueryField(deprecated="yes")]

    with pytest.raises(UnresolvableParameterError) as caught:
        TypeCompiler(ValidationPolicy(stdlib_models=policy)).compile(Filters)

    assert caught.value.detail["reason"] == "bad_constraint"
    assert caught.value.detail["field"] == "Filters.query"
