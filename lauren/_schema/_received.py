"""Tuples that came with the request are data, never ``(body, status)``. (private)

A handler sets the status and headers of its response by returning ``(body, status)`` or ``(body, status, headers)``. A
tuple lauren made from the request, such as ``body.pair`` of a model with ``pair: tuple[str, int]``, looks the same, and
there the client chose the numbers. So the tuples in the arguments of a handler are remembered, and one that it returns
is sent as a list.

This must never cost an app that works anything. So only two things are looked into:

* What the client sent, along the declared type of the parameter (:class:`_Types`). A type without tuples costs nothing.
* What a pipe or a validator returns: that value and the plain ``list``, ``dict`` ... around it (:class:`_Plain`), up to
  a limit that grows with the request.

Objects of other classes are never opened, no property or other code of the app runs, nothing is replaced or wrapped,
and each object is looked at once per place in the type, so cycles end. What is missed that way is listed in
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
import sys
import types
import typing
import uuid
from collections.abc import Callable, Iterable
from itertools import chain, islice
from typing import Any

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
#: How many values made by pipes and validators are looked at for each request, besides one for each byte of it. An app
#: may return a big table of its own there; what a client can blow up grows with what it sends.
_LIMIT = 10_000
#: A type that is larger is not followed further. Only a type that contains ever larger ones gets there.
_MOST_NODES = 5_000

#: Where the client chooses the values.
_CLIENT_SOURCES = frozenset(
    {"path", "host_param", "query", "header", "cookie", "json", "merge_patch", "form", "stream"}
)
#: Without tuples, unless a pipe makes them.
_RAW_SOURCES = frozenset({"bytes", "byte_stream", "upload_file", "pagination"})

_NOTHING: Any = object()


def sets_status(value: Any) -> bool:
    """Whether a returned ``value`` is read as ``(body, status)`` or ``(body, status, headers)``."""
    return type(value) is tuple and len(value) in (2, 3) and isinstance(value[1], int)


def checked_status(status: int) -> int:
    """``status`` of a returned tuple, unless no server can send it."""
    if not 100 <= status <= 999:
        raise ValueError(
            f"a handler returned a tuple with the status {int(status)}, which is not between 100 and 999; "
            "return a list to send a tuple as data"
        )
    return status


# ---------------------------------------------------------------------------
# One walk through a value
# ---------------------------------------------------------------------------


class _Walk:
    """The tuples found in one value or one request."""

    __slots__ = ("found", "todo", "seen", "left", "limit")

    def __init__(self, limit: int) -> None:
        #: The tuples, and the default that some of them may be a part of.
        self.found: list[tuple[list[Any], Any]] = []
        self.todo: list[tuple[_Node, list[Any], Any]] = []
        self.seen: dict[_Node, set[int]] = {}
        #: How many values made by code of the app may still be looked at.
        self.left = limit
        #: How many containers and records one place opens. A client cannot send more than one with each byte, so only
        #: a value that a pipe took from elsewhere, such as a table of the app, gets there.
        self.limit = limit

    def run(self, node: _Node, value: Any) -> None:
        todo = self.todo
        todo.append((node, [value], _NOTHING))
        while todo:
            node, values, default = todo.pop()
            node.look(values, default, self)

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

    def look(self, values: list[Any], default: Any, walk: _Walk) -> None:
        """All members of a union, or what an alias stands for. Each takes the values of its class."""
        for part in self.parts:
            if part.useful:
                walk.todo.append((part, values, default))


#: The place of a type that can have no tuple in it.
_NO_TUPLE = _Node()


class _Items(_Node):
    """``list[T]``, ``tuple[T, U]`` and the like."""

    __slots__ = ("tuples",)

    def __init__(self, *, tuples: bool) -> None:
        super().__init__()
        #: Whether the type is a tuple. A value of another type, such as ``Sequence[T]``, can still be one.
        self.tuples = tuples

    def look(self, values: list[Any], default: Any, walk: _Walk) -> None:
        values = walk.fresh(self, [value for value in values if id(type(value)) in _SEQUENCE_IDS])
        if not values:
            return
        if self.tuples:
            walk.found.append(([value for value in values if type(value) is tuple], default))
        below = [part for part in self.parts if part.useful]
        if below:
            items = list(chain.from_iterable(values))
            for part in below:
                walk.todo.append((part, items, default))


class _Entries(_Node):
    """``dict[K, V]`` and the like: the first part is for the keys, the second for the values."""

    __slots__ = ()

    def look(self, values: list[Any], default: Any, walk: _Walk) -> None:
        values = walk.fresh(self, [value for value in values if id(type(value)) in _MAPPING_IDS])
        keys, items = self.parts
        if keys.useful:
            walk.todo.append((keys, list(chain.from_iterable(values)), default))
        if items.useful:
            walk.todo.append((items, list(chain.from_iterable(map(dict.values, values))), default))


class _Plain(_Node):
    """What code of the app returned: the value itself, and builtin containers in and around it."""

    __slots__ = ()

    def look(self, values: list[Any], default: Any, walk: _Walk) -> None:
        opened = [
            value for value in values if id(type(value)) in _SEQUENCE_IDS or id(type(value)) in _MAPPING_IDS
        ]
        if not opened:
            return
        opened = walk.fresh(self, opened)
        walk.found.append(([value for value in opened if type(value) is tuple], default))
        items: list[Any] = []
        for value in opened:
            if walk.left <= 0:
                break
            count = len(items)
            try:
                items.extend(islice(value, walk.left))
                if isinstance(value, dict):
                    items.extend(islice(dict.values(value), walk.left))
            except RuntimeError:  # another thread of the app changes it
                pass
            walk.left -= len(items) - count
        if items:
            walk.todo.append((self, items, default))


@dataclasses.dataclass(slots=True)
class _Field:
    name: str
    node: _Node
    #: The value, or ``_NOTHING``. Never runs code of the app.
    get: Callable[[Any], Any]
    #: What the app would have taken without a value of the client, or the function that makes it.
    default: Any = _NOTHING
    factory: Any = None


@dataclasses.dataclass(slots=True)
class _Default:
    """The function that makes the default of a field. It is only called for a tuple that the handler returns."""

    make: Callable[[], Any]


class _Record(_Node):
    """A model, dataclass, ``TypedDict`` ... with the fields that can have a tuple in them."""

    __slots__ = ("cls", "fields", "sent_only", "extra", "_known")

    def __init__(self, cls: Any) -> None:
        super().__init__()
        self.cls = cls
        self.fields: list[_Field] = []
        #: Pydantic knows which fields the client sent.
        self.sent_only = False
        #: For the keys that are not declared.
        self.extra: _Node | None = None
        self._known: dict[int, tuple[Any, bool]] = {}

    def _takes(self, kind: Any) -> bool:
        known = self._known.get(id(kind))
        if known is None or known[0] is not kind:
            known = (kind, any(base is self.cls for base in type.__dict__["__mro__"].__get__(kind)))
            if len(self._known) < 1000:
                self._known[id(kind)] = known
        return known[1]

    def look(self, values: list[Any], default: Any, walk: _Walk) -> None:
        values = walk.fresh(self, [value for value in values if self._takes(type(value))])
        if not values:
            return
        if self.sent_only:
            self._look_at_sent(values, default, walk)
            return
        for field in self.fields:
            if not field.node.useful:
                continue
            found = list(map(field.get, values))
            if field.default is not _NOTHING:
                found = [value for value in found if not _equal(value, field.default)]
            made = default if field.factory is None else _Default(field.factory)
            walk.todo.append((field.node, found, made))

    def _look_at_sent(self, values: list[Any], default: Any, walk: _Walk) -> None:
        pairs = [
            (_attribute(value, "__dict__"), _attribute(value, "__pydantic_fields_set__")) for value in values
        ]
        for field in self.fields:
            if field.node.useful:
                name = field.name
                found = [data[name] for data, sent in pairs if name in sent and name in data]
                walk.todo.append((field.node, found, default))
        if self.extra is not None and self.extra.useful:
            extras = [_attribute(value, "__pydantic_extra__") for value in values]
            walk.todo.append((self.extra, [extra for extra in extras if extra], default))


class _Keys(_Record):
    """A ``TypedDict``: a plain dict."""

    __slots__ = ()

    def _takes(self, kind: Any) -> bool:
        return id(kind) in _MAPPING_IDS

    def look(self, values: list[Any], default: Any, walk: _Walk) -> None:
        super().look(values, default, walk)
        if self.extra is not None and self.extra.useful:
            names = {field.name for field in self.fields}
            others = [
                item
                for value in values
                if self._takes(type(value))
                for key, item in dict.items(value)
                if key not in names
            ]
            walk.todo.append((self.extra, others, default))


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


def _overrides(cls: type, name: str) -> bool:
    """Whether a class of the app, not of Pydantic, defines the method ``name``."""
    owner = next((base for base in cls.__mro__ if name in base.__dict__), object)
    if owner is object or owner.__module__.partition(".")[0] in ("pydantic", "typing"):
        return False
    # What Pydantic adds to a class with private attributes only sets their defaults.
    return getattr(owner.__dict__[name], "__name__", "") != "init_private_attributes"


def _runs_code(cls: Any) -> bool:
    """Whether code of the app takes part in making an instance of a model, and so could put anything into it."""
    decorators = getattr(cls, "__pydantic_decorators__", None)
    if decorators is not None and any(
        getattr(decorators, kind, None)
        for kind in ("validators", "field_validators", "root_validators", "model_validators")
    ):
        return True
    if is_pydantic_model(cls):
        return any(_overrides(cls, name) for name in ("__init__", "__new__", "model_post_init"))
    return hasattr(cls, "__post_init__") or hasattr(cls, "__attrs_post_init__")


def _harmless(item: Any) -> bool:
    """Whether metadata of an ``Annotated`` type leaves the value as it is."""
    kind = type(item)
    if kind in (dict, list, tuple, set) or id(kind) in _ATOM_IDS:
        return True
    root = kind.__module__.partition(".")[0]
    if root == "pydantic":
        return not hasattr(item, "func") and not hasattr(kind, "__get_pydantic_core_schema__")
    return root in ("annotated_types", "lauren", "msgspec")


def _hints(cls: Any) -> dict[str, Any]:
    """The types of the fields of a class; an unresolved one is left out."""
    from .._di import _safe_class_hints

    try:
        return _safe_class_hints(cls, include_extras=True)
    except Exception:  # names that exist only for type checkers (Python 3.14)
        return {}


def _reader(cls: Any, name: str) -> Callable[[Any], Any]:
    """Reads a field from the slot or the ``__dict__`` of an instance; a property or an ORM attribute never runs."""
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


class _Types:
    """Finds the places for tuples in types, for one kind of codec."""

    __slots__ = ("_loose", "_nodes", "_known", "_kept", "models")

    def __init__(self, *, loose: bool) -> None:
        #: The codec itself can make tuples, as MessagePack does for the keys of a map.
        self._loose = loose
        self._nodes: list[_Node] = []
        self._known: dict[Any, _Node] = {}
        self._kept: list[Any] = []
        #: Classes with validators, whose constants may be answers of the app.
        self.models: list[Any] = []

    def node(self, tp: Any, *, plain: bool = False) -> _Node:
        """The place for the type ``tp``, and with ``plain`` also for what a pipe makes of it."""
        try:
            node = self._node(tp, {})
        except Exception:  # an unusual annotation must not stop an app that starts without this
            node = self._add(_Plain())
        if plain:
            node = self._any_of([node, self._add(_Plain())])
        self._mark()
        return node

    def _add(self, node: Any) -> Any:
        self._nodes.append(node)
        return node

    def _any_of(self, parts: Iterable[_Node]) -> _Node:
        node: _Node = self._add(_Node())
        node.parts.extend(parts)
        return node

    def _mark(self) -> None:
        """Find out from where a tuple can be reached."""
        above: dict[_Node, list[_Node]] = {}
        useful: list[_Node] = []
        for node in self._nodes:
            below = list(node.parts)
            if isinstance(node, _Record):
                below += [field.node for field in node.fields]
                below += [node.extra] if node.extra is not None else []
            for part in below:
                above.setdefault(part, []).append(node)
            if isinstance(node, _Plain) or (isinstance(node, _Items) and node.tuples):
                useful.append(node)
        while useful:
            node = useful.pop()
            if not node.useful:
                node.useful = True
                useful.extend(above.get(node, ()))

    def _unknown(self) -> _Node:
        """For ``Any``: JSON has no tuples, other formats may."""
        return self._add(_Plain()) if self._loose else _NO_TUPLE

    def _node(self, tp: Any, env: dict[Any, Any]) -> _Node:  # noqa: PLR0911, PLR0912
        """``env``: the types that a generic class was given for its type variables."""
        if len(self._nodes) > _MOST_NODES:
            return _NO_TUPLE
        if isinstance(tp, typing.TypeVar) or type(tp).__name__ == "TypeVar":
            return self._variable(tp, env)
        if id(tp) in _ATOM_IDS:
            return _NO_TUPLE
        if tp is Any or tp is object:
            return self._unknown()
        origin, args = typing.get_origin(tp), typing.get_args(tp)
        if origin is typing.Annotated:
            node = self._node(args[0], env)
            if all(map(_harmless, tp.__metadata__)):
                return node
            for item in tp.__metadata__:
                self._note_code(getattr(item, "func", None))
            return self._any_of([node, self._add(_Plain())])
        if origin is typing.Literal:
            return _NO_TUPLE
        if origin in (typing.Union, types.UnionType) or getattr(origin, "_name", "") in _QUALIFIERS:
            return self._any_of([self._node(arg, env) for arg in args])
        base = tp if origin is None else origin
        if id(base) in _SEQUENCE_TYPE_IDS:
            items = self._add(
                _Items(tuples=base in (tuple, collections.abc.Sequence, collections.abc.Collection))
            )
            items.parts.extend(
                [self._node(arg, env) for arg in args if arg is not Ellipsis] if args else [self._unknown()]
            )
            return items
        if id(base) in _MAPPING_TYPE_IDS:
            entries = self._add(_Entries())
            if base is collections.Counter:
                args = (*args, int)
            keys, values = args if len(args) == 2 else (Any, Any)
            entries.parts.extend([self._node(keys, env), self._node(values, env)])
            return entries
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
        return self._any_of([self._node(option, {}) for option in options]) if options else self._unknown()

    def _alias(self, tp: Any, base: Any, args: Any, env: dict[Any, Any]) -> _Node:
        """``NewType`` and ``type X = ...``, which may contain itself."""
        key, args = self._key(base, args, env)
        node = self._known.get(key)
        if node is None:
            node = self._known[key] = self._any_of([])
            target = getattr(base, "__supertype__", None) or getattr(base, "__value__", None)
            if target is not None:
                node.parts.append(self._node(target, dict(zip(getattr(base, "__type_params__", ()), args))))
        return node

    def _key(self, base: Any, args: Any, env: dict[Any, Any]) -> tuple[Any, tuple[Any, ...]]:
        args = tuple(_given(arg, env) for arg in args)
        self._kept.append((base, args))
        try:
            hash(args)
        except TypeError:
            return (id(base), tuple(map(id, args))), args
        return (id(base), args), args

    def _class(self, tp: Any, base: Any, args: Any, env: dict[Any, Any]) -> _Node:
        key, args = self._key(base, args, env)
        known = self._known.get(key)
        if known is not None:
            return known
        env = dict(zip(getattr(base, "__parameters__", ()), args))
        code = _runs_code(base)
        if code:
            self.models.append(base)
        record: _Record
        if is_pydantic_model(base):
            record = self._known[key] = self._add(_Record(base))
            record.sent_only = True
            for name, info in base.model_fields.items():
                node = self._node(info.annotation, env)
                if code or not all(map(_harmless, info.metadata)):
                    node = self._any_of([node, self._add(_Plain())])
                    for item in info.metadata:
                        self._note_code(getattr(item, "func", None))
                record.fields.append(_Field(name, node, _reader(base, name)))
            if base.model_config.get("extra") == "allow":
                record.extra = self._node(_hints(base).get("__pydantic_extra__", dict[str, Any]), env)
            return record
        if is_typeddict(base):
            record = self._known[key] = self._add(_Keys(base))
            for name, hint in _hints(base).items():
                record.fields.append(_Field(name, self._node(hint, env), _entry(name)))
            extra = getattr(base, "__extra_items__", None)
            if extra is not None and getattr(extra, "__name__", "") not in ("NoExtraItems", "Never"):
                record.extra = self._node(extra, env)
            return record
        defaults = _defaults(base)
        if defaults is None:
            secret = [
                arg for arg in args if base.__module__ == "pydantic.types" and base.__name__ == "Secret"
            ]
            if not secret:
                return _NO_TUPLE  # nothing is known about the class
            record = self._known[key] = self._add(_Record(base))
            record.fields.append(_Field("", self._node(secret[0], env), _reader(base, "_secret_value")))
            return record
        record = self._known[key] = self._add(_Record(base))
        hints = _hints(base)
        for name, default, factory in defaults:
            hint = hints.get(name, Any)
            if id(hint) in _ATOM_IDS and not code:
                continue
            node = self._node(hint, env)
            if code:
                node = self._any_of([node, self._add(_Plain())])
            get = _reader(base, name)
            if issubclass(base, tuple):
                get = _place(base._fields.index(name))
            record.fields.append(_Field(name, node, get, default, factory))
        return record

    def _note_code(self, function: Any) -> None:
        if function is not None:
            self.models.append(function)


def _given(tp: Any, env: dict[Any, Any]) -> Any:
    """``tp`` with the type variables replaced."""
    if not env:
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


def _entry(name: str) -> Callable[[Any], Any]:
    return lambda value: dict.get(value, name, _NOTHING)


def _place(index: int) -> Callable[[Any], Any]:
    return lambda value: tuple.__getitem__(value, index)


def _defaults(cls: Any) -> list[tuple[str, Any, Any]] | None:
    """The fields of a dataclass, Struct, ``NamedTuple`` or attrs class: ``(name, default, default factory)``."""
    if is_dataclass(cls):
        missing = dataclasses.MISSING
        return [
            (
                field.name,
                _NOTHING if field.default is missing else _pydantic_default(field.default)[0],
                _pydantic_default(field.default)[1]
                if field.default_factory is missing
                else field.default_factory,
            )
            for field in dataclasses.fields(cls)
        ]
    if is_msgspec_struct(cls):
        names, values = cls.__struct_fields__, cls.__struct_defaults__
        found = []
        for name, default in zip(names, (*[_NOTHING] * (len(names) - len(values)), *values)):
            factory = getattr(default, "factory", None) if type(default).__name__ == "Factory" else None
            found.append((name, _NOTHING if factory is not None else default, factory))
        return found
    if issubclass(cls, tuple) and hasattr(cls, "_fields"):
        return [(name, cls._field_defaults.get(name, _NOTHING), None) for name in cls._fields]
    if "__attrs_attrs__" in cls.__dict__:
        found = []
        for item in cls.__attrs_attrs__:
            factory = getattr(item.default, "factory", None)
            if getattr(item.default, "takes_self", False):
                factory, default = None, _NOTHING
            else:
                default = _NOTHING if factory is not None else item.default
            found.append((item.name, default, factory))
        return found
    return None


def _pydantic_default(default: Any) -> tuple[Any, Any]:
    """The default and factory in a ``pydantic.Field(...)`` that a dataclass has as its default."""
    if type(default).__name__ != "FieldInfo":
        return default, None
    if default.default_factory is not None:
        takes_data = getattr(default, "default_factory_takes_validated_data", False)
        return _NOTHING, None if takes_data else default.default_factory
    return (_NOTHING if default.is_required() else default.default), None


# ---------------------------------------------------------------------------
# Startup: answers that the app itself has ready
# ---------------------------------------------------------------------------


def _constants(functions: Iterable[Any]) -> dict[int, tuple[Any, ...]]:
    """Tuples such as ``NOT_FOUND = {...}, 404`` that the code of pipes and validators can return, by ``id``.

    They exist when the app starts, so nothing a client sent can be one of them.
    """
    values: list[Any] = []
    packages: set[str] = set()
    for function in functions:
        module = sys.modules.get(getattr(function, "__module__", None) or "")
        if module is not None:
            packages.add(module.__name__.partition(".")[0])
            values.extend(vars(module).values())
        if type(function) not in (types.FunctionType, types.BuiltinFunctionType, types.MethodType):
            for base in (function if isinstance(function, type) else type(function)).__mro__[:-1]:
                values.extend(vars(base).values())
            values.extend([] if isinstance(function, type) else _attribute(function, "__dict__").values())
        values.append(function)
        values.append(getattr(function, "transform", None))
    found: dict[int, tuple[Any, ...]] = {}
    seen: set[int] = set()
    for _ in range(3):  # a table of a class of a module
        below: list[Any] = []
        for value in values:
            if id(value) in seen:
                continue
            seen.add(id(value))
            kind = type(value)
            if kind is tuple or kind is list:
                if sets_status(value):
                    found[id(value)] = value
                elif len(value) <= _LIMIT:
                    below.extend(value)
            elif kind is dict:
                if len(value) <= _LIMIT:
                    below.extend(tuple(value.values()))
            elif kind is types.ModuleType or issubclass(
                kind, type
            ):  # not ``isinstance``: it asks lazy proxies
                space = vars(value)
                name = space.get("__module__" if kind is not types.ModuleType else "__name__")
                if str(name).partition(".")[0] in packages:
                    below.extend(tuple(space.values()))
            elif kind in (staticmethod, classmethod, types.MethodType):
                below.append(value.__func__)
            elif kind is types.FunctionType:
                below.extend(_ready_in(value))
        values = below
    return found


def _ready_in(function: types.FunctionType) -> list[Any]:
    """The constants in the code of a function, and what it encloses."""
    found: list[Any] = []
    codes = [function.__code__]
    while codes:
        for constant in codes.pop().co_consts:
            (codes if isinstance(constant, types.CodeType) else found).append(constant)
    for cell in function.__closure__ or ():
        try:
            found.append(cell.cell_contents)
        except ValueError:  # still empty
            pass
    wrapped = function.__dict__.get("__wrapped__")
    return found if wrapped is None else [*found, wrapped]


# ---------------------------------------------------------------------------
# One request
# ---------------------------------------------------------------------------


class Received:
    """The tuples one request brought.

    They are kept, so that no other object can get the same ``id``. Those that arrive while the handler runs are kept
    apart: as a stream can go on for ever, those that nobody else has any more are dropped from time to time.
    """

    __slots__ = ("_constants", "_found", "_later", "_limit")

    def __init__(self, constants: dict[int, tuple[Any, ...]], found: list[tuple[list[Any], Any]]) -> None:
        self._constants = constants
        self._found = found
        self._later: dict[int, tuple[Any, Any]] = {}
        self._limit = 256

    def note(self, node: _Node, value: Any, size: int) -> None:
        """Remember what is in a ``value`` that the handler gets while it runs."""
        walk = _Walk(_LIMIT + size)
        walk.run(node, value)
        for batch, default in walk.found:
            for item in batch:
                if sets_status(item):
                    self._later[id(item)] = (item, default)
        if len(self._later) > self._limit:
            self._forget()
            self._limit = max(256, 2 * len(self._later))

    def _forget(self) -> None:
        count = getattr(sys, "getrefcount", None)
        if count is None:  # PyPy
            return
        self._later[0] = (object(), None)  # nobody else has this one
        counts = {key: count(entry[0]) for key, entry in self._later.items()}
        self._later = {key: entry for key, entry in self._later.items() if counts[key] > counts[0]}

    def as_data(self, result: Any) -> Any:
        """The ``result`` of a handler, with a tuple from the request as a list: the same JSON, but no status."""
        from ..responses import RESULT_TYPES

        if sets_status(result):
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
        if key in self._constants:
            return False
        known = self._later.get(key)
        defaults = [] if known is None else [known[1]]
        defaults += [default for batch, default in self._found if key in map(id, batch)]
        return bool(defaults) and not any(_is_part_of(item, default) for default in defaults)


def _is_part_of(item: Any, default: Any) -> bool:
    """Whether the function that makes the default of a field makes a tuple like ``item``."""
    if not isinstance(default, _Default):
        return False
    walk, plain = _Walk(_LIMIT), _Plain()
    try:
        walk.run(plain, default.make())
    except Exception:
        return False
    return any(_equal(item, other) for batch, _ in walk.found for other in batch)


class Watch:
    """What to look into for one route."""

    __slots__ = ("_parameters", "_constants")

    def __init__(self, parameters: list[tuple[str, _Node, Any]], constants: dict[int, Any]) -> None:
        #: The name, where its tuples are, and the default the app declared.
        self._parameters = parameters
        self._constants = constants

    @property
    def names(self) -> tuple[str, ...]:
        return tuple(name for name, _, _ in self._parameters)

    def begin(self, arguments: dict[str, Any], request: Any) -> Received:
        """Look into the ``arguments`` before the handler gets them."""
        from ..extractors import MergePatch
        from ..streaming import StreamReader

        size = _size(request)
        walk = _Walk(_LIMIT + size)
        received = Received(self._constants, walk.found)
        for name, node, default in self._parameters:
            value = arguments[name]
            if type(value) is StreamReader:
                value._received = functools.partial(received.note, node)
            elif type(value) is MergePatch:
                value._received = functools.partial(received.note, node, size=size)
            elif value is not default:
                walk.run(node, value)
        walk.seen.clear()
        return received


def _size(request: Any) -> int:
    """How many bytes the client has sent."""
    body = request._body
    size = request.__dict__.get("__lauren_body_bytes_read__", 0) if body is None else len(body)
    size += request._streamed + len(request._path) + len(request._raw_query_string)
    for name, value in request._headers.raw():
        size += len(name) + len(value)
    return size


def watch(extractions: Iterable[Any]) -> Watch | None:
    """What to look into at each request, or ``None`` when no parameter can have a tuple in it."""
    client = [
        ext
        for ext in extractions
        if ext.pipes
        and (ext.source in _RAW_SOURCES or ext.source in _CLIENT_SOURCES)
        or ext.source in _CLIENT_SOURCES
        and (id(ext.inner_type) not in _ATOM_IDS or ext.converter is not None)
    ]
    if not client:
        return None
    types = _Types(loose=any(map(_reads_other_formats, client)))
    parameters = []
    code: list[Any] = []
    for ext in client:
        made = bool(ext.pipes) or ext.converter is not None
        node = types.node(Any if ext.source in _RAW_SOURCES else ext.inner_type, plain=made)
        if node.useful:
            parameters.append((ext.name, node, _declared_default(ext)))
            code += [*ext.pipes, *([] if ext.converter is None else [type(ext.converter)])]
    if not parameters:
        return None
    return Watch(parameters, _constants([*code, *types.models]))


def _declared_default(ext: Any) -> Any:
    if ext.has_default:
        return ext.default
    declared = getattr(ext.field_descriptor, "default", ...)
    return _NOTHING if declared is ... else declared


def _reads_other_formats(ext: Any) -> bool:
    """Whether another codec than lauren's for JSON may read the body."""
    decoding = getattr(ext.compiled, "decoding", None)
    if decoding is None:
        return False
    return decoding.single is None or not type(decoding.single).__module__.startswith("lauren.")


__all__ = ["Received", "Watch", "checked_status", "sets_status", "watch"]
