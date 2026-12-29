"""The official ``socket.io-client`` v4 against a real uvicorn server.

Covers the heartbeat, binary data, acknowledgements in both directions, namespaces, and
reconnecting after the server was stopped and started again.

Engine.IO v4 has the **server** send ``PING`` every ``pingInterval``; a client that sees none within
``pingInterval + pingTimeout`` disconnects ("ping timeout"). This is the end-to-end check of that
behaviour, with a short interval so it needs seconds, not minutes.

To run it, install the pinned client once (``npm ci --prefix tests/e2e/socketio_js``) and have ``node``,
``uvicorn`` and ``websockets`` available. Without them the tests are skipped. With
``LAUREN_E2E_NODE_MODULES`` set to a directory that holds ``node_modules/socket.io-client`` that one is
used, and the tests fail when something is missing: this is what CI does.
"""

from __future__ import annotations

import asyncio
import importlib.util
import json
import os
import shutil
import signal
import socket
import subprocess
import sys
import textwrap
import time
from collections.abc import Callable, Iterator
from contextlib import contextmanager
from pathlib import Path
from typing import Any

import pytest

from lauren import LaurenFactory, module
from lauren.channels import Channels, ChannelsModule, HistoryConfig

from .tcp_pubsub import TcpPubSub

pytestmark = pytest.mark.slow

SERVER = textwrap.dedent(
    """
    import sys

    import uvicorn

    from lauren import LaurenFactory, module
    from lauren.socketio import SocketIOConnection, on_socketio_event, socketio_controller


    @socketio_controller("/socket.io/", ping_interval_ms=300, ping_timeout_ms=900)
    class Gateway:
        @on_socketio_event("hello")
        async def hello(self, conn: SocketIOConnection, name: str) -> dict:
            return {"hello": name}

        @on_socketio_event("binary")
        async def binary(self, conn: SocketIOConnection, body: dict, tail: bytes) -> dict:
            assert type(body["file"]) is bytes and type(tail) is bytes
            await conn.emit("binary-push", {"parts": [body["file"], bytearray(tail)]}, body["name"])
            return {"joined": body["file"] + tail}

        @on_socketio_event("quiz")
        async def quiz(self, conn: SocketIOConnection) -> dict:
            none = await conn.call("nothing", timeout=2)
            two = await conn.call("add", 1, 2, timeout=2)
            binary = await conn.call("reverse", {"data": bytes([1, 2, 255])}, timeout=2)
            assert type(binary["data"]) is bytes
            try:
                await conn.call("too slow", timeout=0.05)
            except TimeoutError:
                return {"none": none, "two": list(two), "binary": binary["data"].hex()}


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
    socket.on("nothing", (callback) => callback());
    socket.on("add", (a, b, callback) => callback(a + b, "sum"));
    socket.on("reverse", (body, callback) => callback({ data: Buffer.from(body.data).reverse() }));
    socket.on("too slow", (callback) => setTimeout(() => callback("late"), 300));
    socket.on("connect", () =>
      socket.timeout(2500).emit("quiz", (err, answers) =>
        log.push(err ? "quiz-error" : "quiz:" + JSON.stringify(answers))));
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

NAMESPACES_SERVER = textwrap.dedent(
    """
    import sys

    import uvicorn

    from lauren import LaurenFactory, module, use_guards
    from lauren.socketio import SocketIOAuth, SocketIOConnection, on_socketio_event, socketio_controller


    class HasToken:
        async def can_activate(self, ctx) -> bool:
            return ctx.request.state[SocketIOAuth].get("token") == "ok"


    def gateway(namespace: str) -> type:
        class Gateway:
            @on_socketio_event("hello")
            async def hello(self, conn: SocketIOConnection) -> str:
                return conn.namespace + " " + await conn.call("name", timeout=2)

            @on_socketio_event("kick")
            async def kick(self, conn: SocketIOConnection) -> None:
                await conn.disconnect()

        return socketio_controller("/socket.io/", namespace=namespace)(Gateway)


    @module(controllers=[gateway("/"), gateway("/kick"), use_guards(HasToken)(gateway("/admin"))])
    class AppModule: ...


    uvicorn.run(LaurenFactory.create(AppModule), host="127.0.0.1", port=int(sys.argv[1]), log_level="warning")
    """
)

NAMESPACES_CLIENT = textwrap.dedent(
    """
    const { Manager } = require("socket.io-client");
    const [port, hold] = [process.argv[2], Number(process.argv[3])];
    const manager = new Manager(`http://127.0.0.1:${port}`, { transports: ["websocket"], reconnection: false });
    const log = [];
    let opened = 0;
    manager.on("open", () => (opened += 1));
    const join = (label, namespace, auth) => {
      const socket = manager.socket(namespace, { auth });
      socket.on("name", (callback) => callback(label));
      socket.on("connect", () =>
        socket.timeout(5000).emit("hello", (err, ack) => {
          log.push(err ? `${label}:ack-error` : `${label}:ack:${ack}`);
          if (namespace === "/kick") socket.emit("kick");
        }));
      socket.on("connect_error", (err) => log.push(`${label}:refused:${err.message}:${err.data && err.data.code}`));
      socket.on("disconnect", (reason) => log.push(`${label}:disconnect:${reason}`));
      return socket;
    };
    const root = join("root", "/");
    join("kick", "/kick");
    join("nope", "/nope");
    const admin = join("admin", "/admin", { token: "bad" });
    admin.once("connect_error", () => {
      admin.auth = { token: "ok" };
      admin.connect();
    });
    setTimeout(() => {
      console.log(JSON.stringify({ connected: root.connected && admin.connected, opened, log }));
      process.exit(0);
    }, hold);
    """
)


RECONNECT_SERVER = textwrap.dedent(
    """
    import sys

    import uvicorn

    from lauren import LaurenFactory, WsShutdown, module, use_guards
    from lauren.signals import StartupComplete, install_signal_handlers
    from lauren.socketio import SocketIOAuth, SocketIOConnection, on_socketio_event, socketio_controller


    class HasToken:
        async def can_activate(self, ctx) -> bool:
            return ctx.request.state[SocketIOAuth].get("token") == "ok"


    def gateway(namespace: str) -> type:
        class Gateway:
            @on_socketio_event("hello")
            async def hello(self, conn: SocketIOConnection) -> str:
                return conn.namespace + " " + await conn.call("name", timeout=10)

            @on_socketio_event("disconnect")
            async def bye(self, conn: SocketIOConnection) -> None:
                print("disconnect", conn.namespace, conn.websocket.close_code, flush=True)

        return socketio_controller("/socket.io/", namespace=namespace)(Gateway)


    port, *namespaces = sys.argv[1:]
    gateways = [gateway(name) if name == "/" else use_guards(HasToken)(gateway(name)) for name in namespaces]


    @module(controllers=gateways)
    class AppModule: ...


    app = LaurenFactory.create(AppModule, ws_shutdown=WsShutdown(code=1012, reason="deploy", grace=5))


    @app.signals.on(StartupComplete)
    async def handle_signals(event):
        install_signal_handlers(app, hand_over=True)


    uvicorn.run(app, host="127.0.0.1", port=int(port), log_level="warning")
    """
)

#: Prints what happens and ends once every namespace was greeted by two servers.
RECONNECT_CLIENT = textwrap.dedent(
    """
    const { Manager } = require("socket.io-client");
    const [port, ...namespaces] = process.argv.slice(2);
    const manager = new Manager(`http://127.0.0.1:${port}`, {
      transports: ["websocket"], reconnectionDelay: 100, reconnectionDelayMax: 300,
    });
    let greetings = 0;
    for (const namespace of namespaces) {
      const socket = manager.socket(namespace, { auth: { token: "ok" } });
      socket.on("name", (callback) => callback("amy"));
      socket.on("connect", async () => {
        console.log("hello", await socket.emitWithAck("hello"));
        greetings += 1;
        if (greetings === 2 * namespaces.length) process.exit(0);
      });
      socket.on("disconnect", (reason) => console.log("left", namespace, reason));
      socket.on("connect_error", (err) => {
        if (err.data) console.log("refused", namespace, err.message);
      });
    }
    """
)


RECOVERY_SERVER = textwrap.dedent(
    """
    import sys

    import uvicorn

    from lauren import LaurenFactory, WsShutdown, module
    from lauren.channels import Channels, ChannelsModule
    from lauren.signals import StartupComplete, install_signal_handlers
    from lauren.socketio import SocketIOConnection, SocketIORecovery, on_socketio_event, socketio_controller


    def gateway(namespace: str) -> type:
        class Gateway:
            def __init__(self, channels: Channels) -> None:
                self.channels = channels

            @on_socketio_event("connect")
            async def hello(self, conn: SocketIOConnection) -> None:
                if not conn.recovered:
                    conn.websocket.state.set("name", conn.auth["name"])
                    await self.channels.join(conn, "news")
                    await conn.emit("news", "welcome")

            @on_socketio_event("disconnect")
            async def bye(self, conn: SocketIOConnection) -> None:
                await self.channels.broadcast("news", "missed " + conn.namespace, event="news")
                await conn.emit("bytes", b"\\x01\\xff")

            @on_socketio_event("name")
            async def name(self, conn: SocketIOConnection) -> str:
                await self.channels.broadcast("news", "live " + conn.namespace, event="news")
                return conn.websocket.state.get("name")

        return socketio_controller("/socket.io/", namespace=namespace, recovery=SocketIORecovery())(Gateway)


    port, *namespaces = sys.argv[1:]


    @module(controllers=[gateway(name) for name in namespaces], imports=[ChannelsModule.for_root()])
    class AppModule: ...


    app = LaurenFactory.create(AppModule, ws_shutdown=WsShutdown(code=1012, grace=5))


    @app.signals.on(StartupComplete)
    async def handle_signals(event):
        install_signal_handlers(app, hand_over=True)


    uvicorn.run(app, host="127.0.0.1", port=int(port), log_level="warning")
    """
)

#: Drops its connection once, then prints ``ready`` and waits for a new server.
RECOVERY_CLIENT = textwrap.dedent(
    """
    const { io } = require("socket.io-client");
    const [port, namespace] = process.argv.slice(2);
    const socket = io(`http://127.0.0.1:${port}${namespace}`, {
      transports: ["websocket"], reconnectionDelay: 100, reconnectionDelayMax: 300, auth: { name: "amy" },
    });
    let connects = 0;
    let first;
    socket.on("news", (text) => console.log("news", text));
    socket.on("bytes", (body) => console.log("bytes", Buffer.from(body).toString("hex")));
    socket.on("connect", async () => {
      connects += 1;
      first = first || socket.id;
      console.log("connect", connects, "recovered", !!socket.recovered, "same id", socket.id === first);
      const name = await socket.emitWithAck("name");
      console.log("name", name);
      if (connects === 1) setTimeout(() => socket.io.engine.close(), 100);
      if (connects === 2) console.log("ready");
      if (connects === 3) process.exit(0);
    });
    """
)


#: One of several workers; ``worker`` is its name.
WORKER = textwrap.dedent(
    """
    import sys

    import uvicorn

    from lauren import LaurenFactory, module
    from lauren.channels import Channels, ChannelsModule, HistoryConfig
    from lauren.stores import MemoryStore, StoresModule
    from lauren.socketio import SocketIOConnection, SocketIORecovery, on_socketio_event, socketio_controller

    port, worker, broker, helpers, *store = sys.argv[1:]
    sys.path.append(helpers)
    from tcp_pubsub import TcpPubSub, TcpStore


    @socketio_controller("/socket.io/", recovery=SocketIORecovery(shared=True, store=store[0] if store else None))
    class Gateway:
        def __init__(self, channels: Channels) -> None:
            self.channels = channels

        @on_socketio_event("connect")
        async def hello(self, conn: SocketIOConnection) -> None:
            print("connect", worker, conn.recovered, flush=True)
            if not conn.recovered:
                conn.websocket.state.set("name", conn.auth["name"])
                await self.channels.join(conn, "news")

        @on_socketio_event("disconnect")
        async def bye(self, conn: SocketIOConnection) -> None:
            await self.channels.broadcast("news", "missed on " + worker, event="news")
            await conn.emit("bytes", b"\\x01\\xff")

        @on_socketio_event("name")
        async def name(self, conn: SocketIOConnection) -> str:
            await self.channels.broadcast("news", "live on " + worker, event="news")
            return conn.websocket.state.get("name")


    @module(
        controllers=[Gateway],
        imports=[
            ChannelsModule.for_root(
                pubsub=lambda: TcpPubSub(int(broker)), history={"*": HistoryConfig(size=50)} if store else None
            ),
            StoresModule.for_root(default=lambda: TcpStore(int(broker)) if store else MemoryStore(max_entries=1)),
        ],
    )
    class AppModule: ...


    uvicorn.run(LaurenFactory.create(AppModule), host="127.0.0.1", port=int(port), log_level="warning")
    """
)

#: Goes from one worker to the other: with a closed connection, then with one it only gave up, and
#: once more when the worker has been killed.
WORKERS_CLIENT = textwrap.dedent(
    """
    const { io } = require("socket.io-client");
    const urls = process.argv.slice(2).map((port) => `http://127.0.0.1:${port}`);
    const socket = io(urls[0], {
      transports: ["websocket"], reconnectionDelay: 50, reconnectionDelayMax: 100, auth: { name: "amy" },
    });
    let connects = 0;
    let first;
    socket.on("news", (text) => console.log("news", text));
    socket.on("bytes", (body) => console.log("bytes", Buffer.from(body).toString("hex")));
    socket.on("connect", async () => {
      const stay = ++connects;
      first = first || socket.id;
      console.log("connect", stay, "recovered", !!socket.recovered, "same id", socket.id === first);
      console.log("name", await socket.emitWithAck("name"));
      if (stay === 4) process.exit(0);
      setTimeout(() => {
        socket.io.uri = urls[stay % 2];
        const engine = socket.io.engine;
        if (stay === 2) engine.transport.doClose = () => {};  // the server hears nothing
        if (stay === 3) console.log("ready");
        else engine.close();
      }, 200);
    });
    """
)

#: Stays while its server is stopped, and finds the next one on another port.
DEPLOY_CLIENT = textwrap.dedent(
    """
    const { io } = require("socket.io-client");
    const urls = process.argv.slice(2).map((port) => `http://127.0.0.1:${port}`);
    const socket = io(urls[0], {
      transports: ["websocket"], reconnectionDelay: 50, reconnectionDelayMax: 100, auth: { name: "amy" },
    });
    let stay = 0;
    let first;
    socket.on("news", (text) => console.log("news", text));
    socket.on("bytes", (body) => console.log("bytes", Buffer.from(body).toString("hex")));
    socket.on("disconnect", (reason) => {
      console.log("disconnect", reason);
      socket.io.uri = urls[1];
    });
    socket.on("connect", async () => {
      first = first || socket.id;
      console.log("connect", ++stay, "recovered", !!socket.recovered, "same id", socket.id === first);
      console.log("name", await socket.emitWithAck("name"));
      if (stay === 1) console.log("ready");
      else setTimeout(() => process.exit(0), 200);
    });
    """
)


BROADCAST_SERVER = textwrap.dedent(
    """
    import sys

    import uvicorn

    from lauren import BroadcastGroup, LaurenFactory, module
    from lauren.channels import ChannelsModule
    from lauren.socketio import SocketIOConnection, on_socketio_event, socketio_controller


    def gateway(namespace: str) -> type:
        class Gateway:
            def __init__(self, rooms: BroadcastGroup) -> None:
                self.rooms = rooms

            @on_socketio_event("connect")
            async def joined(self, conn: SocketIOConnection) -> None:
                await self.rooms.subscribe("room", conn.websocket)

            @on_socketio_event("go")
            async def go(self, conn: SocketIOConnection) -> int:
                await self.rooms.emit("room", "news", 1, {"file": b"\\x01\\xff"}, None)
                await self.rooms.emit("room", "others", exclude=conn.websocket)
                await self.rooms.broadcast("room", {"event": "joined"})
                await self.rooms.broadcast("room", "42 is the answer")
                return await self.rooms.emit("room", "end")

        return socketio_controller("/socket.io/", namespace=namespace)(Gateway)


    port, *options = sys.argv[1:]


    @module(
        controllers=[gateway("/"), gateway("/admin")],
        imports=[ChannelsModule.for_root()] if options else [],
    )
    class AppModule: ...


    uvicorn.run(LaurenFactory.create(AppModule), host="127.0.0.1", port=int(port), log_level="warning")
    """
)

#: Two namespaces in one room; prints what each received, and why it was disconnected if it was.
BROADCAST_CLIENT = textwrap.dedent(
    """
    const { io } = require("socket.io-client");
    const url = `http://127.0.0.1:${process.argv[2]}`;
    const seen = { root: [], admin: [] };
    const root = io(url, { transports: ["websocket"], reconnection: false });
    const admin = io(url + "/admin", { transports: ["websocket"], reconnection: false });
    const finish = () => { console.log(JSON.stringify(seen)); process.exit(0); };
    let open = 2;
    for (const [name, socket] of Object.entries({ root, admin })) {
      socket.onAny((event, ...args) => {
        seen[name].push([event, ...args.map((a) => (a && a.file ? Buffer.from(a.file).toString("hex") : a))]);
        if (event === "end" && --open === 0) finish();
      });
      socket.on("disconnect", (reason) => { seen[name].push(["disconnect", reason]); finish(); });
    }
    const joined = (socket) => new Promise((resolve) => socket.on("connect", resolve));
    Promise.all([joined(root), joined(admin)]).then(() => setTimeout(() => root.emit("go"), 200));
    setTimeout(finish, 20000);
    """
)


ARGUMENTS_SERVER = textwrap.dedent(
    """
    import dataclasses
    import sys

    import uvicorn

    from lauren import Json, LaurenFactory, module
    from lauren.socketio import SocketIOConnection, on_socketio_event, socketio_controller


    @dataclasses.dataclass
    class File:
        name: str
        size: int


    @socketio_controller("/socket.io/")
    class Gateway:
        @on_socketio_event("upload")
        async def upload(
            self, conn: SocketIOConnection, file: Json[File], data: Json[bytes], note: Json[str] | None
        ) -> str:
            return f"{type(file).__name__} {file.name} {file.size == len(data)} {note}"


    @module(controllers=[Gateway])
    class AppModule: ...


    uvicorn.run(LaurenFactory.create(AppModule), host="127.0.0.1", port=int(sys.argv[1]), log_level="warning")
    """
)

#: Ends by itself; the time limit it is given is for a server that does not answer.
ARGUMENTS_CLIENT = textwrap.dedent(
    """
    const { io } = require("socket.io-client");
    const socket = io(`http://127.0.0.1:${process.argv[2]}`, { transports: ["websocket"], reconnection: false });
    const answers = [], errors = [];
    socket.on("error", (error) => errors.push(error));
    socket.on("connect", async () => {
      const data = Buffer.from([1, 2, 255]);
      const upload = (...args) => socket.timeout(20000).emitWithAck("upload", ...args);
      answers.push(await upload({ name: "a", size: 3 }, data));
      answers.push(await upload({ name: "a", size: "x" }, data));
      answers.push(await upload({ name: "a", size: 3 }));
      socket.emit("upload");  // without a callback
      answers.push(await upload({ name: "a", size: 3 }, data, "note", "surplus"));
      console.log(JSON.stringify({ connected: socket.connected, answers, errors }));
      process.exit(0);
    });
    """
)


def _free_port() -> int:
    with socket.socket() as probe:
        probe.bind(("127.0.0.1", 0))
        return int(probe.getsockname()[1])


@pytest.fixture
def node_modules() -> Path:
    requested = os.environ.get("LAUREN_E2E_NODE_MODULES")
    directory = Path(requested).resolve() if requested else Path(__file__).parent / "socketio_js"
    missing = [name for name in ("uvicorn", "websockets") if importlib.util.find_spec(name) is None]
    if shutil.which("node") is None:
        missing.append("node")
    if not (directory / "node_modules" / "socket.io-client").is_dir():
        missing.append(f"socket.io-client (npm ci --prefix {directory})")
    if missing and requested:
        pytest.fail(f"LAUREN_E2E_NODE_MODULES is set, but these are missing: {', '.join(missing)}")
    if missing:
        pytest.skip(f"missing: {', '.join(missing)}")
    return directory


def _wait(condition: Callable[[], bool], what: str, output: Path) -> None:
    deadline = time.monotonic() + 60
    while not condition():
        if time.monotonic() > deadline:
            pytest.fail(f"{what} did not happen; output:\n{output.read_text(encoding='utf-8')}")
        time.sleep(0.05)


@contextmanager
def _script(node_modules: Path, code: str) -> Iterator[Path]:
    """The client script, next to the ``node_modules`` it requires from."""
    script = node_modules / f"lauren_e2e_client_{os.getpid()}.js"
    script.write_text(code, encoding="utf-8")
    try:
        yield script
    finally:
        script.unlink(missing_ok=True)


@contextmanager
def _server(
    tmp_path: Path, code: str, port: int, *arguments: str
) -> Iterator[tuple[subprocess.Popen[bytes], Path]]:
    """A server that accepts connections, and the file it prints to."""
    script, output = tmp_path / "serve.py", tmp_path / "server.log"
    script.write_text(code, encoding="utf-8")
    with output.open("ab") as out:
        server = subprocess.Popen(
            [sys.executable, str(script), str(port), *arguments],
            env={**os.environ, "PYTHONPATH": os.pathsep.join(sys.path)},
            stdout=out,
            stderr=out,
        )

    def listening() -> bool:
        with socket.socket() as probe:
            return server.poll() is not None or probe.connect_ex(("127.0.0.1", port)) == 0

    try:
        _wait(listening, "the start of the server", output)
        assert server.poll() is None, output.read_text(encoding="utf-8")
        yield server, output
    finally:
        if server.poll() is None:
            server.terminate()
            try:
                server.wait(timeout=10)
            except subprocess.TimeoutExpired:
                server.kill()
                server.wait()


def _outcome(
    node_modules: Path, tmp_path: Path, server_code: str, client_code: str, *arguments: str
) -> dict[str, Any]:
    """Run the client against the server for four seconds and return what it printed."""
    port = _free_port()
    with (
        _script(node_modules, client_code) as client_script,
        _server(tmp_path, server_code, port, *arguments),
    ):
        # 4 s is more than three times pingInterval + pingTimeout (1.2 s): without server PINGs the
        # client would have reported "ping timeout" long before.
        done = subprocess.run(
            ["node", str(client_script), str(port), "4000"],
            cwd=node_modules,
            capture_output=True,
            timeout=30,
            check=True,
        )
    outcome: dict[str, Any] = json.loads(done.stdout.decode("utf-8").strip().splitlines()[-1])
    return outcome


def test_the_official_client_stays_connected_and_exchanges_binary_data(
    node_modules: Path, tmp_path: Path
) -> None:
    outcome = _outcome(node_modules, tmp_path, SERVER, CLIENT)

    assert outcome["connected"] is True
    assert outcome["log"].count("connect") == 1
    assert "ack:amy" in outcome["log"]
    # A binary event with two attachments, answered by a binary event and a binary ack.
    assert "binary-push:f:0001feff,0708" in outcome["log"]
    assert "binary-ack:0001feff0708" in outcome["log"]
    # The server's calls, acknowledged with nothing, two values and a buffer; a late one timed out.
    assert 'quiz:{"none":null,"two":[3,"sum"],"binary":"ff0201"}' in outcome["log"]
    assert not any(entry.startswith("disconnect") for entry in outcome["log"])


def test_the_official_client_multiplexes_namespaces_over_one_connection(
    node_modules: Path, tmp_path: Path
) -> None:
    outcome = _outcome(node_modules, tmp_path, NAMESPACES_SERVER, NAMESPACES_CLIENT)

    assert outcome["opened"] == 1
    assert outcome["connected"] is True
    assert sorted(outcome["log"]) == [
        "admin:ack:/admin admin",
        "admin:refused:forbidden:1008",
        "kick:ack:/kick kick",
        "kick:disconnect:io server disconnect",
        "nope:refused:Invalid namespace:undefined",
        "root:ack:/ root",
    ]


def test_the_official_client_learns_why_its_arguments_were_refused(
    node_modules: Path, tmp_path: Path
) -> None:
    outcome = _outcome(node_modules, tmp_path, ARGUMENTS_SERVER, ARGUMENTS_CLIENT)

    def refused(answer: dict[str, Any]) -> list[tuple[Any, ...]]:
        assert answer["code"] == "websocket_validation_error"
        return [(*issue["loc"], issue["type"]) for issue in answer["detail"]["issues"]]

    good, bad_type, missing, with_note = outcome["answers"]
    assert good == "File a True None"
    assert bad_type["error"] == "validation error"
    assert refused(bad_type) == [("args", 0, "size", "int_parsing")]
    assert refused(missing) == [("args", 1, "missing")]
    assert with_note == "File a True note"
    # Every refusal is an ``error`` event too, for an emit without a callback the only sign of it.
    assert [refused(error) for error in outcome["errors"]] == [
        refused(bad_type),
        refused(missing),
        [("args", 0, "missing"), ("args", 1, "missing")],
    ]
    assert outcome["connected"] is True


@pytest.mark.skipif(sys.platform == "win32", reason="POSIX signals")
@pytest.mark.parametrize("namespaces", [["/"], ["/", "/admin"]], ids=["root-only", "namespaces"])
def test_the_official_client_reconnects_after_a_restart(
    node_modules: Path, tmp_path: Path, namespaces: list[str]
) -> None:
    port, printed = _free_port(), tmp_path / "client.log"

    def lines() -> list[str]:
        return printed.read_text(encoding="utf-8").splitlines()

    greetings = [f"hello {namespace} amy" for namespace in namespaces]
    goodbyes = [f"left {namespace} transport close" for namespace in namespaces]
    with _script(node_modules, RECONNECT_CLIENT) as script:
        with (
            _server(tmp_path, RECONNECT_SERVER, port, *namespaces) as (server, output),
            printed.open("wb") as out,
        ):
            command = ["node", str(script), str(port), *namespaces]
            client = subprocess.Popen(command, cwd=node_modules, stdout=out, stderr=out)
            try:
                _wait(lambda: len(lines()) >= len(greetings), "the first greeting", printed)
                server.send_signal(signal.SIGTERM)
                server.wait(timeout=30)
                _wait(lambda: len(lines()) >= 2 * len(greetings), "the end of the connection", printed)
                with _server(tmp_path, RECONNECT_SERVER, port, *namespaces):
                    assert client.wait(timeout=60) == 0
            finally:
                if client.poll() is None:
                    client.kill()
                    client.wait()

    seen, count = lines(), len(namespaces)
    assert sorted(seen[:count]) == greetings
    # Not "io server disconnect", after which the client would stay away.
    assert sorted(seen[count : 2 * count]) == goodbyes
    assert sorted(seen[2 * count :]) == greetings
    stopped = output.read_text(encoding="utf-8").splitlines()[:count]
    assert sorted(stopped) == [f"disconnect {namespace} 1012" for namespace in namespaces]


@pytest.mark.skipif(sys.platform == "win32", reason="POSIX signals")
@pytest.mark.parametrize("namespaces", [["/"], ["/admin", "/"]], ids=["root-only", "namespaces"])
def test_the_official_client_recovers_after_a_lost_connection_but_not_after_a_restart(
    node_modules: Path, tmp_path: Path, namespaces: list[str]
) -> None:
    port, printed, namespace = _free_port(), tmp_path / "client.log", namespaces[0]

    def lines() -> list[str]:
        return printed.read_text(encoding="utf-8").splitlines()

    with _script(node_modules, RECOVERY_CLIENT) as script:
        with _server(tmp_path, RECOVERY_SERVER, port, *namespaces) as (server, _), printed.open("wb") as out:
            client = subprocess.Popen(
                ["node", str(script), str(port), namespace], cwd=node_modules, stdout=out, stderr=out
            )
            try:
                _wait(lambda: "ready" in lines() or client.poll() is not None, "the recovery", printed)
                server.send_signal(signal.SIGTERM)
                server.wait(timeout=30)
                with _server(tmp_path, RECOVERY_SERVER, port, *namespaces):
                    assert client.wait(timeout=60) == 0
            finally:
                if client.poll() is None:
                    client.kill()
                    client.wait()

    # A room's messages and direct ones take different ways, so only their connection counts.
    stays: list[list[str]] = []
    for line in lines():
        if line.startswith("connect"):
            stays.append([])
        stays[-1].append(line)
    assert [sorted(stay) for stay in stays] == [
        ["connect 1 recovered false same id true", "name amy", f"news live {namespace}", "news welcome"],
        [
            "bytes 01ff",
            "connect 2 recovered true same id true",
            "name amy",
            f"news live {namespace}",
            f"news missed {namespace}",
            "ready",
        ],
        ["connect 3 recovered false same id false", "name amy", f"news live {namespace}", "news welcome"],
    ]


def test_the_official_client_recovers_on_another_worker(node_modules: Path, tmp_path: Path) -> None:
    helper, printed = Path(__file__).parent / "tcp_pubsub.py", tmp_path / "client.log"
    broker, *ports = (_free_port() for _ in range(3))
    for name in ("broker", "a", "b"):
        (tmp_path / name).mkdir()

    def lines() -> list[str]:
        return printed.read_text(encoding="utf-8").splitlines()

    def worker(name: str, port: int) -> Any:
        return _server(tmp_path / name, WORKER, port, name, str(broker), str(helper.parent))

    with (
        _script(node_modules, WORKERS_CLIENT) as script,
        _server(tmp_path / "broker", helper.read_text(encoding="utf-8"), broker),
        worker("a", ports[0]) as (first, first_log),
        worker("b", ports[1]) as (_, second_log),
        printed.open("wb") as out,
    ):
        command = ["node", str(script), *map(str, ports)]
        client = subprocess.Popen(command, cwd=node_modules, stdout=out, stderr=out)
        try:
            _wait(lambda: "ready" in lines() or client.poll() is not None, "the recovery", printed)
            first.kill()
            assert client.wait(timeout=60) == 0
        finally:
            if client.poll() is None:
                client.kill()
                client.wait()

    stays: list[list[str]] = []
    for line in lines():
        if line.startswith("connect"):
            stays.append([])
        stays[-1].append(line)
    assert [sorted(stay) for stay in stays] == [
        ["connect 1 recovered false same id true", "name amy", "news live on a"],
        [
            "bytes 01ff",
            "connect 2 recovered true same id true",
            "name amy",
            "news live on b",
            "news missed on a",
        ],
        [
            "bytes 01ff",
            "connect 3 recovered true same id true",
            "name amy",
            "news live on a",
            "news missed on b",
            "ready",
        ],
        ["connect 4 recovered false same id false", "name amy", "news live on b"],
    ]
    assert first_log.read_text(encoding="utf-8").splitlines() == ["connect a False", "connect a True"]
    assert second_log.read_text(encoding="utf-8").splitlines() == ["connect b True", "connect b False"]


def test_the_official_client_recovers_after_a_deploy(node_modules: Path, tmp_path: Path) -> None:
    """The server is stopped with SIGTERM; the next one starts when it has gone."""
    helper, printed = Path(__file__).parent / "tcp_pubsub.py", tmp_path / "client.log"
    broker, *ports = (_free_port() for _ in range(3))
    for name in ("broker", "a", "b"):
        (tmp_path / name).mkdir()

    def lines() -> list[str]:
        return printed.read_text(encoding="utf-8").splitlines()

    def worker(name: str, port: int) -> Any:
        return _server(tmp_path / name, WORKER, port, name, str(broker), str(helper.parent), "default")

    async def broadcast() -> None:
        channels = ChannelsModule.for_root(
            pubsub=lambda: TcpPubSub(broker), history={"*": HistoryConfig(size=50)}
        )

        @module(imports=[channels])
        class Publisher: ...

        app = LaurenFactory.create(Publisher)
        await app.startup()
        hub: Channels = await app.container.resolve(Channels)
        await hub.broadcast("news", "in between", event="news")
        await app.shutdown()

    with (
        _script(node_modules, DEPLOY_CLIENT) as script,
        _server(tmp_path / "broker", helper.read_text(encoding="utf-8"), broker),
        printed.open("wb") as out,
    ):
        client = None
        try:
            with worker("a", ports[0]) as (first, first_log):
                command = ["node", str(script), *map(str, ports)]
                client = subprocess.Popen(command, cwd=node_modules, stdout=out, stderr=out)
                _wait(lambda: "ready" in lines() or client.poll() is not None, "the connection", printed)
                first.terminate()
                first.wait(timeout=60)
            asyncio.run(broadcast())
            with worker("b", ports[1]) as (_, second_log):
                assert client.wait(timeout=60) == 0
        finally:
            if client is not None and client.poll() is None:
                client.kill()
                client.wait()

    printed_lines = lines()
    away = printed_lines.index("disconnect transport close")
    assert sorted(printed_lines[:away]) == [
        "connect 1 recovered false same id true",
        "name amy",
        "news live on a",
        "ready",
    ]
    assert printed_lines[away + 1] == "connect 2 recovered true same id true"
    news = [line for line in printed_lines[away:] if line.startswith("news")]
    assert news == ["news missed on a", "news in between", "news live on b"]
    assert {"bytes 01ff", "name amy"} <= set(printed_lines[away:])
    assert first_log.read_text(encoding="utf-8").splitlines() == ["connect a False"]
    assert second_log.read_text(encoding="utf-8").splitlines() == ["connect b True"]


@pytest.mark.parametrize("options", [[], ["channels"]], ids=["one-process", "channels"])
def test_the_official_client_receives_what_is_sent_to_a_group(
    node_modules: Path, tmp_path: Path, options: list[str]
) -> None:
    outcome = _outcome(node_modules, tmp_path, BROADCAST_SERVER, BROADCAST_CLIENT, *options)
    everybody = [
        ["news", 1, "01ff", None],
        ["message", {"event": "joined"}],
        ["message", "42 is the answer"],
        ["end"],
    ]
    assert outcome == {"root": everybody, "admin": [everybody[0], ["others"], *everybody[1:]]}
