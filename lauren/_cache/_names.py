"""Bring a cached model into the form its own library reads. (private)

An entry is written like a response: with the names of the fields, and with asterisks for a secret. A model with aliases
reads other names, and fills the fields it does not find with their defaults. So the names are changed before an entry
is validated, and an entry with a masked secret is refused. Entries themselves stay as they are, for the code that reads
them without a type.
"""

from __future__ import annotations

import inspect
import logging
import sys
import types
import typing
from collections.abc import Iterator, Mapping
from itertools import islice
from typing import Any, TypeVar

from .._validation import is_dataclass, is_msgspec_struct, is_pydantic_model, is_typeddict

_log = logging.getLogger("lauren.cache")

#: What Pydantic and :class:`lauren.config.Secret` write for a secret.
_MASK = "*" * 10


class MaskedSecret(Exception):
    """The entry has asterisks where the model has a secret."""


class _Fields:
    """What is known of a class. A field is known by its Python name."""

    __slots__ = (
        "stored",
        "paths",
        "types",
        "tags",
        "dropped",
        "renames",
        "either",
        "aliases",
        "keys",
        "required",
        "extra",
    )

    def __init__(self) -> None:
        #: Key in an entry -> field.
        self.stored: dict[str, str] = {}
        #: Field -> where its class reads it: one key, or several for a Pydantic ``AliasPath``.
        self.paths: dict[str, tuple[str | int, ...]] = {}
        self.types: dict[str, Any] = {}
        #: Key in an entry -> the only values it has for this class.
        self.tags: dict[str, tuple[Any, ...]] = {}
        #: Keys that are written, but not read.
        self.dropped: frozenset[str] = frozenset()
        #: An entry has to be changed before the class can read it.
        self.renames = False
        #: Some encoders write the names of the fields, others the aliases.
        self.either = False
        #: Alias -> field, and all keys that tell of this class. Filled in by :meth:`done`.
        self.aliases: dict[str | int, str] = {}
        self.keys: frozenset[str | int] = frozenset()
        #: The fields without a default.
        self.required: set[str] = set()
        #: The type of the values that belong to no field.
        self.extra: Any = Any

    def add(self, name: str, tp: Any, path: tuple[str | int, ...], key: str) -> None:
        self.stored[key] = name
        self.types[name] = tp
        self.paths[name] = path
        self.renames = self.renames or path != (key,)
        if typing.get_origin(tp) is typing.Literal:
            self.tags[key] = typing.get_args(tp)

    def done(self) -> _Fields:
        self.aliases = {path[0]: name for name, path in self.paths.items() if len(path) == 1}
        self.keys = frozenset({*self.stored, *(path[0] for path in self.paths.values()), *self.tags})
        return self


def _path(field: Any, name: str) -> tuple[str | int, ...]:
    """Where Pydantic looks for a field first."""
    alias = field.validation_alias if field.validation_alias is not None else field.alias
    choices = getattr(alias, "choices", None)
    if choices:
        alias = next((choice for choice in choices if isinstance(choice, str)), choices[0])
    if isinstance(alias, str):
        return (alias,)
    return tuple(getattr(alias, "path", None) or (name,))


def _extra_type(cls: Any) -> Any:
    """``X`` of a model with ``__pydantic_extra__: dict[str, X]``."""
    for base in cls.__mro__:
        if base.__module__.startswith("pydantic."):
            break
        try:
            hint = inspect.get_annotations(base).get("__pydantic_extra__")
            if isinstance(hint, str):
                hint = eval(hint, vars(sys.modules[base.__module__]), dict(vars(base)))  # noqa: S307 - as Pydantic does
        except Exception:  # noqa: BLE001 - a name that is known to nobody here
            return Any
        if hint is not None:
            args = typing.get_args(hint)
            return args[1] if len(args) == 2 else Any
    return Any


def _is_named_tuple(tp: Any) -> bool:
    cls = typing.get_origin(tp) or tp
    return isinstance(cls, type) and issubclass(cls, tuple) and hasattr(cls, "_fields")


def _filled(value: Any, params: Any, args: tuple[Any, ...]) -> Any:
    """``value`` with ``args`` in the place of the type variables ``params``."""
    given = dict(zip(params, args))
    if isinstance(value, TypeVar):
        return given.get(value, value)
    wanted = getattr(value, "__parameters__", ()) if given else ()
    return value[tuple(given.get(param, Any) for param in wanted)] if wanted else value


def _pydantic_fields(cls: Any) -> _Fields:
    found = _Fields()
    config = getattr(cls, "model_config", None) or getattr(cls, "__pydantic_config__", None) or {}
    fields = cls.model_fields if is_pydantic_model(cls) else cls.__pydantic_fields__
    paths = {name: _path(field, name) for name, field in fields.items()}
    if config.get("populate_by_name") or config.get("validate_by_name"):
        # The names do as they are, and a validator may expect them, unless one is where another field is read.
        by_alias = any(path[0] in paths and path != (name,) for name, path in paths.items())
    else:
        by_alias = True
    if config.get("validate_by_alias") is False:
        by_alias = False
    aliases: dict[str, str] = {}
    for name, field in fields.items():
        found.add(name, field.annotation, paths[name] if by_alias else (name,), name)
        if field.is_required():
            found.required.add(name)
        if config.get("serialize_by_alias"):
            aliases[field.serialization_alias or field.alias or name] = name
    found.stored.update(aliases)
    if config.get("extra") == "allow":
        found.extra = _extra_type(cls)
    # ``model_computed_fields`` can be read from the class in newer versions only.
    computed = cls.__pydantic_decorators__.computed_fields
    keys = {*computed, *(field.info.alias for field in computed.values() if field.info.alias)}
    found.dropped = frozenset(keys - found.stored.keys())
    found.renames = found.renames or bool(found.dropped)
    return found.done()


def _fields_of(tp: Any) -> _Fields | None:
    cls = typing.get_origin(tp) or tp
    if is_pydantic_model(cls) or (is_dataclass(cls) and hasattr(cls, "__pydantic_fields__")):
        return _pydantic_fields(cls)
    found = _Fields()
    if is_msgspec_struct(cls):
        import msgspec

        found.either = True
        for field in msgspec.structs.fields(tp):
            # Most encoders write the name of the field, that of msgspec the one it reads.
            found.add(field.name, field.type, (field.encode_name,), field.name)
            if field.required:
                found.required.add(field.name)
        config = cls.__struct_config__
        if config.tag is not None:
            found.tags[config.tag_field] = (config.tag,)
        return found.done()
    if is_dataclass(cls) or is_typeddict(cls) or _is_named_tuple(cls):
        from .._di import _safe_class_hints

        params, args = getattr(cls, "__parameters__", ()), typing.get_args(tp)
        for name, hint in _safe_class_hints(cls).items():
            found.add(name, _filled(hint, params, args), (name,), name)
        return found.done()
    return None


def _place(out: dict[str, Any], path: tuple[str | int, ...], value: Any) -> None:
    """Put ``value`` at ``path``, next to the values of other fields that share its beginning."""
    target: Any = out
    for step, following in zip(path, [*path[1:], None]):
        if isinstance(step, int):
            if step < 0:
                raise ValueError("the length of the list is not in the entry")
            target.extend([None] * (step + 1 - len(target)))
        if following is None:
            target[step] = value
        else:
            inner = target[step] if isinstance(step, int) else target.get(step)
            if inner is None:
                inner = target[step] = [] if isinstance(following, int) else {}
            target = inner


def _alias_value(tp: Any) -> Any:
    """What ``type X = ...`` stands for, with the arguments of ``X[...]`` filled in. ``None`` for other types."""
    if isinstance(tp, type) or not hasattr(tp, "__value__"):
        return None
    args = typing.get_args(tp)
    return _filled(tp.__value__, typing.get_origin(tp).__type_params__, args) if args else tp.__value__


def _is_exactly(tp: Any, value: Any) -> bool:
    """Whether ``value`` is a plain value of type ``tp`` already, so that Pydantic prefers ``tp`` in a union."""
    if tp in (str, int, float, bool, type(None)):
        return type(value) is tp or (tp is type(None) and value is None)
    origin, args = typing.get_origin(tp), typing.get_args(tp)
    if origin in (typing.Union, types.UnionType):
        return any(_is_exactly(arg, value) for arg in args)
    if origin is list and args:
        return isinstance(value, list) and all(_is_exactly(args[0], item) for item in value)
    if _is_mapping(tp) and len(args) == 2:
        return isinstance(value, dict) and all(_is_exactly(args[1], item) for item in value.values())
    return False


def _is_mapping(tp: Any) -> bool:
    origin = typing.get_origin(tp)
    return isinstance(origin, type) and issubclass(origin, Mapping)


def _flat(members: tuple[Any, ...]) -> Iterator[Any]:
    """The members of a union, those of the unions in it included."""
    for member in members:
        origin = typing.get_origin(member)
        if origin is typing.Annotated:
            yield from _flat(typing.get_args(member)[:1])
        elif origin in (typing.Union, types.UnionType):
            yield from _flat(typing.get_args(member))
        elif (value := _alias_value(member)) is not None:
            yield from _flat((value,))
        else:
            yield member


class Reader:
    """Changes entries for one type."""

    def __init__(self, tp: Any, *, only_secrets: bool = False) -> None:
        self._type = tp
        #: Give an entry back as it is, unless it has a masked secret.
        self._only_secrets = only_secrets
        self._known: dict[Any, _Fields | None] = {}
        self._warned = False
        self._needed: bool | None = None

    def _fields(self, tp: Any) -> _Fields | None:
        if not isinstance(typing.get_origin(tp) or tp, type):
            return None
        try:
            if tp not in self._known:
                self._known[tp] = _fields_of(tp)
            return self._known[tp]
        except TypeError:  # no hash, such as ``Box[Annotated[int, {"unit": "ms"}]]``
            return _fields_of(tp)

    def __call__(self, data: Any) -> Any:
        if self._needed is None:  # asked with the first entry, when all types are complete
            self._needed = self._is_needed()
        if not self._needed:
            return data
        try:
            read = self._read(self._type, data)
            return data if self._only_secrets else read
        except MaskedSecret:
            if not self._warned:
                self._warned = True
                _log.warning(
                    "The cache does not store the secret in %s, only asterisks. Reading it with type= is always a miss. "
                    "Leave the secret out of what you cache",
                    getattr(self._type, "__name__", self._type),
                )
            raise
        except (ValueError, RecursionError):
            if self._only_secrets:
                return data  # nothing is renamed, so nothing is in the way
            raise

    def _is_needed(self) -> bool:
        """Most types have no alias, computed field or secret: their entries are validated as they are."""
        seen: dict[int, Any] = {}
        todo = [self._type]
        while todo:
            tp = todo.pop()
            if id(tp) in seen or typing.get_origin(tp) is typing.Literal:
                continue
            seen[id(tp)] = tp
            if hasattr(typing.get_origin(tp) or tp, "get_secret_value"):
                return True
            args = typing.get_args(tp)
            todo.extend(args[:1] if typing.get_origin(tp) is typing.Annotated else args)
            todo.append(_alias_value(tp))
            fields = self._fields(tp)
            if fields is not None:
                if fields.renames and not self._only_secrets:
                    return True
                todo.extend((*fields.types.values(), fields.extra))
        return False

    def _read(self, tp: Any, data: Any) -> Any:
        if data is None or isinstance(data, (bool, int, float)):
            return data
        origin, args = typing.get_origin(tp), typing.get_args(tp)
        if origin is typing.Annotated:
            return self._read(args[0], data)
        if (value := _alias_value(tp)) is not None:
            return self._read(value, data)
        if origin in (typing.Union, types.UnionType):
            return self._read(self._member(tuple(_flat(args)), data), data)
        if getattr(tp, "__pydantic_root_model__", False):
            return self._read(tp.model_fields["root"].annotation, data)
        if isinstance(data, str):
            if data == _MASK and hasattr(origin or tp, "get_secret_value"):
                raise MaskedSecret
            return data
        if isinstance(data, list):
            if _is_named_tuple(tp) and (fields := self._fields(tp)) is not None:
                hints = [fields.types.get(name, Any) for name in (origin or tp)._fields]
                return [self._read(hint, item) for hint, item in zip(hints, data)] + data[len(hints) :]
            if not args:
                return data
            if origin is tuple and args[-1] is not Ellipsis:
                return [self._read(arg, item) for arg, item in zip(args, data)] + data[len(args) :]
            return [self._read(args[0], item) for item in data]
        fields = self._fields(tp)
        if fields is not None:
            return self._renamed(fields, data)
        if len(args) == 2:
            return {key: self._read(args[1], item) for key, item in data.items()}
        return data

    def _renamed(self, fields: _Fields, data: dict[str, Any]) -> dict[str, Any]:
        aliases = fields.aliases
        # Written with the aliases: then a key that is a field and the alias of another one is the alias.
        by_name = all(key in fields.stored or key not in aliases for key in data)
        if (
            by_name
            and fields.either
            and any(aliases.get(key, name) != name for key, name in fields.stored.items())
        ):
            by_name = self._has_names(fields, data)
        out: dict[str, Any] = {}
        for key, value in data.items():
            if key in fields.dropped:
                continue
            name = fields.stored.get(key) if by_name or key not in aliases else aliases[key]
            if name is None:
                out[key] = self._read(fields.extra, value)
            else:
                _place(out, fields.paths[name], self._read(fields.types[name], value))
        return out

    @staticmethod
    def _has_names(fields: _Fields, data: dict[str, Any]) -> bool:
        """Tell names from aliases if the alias of one field is the name of another: by the order of the fields."""
        keys = [key for key in data if key in fields.stored or key in fields.aliases]
        if keys == list(fields.stored):
            return True
        if keys == list(fields.aliases):
            return False
        raise ValueError("the names in the entry can be fields or aliases")

    def _member(self, members: tuple[Any, ...], data: Any) -> Any:
        """The member of a union that ``data`` was most likely written from."""
        if isinstance(data, str):
            return next((m for m in members if hasattr(typing.get_origin(m) or m, "get_secret_value")), Any)
        best: tuple[int, bool] | None = None
        chosen: Any = Any
        for member in members:
            rank = self._rank(member, data, 3)
            if rank is not None and (best is None or rank > best):
                best, chosen = rank, member
        return chosen

    def _rank(self, tp: Any, data: Any, depth: int) -> tuple[int, bool] | None:
        """How well ``data`` fits ``tp``, ``None`` for not at all. Of a list or dict, the first item tells."""
        if isinstance(data, dict) and _is_mapping(tp) and _is_exactly(tp, data):
            return (2 * len(data) + 1, True)
        if getattr(tp, "__pydantic_root_model__", False):
            tp = tp.model_fields["root"].annotation
        origin, args = typing.get_origin(tp), typing.get_args(tp)
        if isinstance(data, dict):
            fields = self._fields(tp)
            if fields is not None:
                if any(key in data and data[key] not in values for key, values in fields.tags.items()):
                    return None
                known = len(fields.keys & data.keys())
                score = 2 * known - len(data.keys() - fields.keys - fields.dropped)
                missing = fields.required - data.keys()
                if missing:  # an entry can have them under their aliases
                    missing = {name for name in missing if fields.paths[name][0] not in data}
                    score -= 100 * len(missing)
                return (score, not fields.renames)
            if not _is_mapping(tp):
                return None
            items, item_type = iter(data.values()), args[1] if len(args) == 2 else Any
        elif isinstance(data, list):
            if _is_named_tuple(tp):
                return (0, False) if len(data) <= len((origin or tp)._fields) else None
            if not args or not isinstance(origin, type) or _is_mapping(tp) or self._fields(tp) is not None:
                return None
            items, item_type = iter(data), args[0]
        else:
            return None
        ranks: list[tuple[int, bool] | None] = []
        if depth:
            ranks = [self._rank(m, item, depth - 1) for item in islice(items, 1) for m in _flat((item_type,))]
        return max((rank for rank in ranks if rank is not None), default=(0, False))


__all__ = ["MaskedSecret", "Reader"]
