"""Unit tests for GZip compression middleware."""

from __future__ import annotations

import gzip as _gzip
import threading

import pytest
from lauren import Response

from lauren.middlewares import GZipMiddleware, gzip

from tests.middleware_helpers import build_request, call_next_returning


class TestGZipConfiguration:
    def test_factory_returns_decorated_class(self):
        cls = gzip()
        assert hasattr(cls, "dispatch")
        assert "__lauren_middleware__" in cls.__dict__

    def test_default_class_is_usable(self):
        assert hasattr(GZipMiddleware, "dispatch")

    def test_minimum_size_validation(self):
        with pytest.raises(ValueError, match="minimum_size"):
            gzip(minimum_size=-1)

    def test_compresslevel_validation(self):
        with pytest.raises(ValueError, match="compresslevel"):
            gzip(compresslevel=0)
        with pytest.raises(ValueError, match="compresslevel"):
            gzip(compresslevel=10)


class TestGZipDispatch:
    async def test_skips_when_client_doesnt_accept_gzip(self):
        mw = gzip(minimum_size=10)()
        big_body = b"x" * 10_000
        cn = call_next_returning(
            Response.json({"data": big_body.decode()}).with_header("content-type", "application/json")
        )
        request = build_request("GET", "/x")  # no Accept-Encoding
        response = await mw.dispatch(request, cn)
        assert response.headers.get("content-encoding") is None

    async def test_compresses_large_compressible_body(self):
        mw = gzip(minimum_size=100)()
        big = ("hello world! " * 200).encode()  # ~2.6 KB, very compressible
        cn = call_next_returning(Response(big, status=200).with_header("content-type", "text/plain"))
        request = build_request("GET", "/x", {"accept-encoding": "gzip, deflate, br"})
        response = await mw.dispatch(request, cn)
        assert response.headers.get("content-encoding") == "gzip"
        # Decompressing should give us the original.
        assert _gzip.decompress(response.body) == big
        # Content-Length must reflect the compressed size.
        assert int(response.headers["content-length"]) == len(response.body)
        # Smaller than original.
        assert len(response.body) < len(big)

    async def test_skips_below_minimum_size(self):
        mw = gzip(minimum_size=1024)()
        small = b"hello"
        cn = call_next_returning(Response(small).with_header("content-type", "text/plain"))
        request = build_request("GET", "/x", {"accept-encoding": "gzip"})
        response = await mw.dispatch(request, cn)
        assert response.headers.get("content-encoding") is None
        assert response.body == small

    async def test_skips_non_compressible_media_type(self):
        mw = gzip(minimum_size=10)()
        body = b"\x00" * 5000
        cn = call_next_returning(Response(body).with_header("content-type", "image/png"))
        request = build_request("GET", "/x", {"accept-encoding": "gzip"})
        response = await mw.dispatch(request, cn)
        assert response.headers.get("content-encoding") is None

    async def test_skips_already_encoded(self):
        mw = gzip()()
        body = b"already-encoded-payload" * 200
        cn = call_next_returning(
            Response(body).with_header("content-type", "text/plain").with_header("content-encoding", "br")
        )
        request = build_request("GET", "/x", {"accept-encoding": "gzip"})
        response = await mw.dispatch(request, cn)
        # Content-encoding is unchanged.
        assert response.headers.get("content-encoding") == "br"
        assert response.body == body

    async def test_skips_streaming_responses(self):
        mw = gzip()()

        async def stream():
            yield b"chunk1"
            yield b"chunk2"

        cn = call_next_returning(Response.stream(stream(), media_type="text/plain"))
        request = build_request("GET", "/x", {"accept-encoding": "gzip"})
        response = await mw.dispatch(request, cn)
        # Streamed responses are not touched.
        assert response.headers.get("content-encoding") is None

    async def test_vary_accept_encoding_added(self):
        mw = gzip(minimum_size=10)()
        body = ("a" * 1000).encode()
        cn = call_next_returning(Response(body).with_header("content-type", "text/plain"))
        request = build_request("GET", "/x", {"accept-encoding": "gzip"})
        response = await mw.dispatch(request, cn)
        assert "Accept-Encoding" in response.headers["vary"]

    async def test_existing_vary_preserved(self):
        mw = gzip(minimum_size=10)()
        body = ("a" * 1000).encode()
        cn = call_next_returning(
            Response(body).with_header("content-type", "text/plain").with_header("vary", "Origin")
        )
        request = build_request("GET", "/x", {"accept-encoding": "gzip"})
        response = await mw.dispatch(request, cn)
        v = response.headers["vary"]
        assert "Origin" in v
        assert "Accept-Encoding" in v

    async def test_compressible_types_custom(self):
        mw = gzip(minimum_size=10, compressible_types=["application/x-foo"])()
        body = ("abc" * 1000).encode()
        # Default text/plain is no longer compressible.
        cn = call_next_returning(Response(body).with_header("content-type", "text/plain"))
        request = build_request("GET", "/x", {"accept-encoding": "gzip"})
        response = await mw.dispatch(request, cn)
        assert response.headers.get("content-encoding") is None

        # But application/x-foo is.
        cn2 = call_next_returning(Response(body).with_header("content-type", "application/x-foo"))
        response2 = await mw.dispatch(request, cn2)
        assert response2.headers.get("content-encoding") == "gzip"


def _text(body: bytes = b"a" * 1000, **headers: str) -> Response:
    response = Response(body, media_type="text/plain")
    return response.with_headers({k.replace("_", "-"): v for k, v in headers.items()})


async def _dispatch(response: Response, accept: str = "gzip", **options) -> Response:
    request = build_request("GET", "/x", {"accept-encoding": accept})
    return await gzip(minimum_size=0, **options)().dispatch(request, call_next_returning(response))


class TestGZipNegotiation:
    @pytest.mark.parametrize(
        ("accept", "compressed"),
        [
            ("gzip", True),
            ("br;q=1.0, GZIP;q=0.5", True),
            ("x-gzip", True),
            ("*", True),
            ("gzip;q=0", False),
            ("gzip;q=0, *", False),
            ("*;q=0", False),
            ("gzip;q=0.5, identity", False),
            ("gzip;q=nope", False),
            ("br", False),
            ("not-gzip-at-all", False),
        ],
    )
    async def test_accept_encoding(self, accept, compressed):
        response = await _dispatch(_text(), accept)
        assert ("content-encoding" in response.headers) is compressed

    async def test_uncompressed_copy_varies_too(self):
        response = await _dispatch(_text(), "identity")
        assert response.headers["vary"] == "Accept-Encoding"


class TestGZipLeavesAlone:
    @pytest.mark.parametrize(
        "response",
        [
            _text(content_range="bytes 0-999/5000").with_status(206),
            _text(cache_control="public, No-Transform"),
            _text(content_digest="sha-256=:x:"),
            _text(b""),
            _text(b"").with_status(304),
        ],
        ids=["range", "no-transform", "digest", "empty", "not-modified"],
    )
    async def test_response_is_unchanged(self, response):
        assert await _dispatch(response) is response


class TestGZipRepresentation:
    @pytest.mark.parametrize("etag", ['"v1"', 'W/"v1"'])
    async def test_etag_becomes_weak(self, etag):
        response = await _dispatch(_text(etag=etag))
        assert response.headers["etag"] == 'W/"v1"'

    async def test_ranges_of_the_original_are_not_advertised(self):
        response = await _dispatch(_text(accept_ranges="bytes"))
        assert "accept-ranges" not in response.headers

    async def test_output_does_not_depend_on_the_time(self, monkeypatch):
        first = await _dispatch(_text())
        monkeypatch.setattr("time.time", lambda: 1.0)
        assert (await _dispatch(_text())).body == first.body

    async def test_large_bodies_leave_the_event_loop(self, monkeypatch):
        threads = []
        real = _gzip.compress

        def spy(*args, **kwargs):
            threads.append(threading.current_thread() is threading.main_thread())
            return real(*args, **kwargs)

        monkeypatch.setattr(_gzip, "compress", spy)
        large = await _dispatch(_text(b"a" * 200_000))
        await _dispatch(_text())
        assert threads == [False, True]
        assert _gzip.decompress(large.body) == b"a" * 200_000
