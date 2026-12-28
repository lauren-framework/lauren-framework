"""A ``HistoryPubSub`` and a ``PresenceStore`` on Redis, for tests with several real workers.

``python redis_channels.py PORT`` serves an app on them, with ``REDIS_URL`` and ``TEST_PREFIX`` from the
environment. Not for production: a subscription buffers without a limit, and history has no age limit per message.
"""

from __future__ import annotations

import asyncio
import json
import os
import re
import sys
import uuid
from collections.abc import Sequence
from typing import Any

import redis.asyncio as redis

from lauren.channels import ChannelMessage, HistoryConfig, HistoryReplay, PresenceEntry

#: Append and publish in one step: subscriptions get the order of the history.
_PUBLISH_RETAINED = """
local id = redis.call('XADD', KEYS[1], 'MAXLEN', '=', ARGV[1], '*', 'm', ARGV[2])
redis.call('PEXPIRE', KEYS[1], ARGV[3])
redis.call('PUBLISH', KEYS[2], id .. ' ' .. ARGV[2])
return id
"""
_NOW = "local t = redis.call('TIME'); local now = t[1] * 1000 + math.floor(t[2] / 1000)\n"
_TRACK = (
    _NOW
    + """
redis.call('ZADD', KEYS[1], now + ARGV[2], ARGV[1])
redis.call('HSET', KEYS[1] .. ':n:' .. ARGV[1], ARGV[3], ARGV[4])
redis.call('HSET', KEYS[1] .. ':t:' .. ARGV[5], ARGV[6], ARGV[4])
"""
)
_UNTRACK = """
local node = KEYS[1] .. ':n:' .. ARGV[1]
redis.call('HDEL', node, ARGV[2])
redis.call('HDEL', KEYS[1] .. ':t:' .. ARGV[3], ARGV[4])
if redis.call('EXISTS', node) == 0 then redis.call('ZREM', KEYS[1], ARGV[1]) end
"""
_LIST = (
    _NOW
    + """
local found = {}
for _, raw in ipairs(redis.call('HVALS', KEYS[1] .. ':t:' .. ARGV[1])) do
  local deadline = redis.call('ZSCORE', KEYS[1], cjson.decode(raw).node_id)
  if deadline and tonumber(deadline) > now then found[#found + 1] = raw end
end
return found
"""
)
_TOUCH = (
    _NOW
    + """
if not redis.call('ZSCORE', KEYS[1], ARGV[1]) then return 0 end
redis.call('ZADD', KEYS[1], now + ARGV[2], ARGV[1])
return 1
"""
)
_EXPIRE = (
    _NOW
    + """
local gone = {}
for _, node in ipairs(redis.call('ZRANGEBYSCORE', KEYS[1], '-inf', now)) do
  for _, raw in ipairs(redis.call('HVALS', KEYS[1] .. ':n:' .. node)) do
    local entry = cjson.decode(raw)
    redis.call('HDEL', KEYS[1] .. ':t:' .. entry.topic, node .. ' ' .. entry.connection_id)
    gone[#gone + 1] = raw
  end
  redis.call('DEL', KEYS[1] .. ':n:' .. node)
  redis.call('ZREM', KEYS[1], node)
end
return gone
"""
)


class RedisSubscription:
    """One connection. A task reads it: what arrives goes to a queue, confirmations to those who wait."""

    def __init__(self, node: RedisPubSub, topics: Sequence[str], patterns: Sequence[str]) -> None:
        self._node = node
        self._topics = {*topics, *(p for p in patterns if not p.endswith("*"))}
        self._patterns = tuple(p for p in patterns if p.endswith("*"))
        self._active: dict[str, asyncio.Future[None]] = {}
        self._queue: asyncio.Queue[ChannelMessage | Exception | None] = asyncio.Queue()
        self._connection: Any = None
        self._reading: asyncio.Task[None] | None = None
        self._closed = False

    async def __aenter__(self) -> RedisSubscription:
        if self._connection is None:
            self._connection = self._node.client.pubsub()
            # A subscription without topics needs one to have something to read.
            channels, self._topics = {self._node.prefix, *self._topics}, set()
            await self._connection.subscribe(self._node.prefix)
            self._reading = asyncio.create_task(self._read())
            if self._patterns:
                escaped = [
                    re.sub(r"([*?\[\]\\])", r"\\\1", self._node.channel(p[:-1])) for p in self._patterns
                ]
                waiting = [self._confirmation(pattern + "*") for pattern in escaped]
                await self._connection.psubscribe(*(pattern + "*" for pattern in escaped))
                await asyncio.gather(*waiting)
            await self.add(*(channels - {self._node.prefix}))
        return self

    async def __aexit__(self, *exc: object) -> None:
        await self.aclose()

    def _confirmation(self, channel: str) -> asyncio.Future[None]:
        return self._active.setdefault(channel, asyncio.get_running_loop().create_future())

    async def _read(self) -> None:
        try:
            async for item in self._connection.listen():
                channel = item["channel"].decode()
                if item["type"] in ("subscribe", "psubscribe"):
                    if channel in self._active and not self._active[channel].done():
                        self._active[channel].set_result(None)
                elif item["type"] in ("message", "pmessage"):
                    if item["type"] == "pmessage" and self._node.topic(channel) in self._topics:
                        continue  # the exact subscription has it
                    message_id, _, body = item["data"].partition(b" ")
                    self._queue.put_nowait(ChannelMessage.from_wire(body, id=message_id.decode()))
        except Exception as exc:
            self._queue.put_nowait(exc)
            for waiting in self._active.values():
                if not waiting.done():
                    waiting.set_exception(ConnectionError("the subscription was lost"))

    def __aiter__(self) -> RedisSubscription:
        return self

    async def __anext__(self) -> ChannelMessage:
        item = None if self._closed else await self._queue.get()
        if item is None:
            raise StopAsyncIteration
        if isinstance(item, Exception):
            raise item
        return item

    async def add(self, *topics: str) -> None:
        new = [topic for topic in topics if topic not in self._topics]
        self._topics.update(new)
        waiting = [self._confirmation(self._node.channel(topic)) for topic in new]
        if new:
            await self._connection.subscribe(*(self._node.channel(topic) for topic in new))
            await asyncio.gather(*waiting)

    async def remove(self, *topics: str) -> None:
        known = [topic for topic in topics if topic in self._topics]
        self._topics.difference_update(known)
        for topic in known:
            self._active.pop(self._node.channel(topic), None)
        if known:
            await self._connection.unsubscribe(*(self._node.channel(topic) for topic in known))

    async def aclose(self) -> None:
        if not self._closed:
            self._closed = True
            self._queue.put_nowait(None)
            if self._reading is not None:
                self._reading.cancel()
                await asyncio.wait({self._reading})
                await self._connection.aclose()


class RedisPubSub:
    def __init__(self, url: str, prefix: str) -> None:
        self.node_id = uuid.uuid4().hex
        self.prefix = prefix
        self.client = redis.from_url(url)
        self._subscriptions: list[RedisSubscription] = []

    def channel(self, topic: str) -> str:
        return f"{self.prefix}:{topic}"

    def topic(self, channel: str) -> str:
        return channel.removeprefix(f"{self.prefix}:")

    async def start(self) -> None:
        await self.client.ping()

    async def close(self) -> None:
        for subscription in self._subscriptions:
            await subscription.aclose()
        await self.client.aclose()

    async def publish(self, message: ChannelMessage) -> str:
        message_id = uuid.uuid4().hex
        await self.client.publish(self.channel(message.topic), message_id.encode() + b" " + message.to_wire())
        return message_id

    async def publish_retained(self, message: ChannelMessage, history: HistoryConfig) -> str:
        channel = self.channel(message.topic)
        age = int((history.ttl or 86_400) * 1000)
        message_id = await self.client.eval(
            _PUBLISH_RETAINED, 2, f"{channel}:history", channel, history.size, message.to_wire(), age
        )
        return message_id.decode()

    async def replay(self, topic: str, after: str) -> HistoryReplay:
        if not re.fullmatch(r"[0-9]{1,15}-[0-9]{1,15}", after):
            return HistoryReplay(gap=True)
        found = await self.client.xrange(f"{self.channel(topic)}:history", min=after)
        if not found or found[0][0].decode() != after:
            return HistoryReplay(gap=True)
        return HistoryReplay(
            tuple(ChannelMessage.from_wire(entry[b"m"], id=key.decode()) for key, entry in found[1:])
        )

    def subscribe(self, *topics: str, patterns: Sequence[str] = ()) -> RedisSubscription:
        self._subscriptions = [s for s in self._subscriptions if not s._closed]
        self._subscriptions.append(RedisSubscription(self, topics, patterns))
        return self._subscriptions[-1]


class RedisPresence:
    def __init__(self, url: str, prefix: str) -> None:
        self._key = f"{prefix}:presence"
        self.client = redis.from_url(url)

    async def _run(self, script: str, *arguments: Any) -> Any:
        return await self.client.eval(script, 1, self._key, *arguments)

    async def close(self) -> None:
        await self.client.aclose()

    async def track(self, entry: PresenceEntry, ttl: float) -> None:
        fields = ("topic", "key", "meta", "ref", "node_id", "connection_id")
        raw = json.dumps({name: getattr(entry, name) for name in fields})
        connection = entry.connection_id
        await self._run(
            _TRACK,
            *(entry.node_id, int(ttl * 1000), f"{connection} {entry.topic}", raw),
            *(entry.topic, f"{entry.node_id} {connection}"),
        )

    async def untrack(self, topic: str, node_id: str, connection_id: str) -> None:
        await self._run(_UNTRACK, node_id, f"{connection_id} {topic}", topic, f"{node_id} {connection_id}")

    async def list(self, topic: str) -> Sequence[PresenceEntry]:
        return [PresenceEntry(**json.loads(raw)) for raw in await self._run(_LIST, topic)]

    async def touch_node(self, node_id: str, ttl: float) -> bool:
        return bool(await self._run(_TOUCH, node_id, int(ttl * 1000)))

    async def expire(self) -> Sequence[PresenceEntry]:
        return [PresenceEntry(**json.loads(raw)) for raw in await self._run(_EXPIRE)]


def build(url: str, prefix: str) -> Any:
    from lauren import (
        EventStream,
        LaurenFactory,
        Path,
        Request,
        WebSocket,
        controller,
        get,
        last_event_id,
        module,
        on_connect,
        post,
        ws_controller,
    )
    from lauren.channels import Channels, ChannelsModule, PresenceConfig

    @controller("/")
    class Api:
        def __init__(self, channels: Channels) -> None:
            self.channels = channels

        @get("/ready")
        async def ready(self) -> dict[str, Any]:
            return {"pid": os.getpid()}

        @get("/events")
        async def events(self, request: Request) -> EventStream:
            return EventStream(self.channels.stream("room:1", last_event_id=last_event_id(request.headers)))

        @get("/count")
        async def count(self) -> dict[str, Any]:
            return {"count": self.channels.local_count("room:1")}

        @get("/who")
        async def who(self) -> dict[str, Any]:
            return {"names": sorted(await self.channels.presence.list("lobby"))}

        @post("/burst/{name}")
        async def burst(self, name: Path[str]) -> dict[str, Any]:
            """Eight tasks with 25 messages each."""

            async def talk(task: int) -> None:
                for n in range(25):
                    await self.channels.broadcast("room:1", f"{name}.{task}.{n}")

            await asyncio.gather(*(talk(task) for task in range(8)))
            return {}

    @ws_controller("/ws")
    class Lobby:
        def __init__(self, channels: Channels) -> None:
            self.channels = channels

        @on_connect
        async def joined(self, ws: WebSocket) -> None:
            await self.channels.join(ws, "lobby")
            await self.channels.presence.track(ws, "lobby", key=ws.query_string.decode())

    channels = ChannelsModule.for_root(
        pubsub=lambda: RedisPubSub(url, prefix),
        presence=PresenceConfig(ttl=1.5, store=lambda: RedisPresence(url, prefix)),
        history={"room:*": HistoryConfig(size=2_000)},
        stream_buffer=2_000,
    )

    @module(imports=[channels], controllers=[Api, Lobby])
    class AppModule: ...

    return LaurenFactory.create(AppModule)


if __name__ == "__main__":
    import uvicorn

    app = build(os.environ["REDIS_URL"], os.environ["TEST_PREFIX"])
    uvicorn.run(app, host="127.0.0.1", port=int(sys.argv[1]), log_level="warning")
