"""How WebSocket clients see a real uvicorn stop, with and without ``hand_over=True``.

uvicorn closes every WebSocket itself (1012) on SIGTERM and sends
``lifespan.shutdown`` only once the connections are gone, so ``app.shutdown()``
alone is too late for ``ws_shutdown=``.
"""

from __future__ import annotations

import asyncio
import os
import signal
import socket
import subprocess
import sys
import textwrap
import time
from collections.abc import Iterator
from contextlib import contextmanager
from pathlib import Path

import pytest

pytest.importorskip("uvicorn")
websockets = pytest.importorskip("websockets")

pytestmark = [
    pytest.mark.slow,
    pytest.mark.skipif(sys.platform == "win32", reason="POSIX signals"),
]

REPO_ROOT = Path(__file__).resolve().parents[2]

APP_SOURCE = textwrap.dedent(
    """
    import asyncio
    import os

    from lauren import LaurenFactory, WebSocket, WsShutdown, module, on_disconnect, on_message, ws_controller
    from lauren.signals import ShutdownBegin, StartupComplete, install_signal_handlers


    def log(line):
        with open(os.environ["WS_LOG"], "a", encoding="utf-8") as handle:
            handle.write(line + "\\n")


    @ws_controller("/room")
    class Room:
        @on_message("work")
        async def work(self, ws: WebSocket):
            await asyncio.sleep(0.5)
            await ws.send_text("done")

        @on_disconnect
        async def goodbye(self, ws: WebSocket):
            log(f"on_disconnect {ws.close_code}")


    @module(controllers=[Room])
    class AppModule:
        pass


    app = LaurenFactory.create(
        AppModule, ws_shutdown=WsShutdown(code=1001, reason="deploy", grace=5, spread=0.6)
    )
    app.signals.on(ShutdownBegin)(lambda event: log("lifespan.shutdown"))


    @app.signals.on(StartupComplete)
    async def handle_signals(event):
        if os.environ["HANDLERS"] != "none":
            install_signal_handlers(app, hand_over=os.environ["HANDLERS"] == "hand_over")
    """
)


def free_port() -> int:
    with socket.socket() as sock:
        sock.bind(("127.0.0.1", 0))
        return int(sock.getsockname()[1])


def wait_until_listening(process: subprocess.Popen[bytes], port: int, output: Path) -> None:
    deadline = time.monotonic() + 60
    while time.monotonic() < deadline:
        if process.poll() is not None:
            break
        try:
            socket.create_connection(("127.0.0.1", port), timeout=1).close()
            return
        except OSError:
            time.sleep(0.1)
    pytest.fail(f"uvicorn did not start:\n{output.read_text()}")


async def stop_with_clients(process: subprocess.Popen[bytes], port: int) -> list[tuple[int, str, list[str]]]:
    """SIGTERM the server while three clients are connected; what each of them saw."""
    clients = [await websockets.connect(f"ws://127.0.0.1:{port}/room") for _ in range(3)]
    await clients[0].send('{"event": "work"}')
    await asyncio.sleep(0.2)
    process.send_signal(signal.SIGTERM)

    async def watch(client: object) -> tuple[int, str, list[str]]:
        received: list[str] = []
        try:
            while True:
                received.append(await client.recv())  # type: ignore[attr-defined]
        except websockets.ConnectionClosed:
            pass
        return client.close_code, client.close_reason, received  # type: ignore[attr-defined]

    return await asyncio.wait_for(asyncio.gather(*map(watch, clients)), timeout=30)


@contextmanager
def uvicorn_running(
    tmp_path: Path, handlers: str, source: str = APP_SOURCE
) -> Iterator[tuple[subprocess.Popen[bytes], int]]:
    """uvicorn on a free port; it writes to ``output`` and the app to ``log`` in ``tmp_path``."""
    (tmp_path / "ws_shutdown_app.py").write_text(source, encoding="utf-8")
    output, port = tmp_path / "output", free_port()
    env = {
        **os.environ,
        "PYTHONPATH": os.pathsep.join([str(tmp_path), str(REPO_ROOT)]),
        "WS_LOG": str(tmp_path / "log"),
        "HANDLERS": handlers,
    }
    command = [sys.executable, "-m", "uvicorn", "ws_shutdown_app:app", "--port", str(port)]
    with output.open("wb") as out:
        process = subprocess.Popen(command, cwd=tmp_path, env=env, stdout=out, stderr=out)
        try:
            wait_until_listening(process, port, output)
            yield process, port
        finally:
            if process.poll() is None:
                process.kill()
                process.wait()


@pytest.mark.parametrize("hand_over", [True, False])
def test_what_clients_see_when_uvicorn_stops(tmp_path: Path, hand_over: bool) -> None:
    with uvicorn_running(tmp_path, "hand_over" if hand_over else "none") as (process, port):
        seen = asyncio.run(stop_with_clients(process, port))
        process.wait(timeout=30)

    lines = (tmp_path / "log").read_text().splitlines()
    assert lines[-1] == "lifespan.shutdown", (tmp_path / "output").read_text()
    if hand_over:
        assert [(code, reason) for code, reason, _ in seen] == [(1001, "deploy")] * 3
        assert seen[0][2] == ["done"]  # the running handler could still answer
        assert lines[:-1] == ["on_disconnect 1001"] * 3
    else:
        assert [code for code, _, _ in seen] == [1012] * 3  # uvicorn's own close
        assert seen[0][2] == []


def test_replacing_uvicorns_handlers_warns_because_it_keeps_running(tmp_path: Path) -> None:
    """Without ``hand_over=True`` the app stops on SIGTERM and uvicorn does not notice."""
    with uvicorn_running(tmp_path, "replace") as (process, port):
        warned = (tmp_path / "output").read_text()
        seen = asyncio.run(stop_with_clients(process, port))
        socket.create_connection(("127.0.0.1", port), timeout=5).close()  # still listening
        assert process.poll() is None

    assert [code for code, _, _ in seen] == [1001] * 3
    assert "RuntimeWarning" in warned
    assert "uvicorn" in warned
    assert "hand_over=True" in warned
