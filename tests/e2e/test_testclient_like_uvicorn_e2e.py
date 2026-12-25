"""``client.shutdown(server="uvicorn")`` against a real uvicorn: the app and its clients see the same."""

from __future__ import annotations

import asyncio
import http.client
import importlib.util
import signal
import sys
import textwrap
from pathlib import Path

import pytest

from lauren.testing import TestClient

from .test_ws_shutdown_uvicorn_e2e import uvicorn_running, websockets

pytestmark = [
    pytest.mark.slow,
    pytest.mark.skipif(sys.platform == "win32", reason="POSIX signals"),
]

# Everything waits for the close of ``/first``, so the order does not depend on the machine.
APP_SOURCE = textwrap.dedent(
    """
    import asyncio
    import os

    from lauren import (
        LaurenFactory, Response, WebSocket, WsShutdown, controller, get, module, on_disconnect, on_message,
        ws_controller,
    )
    from lauren.signals import ShutdownBegin

    cut = asyncio.Event()


    def log(line):
        with open(os.environ["WS_LOG"], "a", encoding="utf-8") as handle:
            handle.write(line + "\\n")


    @ws_controller("/first")
    class First:
        @on_disconnect
        async def goodbye(self, ws: WebSocket):
            log(f"first {ws.close_code}")
            cut.set()


    @ws_controller("/busy")
    class Busy:
        @on_message("work")
        async def work(self, ws: WebSocket):
            await ws.send_text("working")
            await cut.wait()
            try:
                await ws.send_text("done")
            except Exception as exc:
                log(f"could not send, connection error: {isinstance(exc, OSError)}")
                raise

        @on_disconnect
        async def goodbye(self, ws: WebSocket):
            log(f"busy {ws.close_code}")


    @controller("/")
    class Downloads:
        @get("/download")
        async def download(self) -> Response:
            async def parts():
                yield b"one "
                await cut.wait()
                yield b"two"
                log("downloaded")

            return Response.stream(parts())


    @module(controllers=[First, Busy, Downloads])
    class AppModule:
        pass


    app = LaurenFactory.create(AppModule, ws_shutdown=WsShutdown(code=1001, reason="never seen"))
    app.signals.on(ShutdownBegin)(lambda event: log("lifespan.shutdown"))
    """
)


def under_uvicorn(tmp_path: Path) -> object:
    async def clients(process: object, port: int) -> list[object]:
        first = await websockets.connect(f"ws://127.0.0.1:{port}/first")
        busy = await websockets.connect(f"ws://127.0.0.1:{port}/busy")
        await busy.send('{"event": "work"}')
        assert await busy.recv() == "working"
        process.send_signal(signal.SIGTERM)  # type: ignore[attr-defined]
        await asyncio.gather(first.wait_closed(), busy.wait_closed())
        with pytest.raises(websockets.ConnectionClosed):
            await busy.recv()
        return [(ws.close_code, ws.close_reason) for ws in (first, busy)]

    with uvicorn_running(tmp_path, "none", APP_SOURCE) as (process, port):
        client = http.client.HTTPConnection("127.0.0.1", port, timeout=30)
        client.request("GET", "/download")
        response = client.getresponse()
        assert response.read(4) == b"one "
        closes = asyncio.run(asyncio.wait_for(clients(process, port), 30))
        rest = response.read()  # raises when the body was cut
        client.close()
        process.wait(timeout=30)
    return closes, rest


def under_the_test_client(tmp_path: Path, monkeypatch: pytest.MonkeyPatch) -> object:
    source = tmp_path / "app_in_process.py"
    source.write_text(APP_SOURCE, encoding="utf-8")
    monkeypatch.setenv("WS_LOG", str(tmp_path / "log"))
    spec = importlib.util.spec_from_file_location("app_in_process", source)
    assert spec is not None and spec.loader is not None
    made = importlib.util.module_from_spec(spec)
    monkeypatch.setitem(sys.modules, "app_in_process", made)
    spec.loader.exec_module(made)

    with TestClient(made.app) as client, client.stream("GET", "/download") as response:
        assert next(response.iter_bytes()) == b"one "
        with client.websocket_connect("/first") as first, client.websocket_connect("/busy") as busy:
            busy.send_json({"event": "work"})
            assert busy.receive_text() == "working"
            client.shutdown(server="uvicorn")
            closes = [(ws.wait_closed(), ws.close_reason) for ws in (first, busy)]
            assert busy.receive()["type"] == "websocket.close"  # nothing came before it
        response.read()
        assert response.aborted is False
    return closes, response.body[4:]


def test_the_app_and_its_clients_see_the_same(tmp_path: Path, monkeypatch: pytest.MonkeyPatch) -> None:
    logs, seen = [], []
    for name in ("real", "imitated"):
        folder = tmp_path / name
        folder.mkdir()
        seen.append(under_uvicorn(folder) if name == "real" else under_the_test_client(folder, monkeypatch))
        logs.append((folder / "log").read_text().splitlines())

    assert seen[0] == seen[1] == ([(1012, "")] * 2, b"two")
    for log in logs:
        assert log[0] == "first 1012"
        assert sorted(log[1:-1]) == ["busy 1012", "could not send, connection error: True", "downloaded"]
        assert log[-1] == "lifespan.shutdown"
