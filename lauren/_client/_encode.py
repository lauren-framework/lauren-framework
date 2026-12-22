"""Turn handler arguments into a :class:`RawRequest` using the server's own wire conventions (private).

Everything the server's extractors read is written back the same way: path
values are percent-encoded by the route's URL template (the F10 formatter), list
parameters repeat their key, headers use their wire names (``_`` becomes ``-``),
model bodies are projected onto their declared shape, and uploads become
``multipart/form-data``.
"""

from __future__ import annotations

import dataclasses
import datetime
import decimal
import enum
import re
import uuid
from collections.abc import Callable, Iterable, Mapping
from types import UnionType
from typing import Any, Union, get_args, get_origin
from urllib.parse import urlencode

from ..reflect._plan import ParamPlan, RoutePlan
from ._wire import RawRequest

#: ``{name}`` / ``{name:conv}`` / ``{*name}`` placeholders of a host or path template.
_PLACEHOLDER = re.compile(r"\{\*?([A-Za-z_][A-Za-z0-9_]*)(?::[^}]*)?\}")


def to_json(value: Any, _depth: int = 0) -> Any:
    """``value`` as JSON-compatible builtins (the fallback when no compiled type projects it)."""
    if isinstance(value, enum.Enum):  # before ``str``: a ``(str, Enum)`` member is a str subclass
        return to_json(value.value, _depth + 1)
    if value is None or isinstance(value, (str, bool, int, float)):
        return value
    if _depth > 32:
        raise ValueError("value is nested too deeply to encode")
    if isinstance(value, (datetime.datetime, datetime.date, datetime.time)):
        return value.isoformat()
    if isinstance(value, (uuid.UUID, decimal.Decimal)):
        return str(value)
    if isinstance(value, Mapping):
        return {str(k): to_json(v, _depth + 1) for k, v in value.items()}
    if isinstance(value, (list, tuple, set, frozenset)):
        return [to_json(v, _depth + 1) for v in value]
    if isinstance(value, (bytes, bytearray)):
        return bytes(value).decode("utf-8", errors="replace")
    if dataclasses.is_dataclass(value) and not isinstance(value, type):
        return {f.name: to_json(getattr(value, f.name), _depth + 1) for f in dataclasses.fields(value)}
    dump = getattr(value, "model_dump", None)
    if callable(dump):
        return to_json(dump(mode="json", by_alias=True), _depth + 1)
    return str(value)


def wire_text(value: Any) -> str:
    """One scalar as the server's coercers read it (booleans lower-case)."""
    if isinstance(value, bool):
        return "true" if value else "false"
    return str(value)


class Wire:
    """The encoding context of one client: the app's type compiler, encoder and codecs (all optional)."""

    def __init__(self, compiler: Any = None, encoder: Any = None, codecs: Any = None) -> None:
        self.compiler = compiler
        self.encoder = encoder
        self.codecs = codecs
        self._compiled: dict[Any, Any] = {}

    def compiled(self, tp: Any) -> Any:
        """The compiled form of ``tp``, or ``None`` without a compiler or for an uncompilable type."""
        if self.compiler is None or tp is None or tp is Any or isinstance(tp, str):
            return None
        try:
            hash(tp)
        except TypeError:
            return None
        if tp not in self._compiled:
            try:
                self._compiled[tp] = self.compiler.compile(tp)
            except Exception:  # noqa: BLE001 - an unsupported type is then encoded without a plan
                self._compiled[tp] = None
        return self._compiled[tp]

    def jsonable(self, tp: Any, value: Any) -> Any:
        """``value`` on the wire: projected onto the declared type, else as-is JSON.

        A value that is not an instance of the declared model (a plain dict) cannot be
        projected; it is sent as given and the server validates it.
        """
        compiled = self.compiled(tp)
        if compiled is not None:
            try:
                return compiled.project(value)
            except Exception:  # noqa: BLE001 - not an instance of the declared type: send it as given
                pass
        return to_json(value)

    def dump_json(self, data: Any) -> bytes:
        """Encode JSON-compatible ``data`` with the app's encoder (stdlib JSON without one)."""
        if self.encoder is not None:
            return bytes(self.encoder.encode(data))
        import json

        return json.dumps(data, separators=(",", ":")).encode("utf-8")

    def validate(self, tp: Any, value: Any, check: Any = None) -> None:
        """Raise :class:`~lauren.validation.ValidationFailed` when ``value`` does not fit.

        ``check`` is the route plan's validator (the declared type plus its constraints);
        without one the bare type is compiled and checked.
        """
        if check is not None:
            check(value)
            return
        compiled = self.compiled(tp)
        if compiled is not None:
            compiled.validate(value)


def _expect_model(tp: Any, value: Any, name: str) -> None:
    """``TypeError`` unless ``value`` is an instance of the declared model class or a plain mapping."""
    from .._validation import is_dataclass, is_msgspec_struct, is_pydantic_model

    args = [a for a in get_args(tp) if a is not type(None)] if get_origin(tp) in (Union, UnionType) else [tp]
    base = args[0] if len(args) == 1 else None
    if isinstance(base, type) and (is_dataclass(base) or is_pydantic_model(base) or is_msgspec_struct(base)):
        if not isinstance(value, (base, Mapping)):
            raise TypeError(
                f"parameter {name!r} takes {base.__name__} or a mapping, got {type(value).__name__}"
            )


def _pairs(param: ParamPlan, value: Any, wire: Wire) -> list[tuple[str, str]]:
    """The ``(key, text)`` pairs one query / form parameter contributes."""
    out: list[tuple[str, str]] = []
    if param.is_model:
        _expect_model(param.type, value, param.name)
        data = wire.jsonable(param.type, value)
        if not isinstance(data, Mapping):
            raise TypeError(
                f"parameter {param.name!r} takes a model or a mapping, got {type(value).__name__}"
            )
        known = {f.wire_name: f for f in param.fields}
        for key, item in data.items():
            spec = known.get(key)
            items = item if isinstance(item, list) and (spec is None or spec.array) else [item]
            out.extend((key, wire_text(v)) for v in items if v is not None)
        return out
    data = wire.jsonable(param.type, value)
    items = data if isinstance(data, list) else [data]
    out.extend((param.wire_name, wire_text(v)) for v in items if v is not None)
    return out


#: RFC 6265 ``cookie-octet``: what a cookie value may carry without quoting or escaping.
_COOKIE_VALUE = re.compile(r"[\x21\x23-\x2b\x2d-\x3a\x3c-\x5b\x5d-\x7e]*")


def _scalar_text(param: ParamPlan, value: Any, wire: Wire) -> str | None:
    """A header or cookie value (a list is comma-joined, as the server splits it).

    ``ValueError`` for a value that cannot travel intact: control characters in a header,
    or anything outside RFC 6265's cookie-octets (``;``, ``,``, spaces, quotes) in a cookie.
    """
    data = wire.jsonable(param.type, value)
    if data is None:
        return None
    text = ",".join(wire_text(v) for v in data) if isinstance(data, list) else wire_text(data)
    if param.source == "cookie":
        if not _COOKIE_VALUE.fullmatch(text):
            raise ValueError(
                f"cookie {param.wire_name!r}: the value contains characters a Cookie header cannot carry "
                "(whitespace, quotes, ',' ';' '\\' or non-ASCII); encode it first"
            )
    elif any(ord(ch) < 32 and ch != "\t" or ord(ch) == 127 for ch in text):
        raise ValueError(f"header {param.wire_name!r}: the value contains control characters")
    return text


def _file_spec(value: Any) -> Any:
    """An upload as ``encode_multipart`` takes it: ``(filename, bytes, content_type)`` or bytes."""
    if isinstance(value, tuple):
        return value
    reader = getattr(value, "read_sync", None)
    if callable(reader) and hasattr(value, "filename"):
        return (value.filename or "upload", reader(), getattr(value, "content_type", None))
    return value


def _check_names(plan: RoutePlan, params: Mapping[str, Any]) -> None:
    accepted = plan.accepted
    label = f"{plan.method} {plan.path_template}"
    server = {name: source for name, source in plan.server_params}
    for name in params:
        if name in server:
            raise TypeError(
                f"{label}: parameter {name!r} is filled by the server (source {server[name]!r}) and "
                f"cannot be passed; accepted: {', '.join(accepted) or 'none'}"
            )
    unknown = [name for name in params if name not in accepted]
    if unknown:
        raise TypeError(
            f"{label}: unknown parameter{'s' if len(unknown) > 1 else ''} "
            f"{', '.join(map(repr, unknown))}; accepted: {', '.join(accepted) or 'none'}"
        )
    required = [p.name for p in plan.params if p.required]
    if plan.body is not None and plan.body.required:
        required.extend(
            [plan.body.name] if plan.body.name else [p.name for p in plan.body.params if p.required]
        )
    missing = [name for name in required if name not in params or params[name] is None]
    if missing:
        raise TypeError(
            f"{label}: missing required parameter{'s' if len(missing) > 1 else ''} "
            f"{', '.join(map(repr, missing))}; accepted: {', '.join(accepted) or 'none'}"
        )


def _json_media(media_types: Iterable[str], codecs: Any) -> tuple[str, Any]:
    """``(media type, codec or None)`` the client sends a structured body as."""
    listed = tuple(media_types)
    for media in listed:
        if "*" not in media and (media == "application/json" or media.endswith("+json")):
            return media, None
    if "application/*+json" in listed or not listed:
        return "application/json", None
    if codecs is not None:
        for media in listed:
            codec = codecs.lookup(media)
            if codec is not None:
                return media, codec
    return listed[0], None


def accept_for(plan: RoutePlan) -> str:
    """The ``Accept`` header the client sends for ``plan`` (its API version included, if that travels there)."""
    plain = _plain_accept(plan)
    if plan.version_wire is None or plan.version_wire[0] != "accept":
        return plain
    return versioned_accept(plain, plan.version_wire[2])


def versioned_accept(plain: str, versioned: str) -> str:
    """``plain`` plus the media type naming the API version (alone when it stands for JSON anyway)."""
    return versioned if plain == "application/json" else f"{plain}, {versioned};q=0.1"


def _plain_accept(plan: RoutePlan) -> str:
    if plan.stream == "items":
        return "application/x-ndjson"
    if plan.stream == "sse":
        return "text/event-stream"
    produces = tuple(plan.produces)
    if not produces or any(m == "application/json" or m.endswith("+json") for m in produces):
        return "application/json"
    return produces[0]


def build_request(
    plan: RoutePlan,
    params: Mapping[str, Any],
    *,
    expand: Callable[[Mapping[str, Any]], str],
    wire: Wire,
    headers: Mapping[str, str] | Iterable[tuple[str, str]] | None,
    timeout: float | None,
    validate: bool,
) -> RawRequest:
    """Bind ``params`` to the route's wire format; ``TypeError`` before anything is sent on a bad call."""
    _check_names(plan, params)
    path_values: dict[str, Any] = {}
    query: list[tuple[str, str]] = []
    out_headers: list[tuple[str, str]] = []
    cookies: list[str] = []
    host_values: dict[str, Any] = {}
    for param in plan.params:
        value = params.get(param.name)
        if value is None:
            continue
        if validate:
            wire.validate(param.type, value, param.check)
        if param.source == "path":
            path_values[param.wire_name] = value
        elif param.source == "host":
            host_values[param.wire_name] = value
        elif param.source == "query":
            query.extend(_pairs(param, value, wire))
        elif param.source == "header":
            text = _scalar_text(param, value, wire)
            if text is not None:
                out_headers.append((param.wire_name, text))
        elif param.source == "cookie":
            text = _scalar_text(param, value, wire)
            if text is not None:
                cookies.append(f"{param.wire_name}={text}")
    body = b""
    content_type: str | None = None
    spec = plan.body
    if spec is not None:
        if spec.kind == "json":
            value = params.get(spec.name or "")
            if value is not None:
                if validate:
                    wire.validate(spec.type, value, spec.check)
                _expect_model(spec.type, value, spec.name or "body")
                media, codec = _json_media(spec.media_types, wire.codecs)
                data = wire.jsonable(spec.type, value)
                body = bytes(codec.encode(data)) if codec is not None else wire.dump_json(data)
                content_type = media
        elif spec.kind == "bytes":
            value = params.get(spec.name or "")
            if value is not None:
                if isinstance(value, str):
                    value = value.encode("utf-8")
                if not isinstance(value, (bytes, bytearray, memoryview)):
                    raise TypeError(f"parameter {spec.name!r} takes bytes, got {type(value).__name__}")
                body = bytes(value)
                content_type = spec.media_types[0] if spec.media_types else "application/octet-stream"
        elif spec.kind == "stream":
            value = params.get(spec.name or "")
            if value is not None:
                if hasattr(value, "__aiter__") or not isinstance(value, Iterable):
                    raise TypeError(f"parameter {spec.name!r} takes a list or iterable of items")
                lines = [wire.dump_json(wire.jsonable(spec.type, item)) for item in value]
                body = b"".join(line + b"\n" for line in lines)
                content_type = "application/x-ndjson"
        else:
            body, content_type = _form_body(spec.kind, spec.params, params, wire, validate)
    path = expand(path_values)
    host = _fill(plan.host, host_values) if plan.host else None
    if host:
        out_headers.append(("host", host))
    if cookies:
        out_headers.append(("cookie", "; ".join(cookies)))
    if content_type:
        out_headers.append(("content-type", content_type))
    supplied = _header_items(headers)
    names = {key.lower() for key, _ in supplied}
    if plan.version_wire is not None:
        where, name, value = plan.version_wire
        if where == "query":
            query.append((name, value))
        elif where == "header" and name.lower() not in names:
            out_headers.append((name.lower(), value))
    if "accept" not in names:
        out_headers.append(("accept", accept_for(plan)))
    out_headers.extend(item for item in supplied)
    return RawRequest(
        plan.method,
        path,
        tuple(query),
        tuple(out_headers),
        body,
        timeout,
        stream=plan.stream is not None,
    )


def _header_items(headers: Any) -> list[tuple[str, str]]:
    if headers is None:
        return []
    items = headers.items() if isinstance(headers, Mapping) else headers
    return [(str(k), str(v)) for k, v in items]


def _fill(pattern: str, values: Mapping[str, Any]) -> str:
    def replace(match: re.Match[str]) -> str:
        name = match.group(1)
        if name not in values:
            raise TypeError(f"host pattern {pattern!r} needs the parameter {name!r}")
        return wire_text(values[name])

    return _PLACEHOLDER.sub(replace, pattern)


def _form_body(
    kind: str, parts: tuple[ParamPlan, ...], params: Mapping[str, Any], wire: Wire, validate: bool
) -> tuple[bytes, str]:
    fields: list[tuple[str, str]] = []
    files: list[tuple[str, Any]] = []
    for part in parts:
        value = params.get(part.name)
        if value is None:
            continue
        if part.source == "file":
            items = value if isinstance(value, list) else [value]
            files.extend((part.wire_name, _file_spec(item)) for item in items)
        elif part.is_model and not part.fields:
            if not isinstance(value, Mapping):
                raise TypeError(f"parameter {part.name!r} takes a mapping of form fields")
            for key, item in value.items():
                for entry in item if isinstance(item, (list, tuple)) else [item]:
                    if entry is not None:
                        fields.append((str(key), wire_text(entry)))
        elif part.is_model:
            _expect_model(part.type, value, part.name)
            data = wire.jsonable(part.type, value)
            if not isinstance(data, Mapping):
                raise TypeError(
                    f"parameter {part.name!r} takes a model or a mapping, got {type(value).__name__}"
                )
            for spec in part.fields:
                if spec.file:  # uploads are read from the value itself: projecting would mangle them
                    given = (
                        value.get(spec.wire_name)
                        if isinstance(value, Mapping)
                        else getattr(value, spec.wire_name, None)
                    )
                    if given is not None:
                        files.extend(
                            (spec.wire_name, _file_spec(f))
                            for f in (given if isinstance(given, list) else [given])
                        )
                    continue
                item = data.get(spec.wire_name)
                for entry in item if isinstance(item, list) else [item]:
                    if entry is not None:
                        fields.append((spec.wire_name, wire_text(entry)))
        else:
            if validate:
                wire.validate(part.type, value)
            fields.extend(_pairs(part, value, wire))
    if files or kind == "multipart":
        from ..testing._encoding import encode_multipart

        payload, content_type = encode_multipart(fields, files)
        return payload, content_type
    return urlencode(fields).encode("ascii"), "application/x-www-form-urlencoded"
