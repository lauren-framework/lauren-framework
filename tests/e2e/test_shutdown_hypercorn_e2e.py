"""A real hypercorn stops with open WebSockets and event streams, as ``docs/guides/websockets.md`` says it should be run.

From Python 3.12.1 on, hypercorn 0.18 waits for every open connection (``Server.wait_closed()``)
before its ``graceful_timeout`` starts, for any ASGI app. With a client that stays connected it
never sends ``lifespan.shutdown`` unless the app ends its connections in ``shutdown_trigger``.
"""

from __future__ import annotations

import asyncio
import http.client
import os
import signal
import subprocess
import sys
import textwrap
from pathlib import Path

import pytest

from .test_ws_shutdown_uvicorn_e2e import free_port, wait_until_listening

pytest.importorskip("hypercorn")
websockets = pytest.importorskip("websockets")

pytestmark = [
    pytest.mark.slow,
    pytest.mark.skipif(sys.platform == "win32", reason="POSIX signals"),
]

REPO_ROOT = Path(__file__).resolve().parents[2]

RUNNER_SOURCE = textwrap.dedent(
    """
    import asyncio
    import signal
    import sys

    from hypercorn.asyncio import serve
    from hypercorn.config import Config

    from lauren import (
        EventStream, LaurenFactory, WebSocket, WsShutdown, controller, get, module, on_disconnect, ws_controller
    )
    from lauren.signals import ShutdownBegin


    @ws_controller("/room")
    class Room:
        @on_disconnect
        async def goodbye(self, ws: WebSocket):
            print(f"on_disconnect {ws.close_code}", flush=True)


    @controller("/")
    class Events:
        @get("/events", on_shutdown="end")
        async def events(self) -> EventStream:
            async def feed():
                yield "hello"
                await asyncio.sleep(3600)

            return EventStream(feed())


    @module(controllers=[Room, Events])
    class AppModule:
        pass


    app = LaurenFactory.create(AppModule, ws_shutdown=WsShutdown(code=1012, reason="deploy"))
    app.signals.on(ShutdownBegin)(lambda event: print("lifespan.shutdown", flush=True))


    async def main():
        sigterm = asyncio.Event()
        asyncio.get_running_loop().add_signal_handler(signal.SIGTERM, sigterm.set)

        async def stop_requested():
            await sigterm.wait()
            await app.close_connections()

        config = Config()
        config.bind = [f"127.0.0.1:{sys.argv[1]}"]
        await serve(app, config, shutdown_trigger=stop_requested)


    asyncio.run(main())
    """
)


async def stop_with_clients(process: subprocess.Popen[bytes], port: int) -> list[tuple[int, str]]:
    clients = [await websockets.connect(f"ws://127.0.0.1:{port}/room") for _ in range(3)]
    process.send_signal(signal.SIGTERM)
    await asyncio.wait_for(asyncio.gather(*(client.wait_closed() for client in clients)), timeout=30)
    return [(client.close_code, client.close_reason) for client in clients]


def test_hypercorn_stops_once_the_app_ended_its_connections(tmp_path: Path) -> None:
    runner, output, port = tmp_path / "runner.py", tmp_path / "output", free_port()
    runner.write_text(RUNNER_SOURCE, encoding="utf-8")
    env = {**os.environ, "PYTHONPATH": str(REPO_ROOT)}
    with output.open("wb") as out:
        process = subprocess.Popen([sys.executable, str(runner), str(port)], env=env, stdout=out, stderr=out)
        try:
            wait_until_listening(process, port, output)
            client = http.client.HTTPConnection("127.0.0.1", port, timeout=30)
            client.request("GET", "/events")
            events = client.getresponse()
            assert events.readline() == b"data: hello\n"
            seen = asyncio.run(stop_with_clients(process, port))
            assert events.read() == b"\n"  # raises ``IncompleteRead`` when the stream was cut
            client.close()
            process.wait(timeout=30)
        finally:
            if process.poll() is None:
                process.kill()
                process.wait()

    text = output.read_text()
    assert seen == [(1012, "deploy")] * 3, text
    assert process.returncode == 0, text
    lines = [line for line in text.splitlines() if line.startswith(("on_disconnect", "lifespan"))]
    assert lines == ["on_disconnect 1012"] * 3 + ["lifespan.shutdown"]
