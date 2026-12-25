"""The official ``socket.io-client`` v4 against a real uvicorn server: heartbeat and binary round trip.

Engine.IO v4 has the **server** send ``PING`` every ``pingInterval``; a client that sees none within
``pingInterval + pingTimeout`` disconnects ("ping timeout"). This is the end-to-end check of that
behaviour, with a short interval so it needs seconds, not minutes.

Opt in: set ``LAUREN_E2E_NODE_MODULES`` to a directory holding ``node_modules/socket.io-client`` (v4),
and have ``node``, ``uvicorn`` and ``websockets`` available. Otherwise the test is skipped.
"""

from __future__ import annotations

import json
import os
import shutil
import socket
import subprocess
import sys
import textwrap
import time
from pathlib import Path

import pytest

pytestmark = pytest.mark.slow

SERVER = textwrap.dedent(
    """
    import sys

    import uvicorn

    from lauren import LaurenFactory, module
    from lauren.socketio import SocketIOConnection, on_socketio_event, socketio_controller


    @socketio_controller("/socket.io/", ping_interval_ms=200, ping_timeout_ms=200)
    class Gateway:
        @on_socketio_event("hello")
        async def hello(self, conn: SocketIOConnection, name: str) -> dict:
            return {"hello": name}

        @on_socketio_event("binary")
        async def binary(self, conn: SocketIOConnection, body: dict, tail: bytes) -> dict:
            assert type(body["file"]) is bytes and type(tail) is bytes
            await conn.emit("binary-push", {"parts": [body["file"], bytearray(tail)]}, body["name"])
            return {"joined": body["file"] + tail}


    @module(controllers=[Gateway])
    class AppModule: ...


    uvicorn.run(LaurenFactory.create(AppModule), host="127.0.0.1", port=int(sys.argv[1]), log_level="warning")
    """
)

CLIENT = textwrap.dedent(
    """
    const { io } = require("socket.io-client");
    const [port, hold] = [process.argv[2], Number(process.argv[3])];
    const socket = io(`http://127.0.0.1:${port}`, { transports: ["websocket"], reconnection: false });
    const log = [];
    socket.on("connect", () => {
      log.push("connect");
      socket.timeout(2000).emit("hello", "amy", (err, ack) => log.push(err ? "ack-error" : "ack:" + ack.hello));
    });
    socket.on("connect", () => {
      const body = { name: "f", file: Buffer.from([0, 1, 254, 255]) };
      socket.timeout(2000).emit("binary", body, new Uint8Array([7, 8]), (err, ack) =>
        log.push(err ? "binary-ack-error" : "binary-ack:" + Buffer.from(ack.joined).toString("hex")));
    });
    socket.on("binary-push", (body, name) =>
      log.push(`binary-push:${name}:` + body.parts.map((part) => Buffer.from(part).toString("hex")).join()));
    socket.on("disconnect", (reason) => log.push("disconnect:" + reason));
    socket.on("connect_error", (err) => log.push("connect_error:" + err.message));
    setTimeout(() => {
      console.log(JSON.stringify({ connected: socket.connected, log }));
      socket.close();
      process.exit(0);
    }, hold);
    """
)


def _free_port() -> int:
    with socket.socket() as probe:
        probe.bind(("127.0.0.1", 0))
        return int(probe.getsockname()[1])


@pytest.fixture
def node_modules() -> Path:
    directory = os.environ.get("LAUREN_E2E_NODE_MODULES")
    if not directory or shutil.which("node") is None:
        pytest.skip(
            "set LAUREN_E2E_NODE_MODULES to a directory with node_modules/socket.io-client and install node"
        )
    if not (Path(directory) / "node_modules" / "socket.io-client").is_dir():
        pytest.skip(f"{directory}/node_modules/socket.io-client is missing")
    pytest.importorskip("uvicorn")
    pytest.importorskip("websockets")
    return Path(directory)


def test_the_official_client_stays_connected_and_exchanges_binary_data(
    node_modules: Path, tmp_path: Path
) -> None:
    server_script = tmp_path / "serve.py"
    client_script = node_modules / "lauren_e2e_client.js"
    server_script.write_text(SERVER, encoding="utf-8")
    client_script.write_text(CLIENT, encoding="utf-8")
    port = _free_port()
    server = subprocess.Popen(
        [sys.executable, str(server_script), str(port)],
        env={**os.environ, "PYTHONPATH": os.pathsep.join(sys.path)},
        stdout=subprocess.PIPE,
        stderr=subprocess.STDOUT,
    )
    try:
        deadline = time.monotonic() + 15
        while time.monotonic() < deadline:
            with socket.socket() as probe:
                if probe.connect_ex(("127.0.0.1", port)) == 0:
                    break
            time.sleep(0.1)
        else:
            pytest.fail("the uvicorn server did not start")

        # 3 s is more than seven times pingInterval + pingTimeout (0.4 s): without server PINGs the
        # client would have reported "ping timeout" long before.
        done = subprocess.run(
            ["node", str(client_script), str(port), "3000"],
            cwd=node_modules,
            capture_output=True,
            timeout=30,
            check=True,
        )
        outcome = json.loads(done.stdout.decode("utf-8").strip().splitlines()[-1])
    finally:
        server.terminate()
        server.wait(timeout=10)
        client_script.unlink(missing_ok=True)

    assert outcome["connected"] is True
    assert "ack:amy" in outcome["log"]
    # A binary event with two attachments, answered by a binary event and a binary ack.
    assert "binary-push:f:0001feff,0708" in outcome["log"]
    assert "binary-ack:0001feff0708" in outcome["log"]
    assert not any(entry.startswith("disconnect") for entry in outcome["log"])
