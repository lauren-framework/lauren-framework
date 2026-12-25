"""Response compression middleware with Zstandard, Brotli and gzip.

The coding is negotiated from ``Accept-Encoding``: the highest weight wins, and your order
of preference decides between equal ones. A response is compressed when its media type is
compressible and it has at least ``minimum_size`` bytes.

A stream is compressed chunk by chunk. Each chunk is flushed, so the client can decode it
as soon as it is sent, and the body is never collected. The size of a stream is not known
beforehand: ``minimum_size`` only counts when the stream declares a ``Content-Length``.

These responses are left alone:

* server-sent events, unless ``compressible_types`` names ``text/event-stream``. Such a
  connection stays open for a long time, and each one would keep a compressor in memory
  (about 75 KB for gzip, 500 KB for Brotli and 800 KB for Zstandard) to save a few bytes
  per event;
* files (``Response.file``, static files): they keep their byte ranges, strong ``ETag`` and
  ``sendfile``. ``StaticFilesModule`` serves precompressed files. The exception are files in a
  :class:`~lauren.static_files.StaticFileCache`: they are compressed once per coding, and the
  result is kept in that cache. A ``Range`` request still gets uncompressed bytes;
* responses that already have a ``Content-Encoding``;
* partial content (``206``) and anything else without a full body. The answer to a ``HEAD``
  has the headers of the compressed ``GET``, without a ``Content-Length``;
* responses marked ``Cache-Control: no-transform`` or carrying a body digest.

A compressed response is a different representation, so a strong ``ETag`` becomes a weak
one and ``Accept-Ranges`` is removed. ``If-None-Match`` keeps working. ``If-Match`` needs
a strong tag: send ``Cache-Control: no-transform`` on resources that rely on it.

Compressing a secret together with attacker-chosen input in one response can leak the
secret through its length (BREACH). Do not echo request data next to one.
"""

from __future__ import annotations

import asyncio
import importlib
import zlib
from collections.abc import AsyncIterator, Callable, Iterable
from dataclasses import dataclass
from functools import partial
from typing import Any

from .._http._encoding import accepted_codings, choose_coding
from .._http._file import FileResponse
from .._http._file_body import FileBody
from .._http._validators import EntityTag, parse_entity_tag, parse_entity_tags
from ..decorators import middleware
from ..exceptions import MiddlewareOptionError
from ..types import CallNext, Request, Response
from ._encoding import (
    DEFAULT_COMPRESSIBLE,
    OFFLOAD_BYTES,
    encoded_headers,
    gzip_bytes,
    import_zstd,
    load_algorithms,
    may_compress,
    no_transform,
    weaken_etag,
)
from ._support import as_tuple, with_vary

_EVENT_STREAM = "text/event-stream"

#: Lowest levels for a cached file, which is compressed once and sent often. Up to these, a file of
#: 200 KB takes about 5 ms; the next ones save 1 to 3 % for several times the CPU time.
_CACHED_LEVELS = {"zstd": 9, "br": 8, "gzip": 6}

#: The offload threshold of the slowest levels, which need up to 1 ms per KiB.
_SLOW_OFFLOAD_BYTES = 4 * 1024


@dataclass(frozen=True, slots=True)
class _Codec:
    """One content coding at a fixed level."""

    #: Compresses a whole body.
    encode: Callable[[bytes], bytes]
    #: Starts a stream; returns ``(add a chunk and flush, end the stream)``.
    start: Callable[[], tuple[Callable[[bytes], bytes], Callable[[], bytes]]]
    #: Bodies and chunks of this many bytes are compressed in a thread.
    offload_bytes: int

    async def run(self, function: Callable[[bytes], bytes], data: bytes) -> bytes:
        """Call ``function(data)``, off the event loop when ``data`` is large."""
        if len(data) >= self.offload_bytes:
            return await asyncio.to_thread(function, data)
        return function(data)


def _zstd_codec(level: int) -> _Codec:
    zstd = import_zstd()

    def start() -> tuple[Callable[[bytes], bytes], Callable[[], bytes]]:
        stream = zstd.ZstdCompressor(level)
        return lambda chunk: stream.compress(chunk, stream.FLUSH_BLOCK), stream.flush

    return _Codec(
        lambda body: zstd.compress(body, level), start, _SLOW_OFFLOAD_BYTES if level > 12 else OFFLOAD_BYTES
    )


def _br_codec(level: int) -> _Codec:
    brotli: Any = importlib.import_module("brotli")

    def start() -> tuple[Callable[[bytes], bytes], Callable[[], bytes]]:
        stream = brotli.Compressor(quality=level)
        return lambda chunk: stream.process(chunk) + stream.flush(), stream.finish

    return _Codec(
        lambda body: brotli.compress(body, quality=level),
        start,
        _SLOW_OFFLOAD_BYTES if level > 8 else OFFLOAD_BYTES,
    )


def _gzip_codec(level: int) -> _Codec:
    def start() -> tuple[Callable[[bytes], bytes], Callable[[], bytes]]:
        stream = zlib.compressobj(level, zlib.DEFLATED, 16 + zlib.MAX_WBITS)  # 16: with a gzip header
        return lambda chunk: stream.compress(chunk) + stream.flush(zlib.Z_SYNC_FLUSH), stream.flush

    return _Codec(lambda body: gzip_bytes(body, level), start, OFFLOAD_BYTES)


#: The codings in the default order of preference.
_CODECS: dict[str, Callable[[int], _Codec]] = {"zstd": _zstd_codec, "br": _br_codec, "gzip": _gzip_codec}


class _CompressedStream:
    """A response body that yields the chunks of another one, each compressed and flushed."""

    def __init__(self, body: Any, codec: _Codec) -> None:
        self._body = body
        self._codec = codec
        self._iterator: Any = None
        self._add: Callable[[bytes], bytes] | None = None
        self._end: Callable[[], bytes] | None = None
        self._compressing = False

    def __aiter__(self) -> AsyncIterator[bytes]:
        return self

    async def __anext__(self) -> bytes:
        if self._iterator is None:
            self._iterator = aiter(self._body)
            self._add, self._end = self._codec.start()
        if self._add is None:
            raise StopAsyncIteration
        while True:
            try:
                chunk = await anext(self._iterator)
            except StopAsyncIteration:
                break
            data = chunk.encode("utf-8") if isinstance(chunk, str) else chunk
            if data:
                self._compressing = True
                compressed = await self._codec.run(self._add, data)
                self._compressing = False
                return compressed
        end, self._add, self._end = self._end, None, None
        assert end is not None
        return end()

    def _trailer(self) -> bytes:
        """The end of the compressed data, when the app ends the body early (at its shutdown)."""
        if self._iterator is None:  # not started: the compressed form of an empty body
            return self._codec.start()[1]()
        # A worker thread may still be compressing the chunk the shutdown interrupted.
        if self._end is None or self._compressing:
            return b""
        end, self._add, self._end = self._end, None, None
        return end()

    async def aclose(self) -> None:
        """Close the wrapped body (the client left, or this is a HEAD request)."""
        self._add = self._end = None
        body = self._body if self._iterator is None else self._iterator
        close = getattr(body, "aclose", None)
        if close is not None:
            await close()


async def _no_body() -> AsyncIterator[bytes]:
    return
    yield b""  # makes this an async generator


def _as_not_modified(request: Request, response: Response) -> Response:
    """Give a ``304`` the ``Vary`` and the weak ``ETag`` of the compressed response it stands for."""
    if no_transform(response):
        return response
    # The media type is gone by now, so Vary may be one name too long. That is harmless.
    response = with_vary(response, "Accept-Encoding")
    tag = parse_entity_tag(response.headers.get("etag") or "")
    if tag is not None and not tag.weak:
        # A client that only knows the weak tag holds a compressed copy. A strong tag in
        # the 304 would not match that copy (RFC 9111 §4.3.4).
        _, known = parse_entity_tags(",".join(request.headers.getall("if-none-match")))
        if tag not in known and EntityTag(tag.opaque, True) in known:
            response = weaken_etag(response)
    return response


def _check_level(option: str, level: int, lowest: int, highest: int) -> int:
    if not isinstance(level, int) or not lowest <= level <= highest:
        raise MiddlewareOptionError(f"compression.{option} must be an integer in {lowest}..{highest}")
    return level


def compression(
    *,
    algorithms: str | Iterable[str] | None = None,
    minimum_size: int = 500,
    zstd_level: int = 3,
    br_level: int = 5,
    gzip_level: int = 6,
    compressible_types: str | Iterable[str] = DEFAULT_COMPRESSIBLE,
) -> type[Any]:
    """Build a configured compression middleware class for Zstandard, Brotli and gzip.

    ``gzip`` needs nothing extra. ``br`` needs the ``brotli`` extra. ``zstd`` is in the
    standard library from Python 3.14 on; older versions need the ``zstd`` extra.

    Parameters
    ----------
    algorithms:
        The codings to offer, from ``"zstd"``, ``"br"`` and ``"gzip"``, the preferred one
        first. The order decides when the client accepts several equally. By default all
        whose library is installed, in this order. Naming one whose library is missing
        raises :class:`~lauren.MiddlewareOptionError`.
    minimum_size:
        Leave bodies smaller than this many bytes alone; compression usually makes
        very small bodies larger.
    zstd_level:
        1 (fast) to 19 (small). Higher levels need a window that browsers reject.
    br_level:
        Brotli quality, 0 (fast) to 11 (small).
    gzip_level:
        1 (fast) to 9 (small).
    compressible_types:
        Prefixes of the media types to compress. Server-sent events are only compressed
        when you name ``"text/event-stream"`` here.
    """
    if minimum_size < 0:
        raise MiddlewareOptionError("compression.minimum_size must be ≥ 0")
    levels = {
        "zstd": _check_level("zstd_level", zstd_level, 1, 19),
        "br": _check_level("br_level", br_level, 0, 11),
        "gzip": _check_level("gzip_level", gzip_level, 1, 9),
    }
    codecs = load_algorithms(
        "compression.algorithms",
        algorithms,
        {name: partial(codec, levels[name]) for name, codec in _CODECS.items()},
    )
    offers = tuple(codecs)
    cached_levels = {name: max(levels[name], _CACHED_LEVELS[name]) for name in offers}
    cached_codecs = {
        name: codecs[name] if level == levels[name] else _CODECS[name](level)
        for name, level in cached_levels.items()
    }
    threshold = max(int(minimum_size), 1)
    types = tuple(t.lower() for t in as_tuple(compressible_types))
    with_events = any(t.startswith(_EVENT_STREAM) for t in types)

    def is_candidate(response: Response) -> bool:
        """Whether some client would get this response compressed."""
        if response.stream_body is None:
            size = len(response.body)
        elif isinstance(response, FileResponse):
            return False
        else:
            declared = response.headers.get("content-length", "")
            size = int(declared) if declared.isdecimal() else threshold
        return (
            size >= threshold
            and may_compress(response, types)
            and (
                with_events or not response.headers.get("content-type", "").lower().startswith(_EVENT_STREAM)
            )
        )

    async def cached_file(request: Request, response: FileResponse, body: FileBody) -> Response:
        """A file from a ``StaticFileCache``, compressed if the client accepts it and it is worth it."""
        if response.size < threshold:
            return response
        if response.status == 206:
            # Its 200 varies, so it has to say so too (RFC 9110 §15.3.7).
            media_type = body.media_type or response.headers.get("content-type", "")
            varies = media_type.lower().startswith(types) and not no_transform(response)
            return with_vary(response, "Accept-Encoding") if varies else response
        if not body.is_whole_file or not may_compress(response, types):
            return response
        coding = choose_coding(accepted_codings(request.headers.getall("accept-encoding")), offers)
        if coding is None:
            return with_vary(response, "Accept-Encoding")
        stored, level = response._stored, cached_levels[coding]
        data = stored.compressed(coding, level)
        if data is None:
            data = await asyncio.to_thread(stored.compress, coding, level, cached_codecs[coding].encode)
        if not data:
            return with_vary(response, "Accept-Encoding")
        headers = encoded_headers(response.headers, coding, len(data))
        return FileResponse._sent(response.status, headers, None, data)

    async def dispatch(self: Any, request: Request, call_next: CallNext) -> Response:
        response = await call_next(request)
        if response.status == 304:
            return _as_not_modified(request, response)
        if isinstance(response, FileResponse) and response._stored is not None:
            if isinstance(response.stream_body, FileBody):  # no other middleware replaced the body
                return await cached_file(request, response, response.stream_body)
        if not is_candidate(response):
            return response

        coding = choose_coding(accepted_codings(request.headers.getall("accept-encoding")), offers)
        if coding is None:
            # The uncompressed copy varies too: caches must keep the two apart.
            return with_vary(response, "Accept-Encoding")

        codec = codecs[coding]
        stream = response.stream_body
        if stream is not None:
            headers = encoded_headers(response.headers, coding, None)
            return response._clone(headers=headers, stream=_CompressedStream(stream, codec))
        if request.method == "HEAD":
            # Nobody reads the body, so do not compress it. As a stream it is sent without
            # a length: the uncompressed one would be wrong.
            headers = encoded_headers(response.headers, coding, None)
            return response._clone(headers=headers, body=b"", stream=_no_body())
        compressed = await codec.run(codec.encode, response.body)
        return response._clone(
            headers=encoded_headers(response.headers, coding, len(compressed)), body=compressed
        )

    cls = type(
        "ConfiguredCompressionMiddleware",
        (),
        {
            "dispatch": dispatch,
            "__doc__": "Compression middleware configured by lauren.middlewares.compression().",
            "_compression_config": {
                "algorithms": offers,
                "minimum_size": int(minimum_size),
                "levels": {name: levels[name] for name in offers},
                "compressible_types": types,
            },
        },
    )
    return middleware()(cls)
