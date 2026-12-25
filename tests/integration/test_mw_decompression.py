"""Compressed request bodies inside an application: every way to read a body, limits, error formats."""

from __future__ import annotations

import gzip
import json

import pytest

from lauren import (
    Bytes,
    ByteStream,
    ContentConfig,
    Form,
    Json,
    LaurenFactory,
    Stream,
    UploadFile,
    controller,
    module,
    post,
    use_middlewares,
)
from lauren.middlewares import decompression
from lauren.testing import TestClient

GZIP = {"content-encoding": "gzip"}
JSON = {**GZIP, "content-type": "application/json"}


@controller("")
class Api:
    @post("/json")
    async def json(self, body: Json[dict]) -> dict:
        return body

    @post("/bytes")
    async def bytes(self, body: Bytes) -> dict:
        return {"size": len(body)}

    @post("/stream")
    async def stream(self, body: ByteStream) -> dict:
        return {"size": sum([len(chunk) async for chunk in body])}

    @post("/small", max_body_size=100)
    async def small(self, body: Bytes) -> dict:
        return {"size": len(body)}

    @post("/large", max_body_size=5_000_000)
    async def large(self, body: Bytes) -> dict:
        return {"size": len(body)}

    @post("/records")
    async def records(self, body: Stream[dict]) -> dict:
        return {"count": len([record async for record in body])}

    @post("/upload")
    async def upload(self, title: Form[str], file: UploadFile) -> dict:
        return {"title": title, "size": len(await file.read())}


def _client(*middlewares, **options) -> TestClient:
    @module(controllers=[Api])
    class App: ...

    return TestClient(LaurenFactory.create(App, global_middlewares=list(middlewares), **options))


@pytest.fixture
def client() -> TestClient:
    return _client(decompression())


def test_json(client):
    response = client.post("/json", content=gzip.compress(b'{"a": 1}'), headers=JSON)
    assert response.json() == {"a": 1}


def test_uncompressed_requests_still_work(client):
    assert client.post("/json", json={"a": 1}).json() == {"a": 1}


@pytest.mark.parametrize("url", ["/bytes", "/stream"])
def test_buffered_and_streamed(client, url):
    data = gzip.compress(b"x" * 500_000)
    assert client.post(url, content=data, headers=GZIP).json() == {"size": 500_000}
    too_large = client.post(url, content=gzip.compress(b"x" * 2_000_000), headers=GZIP)
    assert too_large.status_code == 413
    assert too_large.json()["error"]["code"] == "request_body_too_large"
    invalid = client.post(url, content=data[:-1], headers=GZIP)
    assert invalid.status_code == 400
    assert invalid.json()["error"]["code"] == "invalid_compressed_body"


def test_the_route_limit_counts_decompressed_bytes(client):
    data = gzip.compress(b"x" * 101)
    assert len(data) < 100
    assert client.post("/small", content=data, headers=GZIP).status_code == 413
    data = gzip.compress(b"x" * 4_000_000)
    assert client.post("/large", content=data, headers=GZIP).json() == {"size": 4_000_000}


def test_typed_streams_are_limited_too(client):
    headers = {**GZIP, "content-type": "application/x-ndjson"}
    data = gzip.compress(b'{"n": 1}\n' * 1000)
    assert client.post("/records", content=data, headers=headers).json() == {"count": 1000}
    bomb = gzip.compress(b'{"n": 1}\n' * 200_000)
    assert client.post("/records", content=bomb, headers=headers).status_code == 413


def _multipart(size: int) -> tuple[bytes, dict[str, str]]:
    body = (
        b'--b\r\ncontent-disposition: form-data; name="title"\r\n\r\nhi\r\n'
        b'--b\r\ncontent-disposition: form-data; name="file"; filename="a.bin"\r\n\r\n'
        + b"\0" * size
        + b"\r\n--b--\r\n"
    )
    return gzip.compress(body), {**GZIP, "content-type": "multipart/form-data; boundary=b"}


def test_multipart(client):
    data, headers = _multipart(300_000)
    assert client.post("/upload", content=data, headers=headers).json() == {"title": "hi", "size": 300_000}
    assert client.post("/upload", content=data[:-9], headers=headers).status_code == 400
    data, headers = _multipart(3_000_000)
    assert client.post("/upload", content=data, headers=headers).status_code == 413


def test_strict_content_type_still_sees_that_there_is_a_body():
    client = _client(decompression(), content=ContentConfig(strict_content_type=True))
    assert client.post("/json", content=gzip.compress(b"{}"), headers=GZIP).status_code == 415
    assert client.post("/json", content=gzip.compress(b"{}"), headers=JSON).status_code == 200


def test_errors_follow_the_error_format():
    client = _client(decompression(), error_format="rfc9457")
    for data, headers, status in [
        (b"garbage", JSON, 400),
        (gzip.compress(b"x" * 2_000_000), JSON, 413),
        (b"x", {"content-encoding": "compress"}, 415),
    ]:
        response = client.post("/json", content=data, headers=headers)
        assert response.status_code == status
        assert response.header("content-type") == "application/problem+json"
        assert json.loads(response.body)["status"] == status
        assert ("gzip" in (response.header("accept-encoding") or "")) is (status == 415)


def test_on_one_route():
    @controller("")
    class One:
        @post("/on")
        @use_middlewares(decompression(max_bytes=10))
        async def on(self, body: Bytes) -> str:
            return bytes(body).decode()

        @post("/off")
        async def off(self, body: Bytes) -> dict:
            return {"size": len(body)}

    @module(controllers=[One])
    class App: ...

    client = TestClient(LaurenFactory.create(App))
    data = gzip.compress(b"0123456789")
    assert client.post("/on", content=data, headers=GZIP).body == b"0123456789"
    assert client.post("/on", content=gzip.compress(b"0" * 11), headers=GZIP).status_code == 413
    assert client.post("/off", content=data, headers=GZIP).json() == {"size": len(data)}
