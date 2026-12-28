"""Responses without content under a real server: the next one on the connection stays readable."""

from __future__ import annotations

import socket
import threading
import time

import pytest

from lauren import LaurenFactory, Path, Response, controller, get, module
from lauren.testing import TestClient

uvicorn = pytest.importorskip("uvicorn")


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
        return Response(b"ignored", status=status).with_header("content-length", "7")


@module(controllers=[_Root])
class _App: ...


@pytest.mark.parametrize("http", ["h11", "httptools"])
def test_no_content_under_uvicorn(http: str) -> None:
    pytest.importorskip(http)
    listener = socket.create_server(("127.0.0.1", 0))
    config = uvicorn.Config(LaurenFactory.create(_App), http=http, log_level="error")
    server = uvicorn.Server(config)
    thread = threading.Thread(target=server.run, args=([listener],), daemon=True)
    thread.start()
    try:
        deadline = time.monotonic() + 10
        while not server.started:
            assert time.monotonic() < deadline
            time.sleep(0.01)
        requests = [
            ("GET", "/none", b"204"),
            ("HEAD", "/none", b"204"),
            ("GET", "/body/204", b"204"),
            ("GET", "/status/304", b"304"),
            ("GET", "/body/304", b"304"),
            ("HEAD", "/body/304", b"304"),
            ("GET", "/status/200", b"200"),
        ]
        with socket.create_connection(listener.getsockname(), timeout=10) as client:
            for method, path, status in requests:
                client.sendall(f"{method} {path} HTTP/1.1\r\nHost: x\r\n\r\n".encode())
                received = b""
                while b"\r\n\r\n" not in received:
                    chunk = client.recv(4096)
                    assert chunk, (method, path, received)
                    received += chunk
                head, _, rest = received.partition(b"\r\n\r\n")
                assert head.split()[1] == status and rest == b""
                assert (b"content-length" in head.lower()) is (status == b"200")
                assert b"transfer-encoding" not in head.lower()
    finally:
        server.should_exit = True
        thread.join(10)
        listener.close()


def test_an_informational_status_is_an_error_of_the_app(caplog: pytest.LogCaptureFixture) -> None:
    client = TestClient(LaurenFactory.create(_App))
    response = client.get("/status/103")
    assert response.status_code == 500 and response.json()["error"]["code"] == "internal_error"
    assert "103 is not a final status" in caplog.text
