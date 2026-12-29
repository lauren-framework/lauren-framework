"""Bring a cached model into the form its own library reads. (private)

An entry is written like a response: with the names of the fields, and with asterisks for a secret. A model with aliases
reads other names, and fills the fields it does not find with their defaults. So the names are changed before an entry
is validated, and an entry with a masked secret is refused. Entries themselves stay as they are, for the code that reads
them without a type.
"""

from __future__ import annotations

import logging
import types
import typing
from collections.abc import Iterator
from typing import Any

from .._validation import is_dataclass, is_msgspec_struct, is_pydantic_model, is_typeddict

_log = logging.getLogger("lauren.cache")

#: What Pydantic and :class:`lauren.config.Secret` write for a secret.
_MASK = "*" * 10


class MaskedSecret(Exception):
    """The entry has asterisks where the model has a secret."""


class _Fields:
    """What is known of a class. A field is known by its Python name."""

    __slots__ = ("stored", "paths", "types", "tags", "dropped", "renames")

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

    def add(self, name: str, tp: Any, path: tuple[str | int, ...], key: str) -> None:
        self.stored[key] = name
        self.types[name] = tp
        self.paths[name] = path
        self.renames = self.renames or path != (key,)
        if typing.get_origin(tp) is typing.Literal:
            self.tags[key] = typing.get_args(tp)


def _path(field: Any, name: str) -> tuple[str | int, ...]:
    """Where Pydantic looks for a field first."""
    alias = field.validation_alias if field.validation_alias is not None else field.alias
    choices = getattr(alias, "choices", None)
    if choices:
        alias = next((choice for choice in choices if isinstance(choice, str)), choices[0])
    if isinstance(alias, str):
        return (alias,)
    return tuple(getattr(alias, "path", None) or (name,))


def _pydantic_fields(cls: Any) -> _Fields:
    found = _Fields()
    config = getattr(cls, "model_config", None) or getattr(cls, "__pydantic_config__", None) or {}
    fields = cls.model_fields if is_pydantic_model(cls) else cls.__pydantic_fields__
    by_alias = config.get("validate_by_alias") is not False
    aliases: dict[str, str] = {}
    for name, field in fields.items():
        found.add(name, field.annotation, _path(field, name) if by_alias else (name,), name)
        if config.get("serialize_by_alias"):
            aliases[field.serialization_alias or field.alias or name] = name
    found.stored.update(aliases)
    # ``model_computed_fields`` can be read from the class in newer versions only.
    computed = cls.__pydantic_decorators__.computed_fields
    keys = {*computed, *(field.info.alias for field in computed.values() if field.info.alias)}
    found.dropped = frozenset(keys - found.stored.keys())
    found.renames = found.renames or bool(found.dropped)
    return found


def _fields_of(tp: Any) -> _Fields | None:
    cls = typing.get_origin(tp) or tp
    if is_pydantic_model(cls) or (is_dataclass(cls) and hasattr(cls, "__pydantic_fields__")):
        return _pydantic_fields(cls)
    found = _Fields()
    if is_msgspec_struct(cls):
        import msgspec

        for field in msgspec.structs.fields(tp):
            # Most encoders write the name of the field, that of msgspec the one it reads.
            found.add(field.name, field.type, (field.encode_name,), field.name)
        config = cls.__struct_config__
        if config.tag is not None:
            found.tags[config.tag_field] = (config.tag,)
        return found
    if is_dataclass(cls) or is_typeddict(cls):
        from .._di import _safe_class_hints

        for name, hint in _safe_class_hints(cls).items():
            found.add(name, hint, (name,), name)
        return found
    return None


def _place(out: dict[str, Any], path: tuple[str | int, ...], value: Any) -> None:
    """Put ``value`` at ``path``, next to the values of other fields that share its beginning."""
    target: Any = out
    for step, following in zip(path, [*path[1:], None]):
        if isinstance(step, int):
            target.extend([None] * (step + 1 - len(target)))
        if following is None:
            target[step] = value
        else:
            inner = target[step] if isinstance(step, int) else target.get(step)
            if inner is None:
                inner = target[step] = [] if isinstance(following, int) else {}
            target = inner


def _flat(members: tuple[Any, ...]) -> Iterator[Any]:
    """The members of a union, those of the unions in it included."""
    for member in members:
        origin = typing.get_origin(member)
        if origin is typing.Annotated:
            yield from _flat(typing.get_args(member)[:1])
        elif origin in (typing.Union, types.UnionType):
            yield from _flat(typing.get_args(member))
        elif not isinstance(member, type) and hasattr(member, "__value__"):
            yield from _flat((member.__value__,))
        else:
            yield member


class Reader:
    """Changes entries for one type."""

    def __init__(self, tp: Any) -> None:
        self._type = tp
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
            return self._read(self._type, data)
        except MaskedSecret:
            if not self._warned:
                self._warned = True
                _log.warning(
                    "The cache does not store the secret in %s, only asterisks. Reading it with type= is always a miss. "
                    "Leave the secret out of what you cache",
                    getattr(self._type, "__name__", self._type),
                )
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
            if not isinstance(tp, type) and hasattr(tp, "__value__"):
                todo.append(tp.__value__)
            fields = self._fields(tp)
            if fields is not None:
                if fields.renames:
                    return True
                todo.extend(fields.types.values())
        return False

    def _read(self, tp: Any, data: Any) -> Any:
        if data is None or isinstance(data, (bool, int, float)):
            return data
        origin, args = typing.get_origin(tp), typing.get_args(tp)
        if origin is typing.Annotated:
            return self._read(args[0], data)
        if not isinstance(tp, type) and hasattr(tp, "__value__"):  # ``type X = ...``
            return self._read(tp.__value__, data)
        if origin in (typing.Union, types.UnionType):
            return self._read(self._member(tuple(_flat(args)), data), data)
        if getattr(tp, "__pydantic_root_model__", False):
            return self._read(tp.model_fields["root"].annotation, data)
        if isinstance(data, str):
            if data == _MASK and hasattr(origin or tp, "get_secret_value"):
                raise MaskedSecret
            return data
        if isinstance(data, list):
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
        aliases = {path[0]: name for name, path in fields.paths.items() if len(path) == 1}
        # Written with the aliases: then a key that is a field and the alias of another one is the alias.
        by_name = all(key in fields.stored or key not in aliases for key in data)
        out: dict[str, Any] = {}
        for key, value in data.items():
            if key in fields.dropped:
                continue
            name = fields.stored.get(key) if by_name or key not in aliases else aliases[key]
            if name is None:
                out[key] = value
            else:
                _place(out, fields.paths[name], self._read(fields.types[name], value))
        return out

    def _member(self, members: tuple[Any, ...], data: Any) -> Any:
        """The member of a union that ``data`` was most likely written from."""
        if isinstance(data, str):
            return next((m for m in members if hasattr(typing.get_origin(m) or m, "get_secret_value")), Any)
        if isinstance(data, list):
            return next((m for m in members if typing.get_origin(m) in (list, tuple, set, frozenset)), Any)
        best: tuple[Any, ...] = (-1, False)
        chosen: Any = Any
        for member in members:
            fields = self._fields(member)
            if fields is not None:
                if any(key in data and data[key] not in values for key, values in fields.tags.items()):
                    continue
                keys = {*fields.stored, *(path[0] for path in fields.paths.values()), *fields.tags}
                score = 2 * len(keys & data.keys()) - len(data.keys() - keys - fields.dropped)
                rank = (score, not fields.renames)
            elif typing.get_origin(member) is dict:
                rank = (0, False)
            else:
                continue
            if chosen is Any or rank > best:
                best, chosen = rank, member
        return chosen


__all__ = ["MaskedSecret", "Reader"]
