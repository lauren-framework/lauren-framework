"""Provider-agnostic type detection and the pre-engine validation helpers.

The native validation engine lives in :mod:`lauren._schema` (public surface:
:mod:`lauren.validation`); request parameters, WebSocket payloads and stream
items are compiled by the app's :class:`~lauren.validation.TypeCompiler`.
This module keeps the type detectors the engine and the factory share, and
:func:`validate_as` — the shallow 1.x validator that
``ValidationPolicy(stdlib_models="legacy")`` / ``"warn"`` still answer with and
that the configuration loader uses to build settings from already-coerced
values. :func:`json_schema_for` is a compatibility wrapper around the same
F02 emitter used by compiled types and the OpenAPI document registry.

Nothing here imports pydantic or msgspec to recognise their types: a class of theirs
can only exist once its library is loaded. The validators import them in their bodies.
"""

from __future__ import annotations

import dataclasses
import sys
from typing import Any, Union, get_args, get_origin

from ._json_rules import from_json, is_strict_model, validate_decoded
from .serialization import dataclass_field_names

__all__ = [
    "pydantic_installed",
    "is_pydantic_model",
    "is_msgspec_struct",
    "is_dataclass",
    "is_typeddict",
    "is_json_body_type",
    "validate_as",
    "json_schema_for",
]


# ---------------------------------------------------------------------------
# Internal helpers
# ---------------------------------------------------------------------------


def _peel_to_inner(tp: Any) -> Any:
    """Strip Optional[T] / Annotated[T, ...] wrappers, returning the inner type."""
    import types as _types
    import typing

    origin = get_origin(tp)

    # Annotated[T, ...] -> T
    if origin is typing.Annotated:
        return _peel_to_inner(get_args(tp)[0])

    # Optional[T] == Union[T, None] (typing.Union or PEP 604 types.UnionType)
    _union_types = {Union}
    _union_type = getattr(_types, "UnionType", None)
    if _union_type is not None:
        _union_types.add(_union_type)
    if origin in _union_types:
        args = [a for a in get_args(tp) if a is not type(None)]
        if len(args) == 1:
            return _peel_to_inner(args[0])

    return tp


def _raise_extractor_error(field: str, errors: list[Any]) -> None:
    from .exceptions import ExtractorError

    raise ExtractorError(
        f"Validation failed for field '{field}'",
        detail={"field": field, "errors": [str(e) for e in errors]},
    )


# ---------------------------------------------------------------------------
# Type detection
# ---------------------------------------------------------------------------


def pydantic_installed() -> bool:
    """Whether ``import pydantic`` can be expected to work, found out without importing it."""
    if "pydantic" in sys.modules:
        return sys.modules["pydantic"] is not None
    # What ``importlib.util.find_spec`` does; that module is not worth loading for one question.
    # Like the import system, pass over a finder without ``find_spec``.
    finders = [find for finder in sys.meta_path if (find := getattr(finder, "find_spec", None)) is not None]
    return any(find("pydantic", None) is not None for find in finders)


def is_pydantic_model(tp: Any) -> bool:
    """Return True if *tp* is a Pydantic v2 BaseModel subclass. Never imports pydantic."""
    # ``pydantic.main`` defines ``BaseModel``: until it is loaded there is no model. Reading
    # ``pydantic.BaseModel`` instead would load it, for apps that merely have pydantic around.
    if sys.modules.get("pydantic") is None:
        return False
    base = getattr(sys.modules.get("pydantic.main"), "BaseModel", None)
    tp = _peel_to_inner(tp)
    return base is not None and isinstance(tp, type) and issubclass(tp, base)


def is_msgspec_struct(tp: Any) -> bool:
    """Return True if *tp* is a msgspec Struct subclass, detected via attribute probe."""
    tp = _peel_to_inner(tp)
    return isinstance(tp, type) and hasattr(tp, "__struct_fields__") and hasattr(tp, "__struct_config__")


def is_dataclass(tp: Any) -> bool:
    """Return True if *tp* is a dataclass (not an instance of one)."""
    tp = _peel_to_inner(tp)
    return isinstance(tp, type) and dataclasses.is_dataclass(tp)


def is_typeddict(tp: Any) -> bool:
    """Return True if *tp* is a TypedDict class."""
    tp = _peel_to_inner(tp)
    return (
        isinstance(tp, type)
        and issubclass(tp, dict)
        and hasattr(tp, "__required_keys__")
        and hasattr(tp, "__optional_keys__")
    )


def is_json_body_type(tp: Any) -> bool:
    """Return True if *tp* is any supported structured-body type."""
    return is_pydantic_model(tp) or is_msgspec_struct(tp) or is_dataclass(tp) or is_typeddict(tp)


# ---------------------------------------------------------------------------
# Validation backends
# ---------------------------------------------------------------------------


def _validate_pydantic(tp: Any, data: dict[str, Any], field: str) -> Any:
    try:
        if from_json.get() and is_strict_model(tp):
            return validate_decoded(data, tp.model_validate, tp.model_validate_json)
        return tp.model_validate(data)
    except Exception as exc:
        try:
            errors = exc.errors()  # type: ignore[attr-defined]
        except AttributeError:
            errors = [str(exc)]
        _raise_extractor_error(field, errors)


def _validate_msgspec(tp: Any, data: dict[str, Any], field: str, *, lax: bool = False) -> Any:
    import msgspec
    import msgspec.json

    try:
        if lax:
            return msgspec.convert(data, type=tp, strict=False, dec_hook=_msgspec_passthrough)
        import json

        raw = json.dumps(data).encode()
        return msgspec.json.decode(raw, type=tp)
    except msgspec.ValidationError as exc:
        _raise_extractor_error(field, [str(exc)])


def _msgspec_passthrough(tp: Any, obj: Any) -> Any:
    """``dec_hook`` for lax conversion: accept values already of the declared type."""
    target = get_origin(tp) or tp
    if isinstance(target, type) and isinstance(obj, target):
        return obj
    raise TypeError(f"Expected `{getattr(target, '__name__', target)}`, got `{type(obj).__name__}`")


def _validate_dataclass(tp: Any, data: dict[str, Any], field: str) -> Any:
    try:
        fields = dataclass_field_names(tp)
        filtered = {k: v for k, v in data.items() if k in fields}
        return tp(**filtered)
    except (TypeError, ValueError) as exc:
        _raise_extractor_error(field, [str(exc)])


def _validate_typeddict(tp: Any, data: dict[str, Any], field: str) -> Any:
    required: frozenset[str] = getattr(tp, "__required_keys__", frozenset())
    missing = required - data.keys()
    if missing:
        _raise_extractor_error(field, [f"Missing required keys: {sorted(missing)}"])
    return data


def validator_for(tp: Any) -> Any:
    """The ``(tp, data, field)`` validator :func:`validate_as` runs for ``tp`` (already peeled), or ``None``."""
    if is_pydantic_model(tp):
        return _validate_pydantic
    if is_msgspec_struct(tp):
        return _validate_msgspec
    if is_dataclass(tp):
        return _validate_dataclass
    if is_typeddict(tp):
        return _validate_typeddict
    return None


def validate_as(tp: Any, data: dict[str, Any], *, field: str = "body", lax: bool = False) -> Any:
    """Validate *data* as *tp*, raising :class:`~lauren.exceptions.ExtractorError` on failure.

    ``lax=True`` lets values that are already typed Python objects (dates,
    paths, decimals, :class:`~lauren.config.Secret`, nested instances) through
    the msgspec backend, which otherwise round-trips *data* through JSON.
    The configuration loader uses it after coercing raw strings itself.
    """
    tp = _peel_to_inner(tp)
    validate = validator_for(tp)
    if validate is _validate_msgspec:
        return _validate_msgspec(tp, data, field, lax=lax)
    if validate is not None:
        return validate(tp, data, field)
    raise TypeError(f"Unsupported type for validation: {tp!r}")


# ---------------------------------------------------------------------------
# JSON schema generation
# ---------------------------------------------------------------------------


def json_schema_for(tp: Any) -> dict[str, Any]:
    """Generate a structured model schema through F02's compiled emitter.

    Keep the legacy inline root shape while retaining definitions needed by
    recursive and nested fields. New document builders should keep a shared
    schema registry instead of calling this compatibility helper per type.
    """
    from ._schema._compiler import TypeCompiler

    tp = _peel_to_inner(tp)
    if not is_json_body_type(tp):
        raise TypeError(f"Cannot generate JSON schema for: {tp!r}")
    schema = TypeCompiler().compile(tp).json_schema()
    definitions = schema.get("$defs", {})
    ref = schema.get("$ref", "")
    if ref.startswith("#/$defs/") and ref.removeprefix("#/$defs/") in definitions:
        return {**definitions[ref.removeprefix("#/$defs/")], "$defs": definitions}
    return schema
