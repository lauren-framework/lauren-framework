"""Socket.IO recovery over a real Redis, between server processes.

Runs when ``REDIS_URL`` is set, as it is in CI. Keys use a random prefix and expire. A worker can
reach Redis through a proxy in this process, so that its connection can fail while Redis runs on.
"""

from __future__ import annotations

import asyncio
import json
import math
import os
import re
import signal
import socket
import sys
import time
import uuid
from collections.abc import AsyncIterator
from contextlib import asynccontextmanager
from pathlib import Path
from typing import Any
from urllib.parse import urlsplit

import httpx
import pytest

REDIS_URL = os.environ.get("REDIS_URL", "")

pytestmark = pytest.mark.skipif(not REDIS_URL, reason="REDIS_URL is not set")

pytest.importorskip("redis")
pytest.importorskip("uvicorn")
pytest.importorskip("wsproto")

from wsproto import ConnectionType, WSConnection  # noqa: E402
from wsproto.events import AcceptConnection, CloseConnection, Ping, Request, TextMessage  # noqa: E402

from lauren import LaurenFactory, module  # noqa: E402
from lauren.channels import Channels, ChannelsModule, HistoryConfig  # noqa: E402
from lauren.testing.channels_contract import (  # noqa: E402
    HISTORY_CONTRACT_CHECKS,
    ORDER_CONTRACT_CHECKS,
    PUBSUB_CONTRACT_CHECKS,
    run_pubsub_contract,
)
from lauren.testing.store_contract import STORE_CONTRACT_CHECKS, run_store_contract  # noqa: E402

from .redis_backends import RedisPubSub, RedisStore, connect  # noqa: E402

SAVE_TIMEOUT = 5.0

WORKER = f"""
import sys

import uvicorn

from lauren import LaurenFactory, controller, get, module
from lauren.channels import Channels, ChannelsModule, HistoryConfig
from lauren.socketio import SocketIOConnection, SocketIORecovery, on_socketio_event, socketio_controller
from lauren.stores import StoresModule

port, helpers, url, prefix, ask_timeout = sys.argv[1:]
sys.path.append(helpers)
from redis_backends import RedisPubSub, RedisStore


@socketio_controller(
    "/sio/",
    recovery=SocketIORecovery(
        shared=True, store="default", save_timeout={SAVE_TIMEOUT}, ask_timeout=float(ask_timeout)
    ),
)
class Gateway:
    def __init__(self, channels: Channels) -> None:
        self.channels = channels

    @on_socketio_event("connect")
    async def hello(self, conn: SocketIOConnection) -> None:
        if not conn.recovered:
            conn.websocket.state.set("name", conn.auth["name"])
            for room in conn.auth["rooms"]:
                await self.channels.join(conn, room)
        await conn.emit("hello", [conn.recovered, conn.websocket.state.get("name")])


@controller("")
class Api:
    def __init__(self, channels: Channels) -> None:
        self.channels = channels

    @get("/say/{{room}}/{{n}}")
    async def say(self, room: str, n: int) -> dict:
        await self.channels.broadcast(room, n, event="news")
        return {{}}


@module(
    controllers=[Gateway, Api],
    imports=[
        ChannelsModule.for_root(pubsub=lambda: RedisPubSub(url, prefix), history={{"*": HistoryConfig(size=500)}}),
        StoresModule.for_root(default=lambda: RedisStore(url, prefix)),
    ],
)
class AppModule: ...


uvicorn.run(LaurenFactory.create(AppModule), port=int(port), ws="wsproto", log_level="warning")
"""


@pytest.fixture
async def prefix() -> AsyncIterator[str]:
    name = f"test-{uuid.uuid4().hex}:"
    yield name
    client = connect(REDIS_URL)
    if keys := [key async for key in client.scan_iter(match=name + "*", count=1000)]:
        await client.delete(*keys)
    await client.aclose()


@pytest.mark.parametrize("check", PUBSUB_CONTRACT_CHECKS + ORDER_CONTRACT_CHECKS + HISTORY_CONTRACT_CHECKS)
async def test_pubsub_contract(check: str, prefix: str) -> None:
    await run_pubsub_contract(lambda n: [RedisPubSub(REDIS_URL, prefix) for _ in range(n)], checks=[check])


@pytest.mark.parametrize("check", STORE_CONTRACT_CHECKS)
async def test_store_contract(check: str, prefix: str) -> None:
    stores: list[RedisStore] = []

    def make() -> RedisStore:
        stores.append(RedisStore(REDIS_URL, f"{prefix}{len(stores)}:"))
        return stores[-1]

    await run_store_contract(make, checks=[check], concurrency=100)
    for store in stores:
        await store.aclose()


class Proxy:
    """Stands between one worker and Redis."""

    #: How often ``SET`` may pass before the connection fails, and how it fails.
    sets, then = math.inf, "cut"

    async def start(self) -> Proxy:
        self._streams: set[asyncio.StreamWriter] = set()
        self._flowing = asyncio.Event()
        self._flowing.set()
        self.server = await asyncio.start_server(self._serve, "127.0.0.1", 0)
        self.port = self.server.sockets[0].getsockname()[1]
        self.url = urlsplit(REDIS_URL)._replace(netloc=f"127.0.0.1:{self.port}").geturl()
        return self

    async def _serve(self, reader: asyncio.StreamReader, writer: asyncio.StreamWriter) -> None:
        there = urlsplit(REDIS_URL)
        try:
            up_reader, up_writer = await asyncio.open_connection(there.hostname, there.port or 6379)
        except OSError:
            writer.close()
            return
        self._streams |= {writer, up_writer}
        await asyncio.gather(self._copy(reader, up_writer), self._copy(up_reader, writer))

    async def _copy(self, reader: asyncio.StreamReader, writer: asyncio.StreamWriter) -> None:
        try:
            while data := await reader.read(65536):
                await self._flowing.wait()
                writer.write(data)
                self.sets -= data.upper().count(b"\r\nSET\r\n")
                if self.sets <= 0:
                    self.sets = math.inf
                    await writer.drain()
                    self.fail(self.then)
                await writer.drain()
        except OSError:
            pass
        finally:
            writer.close()

    def fail(self, how: str) -> None:
        """``cut``: connections break and new ones are refused; ``stall``: nothing gets through."""
        if how == "stall":
            self._flowing.clear()
            return
        self.server.close()
        for writer in self._streams:
            writer.transport.abort()

    async def recover(self) -> None:
        self.server = await asyncio.start_server(self._serve, "127.0.0.1", self.port)

    async def stop(self) -> None:
        self._flowing.set()
        self.fail("cut")


class Client:
    """A Socket.IO client that remembers what the official one does."""

    def __init__(self, name: str, *rooms: str) -> None:
        self.auth: dict[str, Any] = {"name": name, "rooms": rooms}
        self.news: list[int] = []
        #: ``[recovered, name]`` for each connection.
        self.hellos: list[Any] = []

    async def connect(self, port: int) -> None:
        self._reader, self._writer = await asyncio.open_connection("127.0.0.1", port)
        self._ws = WSConnection(ConnectionType.CLIENT)
        self._send(Request(host="localhost", target="/sio/?EIO=4&transport=websocket"))
        self.task = asyncio.create_task(self._read())
        async with asyncio.timeout(30):
            stays = len(self.hellos)
            while len(self.hellos) == stays:
                assert not self.task.done(), "the server closed the connection"
                await asyncio.sleep(0.01)

    def _send(self, event: Any) -> None:
        self._writer.write(self._ws.send(event))

    async def _read(self) -> None:
        text = ""
        try:
            while data := await self._reader.read(65536):
                self._ws.receive_data(data)
                for event in self._ws.events():
                    if isinstance(event, AcceptConnection):
                        self._send(TextMessage("40" + json.dumps(self.auth)))
                    elif isinstance(event, TextMessage):
                        text += event.data
                        if event.message_finished:
                            self._take(text)
                            text = ""
                    elif isinstance(event, Ping):
                        self._send(event.response())
                    elif isinstance(event, CloseConnection):
                        return
        except OSError:
            pass
        finally:
            self._writer.close()

    def _take(self, text: str) -> None:
        if text == "2":
            self._send(TextMessage("3"))
        elif text.startswith("40"):
            self.auth["pid"] = json.loads(text[2:])["pid"]
        elif text.startswith("42"):
            name, value, self.auth["offset"] = json.loads(text[2:])
            (self.news if name == "news" else self.hellos).append(value)

    async def got(self, count: int) -> None:
        async with asyncio.timeout(30):
            while len(self.news) < count:
                await asyncio.sleep(0.01)


class Worker:
    def __init__(self, process: asyncio.subprocess.Process, port: int, log: Path) -> None:
        self.process, self.port, self._log = process, port, log

    @property
    def warnings(self) -> list[str]:
        """What Lauren had to say about recovery."""
        return re.findall(r"^Socket\.IO recovery: .*$", self._log.read_text(encoding="utf-8"), re.MULTILINE)

    async def say(self, room: str, n: int) -> None:
        async with httpx.AsyncClient(timeout=30) as client:
            (await client.get(f"http://127.0.0.1:{self.port}/say/{room}/{n}")).raise_for_status()

    async def stop(self) -> float:
        """SIGTERM; how long it took."""
        start = time.monotonic()
        self.process.send_signal(signal.SIGTERM)
        async with asyncio.timeout(60):
            await self.process.wait()
        return time.monotonic() - start


@asynccontextmanager
async def running(
    tmp_path: Path, prefix: str, *urls: str, ask_timeout: float = 1.0
) -> AsyncIterator[list[Worker]]:
    workers: list[Worker] = []
    try:
        for n, url in enumerate(urls):
            with socket.socket() as probe:
                probe.bind(("127.0.0.1", 0))
                port = probe.getsockname()[1]
            log = tmp_path / f"worker{n}.log"
            with log.open("wb") as out:
                process = await asyncio.create_subprocess_exec(
                    *(
                        sys.executable,
                        "-c",
                        WORKER,
                        str(port),
                        str(Path(__file__).parent),
                        url,
                        prefix,
                        str(ask_timeout),
                    ),
                    env={**os.environ, "PYTHONPATH": os.pathsep.join(sys.path)},
                    stdout=out,
                    stderr=out,
                )
            workers.append(Worker(process, port, log))
        for worker in workers:
            async with asyncio.timeout(60):
                while True:
                    try:
                        (await asyncio.open_connection("127.0.0.1", worker.port))[1].close()
                        break
                    except OSError:
                        assert worker.process.returncode is None, worker._log.read_text(encoding="utf-8")
                        await asyncio.sleep(0.05)
        yield workers
    finally:
        for worker in workers:
            if worker.process.returncode is None:
                worker.process.kill()
                await worker.process.wait()


@asynccontextmanager
async def publisher(prefix: str) -> AsyncIterator[Any]:
    """An app without a Socket.IO gateway that broadcasts to the rooms of the workers."""
    history = {"*": HistoryConfig(size=500)}

    @module(imports=[ChannelsModule.for_root(pubsub=RedisPubSub(REDIS_URL, prefix), history=history)])
    class Publisher: ...

    app = LaurenFactory.create(Publisher)
    await app.startup()
    channels: Any = await app.container.resolve(Channels)

    async def say(room: str, n: int) -> None:
        await channels.broadcast(room, n, event="news")

    try:
        yield say
    finally:
        await app.shutdown()


@pytest.mark.parametrize("by", ["the other worker", "an app without a gateway"])
async def test_clients_come_back_after_a_deploy(tmp_path: Path, prefix: str, by: str) -> None:
    """Somebody broadcasts all the time: before, during and after the shutdown."""
    async with running(tmp_path, prefix, REDIS_URL, REDIS_URL) as (old, new), publisher(prefix) as other:
        say = new.say if by == "the other worker" else other
        clients = [Client(f"user{n}", "all", f"room{n}") for n in range(10)]
        for client in clients:
            await client.connect(old.port)
        said, talking = 0, True

        async def talk() -> None:
            nonlocal said
            while talking:
                await say("all", said)
                said += 1
                await asyncio.sleep(0.01)  # not more than the history keeps

        speaker = asyncio.create_task(talk())
        await clients[0].got(5)
        await old.stop()
        assert old.process.returncode in (0, -signal.SIGTERM) and old.warnings == []
        for n in range(10):
            await say(f"room{n}", -1 - n)  # nobody listens to these rooms now
        await asyncio.gather(*(client.connect(new.port) for client in clients))
        await asyncio.sleep(0.2)
        talking = False
        await speaker
        for n, client in enumerate(clients):
            await client.got(said + 1)
            assert client.hellos == [[False, f"user{n}"], [True, f"user{n}"]]
            assert [value for value in client.news if value >= 0] == list(range(said))
            assert client.news.count(-1 - n) == 1 and len(client.news) == said + 1

        # Everything was taken out of the store.
        redis = connect(REDIS_URL)
        assert [key async for key in redis.scan_iter(match=f"{prefix}kv:*")] == []
        await redis.aclose()


@pytest.mark.parametrize("how", ["cut", "stall"])
async def test_redis_is_out_of_reach_during_the_save(tmp_path: Path, prefix: str, how: str) -> None:
    proxy = await Proxy().start()
    async with running(tmp_path, prefix, proxy.url, REDIS_URL) as (old, new):
        client = Client("amy", "all")
        await client.connect(old.port)
        await new.say("all", 1)
        await client.got(1)
        proxy.fail(how)
        took = await old.stop()
        # The limit for saving, one second to give up, and what else a shutdown waits for.
        assert took < SAVE_TIMEOUT + 15
        assert [w for w in old.warnings if "saved 0 of 1" in w] and len(old.warnings) == 1
        await new.say("all", 2)
        await client.connect(new.port)
        assert client.hellos[-1] == [False, "amy"]
        await new.say("all", 3)
        await client.got(2)
        assert client.news == [1, 3]
    await proxy.stop()


@pytest.mark.parametrize("how", ["cut", "stall"])
async def test_redis_goes_away_in_the_middle_of_the_save(tmp_path: Path, prefix: str, how: str) -> None:
    """Some clients are saved and some are not; none of them comes back with a gap."""
    proxy = await Proxy().start()
    # A client whose store calls take longer than ``ask_timeout`` twice connects as new, and its entry
    # stays in the store. With the default of one second that happens on a busy machine.
    async with running(tmp_path, prefix, proxy.url, REDIS_URL, ask_timeout=5.0) as (old, new):
        clients = [Client(f"user{n}", "all", f"room{n}") for n in range(150)]
        for client in clients:
            await client.connect(old.port)
        await new.say("all", 0)
        await asyncio.gather(*(client.got(1) for client in clients))
        redis = connect(REDIS_URL)

        async def saved() -> int:
            return len([key async for key in redis.scan_iter(match=f"{prefix}kv:*", count=1000)])

        proxy.sets, proxy.then = 50, how
        await old.stop()
        entries = await saved()
        await new.say("all", 1)
        # Together: one that is not saved waits for an answer from the old worker first.
        await asyncio.gather(*(client.connect(new.port) for client in clients))
        await new.say("all", 2)
        for client in clients:
            await client.got(3 if client.hellos[-1][0] else 2)
        assert 0 < sum(client.hellos[-1][0] for client in clients) == entries < 150
        for client in clients:
            assert client.news == ([0, 1, 2] if client.hellos[-1][0] else [0, 2])
        assert len(old.warnings) == 1 and "of 150 clients" in old.warnings[0]
        await redis.aclose()
    await proxy.stop()


async def test_redis_forgets_everything_before_the_client_is_back(tmp_path: Path, prefix: str) -> None:
    """As when it restarts without persistence."""
    async with running(tmp_path, prefix, REDIS_URL, REDIS_URL) as (old, new):
        lost, kept = Client("amy", "all"), Client("bob", "other")
        await lost.connect(old.port)
        await kept.connect(old.port)
        await old.stop()
        redis = connect(REDIS_URL)
        keys = [key async for key in redis.scan_iter(match=f"{prefix}hist:all:*")]
        assert keys
        await redis.delete(*keys)  # the history of one room: the client's entry is still there
        await new.say("all", 1)  # with a new epoch, which is not mistaken for the old one
        await asyncio.gather(lost.connect(new.port), kept.connect(new.port))
        assert lost.hellos[-1] == [False, "amy"] and lost.news == []
        assert kept.hellos[-1] == [True, "bob"]
        await redis.aclose()


async def test_the_connection_to_redis_breaks_and_comes_back(tmp_path: Path, prefix: str) -> None:
    """The worker reconnects by itself, and can then save its clients again."""
    proxy = await Proxy().start()
    async with running(tmp_path, prefix, proxy.url, REDIS_URL) as (old, new):
        client = Client("amy", "all")
        await client.connect(old.port)
        proxy.fail("cut")
        await asyncio.sleep(0.2)
        await proxy.recover()
        async with asyncio.timeout(30):
            n = 0
            while not client.news:  # what is sent before it has reconnected is lost, as documented
                n += 1
                await new.say("all", n)
                await asyncio.sleep(0.1)
        await old.stop()
        assert old.warnings == []
        await new.say("all", n + 1)
        await client.connect(new.port)
        assert client.hellos[-1] == [True, "amy"]
        await client.got(2)
        assert client.news == [n, n + 1]
    await proxy.stop()
