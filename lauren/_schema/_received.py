"""Tuples that came with the request are data, never ``(body, status)``. (private)

A handler sets the status and headers of its response by returning ``(body, status)`` or ``(body, status, headers)``. A
tuple lauren made from the request, such as ``body.pair`` of a model with ``pair: tuple[str, int]``, looks the same, and
there the client chose the numbers. So the tuples in the arguments of a handler are remembered, and one that it returns
is sent as a list.

This must never cost an app that works anything. So only what the client sent is looked into, along the declared type
of the parameter (:class:`Types`); a type without tuples costs nothing. Objects of other classes are never opened, no
property or other code of the app runs, and nothing is replaced or wrapped.

It must never hold up the worker either. Each place in the type opens an object once, and only places that open objects
lead to others: aliases and unions that lead to each other are resolved at startup. So a walk ends, also for types and
values that contain themselves. Should that be wrong somewhere, ``_Walk.left`` ends it. Tuples that pipes, validators and codecs make are not known. All that is missed is listed in
``docs/guides/response-contracts.md``; ``response_tuples="data"`` closes it.
"""

from __future__ import annotations

import collections
import collections.abc
import dataclasses
import datetime
import decimal
import enum
import functools
import ipaddress
import pathlib
import re
import sys
import types
import typing
import uuid
from collections.abc import Callable, Iterable
from itertools import chain
from typing import Any

from ..responses import RESULT_TYPES, _sets_status
from .._validation import is_dataclass, is_msgspec_struct, is_pydantic_model, is_typeddict

_ATOMS = (
    str,
    int,
    float,
    bool,
    bytes,
    bytearray,
    complex,
    type(None),
    decimal.Decimal,
    datetime.datetime,
    datetime.date,
    datetime.time,
    datetime.timedelta,
    uuid.UUID,
    pathlib.PurePath,
    pathlib.Path,
    ipaddress.IPv4Address,
    ipaddress.IPv6Address,
)
#: The containers that are opened, as exactly these classes: iterating a subclass could run code of the app.
_SEQUENCES = (list, tuple, set, frozenset, collections.deque)
_MAPPINGS = (dict, collections.OrderedDict, collections.defaultdict, collections.Counter)
_SEQUENCE_TYPES = (
    *_SEQUENCES,
    collections.abc.Collection,
    collections.abc.Sequence,
    collections.abc.MutableSequence,
    collections.abc.Set,
    collections.abc.MutableSet,
)
_MAPPING_TYPES = (*_MAPPINGS, collections.abc.Mapping, collections.abc.MutableMapping)
#: By ``id``, as a class need not have a hash.
_ATOM_IDS = frozenset(map(id, (*_ATOMS, None)))
_SEQUENCE_IDS = frozenset(map(id, _SEQUENCES))
_MAPPING_IDS = frozenset(map(id, _MAPPINGS))
_SEQUENCE_TYPE_IDS = frozenset(map(id, _SEQUENCE_TYPES))
_MAPPING_TYPE_IDS = frozenset(map(id, _MAPPING_TYPES))

#: Of the keys of a ``TypedDict``, in ``typing`` and ``typing_extensions``.
_QUALIFIERS = ("Required", "NotRequired", "ReadOnly")
#: How many containers and records one place in a type opens for each request, besides one for each byte of the body. A
#: client cannot send more; only a value that a pipe took from elsewhere, such as a table of the app, gets there.
_LIMIT = 10_000
#: A type that is larger is not followed further, nor a generic one with larger arguments. Only a type that contains
#: ever larger ones gets there, such as ``type G[T] = list[G[tuple[T, T]]]``.
_MOST_NODES = 5_000

#: Where the client chooses the values.
_CLIENT_SOURCES = frozenset(
    {"path", "host_param", "query", "header", "cookie", "json", "merge_patch", "form", "stream"}
)
_NOTHING: Any = object()


# ---------------------------------------------------------------------------
# One walk through a value
# ---------------------------------------------------------------------------


class _Walk:
    """The tuples found in one value or one request."""

    __slots__ = ("found", "todo", "seen", "limit", "left")

    def __init__(self, limit: int) -> None:
        self.found: list[list[Any]] = []
        self.todo: list[tuple[_Node, list[Any]]] = []
        self.seen: dict[_Node, set[int]] = {}
        #: See ``_LIMIT``.
        self.limit = limit
        self.left = 0

    def run(self, node: _Node, value: Any, ways: int) -> None:
        """``ways``: see :meth:`Types.ways`. What a client sent has at most ``limit`` values for each of them."""
        todo = self.todo
        todo.append((node, [value]))
        self.left = ways * self.limit
        while todo:
            node, values = todo.pop()
            if not values:
                continue
            self.left -= len(values)
            if self.left < 0:  # only for values of the app, or a mistake in this module
                todo.clear()
                return
            node.look(values, self)

    def fresh(self, node: _Node, values: list[Any]) -> list[Any]:
        """The ``values`` that ``node`` has not seen. They stay alive, as the arguments of the handler hold them."""
        seen = self.seen.get(node)
        if seen is None:
            seen = self.seen[node] = set()
        new = []
        for value in values:
            key = id(value)
            if key not in seen:
                if len(seen) >= self.limit:
                    break
                seen.add(key)
                new.append(value)
        return new


class _Node:
    """A place in a type. ``parts`` are the places below it."""

    __slots__ = ("parts", "useful")

    def __init__(self) -> None:
        self.parts: list[_Node] = []
        #: Whether a tuple can be here or below.
        self.useful = False

    def look(self, values: list[Any], walk: _Walk) -> None:
        """All members of a union, or what an alias stands for. Each takes the values of its class."""
        for part in self.parts:
            if part.useful:
                walk.todo.append((part, values))


#: The place of a type that can have no tuple in it.
_NO_TUPLE = _Node()


class _Items(_Node):
    """``list[T]``, ``tuple[T, U]`` and the like."""

    __slots__ = ("tuples",)

    def __init__(self, *, tuples: bool) -> None:
        super().__init__()
        #: Whether a value can be a tuple itself.
        self.tuples = tuples

    def look(self, values: list[Any], walk: _Walk) -> None:
        values = walk.fresh(self, [value for value in values if id(type(value)) in _SEQUENCE_IDS])
        if not values:
            return
        if self.tuples:
            walk.found.append([value for value in values if type(value) is tuple])
        below = [part for part in self.parts if part.useful]
        if below:
            items = list(chain.from_iterable(values))
            for part in below:
                walk.todo.append((part, items))


class _Entries(_Node):
    """``dict[K, V]`` and the like: the first part is for the keys, the second for the values."""

    __slots__ = ()

    def look(self, values: list[Any], walk: _Walk) -> None:
        values = walk.fresh(self, [value for value in values if id(type(value)) in _MAPPING_IDS])
        if not values:
            return
        keys, items = self.parts
        if keys.useful:
            walk.todo.append((keys, list(chain.from_iterable(values))))
        if items.useful:
            walk.todo.append((items, list(chain.from_iterable(map(dict.values, values)))))


@dataclasses.dataclass(slots=True)
class _Field:
    name: str
    node: _Node
    #: The value, or ``_NOTHING``. Never runs code of the app.
    get: Callable[[Any], Any]
    #: What the app takes without a value of the client.
    default: Any = _NOTHING


class _Record(_Node):
    """A model, dataclass, ``TypedDict`` ... with the fields that can have a tuple in them."""

    __slots__ = ("cls", "fields", "sent_only", "extra", "names", "_known")

    def __init__(self, cls: Any) -> None:
        super().__init__()
        self.cls = cls
        self.fields: list[_Field] = []
        #: Pydantic knows which fields the client sent.
        self.sent_only = False
        #: For the keys that are not declared.
        self.extra: _Node | None = None
        #: All fields, also those without a tuple.
        self.names: frozenset[str] = frozenset()
        self._known: dict[int, tuple[Any, bool]] = {}

    def _takes(self, kind: Any) -> bool:
        known = self._known.get(id(kind))
        if known is None or known[0] is not kind:
            known = (kind, any(base is self.cls for base in type.__dict__["__mro__"].__get__(kind)))
            if len(self._known) < 1000:
                self._known[id(kind)] = known
        return known[1]

    def look(self, values: list[Any], walk: _Walk) -> None:
        values = walk.fresh(self, [value for value in values if self._takes(type(value))])
        if not values:
            return
        if self.sent_only:
            self._look_at_sent(values, walk)
        else:
            self._look_at_all(values, walk)

    def _look_at_all(self, values: list[Any], walk: _Walk) -> None:
        for field in self.fields:
            if not field.node.useful:
                continue
            found = list(map(field.get, values))
            if field.default is not _NOTHING:
                found = [value for value in found if not _equal(value, field.default)]
            walk.todo.append((field.node, found))

    def _look_at_sent(self, values: list[Any], walk: _Walk) -> None:
        pairs = [
            (_attribute(value, "__dict__"), _attribute(value, "__pydantic_fields_set__")) for value in values
        ]
        for field in self.fields:
            if field.node.useful:
                name = field.name
                found = [data[name] for data, sent in pairs if name in sent and name in data]
                walk.todo.append((field.node, found))
        if self.extra is not None and self.extra.useful:
            extras = [_attribute(value, "__pydantic_extra__") for value in values]
            walk.todo.append((self.extra, [extra for extra in extras if extra]))


class _Keys(_Record):
    """A ``TypedDict``: a plain dict."""

    __slots__ = ()

    def _takes(self, kind: Any) -> bool:
        return id(kind) in _MAPPING_IDS

    def _look_at_all(self, values: list[Any], walk: _Walk) -> None:
        super()._look_at_all(values, walk)
        if self.extra is not None and self.extra.useful:
            others = [item for value in values for key, item in dict.items(value) if key not in self.names]
            walk.todo.append((self.extra, others))


def _attribute(value: Any, name: str) -> Any:
    """An attribute that Pydantic or Python keeps, whatever ``__getattribute__`` the class has."""
    try:
        found = object.__getattribute__(value, name)
    except AttributeError:
        return {}
    return {} if found is None else found


def _equal(value: Any, default: Any) -> bool:
    """Whether ``value`` is the default or a copy of it. Objects are not compared: their ``__eq__`` may ignore parts."""
    todo = [(value, default)]
    for _ in range(1000):
        if not todo:
            return True
        one, other = todo.pop()
        if one is other:
            continue
        kind = type(one)
        if kind is not type(other):
            return False
        if id(kind) in _ATOM_IDS:
            if one != other:
                return False
        elif kind is list or kind is tuple:
            if len(one) != len(other):
                return False
            todo.extend(zip(one, other))
        elif kind is dict:
            if len(one) != len(other):
                return False
            todo.extend(zip(one, other))
            todo.extend(zip(one.values(), other.values()))
        else:
            return False
    return False


# ---------------------------------------------------------------------------
# Startup: where a type can have a tuple
# ---------------------------------------------------------------------------


def _hints(cls: Any) -> dict[str, Any]:
    """The types of the fields of a class; an unresolved one is left out."""
    from .._di import _safe_class_hints

    try:
        return _safe_class_hints(cls, include_extras=True)
    except Exception:  # names that exist only for type checkers (Python 3.14)
        return {}


def _reader(cls: Any, name: str) -> Callable[[Any], Any]:
    """Reads a field from the slot or the ``__dict__`` of an instance; a property or an ORM attribute never runs."""
    if is_typeddict(cls):
        return lambda value: dict.get(value, name, _NOTHING)
    if issubclass(cls, tuple):
        index = cls._fields.index(name)
        return lambda value: tuple.__getitem__(value, index)
    for base in cls.__mro__:
        member = base.__dict__.get(name)
        if isinstance(member, types.MemberDescriptorType):

            def read(value: Any, get: Any = member.__get__) -> Any:
                try:
                    return get(value)
                except (AttributeError, TypeError):
                    return _NOTHING

            return read
    return lambda value: _attribute(value, "__dict__").get(name, _NOTHING)


class Types:
    """Finds the places for tuples in the types of one app. A type that several routes have is read once."""

    __slots__ = ("_nodes", "_known", "_kept", "_ways", "_generic")

    def __init__(self) -> None:
        self._nodes: list[_Node] = []
        self._known: dict[Any, _Node] = {}
        self._kept: list[Any] = []
        self._ways: dict[_Node, int] = {}
        #: The records for ``Node[int]``, ``Node[str]`` ... of a Pydantic model, by the ``id`` of ``Node``.
        self._generic: dict[int, list[_Node]] = {}

    def node(self, tp: Any) -> _Node:
        """The place for the type ``tp``."""
        try:
            node = self._node(tp, {})
        except Exception:  # an unusual annotation must not stop an app that starts without this
            return _NO_TUPLE
        if node is not _NO_TUPLE:
            self._mark()
        return node

    def ways(self, node: _Node) -> int:
        """In how many ways one place below ``node`` leads to another, and one for ``node`` itself."""
        count = self._ways.get(node)
        if count is None:
            seen, todo, count = {node}, [node], 1
            while todo:
                below = _below(todo.pop())
                count += len(below)
                new = set(below) - seen
                seen |= new
                todo += new
            self._ways[node] = count
        return count

    def _add(self, node: Any) -> Any:
        self._nodes.append(node)
        return node

    def _any_of(self, parts: list[_Node]) -> _Node:
        parts = [part for part in parts if part is not _NO_TUPLE]
        if len(parts) < 2:
            return parts[0] if parts else _NO_TUPLE
        node: _Node = self._add(_Node())
        node.parts = parts
        return node

    def _mark(self) -> None:
        """Find out from where a tuple can be reached."""
        nodes, self._nodes = self._nodes, []  # nothing new can be below those of earlier types
        above: dict[_Node, list[_Node]] = {}
        useful: list[_Node] = []
        for node in nodes:
            below = _below(node)
            for part in below:
                above.setdefault(part, []).append(node)
            if (isinstance(node, _Items) and node.tuples) or any(part.useful for part in below):
                useful.append(node)
        while useful:
            node = useful.pop()
            if not node.useful:
                node.useful = True
                useful.extend(above.get(node, ()))
        for node in nodes:
            if type(node) is _Node:
                node.parts = _opening(node)

    def _node(self, tp: Any, env: dict[Any, Any]) -> _Node:  # noqa: PLR0911, PLR0912
        """``env``: the types that a generic class was given for its type variables."""
        if len(self._nodes) > _MOST_NODES:
            return _NO_TUPLE
        if isinstance(tp, typing.TypeVar) or type(tp).__name__ == "TypeVar":
            return self._variable(tp, env)
        if id(tp) in _ATOM_IDS:
            return _NO_TUPLE
        if tp is Any or tp is object:
            return _NO_TUPLE
        origin, args = typing.get_origin(tp), typing.get_args(tp)
        if origin is typing.Annotated:
            return self._node(args[0], env)
        if origin is typing.Literal:
            return _NO_TUPLE
        if origin in (typing.Union, types.UnionType) or getattr(origin, "_name", "") in _QUALIFIERS:
            return self._any_of([self._node(arg, env) for arg in args])
        if origin is None and env:
            tp = _given(tp, env)
        base = tp if origin is None else origin
        if id(base) in _SEQUENCE_TYPE_IDS:
            tuples = base in (tuple, collections.abc.Sequence, collections.abc.Collection)
            parts = []
            for arg in args:
                part = _NO_TUPLE if arg is Ellipsis or id(arg) in _ATOM_IDS else self._node(arg, env)
                if part is not _NO_TUPLE:
                    parts.append(part)
            if not parts and not tuples:
                return _NO_TUPLE
            items = self._add(_Items(tuples=tuples))
            items.parts = parts
            return items
        if id(base) in _MAPPING_TYPE_IDS:
            if len(args) != 2:  # a ``Counter`` has only a type for the keys
                args = (*args, int) if args else (Any, Any)
            parts = [self._node(arg, env) for arg in args]
            if parts[0] is parts[1] is _NO_TUPLE:
                return _NO_TUPLE
            entries = self._add(_Entries())
            entries.parts = parts
            return entries
        if type(base).__name__ == "PydanticRecursiveRef":
            return self._recursive(base.type_ref)
        if not isinstance(base, type):
            return self._alias(tp, base, args, env)
        if issubclass(base, enum.Enum):
            return _NO_TUPLE
        return self._class(tp, base, args, env)

    def _variable(self, tp: Any, env: dict[Any, Any]) -> _Node:
        given = env.get(tp, tp)
        if given is not tp:
            return self._node(given, {})
        default = getattr(tp, "__default__", None)
        options = [
            *tp.__constraints__,
            tp.__bound__,
            None if getattr(default, "__name__", "") == "NoDefault" else default,
        ]
        options = [option for option in options if option is not None]
        return self._any_of([self._node(option, {}) for option in options]) if options else _NO_TUPLE

    def _alias(self, tp: Any, base: Any, args: Any, env: dict[Any, Any]) -> _Node:
        """``NewType`` and ``type X = ...``, which may contain itself."""
        key, args = self._key(base, args, env)
        if _is_large(args):
            return _NO_TUPLE
        node = self._known.get(key)
        if node is None:
            node = self._known[key] = self._add(_Node())
            target = getattr(base, "__supertype__", None) or getattr(base, "__value__", None)
            if target is not None:
                node.parts.append(self._node(target, dict(zip(getattr(base, "__type_params__", ()), args))))
        return node

    def _recursive(self, ref: str) -> _Node:
        """What Pydantic has for the ``Node[T]`` inside of ``Node[int]``. A record only takes objects of its class."""
        found = re.search(r":(\d+)\[", ref)
        if found is None:
            return _NO_TUPLE
        node: _Node = self._add(_Node())
        node.parts = self._generic.setdefault(int(found[1]), [])
        return node

    def _key(self, base: Any, args: Any, env: dict[Any, Any]) -> tuple[Any, tuple[Any, ...]]:
        self._kept.append((base, args))
        if not args:
            return (id(base), ()), ()
        args = tuple(_given(arg, env) for arg in args)
        if _is_large(args):  # its hash alone could take for ever
            return (id(base), ()), args
        self._kept.append(args)
        try:
            hash(args)
        except TypeError:
            return (id(base), tuple(map(id, args))), args
        return (id(base), args), args

    def _class(self, tp: Any, base: Any, args: Any, env: dict[Any, Any]) -> _Node:
        key, args = self._key(base, args, env)
        if _is_large(args):
            return _NO_TUPLE
        known = self._known.get(key)
        if known is not None:
            return known
        env = _bound(base, dict(zip(getattr(base, "__parameters__", ()), args)))
        model, keys = is_pydantic_model(base), is_typeddict(base)
        defaults = None if model or keys else _defaults(base)
        if not (model or keys or defaults):
            return _NO_TUPLE  # nothing is known about the class
        record = _Keys(base) if keys else _Record(base)
        record.sent_only = model
        self._known[key] = self._add(record)  # before its fields, which may contain it
        if model:
            origin = getattr(base, "__pydantic_generic_metadata__", {}).get("origin")
            if origin is not None:
                self._generic.setdefault(id(origin), []).append(record)
            hints = {name: info.annotation for name, info in base.model_fields.items()}
            if base.model_config.get("extra") == "allow":
                record.extra = self._node(_hints(base).get("__pydantic_extra__", Any), env)
        elif defaults is _SECRET:
            hints = dict.fromkeys(_SECRET, args[0] if args else Any)
        else:
            hints = _hints(base)
            extra = getattr(base, "__extra_items__", None)
            if keys and getattr(extra, "__name__", "") not in ("NoExtraItems", "Never"):
                record.extra = self._node(extra, env)
        record.names = frozenset(hints)
        for name, hint in hints.items():
            if id(hint) in _ATOM_IDS or (defaults is not None and name not in defaults):
                continue
            node = self._node(hint, env)
            if node is not _NO_TUPLE:
                default = _NOTHING if defaults is None else defaults[name]
                record.fields.append(_Field(name, node, _reader(base, name), default))
        if not record.fields and record.extra in (None, _NO_TUPLE):
            self._known[key] = _NO_TUPLE
            return _NO_TUPLE
        return record


def _below(node: _Node) -> list[_Node]:
    below = list(node.parts)
    if isinstance(node, _Record):
        below += [field.node for field in node.fields]
        if node.extra is not None:
            below.append(node.extra)
    return below


def _opening(node: _Node) -> list[_Node]:
    """What the union or alias ``node`` stands for: the places that open values, each once."""
    seen, todo = {node}, [node]
    found: list[_Node] = []
    while todo:
        for part in todo.pop().parts:
            if part.useful and part not in seen:
                seen.add(part)
                (todo if type(part) is _Node else found).append(part)
    return found


def _is_large(args: tuple[Any, ...]) -> bool:
    """Whether the ``args`` of a generic type are more than :data:`_MOST_NODES` types."""
    todo = list(args)
    for _ in range(_MOST_NODES):
        if not todo:
            return False
        todo += typing.get_args(todo.pop())
    return True


def _bound(cls: Any, env: dict[Any, Any]) -> dict[Any, Any]:
    """``env`` with what a class gives its bases for their type variables: ``class Entry(Item[tuple[str, int]])``."""
    env = dict(env)
    for base in cls.__mro__:  # a class before its bases, so that what it passes on is known
        for generic in base.__dict__.get("__orig_bases__", ()):
            parameters = getattr(typing.get_origin(generic), "__parameters__", ())
            for parameter, arg in zip(parameters, typing.get_args(generic)):
                if arg is not parameter:
                    env[parameter] = _given(arg, env)
    return env


def _given(tp: Any, env: dict[Any, Any]) -> Any:
    """``tp`` with the type variables replaced."""
    if not env:
        return tp
    if isinstance(tp, type) and is_pydantic_model(tp):  # ``Model[T]`` is a class
        parameters = getattr(tp, "__pydantic_generic_metadata__", {}).get("parameters", ())
        if any(env.get(parameter, parameter) is not parameter for parameter in parameters):
            return typing.cast(Any, tp)[tuple(env.get(parameter, parameter) for parameter in parameters)]
        return tp
    try:
        if tp in env:
            return env[tp]
        parameters = getattr(tp, "__parameters__", ())
        if parameters and not isinstance(tp, type):
            return tp[tuple(env.get(parameter, parameter) for parameter in parameters)]
    except TypeError:
        pass
    return tp


#: What :func:`_defaults` gives for ``pydantic.Secret[T]``.
_SECRET = {"_secret_value": _NOTHING}


def _defaults(cls: Any) -> dict[str, Any] | None:
    """The fields of a class that is no model or ``TypedDict``, and what the app takes without a value of the client.

    A default that a function makes is not known, so its tuples count as the client's.
    """
    found: dict[str, Any] | None = None
    if is_dataclass(cls):
        found = {field.name: field.default for field in dataclasses.fields(cls)}
        for name, default in found.items():
            if type(default).__name__ == "FieldInfo":  # ``pydantic.Field(...)``
                found[name] = default.default
    elif is_msgspec_struct(cls):
        names, values = cls.__struct_fields__, cls.__struct_defaults__
        found = dict.fromkeys(names, _NOTHING) | dict(zip(names[len(names) - len(values) :], values))
    elif issubclass(cls, tuple) and hasattr(cls, "_fields"):
        found = dict.fromkeys(cls._fields, _NOTHING) | cls._field_defaults
    elif "__attrs_attrs__" in cls.__dict__:
        found = {field.name: field.default for field in cls.__attrs_attrs__}
    elif cls.__module__ == "pydantic.types" and cls.__name__ == "Secret":
        found = _SECRET
    return found


# ---------------------------------------------------------------------------
# One request
# ---------------------------------------------------------------------------


class Received:
    """The tuples one request brought.

    They are kept, so that no other object can get the same ``id``. Those that arrive while the handler runs are kept
    apart: as a stream can go on for ever, those that nobody else has any more are dropped from time to time.
    """

    __slots__ = ("_found", "_later", "_limit")

    def __init__(self, found: list[list[Any]]) -> None:
        self._found = found
        self._later: dict[int, tuple[Any]] = {}
        self._limit = 256

    def note(self, node: _Node, ways: int, value: Any, size: int) -> None:
        """Remember what is in a ``value`` that the handler gets while it runs."""
        walk = _Walk(_LIMIT + size)
        walk.run(node, value, ways)
        for batch in walk.found:
            for item in batch:
                if _sets_status(item):
                    self._later[id(item)] = (item,)
        if len(self._later) > self._limit:
            self._forget()
            self._limit = max(256, 2 * len(self._later))

    def _forget(self) -> None:
        count = getattr(sys, "getrefcount", None)
        if count is None:  # PyPy
            return
        self._later[0] = (object(),)  # nobody else has this one
        counts = {key: count(entry[0]) for key, entry in self._later.items()}
        self._later = {key: entry for key, entry in self._later.items() if counts[key] > counts[0]}

    def as_data(self, result: Any) -> Any:
        """The ``result`` of a handler, with a tuple from the request as a list: the same JSON, but no status."""
        if _sets_status(result):
            if self._has(result):
                return list(result)
            # The body of ``return body, 201`` or ``Created(body)`` is read by the same rules once more.
            body = self.as_data(result[0])
            return result if body is result[0] else (body, *result[1:])
        if isinstance(result, RESULT_TYPES):
            value = getattr(result, "value", None)
            body = self.as_data(value)
            return result if body is value else dataclasses.replace(result, value=body)  # type: ignore[type-var]
        return result

    def _has(self, item: Any) -> bool:
        key = id(item)
        return key in self._later or any(key in map(id, batch) for batch in self._found)


class Watch:
    """What to look into for one route."""

    __slots__ = ("_parameters",)

    def __init__(self, parameters: list[tuple[str, _Node, int, Any]]) -> None:
        #: The name, where its tuples are, :meth:`Types.ways`, and the default the app declared.
        self._parameters = parameters

    @property
    def names(self) -> tuple[str, ...]:
        return tuple(name for name, _, _, _ in self._parameters)

    def begin(self, arguments: dict[str, Any], request: Any) -> Received:
        """Look into the ``arguments`` before the handler gets them."""
        from ..extractors import MergePatch
        from ..streaming import StreamReader

        size = _size(request)
        walk = _Walk(_LIMIT + size)
        received = Received(walk.found)
        for name, node, ways, default in self._parameters:
            value = arguments[name]
            if type(value) is StreamReader:
                value._received = functools.partial(received.note, node, ways)
            elif type(value) is MergePatch:
                value._received = functools.partial(received.note, node, ways, size=size)
            elif value is not default:
                walk.run(node, value, ways)
        walk.seen.clear()
        return received


def _size(request: Any) -> int:
    """How many bytes of the body the client has sent."""
    body = request._body
    return request.__dict__.get("__lauren_body_bytes_read__", 0) if body is None else len(body)


def watch(extractions: Iterable[Any], types: Types) -> Watch | None:
    """What to look into at each request, or ``None`` when no parameter can have a tuple in it."""
    parameters = []
    for ext in extractions:
        if id(ext.inner_type) not in _ATOM_IDS and ext.source in _CLIENT_SOURCES:
            node = types.node(ext.inner_type)
            if node.useful:
                parameters.append((ext.name, node, types.ways(node), _declared_default(ext)))
    return Watch(parameters) if parameters else None


def _declared_default(ext: Any) -> Any:
    if ext.has_default:
        return ext.default
    declared = getattr(ext.field_descriptor, "default", ...)
    return _NOTHING if declared is ... else declared


__all__ = ["Received", "Types", "Watch", "watch"]
