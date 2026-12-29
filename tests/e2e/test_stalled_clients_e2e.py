"""A client that keeps its connection open and reads nothing, with real servers and real sockets."""

from __future__ import annotations

import asyncio
import base64
import os
import socket
import struct
import subprocess
import sys
import textwrap
import time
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


OWN_SOURCE = textwrap.dedent(
    """
    import asyncio
    import os
    import selectors
    import struct
    import sys

    from lauren import LaurenFactory, Response, WebSocket, controller, get, module, on_connect, ws_controller

    CHUNK = b"x" * int(sys.argv[3])


    @ws_controller("/ws")
    class Socket:
        @on_connect
        async def talk(self, ws: WebSocket) -> None:
            await ws.accept()
            try:
                for _ in range(int(sys.argv[4])):
                    await ws.send_bytes(CHUNK)
                await ws.send_text("complete")
            finally:
                print("ended", flush=True)


    @controller("/")
    class Files:
        @get("/file")
        async def file(self) -> Response:
            async def chunks():
                try:
                    for _ in range(int(sys.argv[4])):
                        yield CHUNK
                finally:
                    print("ended", flush=True)

            return Response.stream(chunks())


    @module(controllers=[Socket, Files])
    class AppModule:
        pass


    app = LaurenFactory.create(AppModule, send_timeout=1.0)


    class Selector(selectors.DefaultSelector):
        def select(self, timeout=None):  # it does not know when the clock is put forward
            return super().select(0.01 if timeout is None else min(timeout, 0.01))


    class Loop(asyncio.SelectorEventLoop):
        def __init__(self):
            self.clock = open(sys.argv[5], "rb", buffering=0)
            super().__init__(Selector())

        def time(self):
            return struct.unpack("d", os.pread(self.clock.fileno(), 8, 0))[0]


    server, port = sys.argv[1], int(sys.argv[2])
    if server == "hypercorn":
        from hypercorn.asyncio import serve
        from hypercorn.config import Config

        config = Config()
        config.bind = [f"127.0.0.1:{port}"]
        serving = serve(app, config)
    else:
        import uvicorn

        options = {"ws": server, "ws_ping_interval": None, "log_level": "error"}  # nobody answers a ping
        serving = uvicorn.Server(uvicorn.Config(app, port=port, **options)).serve()
    with asyncio.Runner(loop_factory=Loop) as runner:
        runner.run(serving)
    """
)


class Clock:
    """The clock of the server's event loop: a file with the time."""

    def __init__(self, path: Path) -> None:
        self.path = path
        self.now = 0.0
        self.forward(1.0)

    def forward(self, seconds: float) -> None:
        self.now += seconds
        # In place and at once: the server must not see a file that is empty.
        with self.path.open("r+b" if self.path.exists() else "wb", buffering=0) as file:
            file.write(struct.pack("d", self.now))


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


HEADS = {
    "/file": "GET /file HTTP/1.1\r\nHost: x\r\n\r\n",
    "/ws": (
        "GET /ws HTTP/1.1\r\nHost: x\r\nUpgrade: websocket\r\nConnection: Upgrade\r\n"
        "Sec-WebSocket-Key: MDEyMzQ1Njc4OWFiY2RlZg==\r\nSec-WebSocket-Version: 13\r\n\r\n"
    ),
}


@pytest.mark.parametrize("path", HEADS)
@pytest.mark.parametrize("reads", [False, True], ids=["stalled", "slow"])
@pytest.mark.parametrize("server", ["websockets-sansio", "wsproto", "hypercorn"])
def test_only_a_client_that_takes_nothing_loses_its_connection(
    server: str, reads: bool, path: str, tmp_path: Path
) -> None:
    """The limit is 1 s. The slow client needs 37 s for one message that the server buffers whole.

    These are seconds of the server's clock, which the client puts forward: neither has to be fast.
    """
    pytest.importorskip("hypercorn" if server == "hypercorn" else server.partition("-")[0])
    runner, output, port = tmp_path / "runner.py", tmp_path / "output", free_port()
    runner.write_text(OWN_SOURCE, encoding="utf-8")
    env = {**os.environ, "PYTHONPATH": str(REPO_ROOT)}
    size, count = (12_000_000, 2) if reads else (8_000, 10_000)
    clock = Clock(tmp_path / "clock")
    with output.open("wb") as out:
        command = [sys.executable, str(runner), server, str(port), str(size), str(count), str(clock.path)]
        process = subprocess.Popen(command, env=env, stdout=out, stderr=out)
        try:
            wait_until_listening(process, port, output)
            with socket.socket() as client:
                client.setsockopt(socket.SOL_SOCKET, socket.SO_RCVBUF, 65536)
                client.connect(("127.0.0.1", port))
                client.settimeout(60)
                client.sendall(HEADS[path].encode())
                if reads:
                    received = 0
                    while received < size * count:
                        data = client.recv(1 << 20)
                        assert data, f"cut off after {received} bytes"
                        received += len(data)
                        clock.forward(len(data) / 320_000)  # 320 KB/s
                else:
                    deadline = time.monotonic() + 60
                    while b"ended" not in output.read_bytes():
                        assert time.monotonic() < deadline, "the handler still waits for the client"
                        clock.forward(0.1)
                        time.sleep(0.02)
        finally:
            process.kill()
            process.wait()
