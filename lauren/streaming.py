"""Structured streaming primitives — :class:`Stream` and :class:`StreamingResponse`.

Lauren treats streaming as a first-class citizen rather than a string/bytes
escape hatch. Two building blocks live here:

* :class:`Stream` — an **inbound** extractor. Declaring
  ``audio: Stream[AudioChunk]`` turns the ASGI ``receive`` loop into a typed
  async iterator. Each inbound chunk is decoded according to the request's
  ``Content-Type`` (SSE, NDJSON, JSON Lines by default) and validated against
  the inner model. Invalid payloads raise :class:`~lauren.exceptions.ExtractorError`
  with the offending line and variant attached.

* :class:`StreamingResponse` — an **outbound** return-type marker. A handler
  annotated with ``-> StreamingResponse[Transcript]`` returns an
  :class:`AsyncIterable` of ``Transcript`` instances; the runtime negotiates
  the wire format from the request's ``Accept`` header
  (``text/event-stream`` → SSE, ``application/x-ndjson`` → NDJSON,
  ``application/json+stream`` or ``*/*`` → JSON Lines) and serializes each
  item accordingly. The ``response_model`` OpenAPI metadata still feeds
  schema generation, now with an ``x-streaming: true`` extension.

The two primitives are symmetrical on purpose — the same ``Accept``/``Content-
Type`` vocabulary is honoured in both directions, so an LLM-style bidirectional
handler can simply ``async for`` on the inbound ``Stream[T]`` and ``yield``
``U`` instances on the outbound side without any manual framing.
"""

from __future__ import annotations

import inspect as _inspect
import json as jsonlib
import re
from dataclasses import dataclass
from typing import (
    Annotated,
    Any,
    AsyncIterable,
    Generic,
    TypeVar,
    get_args,
    get_origin,
)

from ._disconnect import TRUNCATED_BODY_MESSAGE
from .exceptions import ExtractorError, RequestBodyTooLarge
from ._json_rules import from_json, has_strict_part, validate_decoded
from .extractors import ExtractionMarker
from ._validation import pydantic_installed


# Computed once, without importing pydantic; kept as a patchable module-level flag for tests.
_PYDANTIC_AVAILABLE = pydantic_installed()


def _pydantic_available() -> bool:
    """Return whether pydantic is available (reads the module-level flag)."""
    return _PYDANTIC_AVAILABLE


T = TypeVar("T")

_SSE_BLANK_LINE = re.compile(rb"\r?\n\r?\n")


# ---------------------------------------------------------------------------
# Wire-format vocabulary — shared by the inbound Stream and outbound
# StreamingResponse paths so the two directions speak the same protocol.
# ---------------------------------------------------------------------------


#: Canonical stream wire formats, ordered by preference when the client's
#: ``Accept`` (or ``Content-Type`` for inbound) contains ``*/*`` or nothing.
STREAM_FORMATS = ("jsonlines", "ndjson", "sse")

#: Media types that identify each wire format, used for both negotiation
#: (request-side) and response ``Content-Type`` emission.
FORMAT_TO_MEDIA_TYPE: dict[str, str] = {
    "sse": "text/event-stream",
    "ndjson": "application/x-ndjson",
    "jsonlines": "application/json+stream",
}

#: Reverse lookup — map a media type string to a canonical format token.
#: Several synonyms are accepted so clients don't need to know our exact
#: spelling (e.g. ``application/jsonl`` or ``application/x-jsonlines`` both
#: resolve to ``"jsonlines"``).
MEDIA_TYPE_TO_FORMAT: dict[str, str] = {
    "text/event-stream": "sse",
    "application/x-ndjson": "ndjson",
    "application/ndjson": "ndjson",
    "application/json+stream": "jsonlines",
    "application/jsonl": "jsonlines",
    "application/x-jsonlines": "jsonlines",
}


def negotiate_stream_format(
    accept_or_content_type: str | None,
    *,
    default: str = "jsonlines",
) -> str:
    """Pick a canonical wire format from an ``Accept`` / ``Content-Type`` header.

    The header is parsed with the framework's RFC 9110 ``Accept`` parser (the
    one ``produces=`` negotiation uses): quality values count and ``q=0``
    excludes a format, the most specific matching range decides a format's
    quality (``text/event-stream`` › ``text/*`` › ``*/*``), and among equally
    preferred formats the one the client lists first wins. Parameters such as
    ``; charset=utf-8`` are ignored. A missing, empty or unknown header — or
    one that only matches through ``*/*`` — returns ``default``.
    """
    if not accept_or_content_type:
        return default
    from ._codecs._accept import negotiate

    default_media = FORMAT_TO_MEDIA_TYPE[default]
    offers = [default_media, *(m for m in MEDIA_TYPE_TO_FORMAT if m != default_media)]
    chosen = negotiate(accept_or_content_type, offers, client_order=True)
    return MEDIA_TYPE_TO_FORMAT[chosen] if chosen is not None else default


# ---------------------------------------------------------------------------
# Stream — inbound extractor marker.
# ---------------------------------------------------------------------------


class Stream(ExtractionMarker):
    """Inbound streaming extractor.

    Usage::

        @post("/transcribe")
        async def transcribe(self, audio: Stream[AudioChunk]) -> ...:
            async for chunk in audio:
                ...  # chunk is a validated AudioChunk

    The framework reads the ASGI receive loop directly, so inbound chunks
    are delivered one at a time without the whole body being buffered first.
    Each chunk's payload is decoded according to the request's
    ``Content-Type`` (one of the media types in :data:`MEDIA_TYPE_TO_FORMAT`;
    JSON Lines is the default) and validated against the inner type.

    ``reads_body`` is set because the extractor consumes the ASGI receive
    loop; it is incompatible with :class:`~lauren.Json` / :class:`~lauren.Form`
    / :class:`~lauren.Bytes` on the same handler — the handler signature
    compiler rejects that combination at startup.
    """

    source = "stream"
    reads_body = True

    @classmethod
    async def extract(
        cls,
        request: Any,
        extraction: Any,
        *,
        container: Any = None,
        request_cache: Any = None,
        owning_module: Any = None,
    ) -> "StreamReader[Any]":
        """Build a :class:`StreamReader` bound to the request's receive loop."""
        inner = extraction.inner_type
        content_type = request.headers.get("content-type") or ""
        fmt = negotiate_stream_format(content_type, default="jsonlines")
        return StreamReader(
            request=request,
            inner_type=inner,
            format=fmt,
            field_name=extraction.name,
            plan=getattr(extraction, "compiled", None),
        )


class StreamReader(Generic[T]):
    """Async iterator producing validated ``T`` values from a streaming body.

    Not directly constructed by user code — lauren creates one for each
    ``Stream[T]`` extractor. It is a thin bridge between the ASGI receive
    callable and the handler's ``async for`` loop: every inbound message is
    buffered into a line accumulator, complete lines are decoded using the
    negotiated wire format, and each decoded payload is validated against
    ``T`` with the item plan the app compiled at startup (the same validator
    an HTTP body or a WebSocket frame of that type uses). Failures raise
    :class:`~lauren.exceptions.ExtractorError` whose ``issues`` are rooted at
    ``("item", n)``.
    """

    __slots__ = (
        "_request",
        "_inner_type",
        "_format",
        "_field_name",
        "_buffer",
        "_searched",
        "_done",
        "_adapter",
        "_plan",
        "_index",
        "_received",
        "_started",
    )

    def __init__(
        self,
        *,
        request: Any,
        inner_type: Any,
        format: str,
        field_name: str,
        plan: Any = None,
    ) -> None:
        self._request = request
        self._inner_type = inner_type
        self._format = format
        self._field_name = field_name
        self._buffer = bytearray()
        #: Where the search for the end of the record goes on: there is none before.
        self._searched = 0
        self._done = False
        self._plan = plan
        self._index = 0
        self._started = False
        #: Told each item and its size; set by the dispatcher when an item can have a tuple in it.
        self._received: Any = None
        # Without a compiled plan (a hand-built extraction) fall back to the
        # pre-engine adapter, built once per reader.
        self._adapter = _build_adapter(inner_type) if plan is None else None

    @property
    def format(self) -> str:
        """The canonical wire format negotiated from the request's Content-Type."""
        return self._format

    @property
    def inner_type(self) -> Any:
        return self._inner_type

    def __aiter__(self) -> "StreamReader[T]":
        return self

    def _start(self) -> None:
        """Take the body from the request if it was read before, by a middleware for example."""
        self._started = True
        request = self._request
        body = getattr(request, "_body", None)
        if body is not None:
            self._buffer += body
            self._done = True
        elif getattr(request, "_body_truncated", False):
            self._done = True
            raise ConnectionResetError(TRUNCATED_BODY_MESSAGE)
        elif getattr(request, "_body_complete", False):  # nothing would arrive until the client leaves
            self._done = True
            raise RuntimeError("request body has already been consumed as a stream")

    async def __anext__(self) -> T:
        if not self._started:
            self._start()
        while True:
            line = self._pop_line()
            if line is None and self._done:
                line = self._pop_rest()
            if line is not None:
                if not line.strip():
                    continue  # a blank line, or an SSE event without data
                return self._item(line)
            if self._done:
                raise StopAsyncIteration
            msg = await self._request._receive()
            mtype = msg.get("type")
            if mtype == "http.disconnect":
                self._done = True
                # An endless client stream legitimately ends when the client
                # closes the connection, so between two records this ends the
                # iteration; the request just learns the client is gone. What
                # is left of a record is no record, even if it is valid JSON.
                cut = bool(self._buffer.strip())
                self._buffer.clear()
                if cut:
                    truncated = getattr(self._request, "_truncated_body", None)
                    raise ConnectionResetError(TRUNCATED_BODY_MESSAGE) if truncated is None else truncated()
                note = getattr(self._request, "_note_disconnect", None)
                if note is not None:
                    note()
                raise StopAsyncIteration
            if mtype == "http.request":
                chunk = msg.get("body", b"") or b""
                if chunk:
                    self._buffer += chunk
                if not msg.get("more_body", False):
                    self._done = True
                    complete = getattr(self._request, "_mark_body_complete", None)
                    if complete is not None:
                        complete()
                continue
            # Unknown message type — keep waiting; ASGI servers generally
            # only emit http.request / http.disconnect on the request side.

    def _pop_rest(self) -> bytes | None:
        """The last record of a complete body, which needs no line end (SSE: no blank line)."""
        rest = bytes(self._buffer)
        self._buffer.clear()
        if self._format == "sse":
            rest = _sse_extract_data(rest)
        return rest if rest.strip() else None

    def _pop_line(self) -> bytes | None:
        """Return the next complete framed record, or ``None`` if incomplete.

        SSE frames end with a blank line (``\\n\\n`` or ``\\r\\n\\r\\n``); NDJSON and JSON Lines
        both frame on a single ``\\n``. The SSE parser consumes the whole
        block and extracts the ``data:`` payload to preserve back-compat
        with existing SSE clients. An SSE event counts for the size limit as it
        was sent: all of its lines, with field names and comments.
        """
        buffer = self._buffer
        if self._format == "sse":
            found = _SSE_BLANK_LINE.search(buffer, self._searched)
            size, end = found.span() if found is not None else (-1, -1)
        else:
            size = buffer.find(b"\n", self._searched)
            end = size + 1
        if size < 0:
            size = self._searched = len(buffer)
            if self._format == "sse":
                # The last three bytes may begin the blank line, and are no part of the event then.
                self._searched = max(size - 3, 0)
                size = self._searched + len(buffer[self._searched :].rstrip(b"\r\n"))
            self._check_size(size)
            return None
        self._check_size(size)
        record = bytes(buffer[:size])
        del buffer[:end]  # moves the start, it does not copy the rest
        self._searched = 0
        return _sse_extract_data(record) if self._format == "sse" else record

    def _check_size(self, size: int) -> None:
        """One record may be as large as a body. The stream may be longer: a feed has no end."""
        limit = getattr(self._request, "_max_body_size", None)
        if limit is not None and size > limit:
            self._done = True
            self._buffer.clear()
            self._searched = 0
            raise RequestBodyTooLarge(
                f"a record of the streaming body exceeds {limit} bytes", detail={"max_body_size": limit}
            )

    def _item(self, line: bytes) -> Any:
        item = self._decode_and_validate(line)
        if self._received is not None:
            self._received(item, len(line))
        return item

    def _decode_and_validate(self, line: bytes) -> Any:
        stripped = line.strip()
        try:
            data = jsonlib.loads(stripped)
        except (ValueError, RecursionError) as e:  # RecursionError: absurdly deep nesting
            from .types import _malformed_body

            message = f"invalid JSON in streaming body: {e}"
            error = _malformed_body(self._request, e, "json_invalid", message, ("item", self._index))
            error.detail.update(
                field=self._field_name,
                format=self._format,
                fragment=stripped[:120].decode("utf-8", errors="replace"),
            )
            raise error from e
        index = self._index
        self._index += 1
        plan = self._plan
        if plan is not None:
            from ._schema._params import ItemFailure

            try:
                if not plan.has_strict_model:
                    return plan.validate(data)
                token = from_json.set(True)
                try:
                    return plan.validate(data)
                finally:
                    from_json.reset(token)
            except ItemFailure as failure:
                issues = [issue.prefixed("item", index) for issue in failure.issues]
                err = ExtractorError.from_issues(
                    issues,
                    message="validation error in streaming body",
                    field=self._field_name,
                    include_input=plan.runtime.include_input,
                    detail={"format": self._format},
                )
                if failure.errors is not None:
                    err.detail["errors"] = failure.errors
                raise err from failure.cause
        if self._adapter is None:
            return data
        token = from_json.set(True)
        try:
            return self._adapter.validate_python(data)
        except Exception as exc:
            _errors = getattr(exc, "errors", None)
            raise ExtractorError(
                "validation error in streaming body",
                detail={
                    "field": self._field_name,
                    "format": self._format,
                    "errors": _errors() if callable(_errors) else [str(exc)],
                },
            ) from exc
        finally:
            from_json.reset(token)


def _sse_extract_data(block: bytes) -> bytes:
    """Extract the concatenated ``data:`` payload from one SSE event block."""
    pieces: list[bytes] = []
    for raw_line in block.split(b"\n"):
        if raw_line.startswith(b"data:"):
            pieces.append(raw_line[5:].lstrip())
        # Ignore ``event:`` / ``id:`` / ``retry:`` / comments — they don't
        # carry the payload. A user who needs that metadata can subscribe
        # to a lower-level API; the typed Stream contract deliberately
        # focuses on the payload only.
    if not pieces:
        return b""
    return b"\n".join(pieces)


# ---------------------------------------------------------------------------
# StreamingResponse — outbound return-type wrapper.
# ---------------------------------------------------------------------------


class _StreamingResponseMeta(type):
    """Metaclass that makes ``StreamingResponse[T]`` return an Annotated alias.

    This mirrors how :class:`ExtractionMarker` produces ``Annotated[T, Marker]``
    so the runtime can detect the return-type marker on a handler without
    requiring a wrapper at call time.
    """

    def __getitem__(cls, item: Any) -> Any:
        return Annotated[AsyncIterable[item], _StreamingMarker(item)]


@dataclass(frozen=True)
class _StreamingMarker:
    """Metadata carried inside ``StreamingResponse[T]`` return annotations.

    Holds the item type ``T`` so the runtime can look up a
    :class:`pydantic.TypeAdapter` to serialize each yielded value and so the
    OpenAPI generator can reference the proper ``$ref`` in the
    ``x-streaming`` response schema.
    """

    item_type: Any


class StreamingResponse(metaclass=_StreamingResponseMeta):
    """Return-type marker for typed streaming responses.

    ``-> StreamingResponse[Transcript]`` tells lauren that the handler will
    return an :class:`AsyncIterable` (typically via ``async def produce():
    ... yield``) of ``Transcript`` values, which the runtime serializes
    according to the request's ``Accept`` header. The negotiation vocabulary
    matches the inbound :class:`Stream` — SSE, NDJSON, and JSON Lines.

    Users should not instantiate this class. ``StreamingResponse[T]`` exists
    solely as a type-annotation alias built by :class:`_StreamingResponseMeta`.
    """


def extract_streaming_item_type(annotation: Any) -> Any | None:
    """Return the ``T`` from a ``StreamingResponse[T]`` annotation, or ``None``.

    Used by both the response-coercion layer (to pick the right serializer)
    and the OpenAPI generator (to emit ``x-streaming`` + the item ``$ref``).
    """
    if annotation is _inspect.Parameter.empty or annotation is None:
        return None
    origin = get_origin(annotation)
    if origin is Annotated or hasattr(annotation, "__metadata__"):
        for extra in get_args(annotation)[1:]:
            if isinstance(extra, _StreamingMarker):
                return extra.item_type
    return None


# ---------------------------------------------------------------------------
# TypeAdapter construction — shared between Stream, Json discriminated
# unions, and response_model serialization so the validation semantics are
# identical in every direction.
# ---------------------------------------------------------------------------


class _ValidationAdapter:
    """Uniform interface over pydantic TypeAdapter, msgspec, or dataclass validation."""

    __slots__ = ("_validate_fn", "_dump_fn", "by_pydantic")

    def __init__(self, validate_fn: Any, dump_fn: Any, *, by_pydantic: bool = False) -> None:
        self._validate_fn = validate_fn
        self._dump_fn = dump_fn
        #: Whether Pydantic validates, which checks a type completely; the other adapters are shallow.
        self.by_pydantic = by_pydantic

    def validate_python(self, data: Any) -> Any:
        return self._validate_fn(data)

    def dump_python(self, value: Any, *, mode: str = "json") -> Any:
        return self._dump_fn(value, mode=mode)


def _build_adapter(target: Any) -> "_ValidationAdapter | None":
    """Build the pre-engine validation adapter for *target*, or None if unsupported.

    This is the ``ValidationPolicy(stdlib_models="legacy"/"warn")`` behaviour of
    WebSocket payloads, stream items and streamed responses. The app builds
    it once per type at startup and keeps it on the compiled plan — there is
    no process-wide cache.

    Resolution order:
      1. pydantic.TypeAdapter (handles BaseModel, discriminated unions, scalars)
      2. msgspec.convert (handles Struct)
      3. validate_as (handles @dataclass and TypedDict)
      4. None (pass-through for scalars and unsupported types)
    """
    adapter: _ValidationAdapter | None = None

    # Path 0 — native Discriminated[A | B, key] (pydantic-free)
    from ._discriminated import is_native_discriminated_union, validate_native_discriminated  # noqa: PLC0415

    if is_native_discriminated_union(target):
        _target = target
        adapter = _ValidationAdapter(
            validate_fn=lambda d: validate_native_discriminated(d, _target, "<stream>"),
            dump_fn=lambda v, mode="json": _to_json_safe(v),
        )
        return adapter

    # Path 1 — pydantic (handles BaseModel + discriminated unions best)
    if _pydantic_available():
        try:
            import pydantic  # noqa: PLC0415

            # ``target`` is only known at runtime, so the adapter's type argument has to
            # be spelled out -- inference from a dynamic value fails on pydantic >= 2.14.
            ta: pydantic.TypeAdapter[Any] = pydantic.TypeAdapter(target)
            validate: Any = ta.validate_python
            if has_strict_part(ta.core_schema):

                def by_origin(data: Any) -> Any:
                    if from_json.get():
                        return validate_decoded(data, ta.validate_python, ta.validate_json)
                    return ta.validate_python(data)

                validate = by_origin

            adapter = _ValidationAdapter(
                validate_fn=validate,
                dump_fn=lambda v, mode="json": ta.dump_python(v, mode=mode),
                by_pydantic=True,
            )
            return adapter
        except Exception:
            pass

    # Path 2 — msgspec.Struct
    inner = _unwrap_annotated_union(target)
    from ._validation import is_msgspec_struct  # noqa: PLC0415

    if inner is not None and is_msgspec_struct(inner):
        try:
            import msgspec  # noqa: PLC0415

            adapter = _ValidationAdapter(
                validate_fn=lambda d, _t=inner: msgspec.convert(d, _t),
                dump_fn=lambda v, mode="json": msgspec.to_builtins(v),
            )
            return adapter
        except ImportError:
            pass

    # Path 3 — dataclass or TypedDict via validate_as
    from ._validation import is_dataclass as _is_dc, is_typeddict, validate_as  # noqa: PLC0415
    import dataclasses as _dc_mod  # noqa: PLC0415

    if inner is not None and (_is_dc(inner) or is_typeddict(inner)):
        _inner = inner

        def _dc_dump(v: Any, mode: str = "json") -> Any:
            return _dc_mod.asdict(v) if (_dc_mod.is_dataclass(v) and not isinstance(v, type)) else v

        optional = _allows_none(target)
        adapter = _ValidationAdapter(
            validate_fn=lambda d, _t=_inner: None if d is None and optional else validate_as(_t, d),
            dump_fn=_dc_dump,
        )
        return adapter

    return None


def _unwrap_annotated_union(target: Any) -> Any:
    """Strip Annotated[T, ...] and Optional[T] wrappers; return the inner type."""
    import typing  # noqa: PLC0415

    origin = get_origin(target)
    if origin is typing.get_origin(typing.Annotated[int, 0]):
        args = get_args(target)
        return _unwrap_annotated_union(args[0]) if args else target
    if origin is typing.Union:
        non_none = [a for a in get_args(target) if a is not type(None)]
        return non_none[0] if len(non_none) == 1 else target
    return target


def _allows_none(target: Any) -> bool:
    """Whether ``None`` is a member of *target* (``T | None``, also inside ``Annotated``)."""
    import types  # noqa: PLC0415
    import typing  # noqa: PLC0415

    origin = get_origin(target)
    if origin is typing.Annotated:
        return _allows_none(get_args(target)[0])
    return origin in (typing.Union, types.UnionType) and type(None) in get_args(target)


def _is_native_discriminated_union(target: Any) -> bool:
    """Return True iff *target* was built by ``Discriminated[A | B, 'key']``."""
    from ._discriminated import is_native_discriminated_union  # noqa: PLC0415

    return is_native_discriminated_union(target)


def _to_json_safe(v: Any) -> Any:
    """Convert any supported struct instance to a JSON-serialisable value."""
    import dataclasses  # noqa: PLC0415

    if dataclasses.is_dataclass(v) and not isinstance(v, type):
        return dataclasses.asdict(v)
    if hasattr(v, "__struct_fields__"):
        try:
            import msgspec  # noqa: PLC0415

            return msgspec.to_builtins(v)
        except ImportError:
            pass
    if hasattr(v, "model_dump"):
        return v.model_dump(mode="json")
    return v


def is_discriminated_union(target: Any) -> bool:
    """Return True iff ``target`` is ``Annotated[Union[...], Field(discriminator=...)]``.

    Used by the JSON extractor (feature 6) to route validation through a
    :class:`pydantic.TypeAdapter` rather than :meth:`BaseModel.model_validate`,
    and by the OpenAPI generator to emit ``oneOf`` + ``discriminator.mapping``.
    """
    if not _pydantic_available():
        return False
    origin = get_origin(target)
    if origin is not Annotated and not hasattr(target, "__metadata__"):
        return False
    args = get_args(target)
    if not args:
        return False
    inner = args[0]
    inner_origin = get_origin(inner)
    # Accept both typing.Union[...] and PEP 604 ``X | Y`` syntaxes.
    import types as _types

    union_types = {Any}
    try:
        import typing as _typing

        union_types.add(_typing.Union)  # type: ignore[arg-type]
    except Exception:  # pragma: no cover
        pass
    try:
        union_types.add(_types.UnionType)  # type: ignore[arg-type]
    except AttributeError:  # pragma: no cover - py<3.10
        pass
    if inner_origin not in union_types and inner_origin is not getattr(_types, "UnionType", None):
        # Try harder — pydantic's tagged unions often come through as
        # Union specialisations whose ``get_origin`` is ``typing.Union``.
        if str(inner_origin) not in ("typing.Union", "types.UnionType"):
            return False
    for extra in args[1:]:
        if _is_discriminator_field(extra):
            return True
    return False


def _is_discriminator_field(obj: Any) -> bool:
    """Heuristically recognize a ``pydantic.Field(discriminator=...)``.

    Pydantic v2 represents this as a :class:`pydantic.fields.FieldInfo`
    whose ``discriminator`` attribute is truthy. We avoid importing
    ``FieldInfo`` at module load so the module stays importable when
    pydantic is missing (the dev-only code path) — hence the attribute
    probe rather than ``isinstance``.
    """
    disc = getattr(obj, "discriminator", None)
    return isinstance(disc, str) and bool(disc)


def discriminator_key(target: Any) -> str | None:
    """Return the tag field name for a discriminated-union ``target``."""
    args = get_args(target)
    for extra in args[1:]:
        if _is_discriminator_field(extra):
            return extra.discriminator  # type: ignore[no-any-return]
    return None


def discriminator_variants(target: Any) -> tuple[type, ...]:
    """Return the variant model classes inside a discriminated union."""
    args = get_args(target)
    if not args:
        return ()
    inner = args[0]
    variants = tuple(a for a in get_args(inner) if isinstance(a, type))
    return variants


__all__ = [
    "Stream",
    "StreamReader",
    "StreamingResponse",
    "STREAM_FORMATS",
    "FORMAT_TO_MEDIA_TYPE",
    "MEDIA_TYPE_TO_FORMAT",
    "negotiate_stream_format",
    "extract_streaming_item_type",
    "is_discriminated_union",
    "_is_native_discriminated_union",
    "discriminator_key",
    "discriminator_variants",
    "_build_adapter",
    "_to_json_safe",
]
