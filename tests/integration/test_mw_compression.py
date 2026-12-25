"""The compression middleware inside an application: conditional requests, HEAD, streams, SSE, files."""

from __future__ import annotations

import gzip as _gzip

import pytest

from lauren import LaurenFactory, Response, controller, etag, get, module
from lauren.middlewares import compression, gzip
from lauren.testing import TestClient
from tests.byteranges import parse_byteranges

ITEMS = [f"item-{n}" for n in range(200)]
GZIP = {"accept-encoding": "gzip"}


@pytest.fixture
def client(tmp_path) -> TestClient:
    path = tmp_path / "notes.txt"
    path.write_bytes(b"0123456789" * 200)

    @controller("")
    class Api:
        @get("/big")
        async def big(self) -> Response:
            return Response.json(ITEMS).with_etag("v1")

        @get("/auto")
        @etag(auto=True)
        async def auto(self) -> list[str]:
            return ITEMS

        @get("/stream")
        async def stream(self) -> Response:
            async def lines():
                for item in ITEMS:
                    yield f"{item}\n".encode()

            return Response.stream(lines(), media_type="application/x-ndjson")

        @get("/events")
        async def events(self) -> Response:
            async def ticks():
                yield "tick"
                yield {"event": "done", "data": "x"}

            return Response.sse(ticks())

        @get("/file")
        async def file(self) -> Response:
            return await Response.file(path)

    @module(controllers=[Api])
    class App: ...

    return TestClient(LaurenFactory.create(App, global_middlewares=[compression()]))


@pytest.mark.parametrize(
    ("url", "tag"), [("/big", 'W/"v1"'), ("/auto", None)], ids=["strong-etag", "auto-etag"]
)
def test_the_etag_of_a_compressed_response_revalidates(client, url, tag):
    first = client.get(url, headers=GZIP)
    assert first.header("content-encoding") == "gzip"
    assert int(first.header("content-length")) == len(first.body)
    assert b"item-199" in _gzip.decompress(first.body)
    known = first.header("etag")
    assert known.startswith("W/") and tag in (None, known)

    second = client.get(url, headers={**GZIP, "if-none-match": known})
    assert second.status_code == 304 and second.body == b""
    assert second.header("etag") == known
    assert second.header("vary") == "Accept-Encoding"
    assert second.header("content-encoding") is None


def test_head_describes_the_compressed_get(client):
    head = client.request("HEAD", "/big", headers=GZIP)
    assert head.status_code == 200 and head.body == b""
    assert head.header("content-encoding") == "gzip"
    assert head.header("etag") == 'W/"v1"'
    assert head.header("content-length") is None


def test_streams_are_compressed(client):
    response = client.get("/stream", headers=GZIP)
    assert response.header("content-encoding") == "gzip"
    assert response.header("content-length") is None
    assert _gzip.decompress(response.body).decode().split() == ITEMS


def test_server_sent_events_are_not(client):
    response = client.get("/events", headers=GZIP)
    assert response.header("content-encoding") is None
    assert response.body == b"data: tick\n\nevent: done\ndata: x\n\n"


def test_files_keep_their_ranges(client):
    whole = client.get("/file", headers=GZIP)
    assert whole.header("content-encoding") is None and whole.header("accept-ranges") == "bytes"
    part = client.get("/file", headers={**GZIP, "range": "bytes=2-5"})
    assert part.status_code == 206 and part.body == b"2345"
    assert part.header("content-encoding") is None


@pytest.mark.parametrize(
    "configured",
    [compression(minimum_size=1, compressible_types=("text/", "multipart/")), gzip(minimum_size=1)],
    ids=["compression", "gzip"],
)
def test_several_ranges_are_not_compressed(tmp_path, configured):
    path = tmp_path / "notes.txt"
    path.write_bytes(b"0123456789" * 200)

    @controller("/file")
    class Files:
        @get("/")
        async def file(self) -> Response:
            return await Response.file(path)

    @module(controllers=[Files])
    class App: ...

    client = TestClient(LaurenFactory.create(App, global_middlewares=[configured]))
    response = client.get("/file", headers={**GZIP, "range": "bytes=0-9,100-104"})
    assert response.status_code == 206 and response.header("content-encoding") is None
    assert int(response.header("content-length")) == len(response.body)
    parts = parse_byteranges(response.header("content-type"), response.body)
    assert [data for _, data in parts] == [b"0123456789", b"01234"]
