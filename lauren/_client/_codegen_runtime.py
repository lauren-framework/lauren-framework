"""Source text of the helper modules every generated Python client carries (private).

The generated package is standalone: it needs ``httpx`` (and ``pydantic`` only with
``models="pydantic"``), never ``lauren``. These strings are written verbatim.
"""

from __future__ import annotations

#: ``_runtime.py`` — wire helpers shared by the sync and async clients.
RUNTIME = '''\
"""Wire helpers of the generated client (generated; do not edit)."""

from __future__ import annotations

import dataclasses
import datetime
import decimal
import enum
import json
import uuid
from collections.abc import AsyncIterator, Callable, Iterable, Iterator, Mapping
from typing import Any
from urllib.parse import quote

import httpx

from .errors import ApiError, error_for

FileInput = bytes | tuple[str, bytes] | tuple[str, bytes, str]
"""An upload: raw bytes, ``(filename, bytes)`` or ``(filename, bytes, content_type)``."""


@dataclasses.dataclass(frozen=True)
class ServerSentEvent:
    """One server-sent event of an ``EventStream`` operation."""

    data: str | None = None
    event: str | None = None
    id: str | None = None
    retry: int | None = None


def wire(value: Any) -> Any:
    """``value`` as JSON-compatible data (models, enums, dates, UUIDs, decimals …)."""
    if isinstance(value, enum.Enum):
        return wire(value.value)
    if value is None or isinstance(value, (str, bool, int, float)):
        return value
    if isinstance(value, (datetime.datetime, datetime.date, datetime.time)):
        return value.isoformat()
    if isinstance(value, (uuid.UUID, decimal.Decimal)):
        return str(value)
    to_json = getattr(value, "to_json", None)
    if callable(to_json):
        return to_json()
    dump = getattr(value, "model_dump", None)
    if callable(dump):
        return dump(mode="json", by_alias=True, exclude_none=True)
    if isinstance(value, Mapping):
        return {str(k): wire(v) for k, v in value.items()}
    if isinstance(value, (list, tuple, set, frozenset)):
        return [wire(v) for v in value]
    if dataclasses.is_dataclass(value) and not isinstance(value, type):
        return {f.name: wire(getattr(value, f.name)) for f in dataclasses.fields(value)}
    raise TypeError(f"cannot encode {type(value).__name__} for the wire")


def text(value: Any) -> str:
    """One query / header / form value as text (booleans lower-case)."""
    data = wire(value)
    if isinstance(data, bool):
        return "true" if data else "false"
    return str(data)


def pairs(items: Iterable[tuple[str, Any]]) -> httpx.QueryParams:
    """Query pairs; ``None`` is skipped and a list repeats its key."""
    out: list[tuple[str, str | int | float | bool | None]] = []
    for key, value in items:
        if value is None:
            continue
        data = wire(value)
        for item in data if isinstance(data, list) else [data]:
            if item is not None:
                out.append((key, text(item)))
    return httpx.QueryParams(out)


def form(items: Iterable[tuple[str, Any]]) -> dict[str, list[str]]:
    """Form fields as ``httpx`` takes them: one list of values per key (``None`` is skipped)."""
    out: dict[str, list[str]] = {}
    for key, value in items:
        if value is None:
            continue
        data = wire(value)
        values = [text(item) for item in (data if isinstance(data, list) else [data]) if item is not None]
        if values:
            out.setdefault(key, []).extend(values)
    return out


def header_values(items: Mapping[str, Any]) -> dict[str, str]:
    """Header / cookie values; a list is comma-joined, ``None`` is skipped."""
    out: dict[str, str] = {}
    for key, value in items.items():
        if value is None:
            continue
        data = wire(value)
        out[key] = ",".join(text(v) for v in data) if isinstance(data, list) else text(data)
    return out


def expand(template: str, values: Mapping[str, Any]) -> str:
    """Fill ``{name}`` placeholders with percent-encoded values (``/`` is escaped)."""
    path = template
    for name, value in values.items():
        path = path.replace("{" + name + "}", quote(text(value), safe=""))
    return path


def files_and_fields(
    fields: Iterable[tuple[str, Any]], files: Iterable[tuple[str, FileInput | list[FileInput] | None]]
) -> tuple[dict[str, list[str]], list[tuple[str, Any]]]:
    """Split a multipart body into text fields and ``httpx`` file tuples."""
    data = form(fields)
    out: list[tuple[str, Any]] = []
    for key, value in files:
        if value is None:
            continue
        for item in value if isinstance(value, list) else [value]:
            out.append((key, ("upload", item) if isinstance(item, bytes) else item))
    return data, out


def parse_json(response: httpx.Response) -> Any:
    """The JSON body of ``response`` (``None`` when it is empty)."""
    return response.json() if response.content else None


def check(response: httpx.Response, expected: Iterable[int]) -> int:
    """The status when it is one of ``expected``; otherwise raise the mapped :class:`ApiError`."""
    status = response.status_code
    if status in tuple(expected):
        return status
    payload: Any = None
    try:
        payload = parse_json(response)
    except ValueError:
        payload = None
    if status >= 400:
        raise error_for(status, payload, response.text[:200], dict(response.headers))
    raise ApiError(status, "undeclared_status", f"unexpected status {status}", {"expected": list(expected)})


def union(value: Any, decoders: list[Callable[[Any], Any]]) -> Any:
    """Decode ``value`` with the first decoder that accepts it."""
    last: Exception | None = None
    for decode in decoders:
        try:
            return decode(value)
        except (KeyError, TypeError, ValueError, AttributeError) as exc:
            last = exc
    raise ValueError(f"the value matches none of the declared types: {last}")


class _Lines:
    """Splits text at CR, LF and CRLF only; httpx also splits inside values, at U+2028 for example."""

    def __init__(self) -> None:
        self._parts: list[str] = []
        self._cr = False

    def feed(self, text: str) -> list[str]:
        if self._cr and text:  # the CR that ended the last text: with an LF now, both are one line end
            self._cr = False
            if text[0] == "\\n":
                text = text[1:]
        self._cr = self._cr or text.endswith("\\r")
        lines = text.replace("\\r\\n", "\\n").replace("\\r", "\\n").split("\\n")
        self._parts.append(lines[0])
        if len(lines) == 1:
            return []
        lines[0] = "".join(self._parts)
        self._parts = [lines.pop()]
        return lines

    def rest(self) -> list[str]:
        line = "".join(self._parts)
        return [line] if line else []


def iter_lines(response: httpx.Response) -> Iterator[str]:
    """The lines of a streamed response."""
    lines = _Lines()
    for text in response.iter_text():
        yield from lines.feed(text)
    yield from lines.rest()


async def aiter_lines(response: httpx.Response) -> AsyncIterator[str]:
    """The lines of a streamed response."""
    lines = _Lines()
    async for text in response.aiter_text():
        for line in lines.feed(text):
            yield line
    for line in lines.rest():
        yield line


def ndjson_line(line: str) -> Any:
    """One JSON Lines record (``None`` for a blank line)."""
    return json.loads(line) if line.strip() else None


class SseParser:
    """Feed ``text/event-stream`` lines; yields an event whenever a blank line completes one."""

    def __init__(self) -> None:
        self._fields: list[tuple[str, str]] = []

    def feed(self, line: str) -> ServerSentEvent | None:
        line = line.rstrip("\\r")
        if not line:
            return self.flush()
        name, _, value = line.partition(":")
        self._fields.append((name, value[1:] if value.startswith(" ") else value))
        return None

    def flush(self) -> ServerSentEvent | None:
        fields, self._fields = self._fields, []
        data = [value for name, value in fields if name == "data"]
        if not data and not any(name in ("event", "id", "retry") for name, _ in fields):
            return None
        last = {name: value for name, value in fields}
        retry = last.get("retry")
        return ServerSentEvent(
            "\\n".join(data) if data else None,
            last.get("event"),
            last.get("id"),
            int(retry) if retry is not None and retry.isdigit() else None,
        )
'''

#: ``errors.py`` — one class per documented error code, filled in by the generator.
ERRORS_HEAD = '''\
"""Typed errors of the generated client (generated; do not edit)."""

from __future__ import annotations

from dataclasses import dataclass
from typing import Any


@dataclass(frozen=True)
class ValidationIssue:
    """One failing field of a ``422`` answer."""

    loc: tuple[str | int, ...]
    type: str
    msg: str
    ctx: dict[str, Any] | None = None


class ApiError(Exception):
    """The service answered with an error; ``code`` is its stable error code."""

    def __init__(
        self,
        status: int,
        code: str,
        message: str = "",
        detail: dict[str, Any] | None = None,
        headers: dict[str, str] | None = None,
    ) -> None:
        super().__init__(f"{status} {code}: {message}" if message else f"{status} {code}")
        self.status = status
        self.code = code
        self.message = message
        self.detail: dict[str, Any] = detail or {}
        self.headers: dict[str, str] = headers or {}

    @property
    def issues(self) -> list[ValidationIssue]:
        """The structured validation issues of a ``422`` (empty for other errors)."""
        rows = self.detail.get("issues")
        if not isinstance(rows, list):
            return []
        return [
            ValidationIssue(
                tuple(row.get("loc") or ()), str(row.get("type", "")), str(row.get("msg", "")), row.get("ctx")
            )
            for row in rows
            if isinstance(row, dict)
        ]

'''

ERRORS_TAIL = '''

def error_for(
    status: int, payload: Any, fallback: str = "", headers: dict[str, str] | None = None
) -> ApiError:
    """The :class:`ApiError` (subclass) for an error answer, from either error envelope."""
    code, message = "http_error", fallback
    detail: dict[str, Any] = {}
    if isinstance(payload, dict):
        inner = payload.get("error")
        if isinstance(inner, dict):
            code = str(inner.get("code") or code)
            message = str(inner.get("message") or "")
            found = inner.get("detail")
            detail = found if isinstance(found, dict) else {}
        elif isinstance(payload.get("code"), str):
            code = payload["code"]
            message = str(payload.get("detail") or payload.get("title") or "")
            found = payload.get("context")
            detail = found if isinstance(found, dict) else {}
    cls = ERRORS_BY_CODE.get(code, ApiError)
    return cls(status, code, message, detail, headers)
'''
