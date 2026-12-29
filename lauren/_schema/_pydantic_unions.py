"""Bounded work for the unions of stdlib models that Pydantic validates. (private)

WebSocket payloads and stream items get their value from Pydantic, unless ``stdlib_models="enforce"``. For a type such
as ``A.child: A | B`` it validates each part of a value once per member and level above it, so the work doubles with
every level of nesting. Here Pydantic is asked from the inside out: which member of the union does it take for the
innermost part, then for the part around that, and so on. In each question the unions further down are replaced by the
answers there are already. The choices, and with them the result, are Pydantic's own.

This costs more than one plain validation, so it is only done for values that would need far more than one.
"""

from __future__ import annotations

import json
from collections.abc import Callable, Iterable
from contextvars import ContextVar
from typing import Any

from .._json_rules import from_json, has_strict_part
from ._nodes import _ATOMS, DiscriminatedNode, Field, Node, RefNode, TooMuchWork, UnionNode

#: Values below this are always validated in one go. A unit is an object, an array or one of their members.
SMALL = 5_000
#: Above it, how many times a part may be read on average before the unions are decided one by one.
REPEATS = 4
#: The most that deciding them one by one may cost, and how often it may read each part on average. A chain of small
#: objects never gets there: Pydantic refuses more than 255 levels.
MOST = 500_000
MOST_REPEATS = 20
#: Decoded JSON for types with a strict part follows the rules of JSON (:mod:`lauren._json_rules`), which cannot be
#: asked for a part of a value. It is validated in one go up to this, or this many reads of each part, and refused above.
MOST_STRICT = 2_000_000
MOST_STRICT_REPEATS = 32

#: Schemas around another one that reads the same value.
_WRAPPERS = {
    "nullable": "schema",
    "default": "schema",
    "custom-error": "schema",
    "function-before": "schema",
    "function-after": "schema",
    "function-wrap": "schema",
    "definitions": "schema",
    "lax-or-strict": "lax_schema",
    "json-or-python": "python_schema",
}
_FUNCTIONS = ("no-info", "with-info")
_ITEMS = ("list", "set", "frozenset", "tuple", "tuple-variable", "tuple-positional")

#: The member each union takes for each part, by the ids of both; ``None`` for a part no member takes.
_CHOSEN: ContextVar[dict[tuple[int, int], str | None]] = ContextVar("lauren_chosen_members")

#: The parts of a value that a schema reads: ``(schema, part)``. ``None`` if it does not read the value.
Reader = Callable[[Any], "Iterable[tuple[Any, Any]] | None"]


def bounded_unions(tp: Any, node: Node | None) -> PydanticUnions | None:
    """The validator for a type with unions of stdlib models that contain themselves; ``None`` for other types.

    ``node`` is the native validator of ``tp``, if there is one: it tells quickly that most types have no such union.
    """
    if node is not None and not _may_repeat(node):
        return None
    try:
        from pydantic import TypeAdapter

        adapter: TypeAdapter[Any] = TypeAdapter(tp)
        found = PydanticUnions(adapter.core_schema)
        return found if found._ours else None
    except Exception:  # noqa: BLE001 - a schema this module does not know
        return None


def _may_repeat(node: Node) -> bool:
    seen: set[int] = set()
    kinds: set[type] = set()
    todo: list[Any] = [node]
    while todo:
        item = todo.pop()
        if id(item) in seen or isinstance(item, type):
            continue
        seen.add(id(item))
        if isinstance(item, (Node, Field)):
            kinds.add(type(item))
            names = (name for cls in type(item).__mro__ for name in getattr(cls, "__slots__", ()))
            todo.extend(getattr(item, name, None) for name in names)
        elif isinstance(item, (list, tuple)):
            todo.extend(item)
        elif isinstance(item, dict):
            todo.extend(item.values())
    return RefNode in kinds and bool(kinds & {UnionNode, DiscriminatedNode})


class PydanticUnions:
    """Decides the unions in one core schema."""

    def __init__(self, core_schema: Any) -> None:
        self._root = core_schema
        self._definitions: dict[str, Any] = {}
        self._readers: dict[int, tuple[list[Reader], list[Any]]] = {}
        self._models: set[int] = set()  # what Pydantic models consist of: unions with one stay with Pydantic
        self._schemas: list[Any] = []
        seen: set[int] = set()
        todo = [core_schema]
        while todo:
            item = todo.pop()
            if isinstance(item, (list, tuple)):
                todo.extend(item)
            if not isinstance(item, dict) or id(item) in seen:
                continue
            seen.add(id(item))
            if isinstance(item.get("type"), str):
                self._schemas.append(item)
                if isinstance(item.get("ref"), str):
                    self._definitions[item["ref"]] = item
                if item["type"] == "model" or "__pydantic_validator__" in getattr(
                    item.get("cls"), "__dict__", ()
                ):
                    self._models.add(id(item))
            todo.extend(part for key, part in item.items() if key not in _NOT_SCHEMAS)
        self._strict = has_strict_part(core_schema)
        #: The unions to decide.
        self._ours = self._recursive()
        self._same = self._equal()
        self._distinct = {id(schema): schema for schema in self._schemas if id(schema) in self._same.values()}
        self._firsts: dict[int, Any] = {}
        self._decide: dict[int, Any] = {}
        self._final: Any = None
        self._plain: Any = None

    def _equal(self) -> dict[int, int]:
        """The first of the equal unions for each one: every member with a ``list[A | B]`` has its own copy."""
        same: dict[int, int] = {}
        distinct: list[tuple[Any, int]] = []
        for union in self._schemas:
            if id(union) in self._ours:
                plain = {
                    key: item
                    for key, item in union.items()
                    if key not in ("ref", "metadata", "serialization")
                }
                same[id(union)] = next((first for other, first in distinct if other == plain), id(union))
                if same[id(union)] == id(union):
                    distinct.append((plain, id(union)))
        return same

    def _recursive(self) -> set[int]:
        """The unions of stdlib models that can meet themselves again further down, in two members or more."""
        below: dict[int, set[int]] = {}

        def reach(schema: Any) -> set[int]:
            known = below.get(id(schema))
            if known is not None:
                return known
            found: set[int] = set()
            todo = [schema]
            while todo:
                item = todo.pop()
                if not isinstance(item, (dict, list, tuple)) or id(item) in found:
                    continue
                found.add(id(item))
                if not isinstance(item, dict):
                    todo.extend(item)
                    continue
                if item.get("type") == "definition-ref":
                    todo.append(self._definitions[item["schema_ref"]])
                todo.extend(part for key, part in item.items() if key not in _NOT_SCHEMAS)
            below[id(schema)] = found
            return found

        return {
            id(schema)
            for schema in self._schemas
            if schema["type"] == "union"
            and sum(id(schema) in reach(choice) for choice in _choices(schema)) > 1
            and not self._models & reach(schema)
        }

    # -- what a value costs ------------------------------------------------

    def _read(self, schema: Any) -> tuple[list[Reader], list[Any]]:
        """What reads the parts of a value given to ``schema``, and the unions it goes through."""
        known = self._readers.get(id(schema))
        if known is not None:
            return known
        readers: list[Reader] = []
        unions: list[Any] = []
        seen: set[int] = set()
        todo = [schema]
        while todo:
            item = todo.pop()
            if id(item) in seen:
                continue
            seen.add(id(item))
            kind = item["type"]
            if kind == "definition-ref":
                todo.append(self._definitions[item["schema_ref"]])
            elif kind in _WRAPPERS:
                todo.append(item[_WRAPPERS[kind]])
            elif kind == "chain":
                todo.extend(item["steps"])
            elif kind == "union":
                if id(item) in self._ours:
                    unions.append(item)
                todo.extend(_choices(item))
            elif kind == "tagged-union" and isinstance(item["discriminator"], str):
                for tag, choice in item["choices"].items():
                    while isinstance(choice, str):
                        choice = item["choices"][choice]
                    below, more = self._read(choice)
                    readers.extend(_tagged_reader(reader, item["discriminator"], tag) for reader in below)
                    unions.extend(more)
            elif kind == "tagged-union":
                todo.extend(_choices(item))
            elif kind in ("model", "model-fields"):
                pass  # their unions are not decided here, and their work is Pydantic's
            elif kind == "dataclass":
                todo.append(item["schema"])
            elif kind in ("dataclass-args", "typed-dict"):
                fields = item["fields"]
                pairs = fields.items() if isinstance(fields, dict) else ((f["name"], f) for f in fields)
                readers.append(_fields_reader([(name, field) for name, field in pairs]))
            elif kind == "call":
                todo.append(item["arguments_schema"])
            elif kind == "named-tuple":
                readers.append(_fields_reader([(f["name"], f) for f in item["fields"]], listed=True))
            elif kind == "arguments":
                readers.append(
                    _fields_reader([(a["name"], a) for a in item["arguments_schema"]], listed=True)
                )
            elif kind in _ITEMS:
                readers.append(_items_reader(item))
            elif kind == "dict":
                readers.append(_values_reader(item.get("values_schema")))
            else:  # nothing below for scalars; for a kind this module does not know, it may be anything
                nested = _nested(item)
                todo.extend(nested)
                readers.extend(_any_reader(part) for part in nested)
        self._readers[id(schema)] = readers, unions
        return readers, unions

    def costs_too_much(self, value: Any) -> bool:
        """Whether one plain validation would read the parts of ``value`` far more than once."""
        return self._plan(value, stop=True) is None

    def _plan(
        self, value: Any, *, stop: bool, most: int = SMALL, repeats: int = REPEATS
    ) -> list[tuple[Any, Any, int]] | None:
        """The unions and the parts they have to decide, from the outside in. ``None``: it costs too much to finish.

        Equal unions are read once. How many there are is counted, because Pydantic reads the part for each.
        """
        root = self._root
        level: dict[tuple[int, int], list[Any]] = {(id(root), id(value)): [root, value, 1, {id(root)}]}
        work = size = 0
        pairs: dict[tuple[int, int], tuple[Any, Any, int]] = {}
        firsts = self._firsts
        while level:
            below: dict[tuple[int, int], list[Any]] = {}
            for schema, part, times, copies in level.values():
                kind = type(part)
                if kind is not dict and kind is not list:
                    continue
                readers, unions = self._read(schema)
                if not stop:
                    for union in unions:
                        pairs[id(union), id(part)] = union, part, len(copies)
                weight = _weight(part)
                counted = weight * len(copies)
                for reader in readers:
                    read = reader(part)
                    if read is None:
                        continue
                    work += times * weight
                    size += counted
                    for inner, element in read:
                        if type(element) not in _ATOMS:
                            first = firsts.get(id(inner)) or self._first(inner)
                            entry = below.get((id(first), id(element)))
                            if entry is None:
                                entry = below[id(first), id(element)] = [first, element, 0, set()]
                            entry[2] = min(entry[2] + times, MOST)
                            entry[3].add(id(inner))
            level = below
        if stop and work > max(most, repeats * size):
            return None
        return list(pairs.values())

    # -- deciding ----------------------------------------------------------

    def validate(self, value: Any) -> Any:
        """What Pydantic makes of ``value``. Raises what it raises, though not with every issue."""
        if self._strict and from_json.get():
            return self._whole(value)
        pairs = self._plan(value, stop=False) or []
        self._check_cost(value, pairs)
        chosen: dict[tuple[int, int], str | None] = {}
        token = _CHOSEN.set(chosen)
        try:
            from pydantic import ValidationError

            for union, part, _ in reversed(pairs):
                key = self._same[id(union)], id(part)
                if key in chosen:
                    continue
                try:
                    choice, _ = self._decider(union).validate_python(part)
                except ValidationError:
                    choice = None
                chosen[key] = choice
            if self._final is None:
                self._final = self._validator(self._changed(self._root))
            return self._final.validate_python(value)
        finally:
            _CHOSEN.reset(token)

    def _whole(self, value: Any) -> Any:
        """As :func:`~lauren._json_rules.validate_decoded`, but without the list of errors: it can be endless."""
        from pydantic import ValidationError

        if self._plan(value, stop=True, most=MOST_STRICT, repeats=MOST_STRICT_REPEATS) is None:
            raise TooMuchWork
        if self._plain is None:
            from pydantic_core import SchemaValidator

            self._plain = SchemaValidator(self._root)
        try:
            text = json.dumps(value)
        except (TypeError, ValueError, RecursionError):
            return self._plain.validate_python(value)
        try:
            return self._plain.validate_json(text)
        except ValidationError as exc:
            if exc.error_count() > 1 or exc.errors()[0]["type"] != "json_invalid":
                raise
        return self._plain.validate_python(value)

    def _first(self, schema: Any) -> Any:
        """The schema to read in place of an equal one."""
        inner = schema
        while inner["type"] in ("nullable", "default"):
            inner = inner["schema"]
        first = self._distinct.get(self._same.get(id(inner), 0), schema)
        self._firsts[id(schema)] = first
        return first

    def _check_cost(self, value: Any, pairs: list[tuple[Any, Any, int]]) -> None:
        """Each decision reads all that is below the part again."""
        sizes: dict[int, int] = {}
        order, todo = [], [value]
        while todo:
            item = todo.pop()
            if type(item) in (dict, list):
                order.append(item)
                todo.extend(_parts(item))
        for item in reversed(order):
            sizes[id(item)] = _weight(item) + sum(sizes.get(id(part), 0) for part in _parts(item))
        cost = sum(sizes[id(part)] * len(union["choices"]) * copies for union, part, copies in pairs)
        size = sum(_weight(part) * len(union["choices"]) * copies for union, part, copies in pairs)
        if cost > max(MOST, MOST_REPEATS * size):
            raise TooMuchWork

    def _decider(self, union: Any) -> Any:
        """Answers ``(member, result)`` for one union."""
        known = self._decide.get(id(union))
        if known is None:
            choices = [
                {"type": "function-after", "schema": self._changed(choice), "function": _named(str(index))}
                for index, choice in enumerate(_choices(union))
            ]
            schema = {key: item for key, item in union.items() if key != "ref"} | {"choices": choices}
            known = self._decide[id(union)] = self._validator(schema)
        return known

    def _validator(self, schema: Any) -> Any:
        from pydantic_core import SchemaValidator

        definitions = [
            self._changed(definition, top=True) | {"ref": ref}
            for ref, definition in self._definitions.items()
        ]
        return SchemaValidator({"type": "definitions", "schema": schema, "definitions": definitions})

    def _changed(self, schema: Any, *, top: bool = False) -> Any:
        """A copy of ``schema`` in which every union takes the member that was chosen."""
        if isinstance(schema, (list, tuple)):
            return type(schema)(self._changed(item) for item in schema)
        if not isinstance(schema, dict):
            return schema
        if not top and isinstance(schema.get("ref"), str):
            return {"type": "definition-ref", "schema_ref": schema["ref"]}
        if schema.get("type") == "definitions":
            return self._changed(schema["schema"])
        copy = {key: item if key in _NOT_SCHEMAS else self._changed(item) for key, item in schema.items()}
        if id(schema) not in self._ours:
            return copy
        copy.pop("ref", None)
        members = {str(index): choice for index, choice in enumerate(_choices(copy))}
        return {
            "type": "tagged-union",
            "discriminator": _chooser(self._same[id(schema)]),
            "choices": {**members, "any": copy},
        }


#: Keys of a core schema that hold values and not schemas.
_NOT_SCHEMAS = frozenset(
    {"cls", "config", "default", "expected", "members", "metadata", "serialization", "ref"}
)


def _choices(union: Any) -> list[Any]:
    choices = union["choices"]
    if isinstance(choices, dict):
        return [choice for choice in choices.values() if isinstance(choice, dict)]
    return [choice[0] if isinstance(choice, tuple) else choice for choice in choices]


def _nested(schema: Any) -> list[Any]:
    """The schemas in a schema of an unknown kind."""
    found = []
    todo = [part for key, part in schema.items() if key not in _NOT_SCHEMAS]
    while todo:
        item = todo.pop()
        if isinstance(item, dict) and isinstance(item.get("type"), str) and item["type"] not in _FUNCTIONS:
            found.append(item)
        elif isinstance(item, (dict, list, tuple)):
            todo.extend(item.values() if isinstance(item, dict) else item)
    return found


def _tagged_reader(reader: Reader, key: str, tag: Any) -> Reader:
    return lambda value: reader(value) if type(value) is dict and value.get(key) == tag else None


def _any_reader(schema: Any) -> Reader:
    return lambda value: [(schema, part) for part in _parts(value)]


def _chooser(union: int) -> Callable[[Any], str | None]:
    # Scalars and parts without parts have not been decided: all members are tried, as always.
    return lambda part: _CHOSEN.get().get((union, id(part)), "any") if type(part) in (dict, list) else "any"


def _named(member: str) -> Any:
    return {"type": "no-info", "function": lambda result: (member, result)}


def _parts(value: Any) -> Iterable[Any]:
    return value.values() if type(value) is dict else value


def _weight(value: Any) -> int:
    """What reading a ``dict`` or ``list`` costs, without what is in its objects and arrays."""
    return 1 + len(value) + sum(len(part) >> 6 for part in _parts(value) if type(part) is str)


def _fields_reader(fields: list[tuple[str, Any]], *, listed: bool = False) -> Reader:
    keys = []
    for name, field in fields:
        alias = field.get("validation_alias", field.get("alias", name))
        keys.append(({name, alias} if isinstance(alias, str) else {name}, field["schema"]))

    def read(value: Any) -> Iterable[tuple[Any, Any]]:
        if type(value) is dict:
            return [(schema, value[key]) for names, schema in keys for key in names if key in value]
        return [(schema, part) for (_, schema), part in zip(keys, value)] if listed else ()

    return read


def _items_reader(schema: Any) -> Reader:
    items = schema.get("items_schema")

    def read(value: Any) -> Iterable[tuple[Any, Any]]:
        if type(value) is not list or not items:
            return ()
        if isinstance(items, dict):
            return [(items, part) for part in value]
        more = schema.get("variadic_item_index")
        rest = items[more] if more is not None else schema.get("extras_schema")
        padded = [*items, *[rest] * max(len(value) - len(items), 0)]
        return [(item, part) for item, part in zip(padded, value) if item is not None]

    return read


def _values_reader(schema: Any) -> Reader:
    return lambda value: [(schema, part) for part in value.values()] if schema and type(value) is dict else ()


__all__ = ["PydanticUnions", "TooMuchWork", "bounded_unions"]
