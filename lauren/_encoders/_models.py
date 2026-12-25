"""Pydantic models straight to JSON bytes (private).

A returned model used to become Python data first (``model_dump(mode="json")``) and
JSON second. pydantic-core writes the same bytes in one step, except for numbers:
the encoders disagree on ``NaN`` (invalid JSON or ``null``) and on how a float is
spelled (``1e+16`` or ``1e16``). A model therefore takes the short way only when no
field of its schema can hold a float or an undeclared value, so what a client
receives never depends on the way taken.

Nothing here imports pydantic: an instance of a model proves that it is loaded.
"""

from __future__ import annotations

import functools
import sys
from typing import Any, cast

#: Core schema types whose JSON every encoder spells the same. A type that is not
#: listed (``float``, ``any``, ``is-instance``, custom serializers, whatever a
#: later pydantic adds) keeps its model on the ordinary path.
_SAME_JSON = frozenset(
    {
        "none", "bool", "int", "str", "bytes", "date", "time", "datetime", "timedelta", "decimal", "uuid", "url",
        "multi-host-url", "nullable", "union", "tagged-union", "list", "tuple", "tuple-variable",
        "tuple-positional", "set", "frozenset", "dict", "default", "chain", "lax-or-strict",
        "json-or-python", "function-before", "function-after", "function-wrap", "definitions",
        "definition-ref", "model", "model-fields", "model-field", "computed-field",
    }
)  # fmt: skip
#: Schema entries that describe no value a field can hold.
_NOT_A_FIELD = frozenset(
    {"config", "metadata", "default", "custom_error_context", "discriminator", "ref", "function"}
)

#: Model class -> (the schema it was judged by, may be written directly). A rebuilt model has
#: another schema and is judged again.
_judged: dict[Any, tuple[Any, bool]] = {}
_JUDGED_LIMIT = 1024
#: Model class -> (its schema, the serializer of a list of it).
_lists: dict[Any, tuple[Any, Any]] = {}


@functools.lru_cache(maxsize=1)
def _dump_options() -> dict[str, Any] | None:
    """``to_json`` options that follow ``model_dump()``'s defaults, or ``None`` if there are none.

    ``warnings="error"`` refuses a value that is not of its field's type (nothing checks an
    assignment by default): it could be a float, which the schema did not announce. pydantic
    knows that option since 2.7; older versions always take the ordinary path.
    """
    import pydantic

    version = tuple(int(part) for part in pydantic.VERSION.split(".")[:2])
    if version < (2, 7):
        return None
    return {"warnings": "error"} if version >= (2, 11) else {"warnings": "error", "by_alias": False}


def _same_json(schema: Any, seen: set[int]) -> bool:
    if isinstance(schema, dict):
        if id(schema) in seen:
            return True
        seen.add(id(schema))
        kind = schema.get("type")
        if kind in ("enum", "literal"):
            values = schema["members"] if kind == "enum" else schema["expected"]
            return "serialization" not in schema and all(
                isinstance(getattr(value, "value", value), (str, int, type(None))) for value in values
            )
        if kind not in _SAME_JSON or schema.get("serialization") is not None:
            return False
        if schema.get("extra_behavior") == "allow" or schema.get("extras_schema") is not None:
            return False
        config = schema.get("config")
        if config and (
            config.get("extra_fields_behavior") == "allow"
            or any(key.startswith("ser_json") for key in config)
        ):
            return False
        return all(
            _same_json(item, seen)
            for key, value in schema.items()
            if key not in _NOT_A_FIELD
            # ``fields`` and tagged ``choices`` map names the user chose to schemas.
            for item in (
                value.values() if key in ("fields", "choices") and isinstance(value, dict) else (value,)
            )
        )
    if isinstance(schema, (list, tuple)):
        return all(_same_json(item, seen) for item in schema)
    return True


def writes_same_json(schema: Any) -> bool:
    """Whether every encoder writes the values of this core schema like pydantic-core does."""
    if not isinstance(schema, dict):  # not built yet
        return False
    return _dump_options() is not None and _same_json(schema, set())


def _writes_directly(cls: Any, schema: Any) -> bool:
    base = getattr(sys.modules.get("pydantic.main"), "BaseModel", None)
    # ``model_dump`` is public API: a class that overrides it expects it to be called.
    if base is None or not issubclass(cls, base) or cls.model_dump is not base.model_dump:
        return False
    return writes_same_json(schema)


def _direct_schema(cls: Any) -> Any:
    """The core schema of ``cls`` if its instances may be written directly, else ``None``."""
    schema = getattr(cls, "__pydantic_core_schema__", None)
    known = _judged.get(cls)
    if known is None or known[0] is not schema:
        if len(_judged) >= _JUDGED_LIMIT:  # classes made at run time must not pile up
            _judged.clear()
            _lists.clear()
        known = _judged[cls] = (schema, _writes_directly(cls, schema))
    return schema if known[1] else None


def model_json(value: Any) -> bytes | None:
    """The compact JSON of ``value.model_dump(mode="json")``, or ``None`` to take the ordinary path."""
    cls: Any = type(value)
    known = _judged.get(cls)
    if known is not None and not known[1] and known[0] is cls.__pydantic_core_schema__:
        return None  # the common "no", without another call
    if _direct_schema(cls) is None:
        return None
    try:
        return cast(bytes, cls.__pydantic_serializer__.to_json(value, **cast(Any, _dump_options())))
    except Exception:  # noqa: BLE001 — the ordinary path decides what its failure means
        return None


def models_json(values: list[Any]) -> bytes | None:
    """:func:`model_json` for a list of models, all of one class, in a single call."""
    cls: Any = type(values[0])
    schema = _direct_schema(cls)
    if schema is None or any(type(value) is not cls for value in values):
        return None
    try:
        known = _lists.get(cls)
        if known is None or known[0] is not schema:
            from pydantic import TypeAdapter

            known = _lists[cls] = (schema, TypeAdapter(list[cls]).serializer)
        return cast(bytes, known[1].to_json(values, **cast(Any, _dump_options())))
    except Exception:  # noqa: BLE001 — the ordinary path decides what its failure means
        return None
