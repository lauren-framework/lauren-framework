"""Unit tests for the decompression middleware (gzip, br, zstd request bodies)."""

from __future__ import annotations

import asyncio
import gzip as _gzip
import importlib
import json
import random
import sys
import threading
import tracemalloc

import pytest

import lauren.middlewares as middlewares
from lauren import MiddlewareOptionError, Response
from lauren.exceptions import HTTPError
from lauren.middlewares import body_size_limit, decompression

from tests.middleware_helpers import build_request, passthrough

MIB = 1024 * 1024


def _zstd():
    for name in ("compression.zstd", "backports.zstd"):
        try:
            return importlib.import_module(name)
        except ImportError:
            continue
    pytest.skip("no zstd library")


def _brotli():
    return pytest.importorskip("brotli")


def _compress(coding: str, data: bytes) -> bytes:
    if coding == "gzip":
        return _gzip.compress(data)
    return _zstd().compress(data) if coding == "zstd" else _brotli().compress(data, quality=5)


@pytest.fixture(params=["zstd", "br", "gzip"])
def coding(request) -> str:
    _compress(request.param, b"")
    return request.param


def _chunks(data: bytes, size: int) -> list[bytes]:
    return [data[i : i + size] for i in range(0, len(data), size)] or [b""]


async def _read(request) -> Response:
    return Response(await request.body())


async def _send(encoding, chunks, handler=_read, *, limit=MIB, headers=None, **options) -> Response:
    request = build_request(
        "POST", "/x", {"content-encoding": encoding, **(headers or {})}, body_chunks=list(chunks)
    )
    request._max_body_size = limit
    return await decompression(**options)().dispatch(request, handler)


def _error(response: Response) -> tuple[int, str]:
    return response.status, json.loads(response.body)["error"]["code"]


TOO_LARGE = (413, "request_body_too_large")
INVALID = (400, "invalid_compressed_body")


class TestOptions:
    @pytest.mark.parametrize(
        ("options", "message"),
        [
            ({"max_bytes": 0}, "max_bytes"),
            ({"algorithms": []}, "at least one"),
            ({"algorithms": "deflate"}, "unknown algorithm 'deflate'"),
            ({"algorithms": ["gzip", "gzip"]}, "twice"),
        ],
    )
    def test_invalid_options_are_refused(self, options, message):
        with pytest.raises(MiddlewareOptionError, match=f"decompression.*{message}"):
            decompression(**options)

    def test_default_class_is_created_once(self):
        cls = middlewares.DecompressionMiddleware
        assert cls is middlewares.DecompressionMiddleware
        assert cls.__name__ == "DecompressionMiddleware"

    def test_missing_libraries(self, monkeypatch):
        for name in ("brotli", "backports.zstd", "compression.zstd"):
            monkeypatch.setitem(sys.modules, name, None)
        assert decompression()._decompression_config["algorithms"] == ("gzip",)
        with pytest.raises(MiddlewareOptionError, match=r"decompression.algorithms: 'br' needs .*\[brotli\]"):
            decompression(algorithms="br")

    def test_a_brotli_that_cannot_limit_its_output_is_not_used(self, monkeypatch):
        class Old:
            Decompressor = object

        monkeypatch.setitem(sys.modules, "brotli", Old)
        with pytest.raises(MiddlewareOptionError, match="brotli>=1.2"):
            decompression(algorithms="br")


class TestDecoding:
    @pytest.mark.parametrize("size", [1, 1000, 10**9])
    async def test_round_trip(self, coding, size):
        body = random.Random(1).randbytes(3000) + b"abc" * 5000
        response = await _send(coding, _chunks(_compress(coding, body), size))
        assert response.body == body

    async def test_large_bodies_in_arbitrary_chunks(self, coding):
        rng = random.Random(2)
        body = b"".join(rng.randbytes(rng.randrange(3000)) * rng.randrange(1, 60) for _ in range(60))
        for size in (777, 50_000, 10**9):
            response = await _send(coding, _chunks(_compress(coding, body), size), limit=len(body))
            assert response.body == body

    async def test_compressed_empty_body(self, coding):
        assert (await _send(coding, [_compress(coding, b"")])).body == b""

    async def test_a_body_without_any_bytes_is_empty(self, coding):
        assert (await _send(coding, [b""])).body == b""

    @pytest.mark.parametrize("encoding", ["x-gzip", "GZip", " gzip ,", "identity, gzip"])
    async def test_spellings_of_gzip(self, encoding):
        assert (await _send(encoding, [_gzip.compress(b"hi")])).body == b"hi"

    async def test_stacked_codings_are_undone_in_reverse(self, coding):
        body = b"twice " * 1000
        data = _compress(coding, _gzip.compress(body))
        assert (await _send(f"gzip, {coding}", _chunks(data, 11))).body == body

    @pytest.mark.parametrize("coding", ["gzip", "zstd"])
    @pytest.mark.parametrize("size", [1, 7, 10**9])
    async def test_concatenated_members(self, coding, size):
        data = b"".join(_compress(coding, part) for part in (b"one ", b"", b"two ", b"three"))
        assert (await _send(coding, _chunks(data, size))).body == b"one two three"

    async def test_chunks_arrive_as_they_are_decoded(self):
        compressor = importlib.import_module("zlib").compressobj(6, 8, 31)
        parts = [compressor.compress(p) + compressor.flush(2) for p in (b"one", b"two")]
        parts.append(compressor.flush())

        async def handler(request) -> Response:
            return Response.json([chunk.decode() async for chunk in request.stream()])

        assert json.loads((await _send("gzip", parts, handler)).body) == ["one", "two"]

    async def test_a_body_an_outer_middleware_already_read(self):
        request = build_request(
            "POST", "/x", {"content-encoding": "gzip"}, body_chunks=[_gzip.compress(b"hi")]
        )
        await request.body()
        assert (await decompression()().dispatch(request, _read)).body == b"hi"


class TestHeaders:
    @staticmethod
    async def _headers(request) -> Response:
        return Response.json(dict(request.headers.raw()))

    async def test_the_handler_sees_the_decoded_body_only(self):
        sent = {"content-length": "20", "content-type": "text/plain"}
        response = await _send("gzip", [], self._headers, headers=sent)
        assert json.loads(response.body) == {"content-type": "text/plain", "transfer-encoding": "chunked"}

    @pytest.mark.parametrize("encoding", ["identity", ""])
    async def test_identity_passes_untouched(self, encoding):
        request = build_request("POST", "/x", {"content-encoding": encoding, "content-length": "2"})
        receive, headers = request._receive, request.headers
        await decompression()().dispatch(request, passthrough)
        assert request._receive is receive and request.headers is headers

    async def test_nothing_is_decoded_unless_the_application_reads(self):
        assert (await _send("gzip", [b"garbage"], passthrough)).status == 200


class TestUnsupported:
    @pytest.mark.parametrize("encoding", ["deflate", "gzip, deflate", "aws-chunked", "gzip;q=1", "*"])
    async def test_unknown_codings(self, encoding):
        response = await _send(encoding, [b""], algorithms=["gzip"])
        assert _error(response) == (415, "unsupported_content_encoding")
        assert response.headers["accept-encoding"] == "gzip"

    async def test_disabled_algorithm(self):
        assert (await _send("br", [b""], algorithms="gzip")).status == 415

    async def test_too_many_codings(self):
        assert (await _send("gzip, gzip", [_gzip.compress(_gzip.compress(b"x"))])).body == b"x"
        assert (await _send("gzip, gzip, gzip", [b""])).status == 415


class TestInvalidData:
    async def test_corrupt(self, coding):
        assert _error(await _send(coding, [b"this is not compressed data"])) == INVALID

    async def test_damaged_in_the_middle(self):
        data = bytearray(_gzip.compress(random.Random(3).randbytes(5000)))
        data[-6] ^= 1  # the checksum
        assert _error(await _send("gzip", [bytes(data)])) == INVALID

    @pytest.mark.parametrize("size", [100, 10**9])
    async def test_truncated(self, coding, size):
        data = _compress(coding, random.Random(4).randbytes(5000))
        for cut in (1, len(data) // 2, len(data) - 1):
            assert _error(await _send(coding, _chunks(data[:cut], size))) == INVALID

    async def test_truncated_inner_coding(self, coding):
        data = _compress(coding, _gzip.compress(b"hello" * 100)[:-1])
        assert _error(await _send(f"gzip, {coding}", [data])) == INVALID

    async def test_trailing_garbage(self, coding):
        assert _error(await _send(coding, [_compress(coding, b"x"), b"garbage!"])) == INVALID
        assert _error(await _send(coding, [_compress(coding, b"x") + b"garbage!"])) == INVALID

    async def test_a_truncated_stream_delivers_its_start_and_then_fails(self, coding):
        data = _compress(coding, random.Random(5).randbytes(300_000))
        seen = []

        async def handler(request) -> Response:
            async for chunk in request.stream():
                seen.append(len(chunk))
            raise AssertionError("the body looked complete")

        assert _error(await _send(coding, _chunks(data[:200_000], 50_000), handler)) == INVALID
        assert sum(seen) > 100_000

    async def test_a_client_that_leaves_is_still_a_disconnect(self):
        request = build_request("POST", "/x", {"content-encoding": "gzip"})
        messages = [
            {"type": "http.request", "body": _gzip.compress(b"x")[:5], "more_body": True},
            {"type": "http.disconnect"},
        ]

        async def receive():
            return messages.pop(0)

        request._receive = receive
        with pytest.raises(ConnectionResetError):
            await decompression()().dispatch(request, _read)

    async def test_the_error_is_repeated(self):
        async def handler(request) -> Response:
            with pytest.raises(HTTPError):
                await request.body()
            await request._receive()
            raise AssertionError("unreachable")

        assert _error(await _send("gzip", [b"garbage"], handler)) == INVALID


class TestLimits:
    async def test_exactly_the_limit_is_allowed(self, coding):
        data = _compress(coding, b"x" * 100_000)
        assert len((await _send(coding, [data], limit=100_000)).body) == 100_000
        assert _error(await _send(coding, [data], limit=99_999)) == TOO_LARGE

    async def test_max_bytes_applies_with_max_body_size(self):
        data = _gzip.compress(b"x" * 1000)
        assert _error(await _send("gzip", [data], max_bytes=999)) == TOO_LARGE
        assert (await _send("gzip", [data], max_bytes=1000)).status == 200
        with pytest.raises(HTTPError, match="exceeds 500 bytes"):
            await _send("gzip", [data], max_bytes=1000, limit=500)

    async def test_a_bomb_is_not_expanded(self, coding):
        """100 MiB of zeros may cost no more memory than the limit and a few buffers."""
        zeros = b"\0" * (100 * MIB)
        bomb = _compress(coding, zeros)
        del zeros
        tracemalloc.start()
        try:
            response = await _send(coding, [bomb])
            _, peak = tracemalloc.get_traced_memory()
        finally:
            tracemalloc.stop()
        assert _error(response) == TOO_LARGE
        assert peak < 4 * MIB

    async def test_a_nested_bomb_is_not_expanded(self, coding):
        bomb = _compress(coding, _gzip.compress(b"\0" * (50 * MIB)))
        assert _error(await _send(f"gzip, {coding}", [bomb])) == TOO_LARGE

    async def test_input_that_decodes_to_nothing_is_limited(self, coding):
        # An empty member is 20 bytes. Behind a second coding, millions of them are tiny.
        empty = _gzip.compress(b"") * 200_000
        assert _error(await _send("gzip", _chunks(empty, 65_536), limit=1000)) == TOO_LARGE
        assert _error(await _send(f"gzip, {coding}", [_compress(coding, empty)], limit=1000)) == TOO_LARGE

    async def test_a_large_zstd_window_is_refused(self):
        zstd = _zstd()
        param = zstd.CompressionParameter
        options = {param.window_log: 27, param.content_size_flag: 0}
        compressor = zstd.ZstdCompressor(options=options)
        data = compressor.compress(b"x") + compressor.flush()
        assert _error(await _send("zstd", [data])) == INVALID

    @pytest.mark.parametrize(("outside", "status"), [(True, 200), (False, 413)])
    async def test_body_size_limit_counts_what_it_sees(self, outside, status):
        data = _gzip.compress(b"x" * 5000)
        limiter = body_size_limit(max_bytes=1000)()
        decoder = decompression()()
        outer, inner = (limiter, decoder) if outside else (decoder, limiter)
        headers = {"content-encoding": "gzip", "content-length": str(len(data))}
        request = build_request("POST", "/x", headers, body_chunks=[data])
        response = await outer.dispatch(request, lambda r: inner.dispatch(r, _read))
        assert response.status == status


class TestEventLoop:
    @pytest.mark.parametrize(("size", "threaded"), [(10_000, False), (900_000, True)])
    async def test_large_bodies_are_decoded_in_a_thread(self, monkeypatch, coding, size, threaded):
        calls = []
        real = asyncio.to_thread

        async def spy(function, *args):
            calls.append(threading.current_thread())
            return await real(function, *args)

        monkeypatch.setattr(asyncio, "to_thread", spy)
        body = b"0123456789" * (size // 10)
        assert (await _send(coding, [_compress(coding, body)])).body == body
        assert bool(calls) is threaded

    async def test_nobody_else_uses_a_decoder_whose_thread_was_abandoned(self, monkeypatch):
        async def cancelled(function, *args):
            raise asyncio.CancelledError

        monkeypatch.setattr(asyncio, "to_thread", cancelled)

        async def handler(request) -> Response:
            with pytest.raises(asyncio.CancelledError):
                await request._receive()
            with pytest.raises(RuntimeError, match="cancelled"):
                await request._receive()
            return Response.empty()

        await _send("gzip", [_gzip.compress(random.Random(6).randbytes(100_000))], handler)
