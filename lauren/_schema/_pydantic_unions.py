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
from contextlib import suppress
from contextvars import ContextVar
from threading import RLock
from typing import Any

from .._json_rules import from_json, has_strict_part
from ._nodes import DiscriminatedNode, Field, Node, RefNode, TooMuchWork, UnionNode
from ._union_parts import Spot, parts_for

#: Values below this are always validated in one go. A unit is an object, an array or one of their members.
SMALL = 5_000
#: Above it, how many times a part may be read on average before the unions are decided one by one.
REPEATS = 4
#: From here on it is quicker to decide them part by part, where that is possible, if parts are read twice on average.
WORTH_IT = 200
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
_CHOSEN: ContextVar[dict[tuple[int, Any], str | None]] = ContextVar("lauren_chosen_members")

_NOT_COMPARED = ("ref", "metadata", "serialization")

#: Schemas below another one: their class, how many readers there have one of it, and the ``id`` of each.
Kids = tuple[int, int, frozenset[int]]


class _Group:
    """What equal schemas read."""

    __slots__ = ("copies", "unions", "keys", "items", "values", "others", "readers")

    def __init__(self, copies: frozenset[int], unions: list[Any]) -> None:
        self.copies = copies
        self.unions = unions
        self.keys: dict[str, tuple[Kids, ...]] = {}
        self.items: tuple[Kids, ...] = ()
        self.values: tuple[Kids, ...] = ()
        self.others: list[Reader] = []
        self.readers = 0


class Count:
    """What a value costs."""

    __slots__ = ("work", "size", "pairs")

    def __init__(self, work: int, size: int, pairs: list[tuple[Any, Any, int]]) -> None:
        self.work = work
        self.size = size
        #: The unions and the parts they have to decide, from the outside in, and how many equal ones there are.
        self.pairs = pairs

    def costs_too_much(self, most: int = SMALL, repeats: int = REPEATS) -> bool:
        return self.work > max(most, repeats * self.size)


def bounded_unions(tp: Any, node: Node | None) -> PydanticUnions | None:
    """The validator for a type with unions of stdlib models that contain themselves; ``None`` for other types.

    ``node`` is the native validator of ``tp``, if there is one: it tells quickly that most types have no such union.
    """
    if node is not None and not _may_repeat(node):
        return None
    try:
        from ._app_names import core_schema_of  # few apps have such a type

        found = PydanticUnions(core_schema_of(tp))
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
        self._model_of: dict[int, Any] = {}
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
                    self._model_of[id(item)] = item
            todo.extend(part for key, part in item.items() if key not in _NOT_SCHEMAS)
        self._strict = has_strict_part(core_schema)
        #: The unions to decide.
        self._ours = self._recursive()
        #: Whether the unions have models of Pydantic beside them. Those were never limited, so nothing is refused for
        #: its cost, and what :attr:`parts` cannot decide is left to Pydantic.
        self.beside_models = False
        if not self._ours and self._models and not self._strict:
            self._ours = self._recursive(beside_models=True)
            self.beside_models = bool(self._ours)
        self._same = self._equal()
        self._distinct = {id(schema): schema for schema in self._schemas if id(schema) in self._same.values()}
        #: What :meth:`count` knows of the schemas: the first of each class of equal ones, and what they read.
        self._firsts: list[tuple[Any, Any]] = []
        self._classes: dict[int, int] = {}
        self._by_id: dict[int, Any] = {}
        self._groups: dict[tuple[int, frozenset[int]], _Group] = {}
        self._lock = RLock()
        self._decide: dict[int, Any] = {}
        #: Decides each part once, if this schema has nothing that needs the whole value.
        self.parts = None if self._strict or not self._ours else parts_for(core_schema, self._definitions)
        self._spots: list[tuple[int, Spot]] = []
        #: What :data:`_CHOSEN` has for each union. Those outside of all others are decided as well, if they can be.
        self._keys = dict(self._same)
        if self.parts is not None:
            keys: dict[int, int] = {}
            for schema in sorted(self._schemas, key=lambda schema: id(schema) not in self._ours):
                if schema["type"] != "union":
                    continue
                spot = self.parts.known(schema)
                if spot is not None and spot.finishes:
                    self._keys[id(schema)] = keys.setdefault(
                        spot.index, self._same.get(id(schema), id(schema))
                    )
                elif id(schema) in self._ours:
                    self.parts = None  # it is in a model, or has one
                    break
            if self.parts is not None:
                self._spots = [(key, self.parts.spots[index]) for index, key in keys.items()]
        if self.beside_models and self.parts is None:
            self._ours = set()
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

    def _recursive(self, beside_models: bool = False) -> set[int]:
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
            and not (
                any(id(schema) in reach(self._model_of[model]) for model in self._models & reach(schema))
                if beside_models
                else self._models & reach(schema)
            )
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
        return self.count(value).costs_too_much()

    def count(self, value: Any) -> Count:
        """How often Pydantic would read what, and the parts that its unions have to decide.

        Equal schemas are walked once. How many there are is counted, because Pydantic reads the part for each. Empty
        objects are all the same, so they are counted as well.
        """
        group = self._group(self._class(self._root), frozenset((id(self._root),)))
        level: dict[Any, list[Any]] = {}
        if type(value) is dict or type(value) is list:
            level[0] = [group, value, 1, 1]
        work = size = 0
        pairs: list[tuple[Any, Any, int]] = []
        while level:
            below: dict[Any, list[Any]] = {}
            for group, part, times, number in level.values():
                for union in group.unions:
                    pairs.append((union, part, len(group.copies) * number))
                weight = _weight(part)
                work += times * weight * group.readers * number
                size += weight * len(group.copies) * group.readers * number
                if type(part) is dict:
                    keys = group.keys
                    if keys:
                        for key in part if len(part) <= len(keys) else part.keys() & keys.keys():
                            for kids in keys.get(key, ()):
                                self._put(below, kids, (part[key],), times)
                    for kids in group.values:
                        self._put(below, kids, part.values(), times)
                else:
                    for kids in group.items:
                        self._put(below, kids, part, times, id(part))
                for reader in group.others:
                    read = reader(part)
                    if read is None:
                        continue
                    work += times * weight
                    size += weight * len(group.copies)
                    for inner, element in read:
                        kids = (self._class(inner), 1, frozenset((id(inner),)))
                        self._put(below, kids, (element,), times)
            for entry in below.values():
                entry[0] = self._group(*entry[0])
            level = below
        return Count(work, size, pairs)

    def _put(
        self,
        below: dict[Any, list[Any]],
        kids: Kids,
        elements: Iterable[Any],
        times: int,
        array: int | None = None,
    ) -> None:
        """Notes that ``kids`` read ``elements``. The empty ones of an array have one entry together."""
        index, each, copies = kids
        times = min(times * each, MOST)
        empty: dict[type, list[Any]] = {}
        for element in elements:
            kind = type(element)
            if kind is not dict and kind is not list:
                continue
            if array is not None and not element:
                if kind in empty:
                    empty[kind][1] += 1
                else:
                    empty[kind] = [element, 1]
                continue
            key = (index, id(element))
            entry = below.get(key)
            if entry is None:
                below[key] = [(index, copies), element, times, 1]
            else:
                entry[2] = min(entry[2] + times, MOST)
                if not copies <= entry[0][1]:
                    entry[0] = (index, entry[0][1] | copies)
        for kind, (element, number) in empty.items():
            entry = below.get((index, kind, array))
            if entry is None:
                below[index, kind, array] = [(index, copies), element, times, number]
            else:
                entry[0] = (index, entry[0][1] | copies)
                entry[2] = min(entry[2] + times, MOST)

    def _class(self, schema: Any) -> int:
        """The number of a schema; equal ones have the same."""
        known = self._classes.get(id(schema))
        if known is not None:
            return known
        with self._lock:
            return self._new_class(schema)

    def _new_class(self, schema: Any) -> int:
        inner = schema
        while inner["type"] in ("nullable", "default"):
            inner = inner["schema"]
        first = self._distinct.get(self._same.get(id(inner), 0))
        if first is not None:
            schema_of = first
            plain: Any = id(first)
        else:
            schema_of = schema
            whole = any(reader.other for reader in self._read(schema)[0])
            plain = id(schema) if whole else {k: v for k, v in schema.items() if k not in _NOT_COMPARED}
        for number, (other, _) in enumerate(self._firsts):
            if type(other) is type(plain) and other == plain:
                break
        else:
            number = len(self._firsts)
            self._firsts.append((plain, schema_of))
        self._classes[id(schema)] = number
        self._by_id[id(schema)] = schema
        return number

    def _group(self, index: int, copies: frozenset[int]) -> _Group:
        """What the equal schemas ``copies`` read together."""
        known = self._groups.get((index, copies))
        if known is not None:
            return known
        first = self._firsts[index][1]
        readers, unions = self._read(first)
        made = _Group(copies, unions)
        # Of equal unions only the first is read: their members are the same objects.
        same = [readers] if id(first) in self._same else [self._read(self._by_id[one])[0] for one in copies]
        for name in ("keys", "items", "values"):
            found: dict[Any, dict[int, list[Any]]] = {}
            for one in same:
                for reader in one:
                    for key, inner in getattr(reader, name):
                        entry = found.setdefault(key, {}).setdefault(self._class(inner), [0, set()])
                        entry[0] += 1
                        entry[1].add(id(inner))
            kids = {
                key: tuple(
                    (number, times // len(same), frozenset(ids)) for number, (times, ids) in one.items()
                )
                for key, one in found.items()
            }
            setattr(made, name, kids if name == "keys" else kids.get(None, ()))
        made.others = [reader for reader in readers if reader.other]
        made.readers = len(readers) - len(made.others)
        self._groups[index, copies] = made
        return made

    # -- deciding ----------------------------------------------------------

    def validate(self, value: Any, count: Count | None = None, *, by_parts: bool = False) -> Any:
        """What Pydantic makes of ``value``. Raises what it raises, though not with every issue.

        With ``by_parts`` it raises ``KeyError`` if it cannot decide each part once.
        """
        if self._strict and from_json.get():
            return self._whole(value)
        pairs = (count or self.count(value)).pairs
        if not self.beside_models:
            self._check_cost(value, pairs)
        chosen: dict[tuple[int, Any], str | None] = {}
        if self.parts is not None:
            with suppress(*(() if by_parts else (KeyError,))):
                run = self.parts.decide(value)
                for union, spot in self._spots:
                    for part, made in run.done[spot.index].items():
                        chosen[union, part] = None if made is None else str(made[3])
                pairs = []
            if pairs and self.beside_models:
                return self._as_it_is().validate_python(value)
        token = _CHOSEN.set(chosen)
        try:
            from pydantic import ValidationError

            for union, part, _ in reversed(pairs):
                key = self._same[id(union)], id(part) if part else type(part)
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

    def _as_it_is(self) -> Any:
        if self._plain is None:
            from pydantic_core import SchemaValidator

            self._plain = SchemaValidator(self._root)
        return self._plain

    def _whole(self, value: Any) -> Any:
        """As :func:`~lauren._json_rules.validate_decoded`, but without the list of errors: it can be endless."""
        from pydantic import ValidationError

        if self.count(value).costs_too_much(MOST_STRICT, MOST_STRICT_REPEATS):
            raise TooMuchWork
        self._as_it_is()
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
        if id(schema) not in self._keys:
            return copy
        copy.pop("ref", None)
        members = {str(index): choice for index, choice in enumerate(_choices(copy))}
        return {
            "type": "tagged-union",
            "discriminator": _chooser(self._keys[id(schema)]),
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


class Reader:
    """The parts of a value that a schema reads, by key, as items or as values, or as ``other`` gives them."""

    __slots__ = ("keys", "items", "values", "other")

    def __init__(
        self,
        keys: Iterable[tuple[str, Any]] = (),
        items: Any = None,
        values: Any = None,
        other: Callable[[Any], Iterable[tuple[Any, Any]] | None] | None = None,
    ) -> None:
        self.keys = tuple(keys)
        self.items = () if items is None else ((None, items),)
        self.values = () if values is None else ((None, values),)
        self.other = other

    def __call__(self, value: Any) -> Iterable[tuple[Any, Any]] | None:
        if self.other is not None:
            return self.other(value)
        if type(value) is dict:
            found = [(schema, value[key]) for key, schema in self.keys if key in value]
            return found + [(schema, part) for _, schema in self.values for part in value.values()]
        if type(value) is list:
            return [(schema, part) for _, schema in self.items for part in value]
        return ()


def _tagged_reader(reader: Reader, key: str, tag: Any) -> Reader:
    return Reader(
        other=lambda value: reader(value) if type(value) is dict and value.get(key) == tag else None
    )


def _any_reader(schema: Any) -> Reader:
    return Reader(other=lambda value: [(schema, part) for part in _parts(value)])


def _chooser(union: int) -> Callable[[Any], str | None]:
    # Scalars and parts without parts have not been decided: all members are tried, as always.
    def choose(part: Any) -> str | None:
        if type(part) not in (dict, list):
            return "any"
        return _CHOSEN.get().get((union, id(part) if part else type(part)), "any")

    return choose


def _named(member: str) -> Any:
    return {"type": "no-info", "function": lambda result: (member, result)}


def _parts(value: Any) -> Iterable[Any]:
    return value.values() if type(value) is dict else value


def _weight(value: Any) -> int:
    """What reading a ``dict`` or ``list`` costs, without what is in its objects and arrays."""
    return 1 + len(value) + sum(len(part) >> 6 for part in _parts(value) if type(part) is str)


def _fields_reader(fields: list[tuple[str, Any]], *, listed: bool = False) -> Reader:
    keys: list[tuple[str, Any]] = []
    for name, field in fields:
        alias = field.get("validation_alias", field.get("alias", name))
        keys.extend((key, field["schema"]) for key in ({name, alias} if isinstance(alias, str) else {name}))
    by_key = Reader(keys)
    if not listed:
        return by_key
    schemas = [field["schema"] for _, field in fields]
    return Reader(other=lambda value: by_key(value) if type(value) is dict else list(zip(schemas, value)))


def _items_reader(schema: Any) -> Reader:
    items = schema.get("items_schema")
    if not items or isinstance(items, dict):
        return Reader(items=items or None)

    def read(value: Any) -> Iterable[tuple[Any, Any]]:
        if type(value) is not list:
            return ()
        more = schema.get("variadic_item_index")
        rest = items[more] if more is not None else schema.get("extras_schema")
        padded = [*items, *[rest] * max(len(value) - len(items), 0)]
        return [(item, part) for item, part in zip(padded, value) if item is not None]

    return Reader(other=read)


def _values_reader(schema: Any) -> Reader:
    return Reader(values=schema or None)


__all__ = ["Count", "PydanticUnions", "TooMuchWork", "bounded_unions"]
