"""Request decompression middleware for gzip, Brotli and Zstandard.

A request whose ``Content-Encoding`` names a supported coding is decoded while the
application reads it: ``body()``, ``stream()``, ``ByteStream``, multipart uploads and typed
streams all get the decoded bytes. Nothing is decoded when nothing is read. The application
sees neither ``Content-Encoding`` nor the compressed ``Content-Length``. As the decoded
length is not known, the request says ``Transfer-Encoding: chunked`` instead.

**Decompression bombs.** The decoders hand out their output in pieces and stop at the
limit, so a small body never expands to more than the limit plus one piece. Three more
limits bound the work and memory of a hostile body:

* the compressed body, and what is between two stacked codings, may have twice the limit
  plus 64 KiB. Such a body can carry any amount of data that decodes to nothing;
* a Zstandard window may have 8 MiB, the most RFC 9659 allows for this coding. Without
  this, a few bytes could reserve 128 MiB. Brotli and gzip windows are at most 16 MiB and
  32 KiB by design;
* at most two codings may be stacked.

There is no limit on the ratio: repetitive data reaches a high one honestly, and the
absolute limit already bounds the damage.

**Which limit counts what.** ``max_bytes`` and Lauren's ``max_body_size`` count
*decompressed* bytes. ``body_size_limit`` counts what it sees: *compressed* bytes outside
this middleware (earlier in the list), *decompressed* ones inside it.

**Errors**, in the app's ``error_format``: ``415`` with ``Accept-Encoding`` for a coding that
is not supported, ``400`` for corrupt or truncated data, ``413`` above a limit. A handler
that streams may have received a part of the body before a ``400`` or ``413``.
"""

from __future__ import annotations

import asyncio
import importlib
import zlib
from collections.abc import Awaitable, Callable, Iterable, Iterator
from contextlib import contextmanager
from typing import Any, Protocol

from ..decorators import middleware
from ..exceptions import BadRequestError, HTTPError, MiddlewareOptionError, RequestBodyTooLarge
from ..types import CallNext, Headers, Request, Response
from ._encoding import import_zstd, load_algorithms
from ._support import error_response

_MAX_CODINGS = 2
_MAX_ZSTD_WINDOW_LOG = 23  # 8 MiB

#: A decoder gets its input in slices and returns its output in pieces of these sizes.
_SLICE = 16 * 1024
_PIECE = 64 * 1024
#: Decoder calls in a row before the event loop gets a turn. It matters for input without output.
_MAX_STEPS = 16
#: How much a thread decodes at once, and the compressed chunk size from which one is used.
_THREAD_PIECE = 256 * 1024
_OFFLOAD_BYTES = 64 * 1024

_Receive = Callable[[], Awaitable[dict[str, Any]]]


class _TooLarge(RequestBodyTooLarge):
    """A limit was exceeded; a route renders it like Lauren's own 413."""


class _InvalidBody(BadRequestError):
    """The compressed data is corrupt or incomplete."""

    code = "invalid_compressed_body"


class _Stage(Protocol):
    """An incremental decoder of one coding."""

    #: What the library raises for corrupt data.
    error: type[Exception]
    #: The decoder needs input to make progress.
    starved: bool
    #: The compressed data was complete at the end of the last input.
    finished: bool

    def decode(self, data: Any, limit: int) -> bytes:
        """Decode ``data`` (empty unless ``starved``) into about ``limit`` bytes at most."""


class _GzipStage:
    error: type[Exception] = zlib.error

    def __init__(self) -> None:
        self._member: Any = None
        self._rest: Any = b""
        self.starved = True
        self.finished = False

    def decode(self, data: Any, limit: int) -> bytes:
        data = self._rest or data
        if data and (self._member is None or self._member.eof):  # a body may have several members
            self._member = zlib.decompressobj(16 + zlib.MAX_WBITS)
        out: bytes = self._member.decompress(data, limit)
        eof = self._member.eof
        self._rest = self._member.unused_data if eof else self._member.unconsumed_tail
        # A full piece may leave more output inside the decoder.
        self.starved = not self._rest and (eof or len(out) < limit)
        self.finished = eof and not self._rest
        return out


class _BrStage:
    def __init__(self, brotli: Any) -> None:
        self.error = brotli.error
        self._decoder = brotli.Decompressor()
        self.starved = True
        self.finished = False

    def decode(self, data: Any, limit: int) -> bytes:
        # The limit is soft: the library overshoots by one buffer of up to 32 KiB.
        out: bytes = self._decoder.process(data, output_buffer_limit=limit)
        self.finished = self._decoder.is_finished()
        # A full piece may leave more output inside the decoder.
        self.starved = self.finished or (len(out) < limit and self._decoder.can_accept_more_data())
        return out


class _ZstdStage:
    def __init__(self, zstd: Any) -> None:
        self.error = zstd.ZstdError
        self._zstd = zstd
        self._frame: Any = None
        self._rest: Any = b""
        self.starved = True
        self.finished = False

    def decode(self, data: Any, limit: int) -> bytes:
        data = self._rest or data
        self._rest = b""
        if data and (self._frame is None or self._frame.eof):  # a body may have several frames
            window = self._zstd.DecompressionParameter.window_log_max
            self._frame = self._zstd.ZstdDecompressor(options={window: _MAX_ZSTD_WINDOW_LOG})
        out: bytes = self._frame.decompress(data, limit)
        if self._frame.eof:
            self._rest = self._frame.unused_data
            self.starved = self.finished = not self._rest
        else:
            self.starved, self.finished = self._frame.needs_input, False
        return out


def _load_zstd() -> Callable[[], _Stage]:
    zstd = import_zstd()
    return lambda: _ZstdStage(zstd)


def _load_br() -> Callable[[], _Stage]:
    brotli: Any = importlib.import_module("brotli")
    if not hasattr(brotli.Decompressor, "can_accept_more_data"):
        raise ImportError("brotli before 1.2 cannot limit its output")
    return lambda: _BrStage(brotli)


_LOADERS: dict[str, Callable[[], Callable[[], _Stage]]] = {
    "zstd": _load_zstd,
    "br": _load_br,
    "gzip": lambda: _GzipStage,
}


class _Decoder:
    """Decodes a body through its codings, a bounded amount at a time."""

    def __init__(self, stages: list[tuple[str, _Stage]]) -> None:
        self._stages = stages  # the coding applied last comes first
        self._inputs = [memoryview(b"")] * len(stages)
        self._produced = [0] * len(stages)
        self._received = 0

    def push(self, data: bytes, limit: int) -> None:
        """Add compressed input. The previous input must be used up."""
        self._received += len(data)
        if self._received > _loose(limit):
            raise _too_large(limit)
        self._inputs[0] = memoryview(data)

    def run(self, limit: int, size: int) -> tuple[bytes, bool]:
        """Decode about ``size`` bytes; the flag says whether to call again before the next input."""
        pieces: list[bytes] = []
        got = 0
        for _ in range(_MAX_STEPS):
            piece = self._step(limit)
            if piece is None:
                return b"".join(pieces), False
            pieces.append(piece)
            got += len(piece)
            if got >= size:
                break
        return b"".join(pieces), True

    def _step(self, limit: int) -> bytes | None:
        """Run the last decoder that can make progress; ``None`` when all need input."""
        final = len(self._stages) - 1
        for index in range(final, -1, -1):
            coding, stage = self._stages[index]
            data = memoryview(b"")
            if stage.starved:
                waiting = self._inputs[index]
                if not waiting:
                    continue
                data, self._inputs[index] = waiting[:_SLICE], waiting[_SLICE:]
            allowed = limit if index == final else _loose(limit)
            try:
                # One byte more than allowed is enough to know that there is too much.
                piece = stage.decode(data, min(_PIECE, allowed - self._produced[index] + 1))
            except stage.error as exc:
                raise _InvalidBody(
                    f"the request body is not valid {coding} data", detail={"encoding": coding}
                ) from exc
            self._produced[index] += len(piece)
            if self._produced[index] > allowed:
                raise _too_large(limit)
            if index == final:
                return piece
            self._inputs[index + 1] = memoryview(piece)
            return b""
        return None

    def finish(self) -> None:
        """Check that the compressed data was complete. A body without any bytes is just empty."""
        for coding, stage in self._stages:
            if self._received and not stage.finished:
                raise _InvalidBody(
                    f"the request body ends within its {coding} data", detail={"encoding": coding}
                )


def _loose(limit: int) -> int:
    """The limit for compressed bytes: a body of many small flushed chunks can be larger than its content."""
    return 2 * limit + 64 * 1024


def _too_large(limit: int) -> _TooLarge:
    return _TooLarge(f"decompressed request body exceeds {limit} bytes", detail={"limit": limit})


class _DecodedReceive:
    """An ASGI ``receive`` that returns the decoded body of another one."""

    def __init__(self, request: Request, source: _Receive, decoder: _Decoder, max_bytes: int | None) -> None:
        self._request = request
        self._source = source
        self._decoder = decoder
        self._max_bytes = max_bytes
        self._more = False  # the decoder has work without new input
        self._thread = False  # and enough of it for a thread
        self._ended = False  # the last compressed chunk is in
        self._done = False
        self._failure: Exception | None = None

    async def __call__(self) -> dict[str, Any]:
        if self._failure is not None:
            raise self._failure
        if self._done:
            return await self._source()  # only http.disconnect is left
        while True:
            # Read each time: the route's own max_body_size replaces the app's after routing.
            limit = self._request._max_body_size if self._max_bytes is None else self._max_bytes
            if not self._more and not self._ended:
                message = await self._source()
                if message["type"] != "http.request":
                    return message
                data = message.get("body") or b""
                self._ended = not message.get("more_body", False)
                self._more = bool(data)
                self._thread = len(data) >= _OFFLOAD_BYTES
                with self._remember_failure():
                    self._decoder.push(data, limit)
            out = b""
            with self._remember_failure():
                if self._thread:
                    out, self._more = await self._run_in_thread(limit)
                elif self._more:
                    out, self._more = self._decoder.run(limit, _PIECE)
                    self._thread = self._more  # there is a lot of it
                if not self._more:
                    self._thread = False
                    if self._ended:
                        self._decoder.finish()
                        self._done = True
            if out or self._done:
                return {"type": "http.request", "body": out, "more_body": not self._done}

    async def _run_in_thread(self, limit: int) -> tuple[bytes, bool]:
        try:
            return await asyncio.to_thread(self._decoder.run, limit, _THREAD_PIECE)
        except asyncio.CancelledError:
            # The thread still uses the decoder, so nobody else may.
            self._failure = RuntimeError("reading the request body was cancelled")
            raise

    @contextmanager
    def _remember_failure(self) -> Iterator[None]:
        """Raise the same error again when the body is read once more."""
        try:
            yield
        except HTTPError as exc:
            self._failure = exc
            raise


def _replay(body: bytes, then: _Receive) -> _Receive:
    """A ``receive`` that returns an already buffered body first."""
    pending = [{"type": "http.request", "body": body, "more_body": False}]

    async def receive() -> dict[str, Any]:
        return pending.pop() if pending else await then()

    return receive


def _decoded_headers(headers: Headers) -> Headers:
    """The headers of the decoded body. ``chunked`` tells the framework that a body still arrives."""
    kept = [(k, v) for k, v in headers.raw() if k not in ("content-encoding", "content-length")]
    if (headers.get("content-length") or "").strip().strip("0") and "transfer-encoding" not in headers:
        kept.append(("transfer-encoding", "chunked"))
    return Headers(kept)


def decompression(
    *,
    max_bytes: int | None = None,
    algorithms: str | Iterable[str] | None = None,
) -> type[Any]:
    """Build a configured request-decompression middleware class.

    ``gzip`` needs nothing extra. ``br`` needs the ``brotli`` extra. ``zstd`` is in the
    standard library from Python 3.14 on; older versions need the ``zstd`` extra.

    Parameters
    ----------
    max_bytes:
        Maximum size of a body after decompression. By default the ``max_body_size`` of the
        route or application. That one also applies when you set this option, except to a
        typed ``Stream``, which has no other limit.
    algorithms:
        The codings to accept, from ``"zstd"``, ``"br"`` and ``"gzip"`` (also as
        ``x-gzip``). By default all whose library is installed. Naming one whose library
        is missing raises :class:`~lauren.MiddlewareOptionError`.
    """
    if max_bytes is not None and max_bytes < 1:
        raise MiddlewareOptionError("decompression.max_bytes must be ≥ 1")
    stages = load_algorithms("decompression.algorithms", algorithms, _LOADERS)
    supported = ", ".join(stages)

    def unsupported(message: str) -> Response:
        response = error_response(415, "unsupported_content_encoding", message, {"supported": list(stages)})
        return response.with_header("accept-encoding", supported)

    async def dispatch(self: Any, request: Request, call_next: CallNext) -> Response:
        values = request.headers.getall("content-encoding")
        if not values:
            return await call_next(request)
        codings = [name for item in ",".join(values).split(",") if (name := item.strip().lower())]
        codings = ["gzip" if name == "x-gzip" else name for name in codings if name != "identity"]
        if not codings:
            return await call_next(request)
        for name in codings:
            if name not in stages:
                return unsupported(f"the content coding {name!r} is not supported")
        if len(codings) > _MAX_CODINGS:
            return unsupported(f"more than {_MAX_CODINGS} content codings are not supported")

        decoder = _Decoder([(name, stages[name]()) for name in reversed(codings)])
        source = request._receive
        if request._body is not None:  # a middleware further out read it already
            source = _replay(request._body, source)
            request._body = None
            request._body_consumed = request._body_complete = False
        request._receive = _DecodedReceive(request, source, decoder, max_bytes)
        request._headers = _decoded_headers(request.headers)
        try:
            return await call_next(request)
        except (_TooLarge, _InvalidBody) as exc:
            # Raised by a middleware further in that read the body. (Inside a route,
            # Lauren has already turned the error into a response.)
            return error_response(exc.status_code, exc.code, exc.message, exc.detail)

    cls = type(
        "ConfiguredDecompressionMiddleware",
        (),
        {
            "dispatch": dispatch,
            "__doc__": "Request-decompression middleware built by lauren.middlewares.decompression().",
            "_decompression_config": {"max_bytes": max_bytes, "algorithms": tuple(stages)},
        },
    )
    return middleware()(cls)
