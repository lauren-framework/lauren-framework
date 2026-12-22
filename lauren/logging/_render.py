"""Rendering helpers shared by the backends: nothing in here may raise.

A log call takes arbitrary application objects, so every step that turns one into
text (``str()``, JSON encoding, iteration) can fail or be hostile. These helpers
always return something printable instead of losing the record.
"""

from __future__ import annotations

import json
import math
import re
import sys
import threading
from collections.abc import Mapping
from typing import TYPE_CHECKING, Any, TextIO

if TYPE_CHECKING:
    from .backends import LogEvent

#: Containers nested deeper than this are replaced by a marker.
MAX_DEPTH = 32
TOO_DEEP = "<max depth exceeded>"
CIRCULAR = "<circular reference>"

# C0 and C1 controls, DEL, the Unicode line separators and the bidi overrides: each
# can start a new line, drive a terminal, or reorder what the reader sees.
_CONTROL = re.compile("[\x00-\x1f\x7f-\x9f\u2028\u2029\u202a-\u202e\u2066-\u2069]")
_CONTROL_EXCEPT_LAYOUT = re.compile("[\x00-\x08\x0b-\x1f\x7f-\x9f\u2028\u2029\u202a-\u202e\u2066-\u2069]")
_NAMED = {"\n": "\\n", "\r": "\\r", "\t": "\\t"}


def _escape(match: re.Match[str]) -> str:
    char = match.group()
    named = _NAMED.get(char)
    if named is not None:
        return named
    code = ord(char)
    return f"\\x{code:02x}" if code <= 0xFF else f"\\u{code:04x}"


def safe_str(value: object) -> str:
    """``str(value)``, or a placeholder when the object's ``__str__`` raises."""
    if isinstance(value, str):
        return value
    try:
        return str(value)
    except Exception as exc:
        return f"<unprintable {type(value).__name__}: {type(exc).__name__}>"


def one_line(value: object) -> str:
    """Render ``value`` on one line, with control characters escaped.

    This is what stops ``"ok\\nERROR forged entry"`` from becoming two log lines.
    """
    return _CONTROL.sub(_escape, safe_str(value))


def indented_block(text: str) -> str:
    """Render a traceback: line breaks stay, other controls are escaped.

    Every line is indented, so an exception message that contains a newline cannot
    produce something that looks like a separate log entry.
    """
    clean = _CONTROL_EXCEPT_LAYOUT.sub(_escape, text.replace("\r\n", "\n"))
    return "\n".join(f"  {line}" for line in clean.split("\n"))


def format_pair(key: object, value: object) -> str:
    """Render ``key=value``; strings containing a space or a quote are quoted."""
    if isinstance(value, str) and any(c in value for c in " \"'"):
        return f"{one_line(key)}={one_line(repr(value))}"
    return f"{one_line(key)}={one_line(value)}"


def snapshot(value: Any, _depth: int = 0, _seen: frozenset[int] = frozenset()) -> Any:
    """Copy the containers in ``value`` so that later mutation cannot reach the copy.

    Leaf objects are kept as they are; only dicts, lists, tuples and sets are copied.
    """
    if not isinstance(value, (Mapping, list, tuple, set, frozenset)):
        return value
    if id(value) in _seen:
        return CIRCULAR
    if _depth >= MAX_DEPTH:
        return TOO_DEEP
    seen = _seen | {id(value)}
    if isinstance(value, Mapping):
        return {k: snapshot(v, _depth + 1, seen) for k, v in list(value.items())}
    items = [snapshot(v, _depth + 1, seen) for v in list(value)]
    return tuple(items) if isinstance(value, tuple) else items


def _jsonable(value: Any, depth: int, seen: frozenset[int]) -> Any:
    if value is None or isinstance(value, (bool, str)):
        return value
    if isinstance(value, int):
        return int(value)
    if isinstance(value, float):
        # NaN and Infinity are not JSON; strict parsers reject the whole line.
        return float(value) if math.isfinite(value) else safe_str(float(value))
    if isinstance(value, (bytes, bytearray)):
        return bytes(value).decode("utf-8", "backslashreplace")
    if isinstance(value, (Mapping, list, tuple, set, frozenset)):
        if id(value) in seen:
            return CIRCULAR
        if depth >= MAX_DEPTH:
            return TOO_DEEP
        seen = seen | {id(value)}
        if isinstance(value, Mapping):
            return {safe_str(k): _jsonable(v, depth + 1, seen) for k, v in list(value.items())}
        return [_jsonable(v, depth + 1, seen) for v in list(value)]
    return safe_str(value)


def dumps(payload: Mapping[str, Any], *, ensure_ascii: bool = False) -> str:
    """Encode ``payload`` as one line of strict JSON, whatever it contains."""
    try:
        return json.dumps(
            payload,
            default=safe_str,
            allow_nan=False,
            ensure_ascii=ensure_ascii,
            separators=(",", ":"),
        )
    except (TypeError, ValueError, RecursionError, RuntimeError):
        # NaN, a cycle, a non-string key, a dict mutated by another thread: take
        # the slower path, which replaces the offending part only.
        return json.dumps(
            _jsonable(payload, 0, frozenset()),
            allow_nan=False,
            ensure_ascii=ensure_ascii,
            separators=(",", ":"),
        )


def merge_fields(payload: dict[str, Any], extra: Mapping[str, Any]) -> None:
    """Add ``extra`` to ``payload``; a colliding key becomes ``extra_<key>``."""
    for key, value in extra.items():
        payload[f"extra_{key}" if key in payload else key] = value


def record_payload(record: LogEvent) -> dict[str, Any]:
    """The JSON object written for ``record`` by the file backends."""
    payload: dict[str, Any] = {
        "ts": record.timestamp.isoformat(),
        "level": record.level.name.lower(),
        "logger": record.logger_name,
        "message": record.message,
    }
    if record.exception is not None:
        payload["exception"] = record.exception.to_dict()
    merge_fields(payload, record.extra)
    if record.trace_id is not None:
        payload.setdefault("trace_id", record.trace_id)
    if record.span_id is not None:
        payload.setdefault("span_id", record.span_id)
    return payload


def write_text(stream: TextIO, text: str) -> None:
    """Write ``text``, escaping what the stream's encoding cannot represent."""
    try:
        stream.write(text)
    except UnicodeEncodeError:
        encoding = getattr(stream, "encoding", None) or "ascii"
        stream.write(text.encode(encoding, "backslashreplace").decode(encoding))


class Warner:
    """Report the logging system's own failures on stderr, once per kind."""

    __slots__ = ("_lock", "_reported")

    def __init__(self) -> None:
        self._lock = threading.Lock()
        self._reported: set[object] = set()

    def warn(self, key: object, message: str) -> None:
        """Print ``message`` the first time ``key`` is seen. Never raises."""
        with self._lock:
            if key in self._reported:
                return
            self._reported.add(key)
        stream = sys.stderr
        if stream is None:  # pythonw, or a daemon that closed its streams
            return
        try:
            write_text(stream, f"[lauren.logging] {one_line(message)}\n")
        except (OSError, ValueError):
            return
