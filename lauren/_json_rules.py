"""Pydantic's JSON-mode rules for JSON that is already decoded (private).

JSON has no dates, UUIDs, enums, sets, tuples or bytes. ``model_validate_json`` therefore takes their JSON form even
under ``strict=True``; ``model_validate`` on the decoded document refuses it, because it cannot know where a string
came from. Code that validates a decoded JSON document sets :data:`from_json`, and Pydantic types with a strict part
then follow the JSON rules. Lax types take the same values either way and never look at it.
"""

from __future__ import annotations

import json
from collections.abc import Callable, Mapping
from contextvars import ContextVar
from typing import Any

#: The value being validated was decoded from JSON.
from_json: ContextVar[bool] = ContextVar("lauren_from_json", default=False)


class JsonRulesError(ValueError):
    """A strict type refused a JSON value; ``errors()`` is that of the ``pydantic.ValidationError``."""

    def __init__(self, exc: Any, python_exc: Any) -> None:
        super().__init__(str(exc))
        self._exc = exc
        self._python_exc = python_exc

    def errors(self, **options: Any) -> list[Any]:
        """What the JSON rules refuse, in the words of the Python rules where both refuse it for the same reason."""
        known = {}
        if self._python_exc is not None:
            known = {(e["loc"], e["type"]): e for e in self._python_exc.errors(**options)}
        return [known.get((e["loc"], e["type"]), e) for e in self._exc.errors(**options)]


def has_strict_part(schema: Any) -> bool:
    """Whether a core schema (or anything in it) is strict. Unreadable schemas count as strict."""
    seen: set[int] = set()
    todo = [schema]
    try:
        while todo:
            item = todo.pop()
            if id(item) in seen:
                continue
            seen.add(id(item))
            if isinstance(item, Mapping):  # a model with unresolved names has a mapping that is not a dict
                if item.get("strict") is True:
                    return True
                todo.extend(value for value in item.values() if isinstance(value, (Mapping, list, tuple)))
            elif isinstance(item, (list, tuple)):
                todo.extend(value for value in item if isinstance(value, (Mapping, list, tuple)))
    except Exception:  # noqa: BLE001 — a name that only resolves later
        return True
    return False


def is_strict_model(model: Any) -> bool:
    """:func:`has_strict_part` of a model class; also ``True`` while its names are not resolved."""
    try:
        return has_strict_part(model.__pydantic_core_schema__)
    except Exception:  # noqa: BLE001 — older versions raise on the attribute itself
        return True


def validate_decoded(
    value: Any, validate_python: Callable[[Any], Any], validate_json: Callable[[Any], Any]
) -> Any:
    """Validate a decoded JSON ``value`` with a strict type by the rules of JSON."""
    from pydantic import ValidationError

    try:
        text = json.dumps(value)
    except (TypeError, ValueError, RecursionError):  # a custom codec made something JSON has no form for
        return validate_python(value)
    try:
        return validate_json(text)
    except ValidationError as exc:
        refused = exc
    unreadable = refused.errors()[0]["type"] == "json_invalid"
    try:
        accepted = validate_python(value)
    except ValidationError as exc:
        if unreadable:
            raise
        raise JsonRulesError(refused, exc) from None
    if unreadable:  # Pydantic's parser has limits (nesting, lone surrogates) the decoder does not have
        return accepted
    raise JsonRulesError(refused, None)
