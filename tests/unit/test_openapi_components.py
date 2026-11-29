"""Component identities survive nested backend imports and many emissions."""

from __future__ import annotations

import dataclasses
import logging
from typing import Annotated, Any, Literal

import pytest

from lauren._openapi._schema import _SchemaRegistry
from lauren.validation import TypeCompiler


def _native(name: str, module: str, field: str = "id", tp: Any = int) -> type:
    cls = dataclasses.make_dataclass(name, [(field, tp)])
    cls.__module__ = module  # make_dataclass derives it from the caller on 3.12+
    return cls


def _model(backend: str, name: str, module: str, field: str, tp: Any) -> type:
    if backend == "native":
        return _native(name, module, field, tp)
    if backend == "pydantic":
        pydantic = pytest.importorskip("pydantic")
        return pydantic.create_model(name, __module__=module, **{field: (tp, ...)})
    msgspec = pytest.importorskip("msgspec")
    return msgspec.defstruct(name, [(field, tp)], module=module)


def _build(types: list[Any], **kwargs: Any) -> tuple[dict, _SchemaRegistry]:
    registry = _SchemaRegistry(TypeCompiler(), **kwargs)
    registry.reserve(types)
    document = {"roots": [registry.schema(tp) for tp in types], "components": {"schemas": registry.schemas}}
    registry.finalize(document)
    return document, registry


def _component(document: dict, schema: dict) -> dict:
    return document["components"]["schemas"][schema["$ref"].rsplit("/", 1)[1]]


def _assert_refs(document: dict) -> None:
    def visit(value: Any) -> None:
        if isinstance(value, dict):
            for key, item in value.items():
                if key == "$ref":
                    target: Any = document
                    assert item.startswith("#/components/schemas/")
                    for segment in item[2:].split("/"):
                        target = target[segment]
                    assert target
                elif key not in ("default", "examples", "example", "enum", "const"):
                    visit(item)
        elif isinstance(value, list):
            for item in value:
                visit(item)

    visit(document)


def test_same_name_classes_both_qualify_and_log(caplog: pytest.LogCaptureFixture) -> None:
    left, right = _native("User", "models_a", "id"), _native("User", "models_b", "username", str)

    with caplog.at_level(logging.INFO, logger="lauren"):
        document, _ = _build([left, right])

    assert document["roots"] == [
        {"$ref": "#/components/schemas/models_a__User"},
        {"$ref": "#/components/schemas/models_b__User"},
    ]
    assert _component(document, document["roots"][0])["properties"] == {"id": {"type": "integer"}}
    assert _component(document, document["roots"][1])["properties"] == {"username": {"type": "string"}}
    assert "qualifying colliding component name User" in caplog.text


def test_late_collisions_rewrite_already_emitted_references_without_reserve() -> None:
    registry = _SchemaRegistry(TypeCompiler())
    first = registry.schema(_native("User", "first"))
    document = {"first": {"schema": dict(first)}}
    document["second"] = {"schema": registry.schema(_native("User", "second", "email", str))}
    registry.finalize(document)

    assert first == {"$ref": "#/components/schemas/first__User"}
    assert document["first"]["schema"] == first
    assert document["second"]["schema"] == {"$ref": "#/components/schemas/second__User"}
    _assert_refs(document)


@pytest.mark.parametrize("backend", ["native", "pydantic", "msgspec"])
def test_many_separate_emissions_share_one_ownership_registry(backend: str) -> None:
    types = [_model(backend, "User", f"models_{index}", f"value_{index}", str) for index in range(12)]
    registry = _SchemaRegistry(TypeCompiler())
    roots = [registry.schema(tp) for tp in types]
    # Re-emission must neither rename a second time nor clone a component.
    repeated = registry.schema(types[0])
    document = {"roots": roots, "repeated": repeated}
    registry.finalize(document)

    assert len(registry.schemas) == 12
    assert document["repeated"] == document["roots"][0]
    for index, root in enumerate(document["roots"]):
        assert root == {"$ref": f"#/components/schemas/models_{index}__User"}
        assert set(_component(document, root)["properties"]) == {f"value_{index}"}
    _assert_refs(document)


@pytest.mark.parametrize("backend", ["pydantic", "msgspec"])
def test_lifted_backend_definitions_collide_with_native_and_each_other(backend: str) -> None:
    first = _model(backend, "User", "backend_a", "email", str)
    second = _model(backend, "User", "backend_b", "karma", int)
    left = _model(backend, "Left", "containers", "user", first)
    right = _model(backend, "Right", "containers", "user", second)
    native = _native("User", "native", "id")
    document, registry = _build([left, right, native])

    assert set(registry.schemas) == {"Left", "Right", "backend_a__User", "backend_b__User", "native__User"}
    assert registry.schemas["Left"]["properties"]["user"] == {"$ref": "#/components/schemas/backend_a__User"}
    assert registry.schemas["Right"]["properties"]["user"] == {"$ref": "#/components/schemas/backend_b__User"}
    assert set(registry.schemas["backend_a__User"]["properties"]) == {"email"}
    assert set(registry.schemas["backend_b__User"]["properties"]) == {"karma"}
    _assert_refs(document)


@pytest.mark.parametrize("backend", ["pydantic", "msgspec"])
def test_backend_can_contain_two_same_named_nested_classes(backend: str) -> None:
    first = _model(backend, "User", "nested_a", "a", int)
    second = _model(backend, "User", "nested_b", "b", str)
    pair = _model(backend, "Pair", "pairs", "users", tuple[first, second])
    document, registry = _build([pair])

    assert set(registry.schemas) == {"Pair", "nested_a__User", "nested_b__User"}
    _assert_refs(document)


def test_component_names_and_document_order_do_not_depend_on_emission_order() -> None:
    first, second = _native("User", "a"), _native("User", "b", "name", str)
    forward, _ = _build([first, second])
    reverse, _ = _build([second, first])

    assert forward["components"] == reverse["components"]
    assert list(forward["components"]["schemas"]) == ["a__User", "b__User"]
    assert forward["roots"] == list(reversed(reverse["roots"]))


def test_qualified_policy_uses_module_and_nested_qualname() -> None:
    model = _native("User", "models.users")
    model.__qualname__ = "Outer.User"
    document, _ = _build([model], component_names="qualified")

    assert document["roots"] == [{"$ref": "#/components/schemas/models__users__Outer__User"}]


def test_generated_and_qualified_names_cannot_silently_collide() -> None:
    types = [_native("User", "a"), _native("User", "b"), _native("a__User", "c")]
    document, registry = _build(types)

    assert len(registry.schemas) == 3
    assert len({root["$ref"] for root in document["roots"]}) == 3
    _assert_refs(document)


def test_dataclass_signature_is_not_a_description_but_explicit_doc_is_kept() -> None:
    @dataclasses.dataclass
    class Generated:
        value: int

    @dataclasses.dataclass
    class Explicit:
        """Public description.

        Keep this second paragraph too.
        """

        value: int

    _, registry = _build([Generated, Explicit])

    assert "description" not in registry.schemas["Generated"]
    assert (
        registry.schemas["Explicit"]["description"]
        == "Public description.\n\nKeep this second paragraph too."
    )


@pytest.mark.parametrize("backend", ["pydantic", "msgspec"])
def test_dataclass_signatures_are_suppressed_in_lifted_backend_definitions(backend: str) -> None:
    native = _native("Native", "model")
    container = _model(backend, "Container", "model", "value", native)
    _, registry = _build([container])

    assert "description" not in registry.schemas["Native"]


def test_custom_name_callback_controls_nested_types_too() -> None:
    child = _native("Child", "models")
    parent = _native("Parent", "models", "child", child)
    document, registry = _build([parent], component_names=lambda tp: "Custom-" + tp.__name__)

    assert set(registry.schemas) == {"Custom-Parent", "Custom-Child"}
    _assert_refs(document)


def test_custom_collisions_report_issues_instead_of_reusing_other_types() -> None:
    first, second = _native("First", "models"), _native("Second", "models")
    issues = []
    registry = _SchemaRegistry(
        TypeCompiler(), component_names=lambda tp: "Same", on_issue=lambda *args: issues.append(args)
    )
    document = {"first": registry.schema(first)}
    document["second"] = registry.schema(second, where={"location": "response"})
    registry.finalize(document)

    assert document["second"] == {}
    assert len(registry.schemas) == 1
    assert issues[0][0] == "component_name_conflict"
    assert issues[0][1] is second
    assert issues[0][2] == {"location": "response"}


@pytest.mark.parametrize("name", ["", "a/b", "a b", "a#b", None])
def test_invalid_custom_names_are_issues(name: Any) -> None:
    issues = []
    registry = _SchemaRegistry(
        TypeCompiler(), component_names=lambda tp: name, on_issue=lambda *args: issues.append(args)
    )

    assert registry.schema(_native("User", "models")) == {}
    assert issues[0][0] == "invalid_component_name"


def test_failing_custom_name_callable_is_an_issue() -> None:
    def fail(tp: type) -> str:
        raise ValueError("name generation failed")

    issues = []
    registry = _SchemaRegistry(
        TypeCompiler(), component_names=fail, on_issue=lambda *args: issues.append(args)
    )

    assert registry.schema(_native("User", "models")) == {}
    assert issues[0][0] == "component_name_error"
    assert issues[0][3] == "name generation failed"


def test_equal_pydantic_modes_keep_one_component() -> None:
    model = _model("pydantic", "Unchanged", "models", "value", str)
    registry = _SchemaRegistry(TypeCompiler())
    document = {"input": registry.schema(model), "output": registry.schema(model, mode="serialization")}
    registry.finalize(document)

    assert document["input"] == document["output"] == {"$ref": "#/components/schemas/Unchanged"}
    assert set(registry.schemas) == {"Unchanged"}


def test_computed_fields_split_input_and_output_and_propagate_to_parent() -> None:
    pydantic = pytest.importorskip("pydantic")

    class Value(pydantic.BaseModel):
        number: int

        @pydantic.computed_field
        @property
        def doubled(self) -> int:
            return self.number * 2

    container = _model("pydantic", "Container", "models", "value", Value)
    registry = _SchemaRegistry(TypeCompiler())
    document = {
        "input": registry.schema(container),
        "output": registry.schema(container, mode="serialization"),
    }
    registry.finalize(document)

    assert set(registry.schemas) == {"Container-Input", "Container-Output", "Value-Input", "Value-Output"}
    assert "doubled" not in registry.schemas["Value-Input"]["properties"]
    assert registry.schemas["Value-Output"]["properties"]["doubled"]["readOnly"] is True
    assert "doubled" in registry.schemas["Value-Output"]["required"]
    assert registry.schemas["Container-Input"]["properties"]["value"] == {
        "$ref": "#/components/schemas/Value-Input"
    }
    assert registry.schemas["Container-Output"]["properties"]["value"] == {
        "$ref": "#/components/schemas/Value-Output"
    }
    _assert_refs(document)


def test_pydantic_serializers_change_output_field_schema() -> None:
    pydantic = pytest.importorskip("pydantic")

    class Value(pydantic.BaseModel):
        number: int

        @pydantic.field_serializer("number")
        def serialize_number(self, value: int) -> str:
            return str(value)

    _, registry = _build([Value])

    assert registry.schemas["Value-Input"]["properties"]["number"]["type"] == "integer"
    assert registry.schemas["Value-Output"]["properties"]["number"]["type"] == "string"


def test_pydantic_adapter_mode_includes_computed_fields_and_discriminator_mappings() -> None:
    pydantic = pytest.importorskip("pydantic")

    class Cat(pydantic.BaseModel):
        kind: Literal["cat"]

        @pydantic.computed_field
        @property
        def lives(self) -> int:
            return 9

    class Dog(pydantic.BaseModel):
        kind: Literal["dog"]

    tp = Annotated[Cat | Dog, pydantic.Field(discriminator="kind")]
    registry = _SchemaRegistry(TypeCompiler())
    document = {"input": registry.schema(tp), "output": registry.schema(tp, mode="serialization")}
    registry.finalize(document)

    assert document["input"]["discriminator"]["mapping"] == {
        "cat": "#/components/schemas/Cat-Input",
        "dog": "#/components/schemas/Dog",
    }
    assert document["output"]["discriminator"]["mapping"] == {
        "cat": "#/components/schemas/Cat-Output",
        "dog": "#/components/schemas/Dog",
    }
    _assert_refs(document)


@pytest.mark.parametrize("backend", ["pydantic", "msgspec"])
def test_recursive_backend_definitions_are_objects_not_self_references(backend: str) -> None:
    if backend == "pydantic":
        pydantic = pytest.importorskip("pydantic")

        class Tree(pydantic.BaseModel):
            children: list[Tree] = []

        Tree.model_rebuild()
    else:
        msgspec = pytest.importorskip("msgspec")

        class Tree(msgspec.Struct):
            children: list[Tree] = []

        # msgspec resolves names in module globals, not the enclosing function.
        Tree.__annotations__["children"] = list[Tree]

    document, registry = _build([Tree])

    # Pydantic < 2.4 marks defaulted fields required when serializing, so the
    # registry may legitimately split the component into -Input / -Output.
    name = (
        "Tree" if "Tree" in registry.schemas else next(n for n in registry.schemas if n.startswith("Tree-"))
    )
    assert registry.schemas[name]["type"] == "object"
    assert registry.schemas[name]["properties"]["children"]["items"] == {
        "$ref": f"#/components/schemas/{name}"
    }
    _assert_refs(document)


def test_same_qualified_name_uses_stable_schema_fingerprints() -> None:
    first, second = _native("User", "same", "id"), _native("User", "same", "email", str)
    forward, _ = _build([first, second])
    reverse, _ = _build([second, first])

    assert forward["components"] == reverse["components"]
    assert forward["roots"] == list(reversed(reverse["roots"]))
    assert len(forward["components"]["schemas"]) == 2


def test_preexisting_manual_components_are_never_overwritten() -> None:
    registry = _SchemaRegistry(TypeCompiler())
    manual = {"type": "string", "description": "manual contract"}
    document = {
        "schema": registry.schema(_native("User", "models")),
        "components": {"schemas": {"User": manual}},
    }
    registry.finalize(document)
    registry.finalize(document)

    assert document["components"]["schemas"]["User"] == manual
    assert document["schema"] != {"$ref": "#/components/schemas/User"}
    assert len(registry.schemas) == 2
    assert _component(document, document["schema"])["properties"] == {"id": {"type": "integer"}}
    _assert_refs(document)


def test_custom_name_mode_suffix_collision_is_reported_and_cannot_overwrite() -> None:
    pydantic = pytest.importorskip("pydantic")

    class Value(pydantic.BaseModel):
        number: int

        @pydantic.computed_field
        @property
        def doubled(self) -> int:
            return self.number * 2

    other = _native("Value-Input", "other", "email", str)
    issues = []
    document, registry = _build(
        [Value, other],
        component_names=lambda tp: tp.__name__,
        on_issue=lambda *args: issues.append(args),
    )

    assert len(registry.schemas) == 3
    assert issues[0][0] == "component_name_conflict"
    assert set(_component(document, document["roots"][1])["properties"]) == {"email"}
    _assert_refs(document)


def test_pydantic_dataclass_adapter_uses_serialization_mode() -> None:
    pydantic = pytest.importorskip("pydantic")
    pydantic_dataclasses = pytest.importorskip("pydantic.dataclasses")

    @pydantic_dataclasses.dataclass
    class Value:
        number: int

        @pydantic.field_serializer("number")
        def serialize_number(self, value: int) -> str:
            return str(value)

    _, registry = _build([Value])

    assert registry.schemas["Value-Input"]["properties"]["number"]["type"] == "integer"
    assert registry.schemas["Value-Output"]["properties"]["number"]["type"] == "string"
    assert "description" not in registry.schemas["Value-Input"]


def test_pydantic_wire_aliases_follow_each_mode() -> None:
    pydantic = pytest.importorskip("pydantic")
    model = pydantic.create_model(
        "Aliased",
        value=(int, pydantic.Field(validation_alias="inputValue", serialization_alias="outputValue")),
    )
    _, registry = _build([model])

    assert set(registry.schemas["Aliased-Input"]["properties"]) == {"inputValue"}
    assert set(registry.schemas["Aliased-Output"]["properties"]) == {"outputValue"}


def test_ref_rewriting_does_not_rewrite_application_defaults_or_property_names() -> None:
    model = dataclasses.make_dataclass(
        "Defaults",
        [
            ("example", str, dataclasses.field(default="#/components/schemas/__lauren_schema_0")),
            ("enum", _native("Child", "models")),
        ],
        kw_only=True,
        namespace={"__module__": "models"},
    )
    document, registry = _build([model])

    assert (
        registry.schemas["Defaults"]["properties"]["example"]["default"]
        == "#/components/schemas/__lauren_schema_0"
    )
    assert registry.schemas["Defaults"]["properties"]["enum"] == {"$ref": "#/components/schemas/Child"}
    _assert_refs(document)
