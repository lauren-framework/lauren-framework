"""Unit tests for the compression middleware (zstd, br, gzip)."""

from __future__ import annotations

import gzip as _gzip
import importlib
import sys
import threading
import zlib

import pytest

import lauren.middlewares as middlewares
from lauren import MiddlewareOptionError, Response
from lauren.middlewares import compression, gzip

from tests.middleware_helpers import build_request, call_next_returning


def _zstd():
    for name in ("compression.zstd", "backports.zstd"):
        try:
            return importlib.import_module(name)
        except ImportError:
            continue
    pytest.skip("no zstd library")


def _brotli():
    return pytest.importorskip("brotli")


def _decompress(coding: str, data: bytes) -> bytes:
    if coding == "gzip":
        return _gzip.decompress(data)
    return _zstd().decompress(data) if coding == "zstd" else _brotli().decompress(data)


def _decoder(coding: str):
    """A function that decodes what one more chunk makes available."""
    if coding == "gzip":
        return zlib.decompressobj(31).decompress
    if coding == "zstd":
        return _zstd().ZstdDecompressor().decompress
    return _brotli().Decompressor().process


@pytest.fixture(params=["zstd", "br", "gzip"])
def coding(request) -> str:
    {"zstd": _zstd, "br": _brotli, "gzip": lambda: None}[request.param]()
    return request.param


@pytest.fixture
def all_codings() -> None:
    _zstd()
    _brotli()


def _text(body: bytes = b"a" * 1000, **headers: str) -> Response:
    response = Response(body, media_type="text/plain")
    return response.with_headers({k.replace("_", "-"): v for k, v in headers.items()})


class _Source:
    """A stream that records how far it was read and whether it was closed."""

    def __init__(self, *chunks) -> None:
        self.chunks = list(chunks)
        self.read = 0
        self.closed = False

    def __aiter__(self):
        return self

    async def __anext__(self):
        if self.read == len(self.chunks):
            raise StopAsyncIteration
        self.read += 1
        return self.chunks[self.read - 1]

    async def aclose(self) -> None:
        self.closed = True


async def _dispatch(
    response: Response, accept: str | None = "gzip", method: str = "GET", headers=None, **options
) -> Response:
    options.setdefault("minimum_size", 0)
    sent = {} if accept is None else {"accept-encoding": accept}
    request = build_request(method, "/x", {**sent, **(headers or {})})
    return await compression(**options)().dispatch(request, call_next_returning(response))


class TestOptions:
    @pytest.mark.parametrize(
        ("options", "message"),
        [
            ({"algorithms": []}, "at least one"),
            ({"algorithms": ["gzip", "deflate"]}, "unknown algorithm 'deflate'"),
            ({"algorithms": ["gzip", "gzip"]}, "twice"),
            ({"minimum_size": -1}, "minimum_size"),
            ({"zstd_level": 0}, "zstd_level"),
            ({"zstd_level": 20}, "zstd_level"),
            ({"br_level": 12}, "br_level"),
            ({"br_level": -1}, "br_level"),
            ({"gzip_level": 0}, "gzip_level"),
            ({"gzip_level": "6"}, "gzip_level"),
        ],
    )
    def test_invalid_options_are_refused(self, options, message):
        with pytest.raises(MiddlewareOptionError, match=message):
            compression(**options)

    def test_one_algorithm_may_be_a_string(self):
        assert compression(algorithms="gzip")._compression_config["algorithms"] == ("gzip",)

    def test_default_class_is_created_once(self):
        cls = middlewares.CompressionMiddleware
        assert cls is middlewares.CompressionMiddleware
        assert cls.__name__ == "CompressionMiddleware"
        assert "__lauren_middleware__" in cls.__dict__
        with pytest.raises(AttributeError, match="no attribute 'Nope'"):
            middlewares.Nope  # noqa: B018

    @pytest.mark.usefixtures("all_codings")
    def test_every_installed_algorithm_is_offered_by_default(self):
        assert compression()._compression_config["algorithms"] == ("zstd", "br", "gzip")


class TestMissingLibraries:
    @pytest.fixture(autouse=True)
    def without_libraries(self, monkeypatch):
        for name in ("brotli", "backports.zstd", "compression.zstd"):
            monkeypatch.setitem(sys.modules, name, None)

    def test_the_default_uses_what_is_available(self):
        assert compression()._compression_config["algorithms"] == ("gzip",)

    def test_naming_brotli_says_what_to_install(self):
        with pytest.raises(MiddlewareOptionError, match=r"'br' needs .*\[brotli\] extra"):
            compression(algorithms=["br", "gzip"])

    @pytest.mark.parametrize(("version", "hint"), [((3, 13), r"\[zstd\] extra"), ((3, 14), "built without")])
    def test_naming_zstd_says_what_to_install(self, monkeypatch, version, hint):
        monkeypatch.setattr(sys, "version_info", version)
        with pytest.raises(MiddlewareOptionError, match=f"'zstd' needs .*{hint}"):
            compression(algorithms="zstd")


@pytest.mark.usefixtures("all_codings")
class TestNegotiation:
    @pytest.mark.parametrize(
        ("accept", "chosen"),
        [
            (None, None),
            ("", None),
            ("gzip", "gzip"),
            ("x-gzip", "gzip"),
            ("GZIP, BR", "br"),
            ("gzip, deflate, br, zstd", "zstd"),
            ("gzip, deflate, br", "br"),
            ("deflate", None),
            # Weights beat the server's order.
            ("zstd;q=0.5, br;q=0.9, gzip;q=0.8", "br"),
            ("zstd; q=0.1 , gzip ;q=0.2", "gzip"),
            ("zstd;q=0.5, br;q=0.5", "zstd"),
            # "*" covers only what is not named.
            ("*", "zstd"),
            ("*;q=0.1, gzip", "gzip"),
            ("zstd;q=0, *", "br"),
            ("zstd;q=0, br;q=0, *;q=0.5", "gzip"),
            ("gzip, *;q=0", "gzip"),
            ("*;q=0", None),
            # q=0 and identity.
            ("zstd;q=0, br;q=0.000, gzip;q=0", None),
            ("identity", None),
            ("identity, gzip;q=0.5", None),
            ("identity;q=0.5, gzip;q=0.5", "gzip"),
            ("identity;q=0.5, gzip", "gzip"),
            ("identity;q=0, br", "br"),
            ("identity;q=0", None),
            # A malformed weight is no permission.
            ("zstd;q=high, br", "br"),
        ],
    )
    async def test_accept_encoding(self, accept, chosen):
        response = await _dispatch(_text(), accept)
        assert response.headers.get("content-encoding") == chosen
        assert response.headers["vary"] == "Accept-Encoding"

    @pytest.mark.parametrize("order", [("gzip", "br", "zstd"), ("br", "zstd", "gzip")])
    async def test_the_configured_order_breaks_ties(self, order):
        response = await _dispatch(_text(), "zstd, gzip, br", algorithms=order)
        assert response.headers["content-encoding"] == order[0]


class TestBufferedBodies:
    async def test_round_trip(self, coding):
        body = "häagen dazs ".encode() * 500
        response = await _dispatch(_text(body, etag='"v1"', accept_ranges="bytes"), coding)
        assert response.headers["content-encoding"] == coding
        assert response.headers["content-length"] == str(len(response.body))
        assert response.headers["etag"] == 'W/"v1"'
        assert "accept-ranges" not in response.headers
        assert len(response.body) < len(body)
        assert _decompress(coding, response.body) == body

    async def test_the_level_is_used(self, coding):
        body = b"".join(b"%d," % (n * n) for n in range(5000))
        option = f"{coding}_level"
        low = await _dispatch(_text(body), coding, **{option: 1})
        high = await _dispatch(_text(body), coding, **{option: 9})
        assert low.body != high.body

    async def test_gzip_output_equals_the_gzip_middleware(self):
        request = build_request("GET", "/x", {"accept-encoding": "gzip"})
        expected = await gzip()().dispatch(request, call_next_returning(_text(etag='"v1"')))
        actual = await _dispatch(_text(etag='"v1"'), "gzip")
        assert actual.body == expected.body
        assert sorted(actual.headers.raw()) == sorted(expected.headers.raw())

    @pytest.mark.parametrize(
        ("options", "size", "offloaded"),
        [
            ({"algorithms": "gzip"}, 200_000, True),
            ({"algorithms": "gzip"}, 20_000, False),
            ({"algorithms": "br"}, 20_000, False),
            ({"algorithms": "br", "br_level": 11}, 20_000, True),
            ({"algorithms": "zstd"}, 20_000, False),
            ({"algorithms": "zstd", "zstd_level": 19}, 20_000, True),
        ],
    )
    @pytest.mark.parametrize("streamed", [False, True])
    async def test_slow_work_leaves_the_event_loop(self, monkeypatch, options, size, offloaded, streamed):
        coding = options["algorithms"]
        {"zstd": _zstd, "br": _brotli, "gzip": lambda: None}[coding]()
        calls = []
        real = threading.Thread.start
        monkeypatch.setattr(threading.Thread, "start", lambda self: (calls.append(self), real(self))[1])
        body = b"a" * size
        response = Response.stream(_Source(body), media_type="text/plain") if streamed else _text(body)
        response = await _dispatch(response, coding, **options)
        data = b"".join([c async for c in response.stream_body]) if streamed else response.body
        assert _decompress(coding, data) == body
        assert bool(calls) is offloaded


class TestLeavesAlone:
    @pytest.mark.parametrize(
        "response",
        [
            _text(content_encoding="br"),
            _text(content_range="bytes 0-999/5000").with_status(206),
            _text(cache_control="public, No-Transform"),
            _text(content_digest="sha-256=:x:"),
            _text(b""),
            _text(b"").with_status(204),
            _text(b"", cache_control="no-transform").with_status(304),
            Response(b"\x00" * 5000, media_type="image/png"),
            Response(b"\x00" * 5000, media_type="application/zip"),
            Response(b"a" * 5000),
            Response.stream(_Source(b"x"), media_type="video/mp4"),
            Response.sse(_Source("x")),
            Response.stream(_Source(b"x"), media_type="Text/Event-Stream; charset=utf-8"),
        ],
        ids=[
            "encoded",
            "range",
            "no-transform",
            "digest",
            "empty",
            "no-content",
            "not-modified-no-transform",
            "image",
            "archive",
            "untyped",
            "video-stream",
            "sse",
            "sse-charset",
        ],
    )
    async def test_response_is_unchanged(self, response):
        assert await _dispatch(response) is response

    async def test_small_bodies(self):
        small = _text(b"a" * 499)
        assert await _dispatch(small, minimum_size=500) is small
        assert "content-encoding" in (await _dispatch(_text(b"a" * 500), minimum_size=500)).headers

    async def test_streams_that_declare_a_small_length(self):
        stream = Response.stream(_Source(b"abc"), media_type="text/plain").with_header("content-length", "3")
        assert await _dispatch(stream, minimum_size=500) is stream

    async def test_files(self, tmp_path):
        path = tmp_path / "notes.txt"
        path.write_bytes(b"a" * 5000)
        response = await Response.file(path)
        assert await _dispatch(response) is response

    async def test_custom_types(self):
        types = ["application/x-foo"]
        assert "content-encoding" not in (await _dispatch(_text(), compressible_types=types)).headers
        foo = Response(b"a" * 1000, media_type="application/X-Foo; v=1")
        assert "content-encoding" in (await _dispatch(foo, compressible_types=types)).headers


class TestStreams:
    async def test_each_chunk_can_be_decoded_at_once(self, coding):
        source = _Source(b"first ", "sécond ", b"", b"third")
        response = Response.stream(source, media_type="text/plain").with_headers(
            {"content-length": "5000", "etag": '"v1"'}
        )
        response = await _dispatch(response, coding, minimum_size=500)
        assert response.headers["content-encoding"] == coding
        assert response.headers["vary"] == "Accept-Encoding"
        assert response.headers["etag"] == 'W/"v1"'
        assert "content-length" not in response.headers
        assert source.read == 0

        decode = _decoder(coding)
        body = response.stream_body
        assert decode(await anext(body)) == b"first "
        assert source.read == 1
        assert decode(await anext(body)) == "sécond ".encode()
        assert source.read == 2
        assert decode(await anext(body)) == b"third"  # the empty chunk is skipped
        decode(await anext(body))
        with pytest.raises(StopAsyncIteration):
            await anext(body)

    async def test_an_empty_stream_is_a_valid_body(self, coding):
        response = await _dispatch(Response.stream(_Source(), media_type="text/plain"), coding)
        data = b"".join([chunk async for chunk in response.stream_body])
        assert data and _decompress(coding, data) == b""

    async def test_sse_is_flushed_per_event_when_named(self, coding):
        response = await _dispatch(
            Response.sse(_Source("one", "two")), coding, compressible_types=["text/event-stream"]
        )
        decode = _decoder(coding)
        body = response.stream_body
        assert decode(await anext(body)) == b"data: one\n\n"
        assert decode(await anext(body)) == b"data: two\n\n"

    @pytest.mark.parametrize("started", [False, True])
    async def test_closing_reaches_the_source(self, started):
        source = _Source(b"a", b"b")
        response = await _dispatch(Response.stream(source, media_type="text/plain"))
        if started:
            await anext(response.stream_body)
        await response.stream_body.aclose()
        assert source.closed

    async def test_an_error_in_the_source_is_not_hidden(self):
        async def broken():
            yield b"a"
            raise RuntimeError("boom")

        response = await _dispatch(Response.stream(broken(), media_type="text/plain"))
        await anext(response.stream_body)
        with pytest.raises(RuntimeError, match="boom"):
            await anext(response.stream_body)


class TestHead:
    async def test_same_headers_as_get_without_compressing(self):
        get = await _dispatch(_text(etag='"v1"'))
        head = await _dispatch(_text(etag='"v1"'), method="HEAD")
        assert head.body == b"" and "content-length" not in head.headers
        assert sorted(head.headers.raw()) == sorted(get.without_header("content-length").headers.raw())

    async def test_uncompressed_head_is_kept(self):
        head = await _dispatch(_text(), "identity", method="HEAD")
        assert len(head.body) == 1000


class TestNotModified:
    @pytest.mark.parametrize(
        ("known", "tag", "expected"),
        [
            ('W/"v1"', '"v1"', 'W/"v1"'),  # the client holds a compressed copy
            ('"v1"', '"v1"', '"v1"'),  # an uncompressed one
            ('W/"v1", "v1"', '"v1"', '"v1"'),
            ('W/"v1"', 'W/"v1"', 'W/"v1"'),
            ("*", '"v1"', '"v1"'),
        ],
    )
    async def test_etag_matches_the_copy_of_the_client(self, known, tag, expected):
        response = _text(b"", etag=tag).with_status(304)
        response = await _dispatch(response, headers={"if-none-match": known})
        assert response.status == 304
        assert response.headers["etag"] == expected
        assert response.headers["vary"] == "Accept-Encoding"
        assert "content-encoding" not in response.headers
