"""Translation of msgspec error messages to validation issues (private).

Separate from :mod:`._backends` because compiling these patterns is a visible part of
``import lauren`` and only apps with msgspec need them; :class:`~lauren._schema._backends.MsgspecStructNode`
and :class:`~lauren._schema._params.ValidationRuntime` load the module while the app is built.
"""

from __future__ import annotations

import re
from typing import Any

from ._issues import ValidationIssue, make_issue

_MSGSPEC_LOC = re.compile(r"\.([^.\[]+)|\[(\d+)\]|\[(\.\.\.)\]")
_EXPECTED_GOT = re.compile(r"^Expected `([^`]+)`, got `([^`]+)`$")
_EXPECTED_BOUND = re.compile(r"^Expected `([^`]+)` (>=|>|<=|<) (\S+)$")
_EXPECTED_LENGTH = re.compile(r"^Expected `([^`]+)` of length (>=|<=) (\d+)$")
_EXPECTED_MULTIPLE = re.compile(r"^Expected `([^`]+)` that's a multiple of (\S+)$")
_EXPECTED_PATTERN = re.compile(r"^Expected `str` matching regex (.+)$")
_MISSING_FIELD = re.compile(r"^Object missing required field `([^`]+)`$")
_UNKNOWN_FIELD = re.compile(r"^Object contains unknown field `([^`]+)`$")
_INVALID_ENUM = re.compile(r"^Invalid enum value (.+)$")

_TYPE_CODES = {
    "int": "int_type",
    "float": "float_type",
    "str": "string_type",
    "bool": "bool_type",
    "array": "list_type",
    "object": "dict_type",
    "null": "none_required",
    "bytes": "bytes_type",
}
_BOUND_TYPES = {
    ">=": ("greater_than_equal", "ge"),
    ">": ("greater_than", "gt"),
    "<=": ("less_than_equal", "le"),
    "<": ("less_than", "lt"),
}
_INVALID_MESSAGES = {
    "Invalid UUID": "uuid_parsing",
    "Invalid RFC3339 encoded datetime": "datetime_parsing",
    "Invalid RFC3339 encoded date": "date_parsing",
    "Invalid RFC3339 encoded time": "time_parsing",
    "Invalid ISO8601 duration": "time_delta_parsing",
    "Invalid decimal string": "decimal_parsing",
    "Invalid base64 encoded string": "bytes_type",
}


def _number(text: str) -> Any:
    try:
        return int(text)
    except ValueError:
        try:
            return float(text)
        except ValueError:
            return text


def msgspec_loc(path: str) -> tuple[str | int, ...]:
    """``$.a[0].b`` → ``("a", 0, "b")``; a hidden dict key (``[...]``) becomes ``"..."``."""
    out: list[str | int] = []
    for name, index, hidden in _MSGSPEC_LOC.findall(path.lstrip("$")):
        if name:
            out.append(name)
        elif index:
            out.append(int(index))
        elif hidden:
            out.append("...")
    return tuple(out)


def translate_msgspec(message: str) -> list[ValidationIssue]:
    """Translate one ``msgspec.ValidationError`` message into issues."""
    text, _, where = message.partition(" - at `")
    loc = msgspec_loc(where.rstrip("`")) if where else ()
    text = text.strip()
    match = _MISSING_FIELD.match(text)
    if match:
        return [make_issue("missing", loc=(*loc, match.group(1)))]
    match = _UNKNOWN_FIELD.match(text)
    if match:
        return [make_issue("extra_forbidden", loc=(*loc, match.group(1)))]
    match = _EXPECTED_GOT.match(text)
    if match:
        expected, got = match.groups()
        if expected == "int" and got == "float":
            return [make_issue("int_from_float", loc=loc)]
        code = _TYPE_CODES.get(expected.split(" ")[0].split("[")[0])
        if code is not None:
            return [make_issue(code, loc=loc)]
        return [make_issue("value_error", ctx={"error": text}, loc=loc, msg=text)]
    match = _EXPECTED_BOUND.match(text)
    if match:
        code, key = _BOUND_TYPES[match.group(2)]
        return [make_issue(code, ctx={key: _number(match.group(3))}, loc=loc)]
    match = _EXPECTED_LENGTH.match(text)
    if match:
        kind, op, size = match.group(1), match.group(2), int(match.group(3))
        key = "min_length" if op == ">=" else "max_length"
        if kind == "str":
            code = "string_too_short" if op == ">=" else "string_too_long"
            return [make_issue(code, ctx={key: size}, loc=loc)]
        if kind == "bytes":
            code = "bytes_too_short" if op == ">=" else "bytes_too_long"
            return [make_issue(code, ctx={key: size}, loc=loc)]
        code = "too_short" if op == ">=" else "too_long"
        field_type = "Dictionary" if kind == "object" else "List"
        bound = "at least" if op == ">=" else "at most"
        msg = f"{field_type} should have {bound} {size} item{'' if size == 1 else 's'}"
        return [make_issue(code, ctx={"field_type": field_type, key: size}, loc=loc, msg=msg)]
    match = _EXPECTED_MULTIPLE.match(text)
    if match:
        return [make_issue("multiple_of", ctx={"multiple_of": _number(match.group(2))}, loc=loc)]
    match = _EXPECTED_PATTERN.match(text)
    if match:
        pattern = match.group(1).strip()
        if len(pattern) >= 2 and pattern[0] == pattern[-1] and pattern[0] in "'\"":
            pattern = pattern[1:-1]
        return [make_issue("string_pattern_mismatch", ctx={"pattern": pattern}, loc=loc)]
    match = _INVALID_ENUM.match(text)
    if match:
        return [make_issue("enum", ctx={"expected": "one of the declared values"}, loc=loc, msg=text)]
    code = _INVALID_MESSAGES.get(text)
    if code is not None:
        return [make_issue(code, loc=loc)]
    return [make_issue("value_error", ctx={"error": text}, loc=loc, msg=text)]


__all__ = ["msgspec_loc", "translate_msgspec"]
