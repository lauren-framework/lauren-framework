"""Under a real server: the body of a 204 or 304 must not be taken for the next response on the connection."""

from __future__ import annotations

import socket
import threading
import time
from collections.abc import AsyncIterator

import pytest

from lauren import LaurenFactory, Path, Response, controller, get, module
from lauren.testing import TestClient

uvicorn = pytest.importorskip("uvicorn")

FORGED = b"HTTP/1.1 200 OK\r\ncontent-length: 6\r\n\r\nforged"


async def _chunks() -> AsyncIterator[bytes]:
    yield FORGED


@controller("/")
class _Root:
    @get("/none")
    async def none(self) -> None:
        return None

    @get("/status/{status}")
    async def status(self, status: Path[int]) -> Response:
        return Response(b"", status=status)

    @get("/body/{status}")
    async def body(self, status: Path[int]) -> Response:
        return Response(FORGED, status=status)

    @get("/stream/{status}")
    async def stream(self, status: Path[int]) -> Response:
        response = Response(b"", status=status, stream=_chunks())
        return response.with_header("content-length", str(len(FORGED)))

    @get("/chunked/{status}")
    async def chunked(self, status: Path[int]) -> Response:
        response = Response(b"", status=status, stream=_chunks())
        return response.with_header("Transfer-Encoding", "chunked")

    @get("/next")
    async def next(self) -> Response:
        return Response(b"next")


@module(controllers=[_Root])
class _App: ...


@pytest.mark.parametrize("http", ["h11", "httptools"])
def test_the_next_response_is_the_next_one(http: str) -> None:
    pytest.importorskip(http)
    listener = socket.create_server(("127.0.0.1", 0))
    server = uvicorn.Server(uvicorn.Config(LaurenFactory.create(_App), http=http, log_level="error"))
    thread = threading.Thread(target=server.run, args=([listener],), daemon=True)
    thread.start()
    try:
        deadline = time.monotonic() + 10
        while not server.started:
            assert time.monotonic() < deadline
            time.sleep(0.01)
        with socket.create_connection(listener.getsockname(), timeout=10) as client:
            for method, path in (
                ("GET", "/none"),
                ("HEAD", "/none"),
                ("GET", "/body/204"),
                ("GET", "/stream/204"),
                ("GET", "/chunked/204"),
                ("GET", "/status/304"),
                ("GET", "/body/304"),
                ("HEAD", "/body/304"),
                ("GET", "/stream/304"),
                ("GET", "/chunked/304"),
            ):
                for verb, target in ((method, path), ("GET", "/next")):
                    client.sendall(f"{verb} {target} HTTP/1.1\r\nHost: x\r\n\r\n".encode())
                    received = b""
                    while not received.endswith(b"\r\n\r\n" if target == path else b"\r\n\r\nnext"):
                        chunk = client.recv(4096)
                        assert chunk, (target, received)
                        received += chunk
                        assert b"forged" not in received, target
                    head, _, rest = received.partition(b"\r\n\r\n")
                    assert head.startswith(b"HTTP/1.1 ") and rest == (b"" if target == path else b"next"), (
                        target
                    )
                    assert target != path or b"transfer-encoding" not in head.lower()
                    assert (b"content-length" in head.lower()) is (target != path)
    finally:
        server.should_exit = True
        thread.join(10)
        listener.close()


def test_an_informational_status_is_an_error_of_the_app(caplog: pytest.LogCaptureFixture) -> None:
    client = TestClient(LaurenFactory.create(_App))
    response = client.get("/status/103")
    assert response.status_code == 500 and response.json()["error"]["code"] == "internal_error"
    assert "103 is not a final status" in caplog.text
