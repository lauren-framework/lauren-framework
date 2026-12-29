"""Decides the unions of a value part by part, each part once. (private)

:mod:`lauren._schema._pydantic_unions` asks Pydantic which member of a union takes a part, from the inside out. A plain
question reads everything below the part again, for every member. Here the parts below are finished already: in their
place Pydantic gets a stand-in with the finished result, which is exactly as exact and has as many fields set as the part
itself. These two are what Pydantic compares, so its choice is the same, and each part is read once per member.

This only covers what dataclasses and ``TypedDict``s without validators of Pydantic consist of, plain models without
unions of models, and versions of Pydantic that count fields (from 2.8 on). For everything else :func:`parts_for` gives ``None``.
"""

from __future__ import annotations

from contextvars import ContextVar
from functools import lru_cache
from typing import Any

EXACT, STRICT, LAX = 0, 1, 2

#: Schemas that find fields. What has none of them below is left to Pydantic as it is.
_FIELDS = frozenset(
    {
        "dataclass",
        "dataclass-args",
        "typed-dict",
        "model",
        "model-fields",
        "call",
        "arguments",
        "arguments-v3",
    }
)
#: Settings with which a field has more names than its alias.
_BY_NAME = frozenset({"populate_by_name", "validate_by_name", "validate_by_alias"})
_NOT_COMPARED = ("ref", "metadata", "serialization")

_RUN: ContextVar[Run] = ContextVar("lauren_union_parts")


class Unsupported(Exception):
    """A schema that is not decided here."""


class ChangedParts(Exception):
    """A constructor has changed the objects it got. Every member has to get its own then."""


def _after(schema: Any, function: Any) -> Any:
    return {"type": "function-after", "function": {"type": "no-info", "function": function}, "schema": schema}


def _before(schema: Any, function: Any) -> Any:
    return {
        "type": "function-before",
        "function": {"type": "no-info", "function": function},
        "schema": schema,
    }


#: A validator that is exact, strict or lax, whatever it gets.
_AS_EXACT = {
    EXACT: _before({"type": "none"}, lambda _: None),
    STRICT: _before({"type": "float"}, lambda _: 1),
    LAX: _before({"type": "int"}, lambda _: "1"),
}


def _counting(most: int) -> Any:
    """A schema that sets as many fields as the ``dict`` it gets has."""
    field = {"type": "typed-dict-field", "schema": {"type": "none"}, "required": False}
    return {"type": "typed-dict", "fields": {str(index): field for index in range(most)}}


def _is_model(schema: Any) -> bool:
    """Whether it is a model or dataclass of Pydantic, which has a validator of its own."""
    return schema["type"] == "model" or "__pydantic_validator__" in getattr(schema.get("cls"), "__dict__", ())


class Member:
    """One way to read a part: a member of a union, or the only one."""

    __slots__ = ("kind", "schema", "fields", "children", "item", "plain_list")

    def __init__(self, kind: str, schema: Any) -> None:
        self.kind = kind  #: "leaf", "fields", "model", "list", "tuple" or "dict"
        self.schema = schema  #: with stand-ins below
        self.fields: frozenset[str] = frozenset()
        self.children: tuple[tuple[str, Spot], ...] = ()
        self.item: Spot | None = None
        self.plain_list = False


class Spot:
    """A place in the schema that reads objects or arrays: a union, or a container or model outside of one."""

    __slots__ = (
        *(
            "index",
            "schema",
            "union",
            "members",
            "keys",
            "items",
            "values",
            "most",
            "dataclasses",
            "constructs",
            "finishes",
        ),
        *("_strict_last", "_strict_first", "_alone", "_schemas"),
    )

    def __init__(self, index: int, schema: Any) -> None:
        self.index = index
        self.schema = schema
        self.union = schema["type"] == "union"
        self.members: list[Member] = []
        self.keys: dict[str, tuple[Spot, ...]] = {}
        self.items: tuple[Spot, ...] = ()
        self.values: tuple[Spot, ...] = ()
        self.most = 0
        self.dataclasses = False
        #: Whether code of the app runs for a member and gets the parts below.
        self.constructs = False
        #: Whether it can be finished here. A model of Pydantic, and what has one, only leads to what can be.
        self.finishes = True
        self._strict_last: list[Any] = [None, None]
        self._strict_first: list[Any] = [None, None]
        self._alone: list[Any] = [None, None]
        self._schemas: list[Any] = [None, None]


class Run:
    """The parts of one value that are finished."""

    __slots__ = ("done", "current", "added", "kept")

    def __init__(self, spots: int) -> None:
        #: By spot and the ``id`` of the part (its type, if it is empty): ``(result, exactness, fields, member)``, or
        #: ``None`` if it is refused. ``fields`` is ``None`` if nothing below has fields.
        self.done: list[dict[Any, Any]] = [{} for _ in range(spots)]
        self.current: Any = None
        #: How many fields to add for each member of the union that is being decided.
        self.added: list[int | None] = []
        self.kept: Any = None


class Parts:
    """The spots of one core schema."""

    def __init__(self, root: Any, definitions: dict[str, Any]) -> None:
        self._definitions = definitions
        self._leaves: dict[int, bool] = {}
        self._by_id: dict[int, Spot] = {}
        self._distinct: list[tuple[Any, Spot]] = []
        self.spots: list[Spot] = []
        self.root = self.spot(root)
        changed = True
        while changed:
            changed = False
            for spot in self.spots:
                below = [child for member in spot.members for _, child in member.children]
                below += [member.item for member in spot.members if member.item is not None]
                if spot.finishes and not all(child.finishes for child in below):
                    spot.finishes, changed = False, True

    # -- the schema --------------------------------------------------------

    def _is_leaf(self, schema: Any) -> bool:
        known = self._leaves.get(id(schema))
        if known is None:
            seen: set[int] = set()
            todo, known = [schema], True
            while todo and known:
                item = todo.pop()
                if id(item) in seen:
                    continue
                if isinstance(item, dict):
                    seen.add(id(item))
                    kind = item.get("type")
                    if isinstance(kind, str) and kind in _FIELDS:
                        known = False
                    if kind == "definition-ref":
                        todo.append(self._definitions[item["schema_ref"]])
                    todo.extend(
                        part for key, part in item.items() if key not in ("metadata", "serialization")
                    )
                elif isinstance(item, (list, tuple)):
                    seen.add(id(item))
                    todo.extend(item)
            self._leaves[id(schema)] = known
        return known

    def _core(self, schema: Any, wrappers: bool = True) -> Any:
        while True:
            kind = schema["type"]
            if kind == "definition-ref":
                schema = self._definitions[schema["schema_ref"]]
            elif kind == "definitions":
                schema = schema["schema"]
            elif wrappers and kind == "nullable":
                schema = schema["schema"]
            elif wrappers and kind == "default":
                if schema.get("validate_default") or schema.get("on_error", "raise") != "raise":
                    raise Unsupported(kind)
                schema = schema["schema"]
            else:
                return schema

    def _is_simple(self, core: Any, nested: bool) -> bool:
        """Whether it is a model that Pydantic can read as it is, because its result tells how many fields are set.

        With ``nested`` it can have models in its fields. All of them are plain: validators could change the fields.
        """
        seen: set[int] = set()
        todo = [core]
        while todo:
            item = todo.pop()
            if id(item) in seen or (item is not core and self._is_leaf(item)):
                continue
            seen.add(id(item))
            kind = item["type"]
            if kind == "model" and (nested or item is core):
                fields = item["schema"]
                if (
                    fields["type"] != "model-fields"
                    or item.get("custom_init")
                    or item.get("root_model")
                    or item.get("post_init")
                    or fields.get("extra_behavior", "ignore") == "allow"
                    or fields.get("extras_schema")
                    or (item.get("config") or {}).get("extra_fields_behavior") == "allow"
                ):
                    return False
                todo.extend(field["schema"] for field in fields["fields"].values())
            elif kind == "definition-ref":
                todo.append(self._definitions[item["schema_ref"]])
            elif kind == "nullable" or (kind == "default" and not item.get("validate_default")):
                todo.append(item["schema"])
            elif kind == "list":
                todo.append(item["items_schema"])
            elif kind == "dict" and self._is_leaf(item.get("keys_schema") or {"type": "any"}):
                todo.append(item["values_schema"])
            else:
                return False
        return core["type"] == "model"

    def spot(self, schema: Any) -> Spot | None:
        """The spot at ``schema``; ``None`` for a leaf."""
        if self._is_leaf(schema):
            return None
        core = self._core(schema)
        known = self._by_id.get(id(core))
        if known is not None:
            return known
        plain = {key: item for key, item in core.items() if key not in _NOT_COMPARED}
        for other, spot in self._distinct:
            if other == plain:
                self._by_id[id(core)] = spot
                return spot
        spot = Spot(len(self.spots), core)
        self.spots.append(spot)
        self._distinct.append((plain, spot))
        self._by_id[id(core)] = spot
        if _is_model(core) and not self._is_simple(core, nested=not spot.union):
            spot.finishes = False
            return spot
        if spot.union:
            if core.get("mode", "smart") != "smart" or core.keys() & {"custom_error_type", "strict"}:
                raise Unsupported("union")
            choices = [choice[0] if isinstance(choice, tuple) else choice for choice in core["choices"]]
            spot.members = [self._member(choice) for choice in choices]
        else:
            spot.members = [self._member(core, nested=True)]
        spot.dataclasses = all(member.schema["type"] == "dataclass" for member in spot.members)
        spot.constructs = any(member.schema.get("post_init") for member in spot.members)
        spot.most = len(spot.members) * (1 + max(len(member.fields) for member in spot.members))
        keys: dict[str, dict[int, Spot]] = {}
        for member in spot.members:
            for key, child in member.children:
                keys.setdefault(key, {})[child.index] = child
        spot.keys = {key: tuple(found.values()) for key, found in keys.items()}
        lists = {m.item.index: m.item for m in spot.members if m.item is not None and m.kind != "dict"}
        spot.items = tuple(lists.values())
        dicts = {m.item.index: m.item for m in spot.members if m.item is not None and m.kind == "dict"}
        spot.values = tuple(dicts.values())
        return spot

    def known(self, schema: Any) -> Spot | None:
        """The spot for ``schema`` or an equal one, if there is one."""
        found = self._by_id.get(id(schema))
        if found is None:
            plain = {key: item for key, item in schema.items() if key not in _NOT_COMPARED}
            found = next((spot for other, spot in self._distinct if other == plain), None)
        return found

    def _member(self, schema: Any, nested: bool = False) -> Member:
        if self._is_leaf(schema):
            return Member("leaf", schema)
        core = self._core(schema, wrappers=False)
        if _is_model(core):
            if not self._is_simple(core, nested):
                raise Unsupported("a model in a union")
            member = Member("model", {key: item for key, item in core.items() if key != "ref"})
            member.fields = frozenset(core["schema"]["fields"])
            return member
        kind = core["type"]
        copy = {key: item for key, item in core.items() if key != "ref"}
        if kind in ("dataclass", "typed-dict"):
            if kind == "dataclass":
                holder = core["schema"]
                if holder["type"] != "dataclass-args":
                    raise Unsupported(kind)
                fields = [(field["name"], field) for field in holder["fields"]]
            else:
                holder = core
                fields = list(core["fields"].items())
            if (
                holder.get("extra_behavior", "ignore") == "allow"
                or holder.get("extras_schema")
                or (core.get("config") or {}).get("extra_fields_behavior") == "allow"
                or (core.get("config") or {}).keys() & _BY_NAME
                or any(
                    "alias" in f or type(f.get("validation_alias", "")) is not str or f.get("init") is False
                    for _, f in fields
                )
            ):
                raise Unsupported(kind)
            member = Member("fields", copy)
            member.fields = frozenset(field.get("validation_alias", name) for name, field in fields)
            children = []
            changed = []
            for name, field in fields:
                child = self.spot(field["schema"])
                if child is not None:
                    children.append((field.get("validation_alias", name), child))
                    field = field | {"schema": self._stand_in(field["schema"], child)}
                changed.append((name, field))
            member.children = tuple(children)
            if kind == "dataclass":
                copy["schema"] = holder | {"fields": [field for _, field in changed]}
            else:
                copy["fields"] = dict(changed)
            return member
        if kind == "list":
            member = Member("list", copy)
            member.item = self.spot(core["items_schema"])
            copy["items_schema"] = self._stand_in(core["items_schema"], member.item)
            member.plain_list = core.keys() <= {"type", "items_schema", *_NOT_COMPARED} and (
                core["items_schema"]["type"] != "nullable"
            )
            return member
        if kind == "tuple" and len(core["items_schema"]) == 1 and core.get("variadic_item_index") == 0:
            member = Member("tuple", copy)
            member.item = self.spot(core["items_schema"][0])
            copy["items_schema"] = [self._stand_in(core["items_schema"][0], member.item)]
            return member
        if kind == "dict" and self._is_leaf(core.get("keys_schema") or {"type": "any"}):
            member = Member("dict", copy)
            member.item = self.spot(core["values_schema"])
            copy["values_schema"] = self._stand_in(core["values_schema"], member.item)
            return member
        raise Unsupported(kind)

    def _stand_in(self, schema: Any, spot: Any) -> Any:
        """``schema`` with the finished part in the place of ``spot``."""
        kind = schema["type"]
        if kind in ("nullable", "default"):
            return {key: item for key, item in schema.items() if key != "ref"} | {
                "schema": self._stand_in(schema["schema"], spot)
            }
        index = spot.index

        def choose(part: Any) -> str | None:
            if type(part) is not dict and type(part) is not list:
                return "any"
            run = _RUN.get()
            run.current = made = run.done[index][id(part) if part else type(part)]
            return None if made is None else _TAGS[made[1]]

        plain = schema
        if kind != "definition-ref":
            plain = {key: item for key, item in schema.items() if key != "ref"}
        stands = {tag: _after(_AS_EXACT[level], _result) for level, tag in enumerate(_TAGS)}
        return {"type": "tagged-union", "discriminator": choose, "choices": {**stands, "any": plain}}

    # -- the validators of a spot ------------------------------------------

    def _schema(self, spot: Spot, counted: bool) -> Any:
        choices = []
        for index, member in enumerate(spot.members):
            schema = member.schema
            if counted:
                schema = {"type": "chain", "steps": [schema, _adding(index, spot.most)]}
            choices.append(_after(schema, _naming(index)))
        return {"type": "union", "choices": choices}

    def _validator(self, made: list[Any], counted: bool, *choices: Any) -> Any:
        known = made[counted]
        if known is None:
            from pydantic_core import SchemaValidator

            schema: Any = {"type": "union", "choices": list(choices)} if len(choices) > 1 else choices[0]
            definitions = [definition | {"ref": ref} for ref, definition in self._definitions.items()]
            whole: Any = {"type": "definitions", "schema": schema, "definitions": definitions}
            known = made[counted] = SchemaValidator(whole)
        return known

    def _ask(self, spot: Spot, part: Any, counted: bool) -> tuple[int, Any, int] | None:
        """The member that Pydantic takes, its result, and how exact it is."""
        from pydantic import ValidationError

        members = spot._schemas[counted]
        if members is None:
            members = spot._schemas[counted] = self._schema(spot, counted)
        alone = self._validator(spot._alone, counted, members)
        # A member with fields wins against one without if it is more exact, so this tells how exact it is.
        found = self._validator(spot._strict_last, counted, members, _PROBE).validate_python(part)
        if found is None:
            try:
                index, result = alone.validate_python(part)
            except ValidationError:
                return None
            return index, result, LAX
        if spot.dataclasses:  # one that is made of a ``dict`` is never exact
            return found[0], found[1], STRICT
        if self._validator(spot._strict_first, counted, _PROBE, members).validate_python(part) is None:
            return found[0], found[1], STRICT
        return found[0], found[1], EXACT

    # -- deciding ----------------------------------------------------------

    def order(self, value: Any) -> list[tuple[Spot, Any]]:
        """The parts to decide, from the outside in."""
        if self.root is None or (type(value) is not dict and type(value) is not list):
            return []
        found: list[tuple[Spot, Any]] = [(self.root, value)]
        seen = {(self.root.index, id(value) if value else type(value))}
        for spot, part in found:  # which grows meanwhile
            if type(part) is dict:
                if spot.keys:
                    for key in part.keys() & spot.keys.keys() if len(part) > 4 else part:
                        for child in spot.keys.get(key, ()):
                            element = part[key]
                            if type(element) is dict or type(element) is list:
                                mark = (child.index, id(element) if element else type(element))
                                if mark not in seen:
                                    seen.add(mark)
                                    found.append((child, element))
                below = spot.values
                elements: Any = part.values()
            else:
                below, elements = spot.items, part
            for child in below:
                index = child.index
                for element in elements:
                    if type(element) is dict or type(element) is list:
                        mark = (index, id(element) if element else type(element))
                        if mark not in seen:
                            seen.add(mark)
                            found.append((child, element))
        return found

    def decide(self, value: Any) -> Run:
        """All parts of ``value``, finished. ``KeyError`` if an object is in it more than once, at different depths."""
        run = Run(len(self.spots))
        token = _RUN.set(run)
        try:
            order = self.order(value)
            for spot, part in order:
                if (
                    not part and spot.finishes
                ):  # the same everywhere, so it can be needed further in than it was found
                    run.done[spot.index][type(part)] = self._finish(run, spot, part)
            for spot, part in reversed(order):
                if part and spot.finishes:
                    run.done[spot.index][id(part)] = self._finish(run, spot, part)
        finally:
            _RUN.reset(token)
        return run

    def _finish(self, run: Run, spot: Spot, part: Any) -> Any:
        members = spot.members
        first = members[0]
        if not spot.union and first.plain_list and type(part) is list and part:
            done = run.done[first.item.index]  # type: ignore[union-attr]
            if all(type(element) is dict or type(element) is list for element in part):
                made = [done[id(element) if element else type(element)] for element in part]
                if None in made:
                    return None
                numbers = [one[2] for one in made if one[2] is not None]
                return (
                    [one[0] for one in made],
                    max(one[1] for one in made),
                    sum(numbers) if numbers else None,
                    0,
                )
        below = [_fields_below(run, member, part) for member in members]
        added = _evened(below, members, spot.most)
        counted = any(added) or any(
            number is not None and member.kind not in ("fields", "model")
            for number, member in zip(added, members)
        )
        run.added = added
        if spot.constructs:
            before = _snapshot(run, spot, part)
            answer = self._ask(spot, part, counted)
            if before != _snapshot(run, spot, part):
                raise ChangedParts
        else:
            answer = self._ask(spot, part, counted)
        if answer is None:
            return None
        index, result, exactness = answer
        member = members[index]
        fields = below[index]
        if member.kind == "fields":
            fields = (fields or 0) + len(member.fields & part.keys())
        elif member.kind == "model":
            fields = _fields_set(result)
        return result, exactness, fields, index


_TAGS = ("exact", "strict", "lax")

#: Exactly strict, without fields; its result is ``None``, and no member has that.
_PROBE = _after(_AS_EXACT[STRICT], lambda _: None)


def _result(_: Any) -> Any:
    return _RUN.get().current[0]


def _naming(index: int) -> Any:
    return lambda result: (index, result)


def _adding(index: int, most: int) -> Any:
    """Sets the fields that the parts below have, and passes the value on."""

    def keep(value: Any) -> Any:
        run = _RUN.get()
        run.kept = value
        return dict.fromkeys(map(str, range(run.added[index] or 0)))

    return {
        "type": "tagged-union",
        "discriminator": lambda _: "none" if _RUN.get().added[index] is None else "some",
        "choices": {
            "some": _after(_before(_counting(most), keep), lambda _: _RUN.get().kept),
            "none": {"type": "is-instance", "cls": object},
        },
    }


def _fields_set(result: Any) -> int:
    """How many fields Pydantic has set in a model and in the models below."""
    total, todo = 0, [result]
    while todo:
        item = todo.pop()
        if isinstance(item, dict):
            todo.extend(item.values())
        elif isinstance(item, list):
            todo.extend(item)
        elif hasattr(type(item), "__pydantic_fields_set__"):
            names = item.__pydantic_fields_set__
            total += len(names)
            todo.extend(item.__dict__[name] for name in names)
    return total


def _snapshot(run: Run, spot: Spot, part: Any) -> list[Any]:
    """What is in the finished parts below ``part``."""
    todo: list[Any] = []
    if type(part) is dict:
        for key in part.keys() & spot.keys.keys():
            _add_parts(run, spot.keys[key], (part[key],), todo)
        _add_parts(run, spot.values, part.values(), todo)
    else:
        _add_parts(run, spot.items, part, todo)
    seen: list[Any] = []
    while todo:
        item = todo.pop()
        kind = type(item)
        seen.append(kind)
        if kind is dict:
            seen.extend(item)
            todo.extend(item.values())
        elif kind in (list, tuple, set, frozenset):
            seen.append(len(item))
            todo.extend(item)
        elif hasattr(kind, "__dataclass_fields__"):
            for name in kind.__dataclass_fields__:
                todo.append(getattr(item, name, None))
            known = getattr(item, "__dict__", None)
            if known is not None and len(known) != len(kind.__dataclass_fields__):
                seen.extend(known)
                todo.extend(known.values())
        elif hasattr(kind, "__pydantic_fields_set__"):
            seen.extend(item.__pydantic_fields_set__)
            seen.extend(item.__dict__)
            todo.extend(item.__dict__.values())
        else:
            seen.append(item)
    return seen


def _add_parts(run: Run, spots: tuple[Spot, ...], elements: Any, found: list[Any]) -> None:
    for spot in spots:
        done = run.done[spot.index]
        for element in elements:
            if type(element) is dict or type(element) is list:
                made = done[id(element) if element else type(element)]
                if made is not None:
                    found.append(made[0])


def _fields_below(run: Run, member: Member, part: Any) -> int | None:
    """How many fields are set in what ``member`` reads below ``part``."""
    total: int | None = None
    if type(part) is dict:
        for key, child in member.children:
            element = part.get(key)
            if type(element) is dict or type(element) is list:
                made = run.done[child.index][id(element) if element else type(element)]
                if made is not None and made[2] is not None:
                    total = (total or 0) + made[2]
    item = member.item
    if item is None or (type(part) is dict) is not (member.kind == "dict"):
        return total
    done = run.done[item.index]
    for element in part.values() if type(part) is dict else part:
        if type(element) is dict or type(element) is list:
            made = done[id(element) if element else type(element)]
            if made is not None and made[2] is not None:
                total = (total or 0) + made[2]
    return total


def _evened(below: list[int | None], members: list[Member], most: int) -> list[int | None]:
    """Small numbers that compare as those in ``below``, whatever fields of its own each member finds."""
    known = sorted({number or 0 for number in below})
    if len(known) == 1:
        return [None if number is None else 0 for number in below]
    step = most // len(members)  # one more than any member has fields of its own
    small, last = {known[0]: 0}, 0
    for lower, higher in zip(known, known[1:]):
        last += min(higher - lower, step)
        small[higher] = last
    return [None if number is None else small[number] for number in below]


@lru_cache(maxsize=1)
def _compares() -> bool:
    """Whether Pydantic compares fields first and then exactness, and lets the functions here set both."""
    from pydantic_core import SchemaValidator

    def given(exactness: int, fields: int | None, name: str) -> Any:
        steps = [_AS_EXACT[exactness]]
        if fields is not None:
            steps.append(_before(_counting(3), lambda _: dict.fromkeys(map(str, range(fields)))))
        return _after({"type": "chain", "steps": steps}, lambda _: name)

    def wins(*choices: Any) -> str:
        return SchemaValidator({"type": "union", "choices": list(choices)}).validate_python(0)  # type: ignore[no-any-return]

    levels = (EXACT, STRICT, LAX)
    for one in levels:
        for other in levels:
            if wins(given(one, 1, "a"), given(other, 2, "b")) != "b":
                return False
            for fields in (None, 0):
                if wins(given(one, fields, "a"), given(other, 0, "b")) != ("b" if other < one else "a"):
                    # Exact and without fields, it is taken at once.
                    return False
    return True


def parts_for(core_schema: Any, definitions: dict[str, Any]) -> Parts | None:
    """What decides the unions in a schema part by part; ``None`` if it has something that needs the whole value."""
    try:
        return Parts(core_schema, definitions) if _compares() else None
    except Exception:  # noqa: BLE001 - ``Unsupported``, or a schema this module does not know
        return None


__all__ = ["ChangedParts", "Parts", "Spot", "parts_for"]
