"""A client that keeps its connection open and reads nothing, with real servers and real sockets."""

from __future__ import annotations

import asyncio
import base64
import os
import socket
import subprocess
import sys
import textwrap
from pathlib import Path

import pytest

from .test_ws_shutdown_uvicorn_e2e import free_port, wait_until_listening

pytest.importorskip("uvicorn")
websockets = pytest.importorskip("websockets")

pytestmark = [
    pytest.mark.slow,
    pytest.mark.skipif(sys.platform == "win32", reason="needs small socket buffers"),
]

REPO_ROOT = Path(__file__).resolve().parents[2]

RUNNER_SOURCE = textwrap.dedent(
    """
    import asyncio
    import sys

    from lauren import (
        BroadcastGroup, LaurenFactory, WebSocket, injectable, module, on_connect, on_disconnect, on_message,
        ws_controller,
    )


    @injectable(provides=[BroadcastGroup])
    class Rooms(BroadcastGroup):
        send_timeout = 1.0


    @ws_controller("/room")
    class Room:
        def __init__(self, rooms: BroadcastGroup) -> None:
            self.rooms = rooms

        @on_connect
        async def joined(self, ws: WebSocket) -> None:
            await self.rooms.subscribe("room", ws)

        @on_message("fill")
        async def fill(self, ws: WebSocket) -> None:
            while await self.rooms.broadcast("room", "x" * 200_000) > 1:
                pass
            await ws.send_text("alone")

        @on_disconnect
        async def left(self, ws: WebSocket) -> None:
            print(f"left {ws.close_code}", flush=True)


    @module(controllers=[Room], providers=[Rooms])
    class AppModule:
        pass


    app = LaurenFactory.create(AppModule)
    server, port = sys.argv[1], int(sys.argv[2])
    if server == "hypercorn":
        from hypercorn.asyncio import serve
        from hypercorn.config import Config

        config = Config()
        config.bind = [f"127.0.0.1:{port}"]
        asyncio.run(serve(app, config))
    else:
        import uvicorn

        uvicorn.run(app, host="127.0.0.1", port=port, ws=server, log_level="error")
    """
)


async def play(port: int, *, dropped: bool) -> None:
    loop = asyncio.get_running_loop()
    with socket.socket() as stalled:
        stalled.setsockopt(socket.SOL_SOCKET, socket.SO_RCVBUF, 4096)
        stalled.setblocking(False)
        await loop.sock_connect(stalled, ("127.0.0.1", port))
        key = base64.b64encode(os.urandom(16)).decode()
        head = (
            f"GET /room HTTP/1.1\r\nHost: x\r\nUpgrade: websocket\r\nConnection: Upgrade\r\n"
            f"Sec-WebSocket-Key: {key}\r\nSec-WebSocket-Version: 13\r\n\r\n"
        )
        await loop.sock_sendall(stalled, head.encode())
        assert (await loop.sock_recv(stalled, 12)) == b"HTTP/1.1 101"
        async with websockets.connect(f"ws://127.0.0.1:{port}/room", max_size=None) as reader:
            await reader.send('{"event":"fill"}')
            async with asyncio.timeout(20):
                while await reader.recv() != "alone":
                    pass
            if dropped:  # the kernel has at most its buffers left, then the connection is over
                async with asyncio.timeout(10):
                    try:
                        while await loop.sock_recv(stalled, 1 << 20):
                            pass
                    except ConnectionError:
                        pass


@pytest.mark.parametrize("server", ["websockets-sansio", "wsproto", "websockets", "hypercorn"])
def test_a_room_drops_a_client_that_does_not_read(server: str, tmp_path: Path) -> None:
    pytest.importorskip("hypercorn" if server == "hypercorn" else server.partition("-")[0])
    runner, output, port = tmp_path / "runner.py", tmp_path / "output", free_port()
    runner.write_text(RUNNER_SOURCE, encoding="utf-8")
    env = {**os.environ, "PYTHONPATH": str(REPO_ROOT)}
    with output.open("wb") as out:
        command = [sys.executable, str(runner), server, str(port)]
        process = subprocess.Popen(command, env=env, stdout=out, stderr=out)
        try:
            wait_until_listening(process, port, output)
            asyncio.run(play(port, dropped=server != "hypercorn"))
        finally:
            process.kill()
            process.wait()
    left = [line for line in output.read_text().splitlines() if line.startswith("left")]
    assert left[0] == "left 1013"
