"""A small networked ``PubSub`` for tests: one broker process sends every message to every worker.

``python tcp_pubsub.py PORT`` runs the broker. Not for production: no reconnecting, no filter.
"""

from __future__ import annotations

import asyncio
import sys
import uuid
from collections.abc import Sequence
from typing import Any

from lauren.channels import ChannelMessage

_LIMIT = 2**26


async def serve_broker(port: int = 0) -> asyncio.Server:
    """Relay each line to all connections, the sender's too, in one order."""
    connections: set[asyncio.StreamWriter] = set()

    async def relay(reader: asyncio.StreamReader, writer: asyncio.StreamWriter) -> None:
        connections.add(writer)
        try:
            while line := await reader.readline():
                for connection in tuple(connections):
                    connection.write(line)
        except ConnectionError:
            pass
        finally:
            connections.discard(writer)
            writer.close()

    return await asyncio.start_server(relay, "127.0.0.1", port, limit=_LIMIT)


class TcpSubscription:
    def __init__(self, node: TcpPubSub, topics: Sequence[str], patterns: Sequence[str]) -> None:
        self._node, self._topics = node, {*topics, *(p for p in patterns if not p.endswith("*"))}
        self._prefixes = tuple(p[:-1] for p in patterns if p.endswith("*"))
        self._queue: asyncio.Queue[ChannelMessage | None] = asyncio.Queue()
        self._closed = False

    def offer(self, message: ChannelMessage) -> None:
        if message.topic in self._topics or any(message.topic.startswith(p) for p in self._prefixes):
            self._queue.put_nowait(message)

    async def __aenter__(self) -> TcpSubscription:
        if not self._closed:
            self._node.subscriptions.add(self)
        return self

    async def __aexit__(self, *exc: object) -> None:
        await self.aclose()

    def __aiter__(self) -> TcpSubscription:
        return self

    async def __anext__(self) -> ChannelMessage:
        message = None if self._closed else await self._queue.get()
        if message is None:
            raise StopAsyncIteration
        return message

    async def add(self, *topics: str) -> None:
        # The broker sends everything, so a topic is active at once. A round trip as with a real one.
        self._topics.update(topics)
        await self._node.echo()

    async def remove(self, *topics: str) -> None:
        self._topics.difference_update(topics)

    async def aclose(self) -> None:
        self._closed = True
        self._node.subscriptions.discard(self)
        self._queue.put_nowait(None)


class TcpPubSub:
    def __init__(self, port: int) -> None:
        self.node_id = uuid.uuid4().hex
        self.subscriptions: set[TcpSubscription] = set()
        self._port = port
        self._accepted: dict[str, asyncio.Future[None]] = {}
        self._writer: Any = None

    async def start(self) -> None:
        reader, self._writer = await asyncio.open_connection("127.0.0.1", self._port, limit=_LIMIT)
        self._reading = asyncio.create_task(self._read(reader))

    async def _read(self, reader: asyncio.StreamReader) -> None:
        while line := await reader.readline():
            number, _, body = line.decode().rstrip("\n").partition(" ")
            if body:
                message = ChannelMessage.from_wire(body, id=number)
                for subscription in tuple(self.subscriptions):
                    subscription.offer(message)
            accepted = self._accepted.pop(number, None)
            if accepted is not None and not accepted.done():
                accepted.set_result(None)

    async def echo(self, body: bytes = b"") -> str:
        """Send ``body`` and wait until the broker has passed it on."""
        number = uuid.uuid4().hex
        accepted = self._accepted[number] = asyncio.get_running_loop().create_future()
        self._writer.write(number.encode() + b" " + body + b"\n")
        await accepted
        return number

    async def publish(self, message: ChannelMessage) -> str:
        return await self.echo(message.to_wire())

    def subscribe(self, *topics: str, patterns: Sequence[str] = ()) -> TcpSubscription:
        return TcpSubscription(self, topics, patterns)

    async def close(self) -> None:
        for subscription in tuple(self.subscriptions):
            await subscription.aclose()
        if self._writer is not None:
            self._reading.cancel()
            self._writer.close()


async def _main() -> None:
    async with await serve_broker(int(sys.argv[1])) as broker:
        await broker.serve_forever()


if __name__ == "__main__":
    asyncio.run(_main())
