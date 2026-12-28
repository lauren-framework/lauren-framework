"""What Pydantic accepts for a stdlib type and the native validator does not. (private)

Pydantic reads some JSON values more generously than lauren: a Unix timestamp is a ``datetime``, ``true`` is an ``int``,
``"10:00"`` is a ``timedelta``. Under ``ValidationPolicy(stdlib_models="warn")`` such values have always reached the
handler, so where that policy converts, it converts them too (:class:`LenientNode`). :func:`lenient` copies a validator
and lets its scalars take these values. Everything else, models of Pydantic and msgspec included, stays as it is.

Pydantic converts the scalars where it is installed; without it, :data:`_CONVERTERS` follows its rules.
"""

from __future__ import annotations

import datetime
import re
from collections.abc import Callable
from copy import copy
from typing import Any, Literal

from ._issues import _Invalid, make_issue
from ._nodes import (
    BoolNode,
    BytesNode,
    ComplexNode,
    ConstrainedNode,
    DateNode,
    DatetimeNode,
    DecimalNode,
    DictNode,
    DiscriminatedNode,
    EnumNode,
    FloatNode,
    IntNode,
    LiteralNode,
    ModelNode,
    Node,
    OptionalNode,
    PathNode,
    RefNode,
    SequenceNode,
    TimedeltaNode,
    TimeNode,
    TupleNode,
    UnionNode,
    UUIDNode,
    weighs_models,
)
from ._scalars import parse_iso_duration

_NUMBER = re.compile(r"[+-]?\d+(\.\d+)?")
_DURATION = re.compile(
    r"(?P<sign>[+-])?((?P<days>\d+) ?d(ays?)?,? ?)?(?P<hours>\d\d?):(?P<minutes>[0-5]\d)(:(?P<seconds>[0-5]\d(\.\d+)?))?",
    re.IGNORECASE,
)
_ISO_YEARS = re.compile(r"(?P<sign>[+-]?)P((?P<years>\d+)Y)?((?P<months>\d+)M)?(?P<rest>.*)", re.IGNORECASE)
_UTC = datetime.timezone.utc

# A converter raises ``ValueError``, ``TypeError`` or ``OverflowError`` for a value Pydantic refuses as well.


def _number(value: Any) -> float:
    if isinstance(value, str) and _NUMBER.fullmatch(value.strip()):
        return float(value)
    if isinstance(value, (int, float)) and not isinstance(value, bool):
        return value
    raise ValueError


def _text(value: Any) -> str:
    if not isinstance(value, str):
        raise ValueError
    return value.strip().upper()


def _int(node: Any, value: Any) -> Any:
    number = float(value) if isinstance(value, bool) else _number(value)
    if not number.is_integer():
        raise ValueError
    return int(number)


def _float(node: Any, value: Any) -> Any:
    if isinstance(value, bool):
        return float(value)
    raise ValueError


def _bool(node: Any, value: Any) -> Any:
    token = value.lower() if isinstance(value, str) else value
    if token in ("t", "y", 1.0):
        return True
    if token in ("f", "n", 0.0):
        return False
    raise ValueError


def _datetime(node: Any, value: Any) -> Any:
    try:
        seconds = _number(value)
    except ValueError:
        return datetime.datetime.fromisoformat(_text(value))  # ``2024-01-01t10:00:00z``
    if abs(seconds) > 2e10:  # milliseconds
        seconds /= 1000
    return datetime.datetime(1970, 1, 1, tzinfo=_UTC) + datetime.timedelta(seconds=seconds)


def _date(node: Any, value: Any) -> Any:
    moment = _datetime(node, value)
    if moment.time() != datetime.time():
        raise ValueError
    return moment.date()


def _time(node: Any, value: Any) -> Any:
    try:
        seconds = _number(value)
    except ValueError:
        return datetime.time.fromisoformat(_text(value))
    if not 0 <= seconds < 86400:
        raise ValueError
    return (datetime.datetime(1970, 1, 1, tzinfo=_UTC) + datetime.timedelta(seconds=seconds)).timetz()


def _timedelta(node: Any, value: Any) -> Any:
    if isinstance(value, bool):
        return datetime.timedelta(seconds=value)
    iso = _ISO_YEARS.fullmatch(value)
    if iso is not None and (iso["years"] or iso["months"]):  # a year has 365 days, a month 30
        days = 365 * int(iso["years"] or 0) + 30 * int(iso["months"] or 0)
        rest = datetime.timedelta() if iso["rest"] in ("", "T") else parse_iso_duration("P" + iso["rest"])
        if rest is None:
            raise ValueError
        return (datetime.timedelta(days=days) + rest) * (-1 if iso["sign"] == "-" else 1)
    match = _DURATION.fullmatch(value)
    if match is None:
        raise ValueError
    parts = {k: float(v) for k, v in match.groupdict("0").items() if k != "sign"}
    return datetime.timedelta(**parts) * (-1 if match["sign"] == "-" else 1)


def _member(values: Any, value: Any) -> Any:
    for candidate in values:
        if candidate == value:
            return candidate
    raise ValueError


def _enum(node: Any, value: Any) -> Any:
    numeric = issubclass(node.cls, int) and isinstance(value, str)
    return node.cls(_member([m.value for m in node.cls], float(value) if numeric else value))


def _literal(node: Any, value: Any) -> Any:
    return _member(node.values, value)


_CONVERTERS: dict[type, Callable[[Any, Any], Any]] = {
    IntNode: _int,
    FloatNode: _float,
    ComplexNode: _float,
    BoolNode: _bool,
    DatetimeNode: _datetime,
    DateNode: _date,
    TimeNode: _time,
    TimedeltaNode: _timedelta,
    EnumNode: _enum,
    LiteralNode: _literal,
}

_TYPES: dict[type, Callable[[Any], Any]] = {
    IntNode: lambda node: int,
    FloatNode: lambda node: float,
    BoolNode: lambda node: bool,
    DecimalNode: lambda node: node.EXACT[0],
    ComplexNode: lambda node: complex,
    BytesNode: lambda node: bytes,
    UUIDNode: lambda node: node.EXACT[0],
    DatetimeNode: lambda node: datetime.datetime,
    DateNode: lambda node: datetime.date,
    TimeNode: lambda node: datetime.time,
    TimedeltaNode: lambda node: datetime.timedelta,
    PathNode: lambda node: node.cls,
    EnumNode: lambda node: node.cls,
    LiteralNode: lambda node: Literal[node.values],
}


class _LenientScalar(Node):
    """A scalar validator that asks ``convert`` about the values it refuses."""

    __slots__ = ("inner", "convert")

    def __init__(self, inner: Node, convert: Callable[[Any], Any]) -> None:
        super().__init__()
        self.inner = inner
        self.convert = convert
        self.exact_types = inner.exact_types

    def validate(self, value: Any) -> Any:
        try:
            return self.inner.validate(value)
        except _Invalid as exc:
            try:
                return self.convert(value)
            except (
                ValueError,
                TypeError,
                OverflowError,
            ):  # Pydantic's ``ValidationError`` is a ``ValueError``
                raise exc from None

    def is_instance(self, value: Any) -> bool:
        return self.inner.is_instance(value)

    @property
    def label(self) -> str:
        return self.inner.label


def _scalar(node: Node) -> Node:
    from ..streaming import _pydantic_available

    kind = type(node)
    if kind not in _TYPES or getattr(node, "strict", False):
        return node
    if _pydantic_available():
        import pydantic

        try:
            return _LenientScalar(node, pydantic.TypeAdapter(_TYPES[kind](node)).validate_python)
        except Exception:  # noqa: BLE001 - a type this Pydantic version has no schema for
            return node
    converter = _CONVERTERS.get(kind)
    return node if converter is None else _LenientScalar(node, lambda value: converter(node, value))


def lenient(node: Node, _known: dict[int, Node] | None = None) -> Node:
    """A copy of ``node`` that accepts what Pydantic accepts for stdlib types."""
    known: dict[int, Node] = {} if _known is None else _known
    if id(node) in known:
        return known[id(node)]
    made: Any = copy(node)
    known[id(node)] = made  # a recursive type refers to itself

    def part(child: Node) -> Node:
        return lenient(child, known)

    if isinstance(node, RefNode):
        made.target = part(node._node())
    elif isinstance(node, (OptionalNode, ConstrainedNode)):
        made.inner = part(node.inner)
    elif isinstance(node, SequenceNode):
        made.item = part(node.item)
    elif isinstance(node, TupleNode):
        made.items = tuple(map(part, node.items))
    elif isinstance(node, DictNode):
        made.key, made.value = part(node.key), part(node.value)
    elif isinstance(node, UnionNode):
        made.members = tuple(map(part, node.members))
        # What the native validator takes means the same as in a value it takes as a whole.
        made.native = tuple(member for member in node.members if type(member) in _TYPES)
    elif isinstance(node, DiscriminatedNode):
        made.variants = {tag: part(variant) for tag, variant in node.variants.items()}
    elif isinstance(node, ModelNode):
        fields = []
        for field in node.fields:
            field = copy(field)
            field.node = part(field.node)
            fields.append(field)
        made.fields = tuple(fields)
        made._plan = tuple((f.name, f.wire, f.node.validate, f.required) for f in fields)
    else:
        known[id(node)] = made = _scalar(node)
    return made  # type: ignore[no-any-return]


def too_deep() -> _Invalid:
    error = "the value is nested too deeply"
    return _Invalid([make_issue("value_error", ctx={"error": error})])


class LenientNode(Node):
    """``inner``, and what :func:`lenient` adds to it."""

    __slots__ = ("inner", "_lenient", "_native_first")

    def __init__(self, inner: Node) -> None:
        super().__init__()
        self.inner = inner
        self._lenient: Node | None = None  # made for the first value that needs it
        # A union of models weighs its members against each other, so none may be missing.
        self._native_first = not weighs_models(inner)

    def validate(self, value: Any) -> Any:
        try:
            if self._native_first:
                try:
                    return self.inner.validate(value)
                except _Invalid:
                    pass
            if self._lenient is None:
                self._lenient = lenient(self.inner)
            return self._lenient.validate(value)
        except RecursionError:
            raise too_deep() from None


__all__ = ["LenientNode", "lenient", "too_deep"]
