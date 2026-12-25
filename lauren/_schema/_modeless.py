"""Which Pydantic schemas are the same for input and output (private).

Pydantic generates a JSON Schema for one *mode*: what a type accepts (``"validation"``) or
what it is written as (``"serialization"``). An OpenAPI document needs both, to split a model
whose two schemas differ, but for most models they are equal and the second run is wasted.

A schema counts as equal only when everything its core schema is made of is known not to
depend on the mode. The lists below name what was checked in the source of the Pydantic
versions in ``VERIFIED``; anything else is generated twice. The check is one walk over the
core schema, which has to be walked anyway to find the classes of its definitions.
"""

from __future__ import annotations

from typing import Any

#: The Pydantic versions (inclusive) whose generator was checked. ``tests/unit/test_schema_modeless.py``
#: compares both modes for many models: extend the range when it passes with a newer version.
VERIFIED = ((2, 11), (2, 14))

#: Core schema types whose JSON Schema method never asks for the mode, given what is refused below.
#: Among those left out: ``decimal``, ``json``, ``chain``, ``function-plain``, ``dataclass``, ``typed-dict``.
_MODELESS_TYPES = frozenset(
    {
        "any",
        "none",
        "bool",
        "int",
        "float",
        "str",
        "date",
        "time",
        "datetime",
        "timedelta",
        "uuid",
        "literal",
        "enum",
        "url",
        "list",
        "tuple",
        "set",
        "frozenset",
        "dict",
        "nullable",
        "default",
        "union",
        "tagged-union",
        "function-after",
        "function-before",
        "function-wrap",
        "model",
        "model-fields",
        "model-field",
        "definitions",
        "definition-ref",
    }
)

#: Keys whose presence, with a true value, makes the modes differ or runs code of the user's.
_MODE_KEYS = (
    "serialization",
    "serialization_exclude",
    "serialization_exclude_if",
    "computed_fields",
    "json_schema_input_schema",
)

#: ``model_config`` settings that say nothing about the mode. Unknown ones are refused.
_MODELESS_CONFIG = frozenset(
    {
        "title",
        "extra",
        "json_schema_extra",  # unless it is a function
        "frozen",
        "strict",
        "from_attributes",
        "populate_by_name",
        "alias_generator",  # its result is compared, field by field
        "arbitrary_types_allowed",
        "validate_default",
        "validate_assignment",
        "revalidate_instances",
        "use_enum_values",
        "use_attribute_docstrings",
        "protected_namespaces",
        "hide_input_in_errors",
        "str_strip_whitespace",
        "str_to_lower",
        "str_to_upper",
        "str_min_length",
        "str_max_length",
    }
)

_SCALARS = (type(None), str, int, float, bool)


def inspect_core_schema(core_schema: Any) -> tuple[dict[str, Any], bool]:
    """``(classes by core reference, the JSON Schema is certainly the same in both modes)``."""
    classes: dict[str, Any] = {}
    modeless = isinstance(core_schema, dict) and _verified()  # else a class that is not complete yet
    seen: set[int] = set()

    def walk(value: Any) -> None:
        nonlocal modeless
        if id(value) in seen:
            return
        seen.add(id(value))
        if isinstance(value, dict):
            cls = value.get("cls")
            if isinstance(cls, type) and isinstance(value.get("ref"), str):
                classes[value["ref"]] = cls
            # Not only core schemas come by here (also defaults, metadata), which can only refuse more.
            modeless = modeless and _is_modeless(value)
            for item in value.values():
                if isinstance(item, (dict, list, tuple)):
                    walk(item)
        else:
            for item in value:
                if isinstance(item, (dict, list, tuple)):
                    walk(item)

    if isinstance(core_schema, (dict, list, tuple)):
        walk(core_schema)
    return classes, modeless


def is_pydantics_own(generate: Any) -> bool:
    """Whether ``generate`` is Pydantic's method, not one a model overrides."""
    from pydantic import BaseModel, TypeAdapter

    function = getattr(generate, "__func__", None)
    return function in (BaseModel.model_json_schema.__func__, TypeAdapter.json_schema)  # type: ignore[attr-defined]


def _verified() -> bool:
    from pydantic import VERSION

    major, minor = VERSION.split(".")[:2]
    return VERIFIED[0] <= (int(major), int(minor)) <= VERIFIED[1]


def _is_modeless(node: dict[str, Any]) -> bool:
    kind = node.get("type")
    if isinstance(kind, str):
        if kind not in _MODELESS_TYPES:
            return False
        if kind == "model" and not _is_modeless_model(node.get("cls")):
            return False
        if kind == "default" and not _is_plain(node.get("default")):
            return False  # it may be written by a serializer of its own
    for key in _MODE_KEYS:
        if node.get(key):
            return False
    if node.get("validation_alias") != node.get("serialization_alias"):
        return False
    if callable(node.get("pydantic_js_extra")):
        return False
    for key in ("pydantic_js_functions", "pydantic_js_annotation_functions"):
        functions = node.get(key)
        if functions and not (isinstance(functions, list) and all(map(_is_modeless_function, functions))):
            return False
    return True


def _is_modeless_model(cls: Any) -> bool:
    from pydantic import BaseModel

    if not (isinstance(cls, type) and issubclass(cls, BaseModel)):
        return False
    config = cls.model_config
    if not _MODELESS_CONFIG.issuperset(config) or callable(config.get("json_schema_extra")):
        return False
    return not (cls.__pydantic_root_model__ and callable(cls.model_fields["root"].json_schema_extra))


def _is_plain(default: Any) -> bool:
    if type(default) is dict:
        return all(type(item) in _SCALARS for pair in default.items() for item in pair)
    if type(default) in (list, tuple):
        return all(type(item) in _SCALARS for item in default)
    return type(default) in _SCALARS


def _is_modeless_function(function: Any) -> bool:
    """The hook every model inherits, or one Pydantic made for a standard type (an enum, a path)."""
    from pydantic import BaseModel

    if getattr(function, "__func__", None) is BaseModel.__get_pydantic_json_schema__.__func__:  # type: ignore[attr-defined]
        return True
    return getattr(function, "__module__", None) == "pydantic._internal._generate_schema"
