"""Turn a :class:`RawResponse` into the declared return value, a mapped error or a stream (private).

Decoding is driven by the route's compiled response contract (F01): the status
picks the declared result, typed wrappers (``Created`` / ``Accepted`` / ``NoContent``
/ ``Ok``) are rebuilt around the value, and the body is validated into the
declared type with the app's own type compiler (F02). Error envelopes are
parsed in both ``default`` and RFC 9457 / 7807 shapes and re-raised as the
server's error class (F05) when the ``code`` is known, else as ``ApiError``.
"""

from __future__ import annotations

import json as jsonlib
from collections import deque
from collections.abc import AsyncIterator, Iterator, Mapping
from typing import Any

from ..exceptions import LaurenError, _error_fields
from ..reflect._plan import ResultPlan, RoutePlan
from ..responses import Accepted, Created, NoContent, Ok
from ..sse import ServerSentEvent
from ._encode import Wire
from ._wire import ApiError, RawResponse

_EMPTY: Any = object()


def error_registry(extra: Any = ()) -> dict[str, type[LaurenError]]:
    """``code → error class`` for every HTTP error class defined so far, plus ``extra``.

    The classes come from :func:`~lauren.reflect.error_catalog` (framework classes
    first, then application subclasses in definition order). A class that declares
    its own ``code`` wins over subclasses that only inherit it; ``extra`` classes
    override everything.
    """
    from ..reflect import error_catalog

    own: dict[str, type[LaurenError]] = {}
    inherited: dict[str, type[LaurenError]] = {}
    for entry in error_catalog():
        if entry.category != "http":
            continue
        target = own if "code" in entry.cls.__dict__ else inherited
        target.setdefault(entry.code, entry.cls)
    registry = {**inherited, **own}
    for cls in extra:
        if isinstance(cls, type) and issubclass(cls, LaurenError):
            registry[str(cls.code)] = cls
    return registry


def _payload(raw: RawResponse) -> Any:
    try:
        return jsonlib.loads(raw.content) if raw.content else None
    except ValueError:
        return None


def build_error(raw: RawResponse, registry: Mapping[str, type[LaurenError]]) -> Exception:
    """The exception for an error response: the server's class when its ``code`` is known, else ``ApiError``."""
    payload = _payload(raw)
    status = raw.status
    if not isinstance(payload, Mapping) or not (
        isinstance(payload.get("error"), Mapping) or isinstance(payload.get("code"), str)
    ):
        text = raw.content[:200].decode("utf-8", errors="replace").strip() if raw.content else ""
        return ApiError(status, "http_error", text, headers=raw.headers)
    code, message, detail = _error_fields(payload)
    cls = registry.get(code) if code else None
    if cls is not None:
        return cls.from_payload(payload, status=status, headers=raw.headers)
    return ApiError(status, code or "http_error", message, detail, headers=raw.headers)


def _parse(raw: RawResponse, wire: Wire) -> Any:
    """The body as Python data (``_EMPTY`` when there is none), through the codec of its media type."""
    content = raw.content
    if not content:
        return _EMPTY
    media = raw.media_type
    codec = wire.codecs.lookup(media) if wire.codecs is not None and media else None
    try:
        if codec is not None and not (media == "application/json" or media.endswith("+json")):
            return codec.decode(content)
        return jsonlib.loads(content)
    except ValueError as exc:
        raise ApiError(
            raw.status, "response_decode_error", f"the response body is not valid {media or 'JSON'}: {exc}"
        ) from None


class ResponseDecoder:
    """Decodes the responses of one route."""

    def __init__(self, plan: RoutePlan, wire: Wire, errors: Mapping[str, type[LaurenError]]) -> None:
        self.plan = plan
        self.wire = wire
        raised: dict[str, type[LaurenError]] = {
            str(cls.code): cls
            for cls in plan.raises
            if isinstance(cls, type) and issubclass(cls, LaurenError)
        }
        self.errors: Mapping[str, type[LaurenError]] = {**errors, **raised}

    # -- errors -----------------------------------------------------------------

    def error(self, raw: RawResponse) -> Exception:
        return build_error(raw, self.errors)

    # -- results ----------------------------------------------------------------

    def result_for(self, raw: RawResponse) -> ResultPlan:
        """The declared result for ``raw.status`` (``ApiError`` ``undeclared_status`` otherwise)."""
        from ..types import Response

        status = raw.status
        for result in self.plan.results:
            if result.status == status:
                return result
        bare = next((r for r in self.plan.results if r.wrapper is None), None)
        if bare is not None and bare.body_type is Any and 200 <= status < 300:
            return ResultPlan(status, Any)
        if bare is not None and bare.body_type is Response and status < 400:
            return ResultPlan(status, Response)
        declared = ", ".join(str(r.status) for r in self.plan.results) or "none"
        raise ApiError(
            status,
            "undeclared_status",
            f"{self.plan.method} {self.plan.path_template} answered {status}, which it does not declare "
            f"(declared: {declared})",
            {"declared": [r.status for r in self.plan.results]},
            headers=raw.headers,
        )

    def success(self, raw: RawResponse) -> Any:
        """Decode a buffered success response into the declared return value."""
        result = self.result_for(raw)
        value = self._value(result, raw)
        wrapper = result.wrapper
        if wrapper is None:
            return value
        if wrapper is NoContent:
            return NoContent()
        if wrapper is Ok:
            return Ok(value)
        location = raw.header("location")
        if wrapper is Created:
            return Created(value, location=location)
        if wrapper is Accepted:
            return Accepted(value, location=location)
        return value

    def _value(self, result: ResultPlan, raw: RawResponse) -> Any:
        from .._pagination._openapi import page_type
        from ..types import Headers, Response

        body = result.body_type
        if body is None:
            return None
        if body is Response:
            return Response(raw.content, status=raw.status, headers=Headers(list(raw.headers)))
        if body is bytes:
            return raw.content
        if body is str:
            return raw.text()
        if body is Any:
            media = raw.media_type
            if raw.content and not (media == "application/json" or media.endswith("+json") or not media):
                codec = self.wire.codecs.lookup(media) if self.wire.codecs is not None else None
                if codec is None:
                    return raw.text()
            data = _parse(raw, self.wire)
            return None if data is _EMPTY else data
        data = _parse(raw, self.wire)
        if page_type(body) is not None:
            return None if data is _EMPTY else data
        return self._validate(body, None if data is _EMPTY else data, raw.status)

    def _validate(self, tp: Any, data: Any, status: int, *, index: int | None = None) -> Any:
        from .._schema._issues import ValidationFailed

        compiled = self.wire.compiled(tp)
        if compiled is None:
            return data
        try:
            return compiled.validate(data)
        except ValidationFailed as exc:
            where = "" if index is None else f" (item {index})"
            detail: dict[str, Any] = {"issues": exc.errors()}
            if index is not None:
                detail["index"] = index
            raise ApiError(
                status,
                "response_decode_error",
                f"the response{where} does not match the declared type: {exc}",
                detail,
            ) from None

    # -- streams ----------------------------------------------------------------

    def frames(self, raw: RawResponse) -> FrameReader:
        """A frame reader for a streamed success response."""
        self.result_for(raw)
        return FrameReader(self, raw.media_type)


class FrameReader:
    """Splits a streamed body into decoded items (NDJSON / JSON Lines) or server-sent events."""

    def __init__(self, decoder: ResponseDecoder, media_type: str) -> None:
        self._decoder = decoder
        self._sse = media_type == "text/event-stream"
        self._events = decoder.plan.stream == "sse"
        self._buffer = b""
        self._fields: list[tuple[str, str]] = []
        self._index = 0

    def feed(self, chunk: bytes) -> list[Any]:
        self._buffer += chunk
        out: list[Any] = []
        while True:
            newline = self._buffer.find(b"\n")
            if newline < 0:
                return out
            line, self._buffer = self._buffer[:newline], self._buffer[newline + 1 :]
            item = self._line(line.rstrip(b"\r"))
            if item is not _EMPTY:
                out.append(item)

    def finish(self) -> list[Any]:
        out: list[Any] = []
        if self._buffer.strip():
            item = self._line(self._buffer.rstrip(b"\r"))
            self._buffer = b""
            if item is not _EMPTY:
                out.append(item)
        if self._sse:
            item = self._dispatch()
            if item is not _EMPTY:
                out.append(item)
        return out

    def _line(self, line: bytes) -> Any:
        if not self._sse:
            stripped = line.strip()
            if not stripped:
                return _EMPTY
            return self._item(self._json(stripped))
        if not line:
            return self._dispatch()
        text = line.decode("utf-8", errors="replace")
        name, sep, value = text.partition(":")
        if not sep:
            value = ""
        self._fields.append((name, value[1:] if value.startswith(" ") else value))
        return _EMPTY

    def _dispatch(self) -> Any:
        fields, self._fields = self._fields, []
        if not fields:
            return _EMPTY
        data = [value for name, value in fields if name == "data"]
        event = next((value for name, value in reversed(fields) if name == "event"), None)
        ident = next((value for name, value in reversed(fields) if name == "id"), None)
        retry = next((value for name, value in reversed(fields) if name == "retry"), None)
        comment = next((value for name, value in fields if name == ""), None)
        if not data and comment is None and event is None and ident is None and retry is None:
            return _EMPTY
        if self._events:
            return ServerSentEvent(
                "\n".join(data) if data else None,
                event,
                ident,
                int(retry) if retry is not None and retry.isdigit() else None,
                comment if not data else None,
            )
        if not data:
            return _EMPTY
        return self._item(self._json("\n".join(data)))

    def _json(self, text: bytes | str) -> Any:
        try:
            return jsonlib.loads(text)
        except ValueError as exc:
            raise ApiError(200, "response_decode_error", f"a stream frame is not valid JSON: {exc}") from None

    def _item(self, data: Any) -> Any:
        index, self._index = self._index, self._index + 1
        return self._decoder._validate(self._decoder.plan.stream_item, data, 200, index=index)


class ApiStream:
    """The decoded items of a streamed response; ``async for`` it, then it closes itself.

    Also an async context manager, so ``async with await api.call(...) as stream:`` closes
    the connection when the block ends early.
    """

    def __init__(self, raw: RawResponse, reader: FrameReader) -> None:
        self._raw = raw
        self._reader = reader
        self._chunks: AsyncIterator[bytes] = raw.aiter_bytes()
        self._pending: deque[Any] = deque()
        self._done = False

    def __aiter__(self) -> ApiStream:
        return self

    async def __anext__(self) -> Any:
        while not self._pending:
            if self._done:
                await self.aclose()
                raise StopAsyncIteration
            try:
                chunk = await self._chunks.__anext__()
            except StopAsyncIteration:
                self._pending.extend(self._reader.finish())
                self._done = True
                continue
            except BaseException:
                await self.aclose()
                raise
            try:
                self._pending.extend(self._reader.feed(chunk))
            except BaseException:
                await self.aclose()
                raise
        return self._pending.popleft()

    async def aclose(self) -> None:
        """Stop reading and release the connection."""
        self._done = True
        await self._raw.aclose()

    async def __aenter__(self) -> ApiStream:
        return self

    async def __aexit__(self, *exc_info: Any) -> None:
        await self.aclose()


class SyncApiStream:
    """The blocking twin of :class:`ApiStream` (``for item in stream``)."""

    def __init__(self, raw: RawResponse, reader: FrameReader) -> None:
        self._raw = raw
        self._reader = reader
        self._chunks: Iterator[bytes] = raw.iter_bytes()
        self._pending: deque[Any] = deque()
        self._done = False

    def __iter__(self) -> SyncApiStream:
        return self

    def __next__(self) -> Any:
        while not self._pending:
            if self._done:
                self.close()
                raise StopIteration
            try:
                chunk = next(self._chunks)
            except StopIteration:
                self._pending.extend(self._reader.finish())
                self._done = True
                continue
            except BaseException:
                self.close()
                raise
            try:
                self._pending.extend(self._reader.feed(chunk))
            except BaseException:
                self.close()
                raise
        return self._pending.popleft()

    def close(self) -> None:
        """Stop reading and release the connection."""
        self._done = True
        self._raw.close()

    def __enter__(self) -> SyncApiStream:
        return self

    def __exit__(self, *exc_info: Any) -> None:
        self.close()


__all__ = ["ApiStream", "FrameReader", "ResponseDecoder", "SyncApiStream", "build_error", "error_registry"]
