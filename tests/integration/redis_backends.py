"""``PubSub``, history and ``Store`` on a real Redis, for tests.

Not for production: a subscription ends with its connection, as the protocol asks, and nothing here
is tuned. Keys start with ``prefix`` and expire.
"""

from __future__ import annotations

import asyncio
import uuid
from collections.abc import Sequence
from typing import Any

import redis.asyncio as redis
from redis.asyncio.retry import Retry
from redis.backoff import NoBackoff

from lauren.channels import ChannelMessage, HistoryConfig, HistoryReplay
from lauren.stores import PrefixedStore

#: Seconds after which keys go away by themselves, whatever a test left behind.
_KEEP = 600

# An id is "epoch-number". The epoch is lost together with the history, for example when Redis
# restarts without persistence: then every older id is a gap instead of a wrong place.
_RETAIN = """
local epoch = redis.call('HGET', KEYS[1], 'epoch')
if not epoch then
  epoch = ARGV[4]
  redis.call('HSET', KEYS[1], 'epoch', epoch, 'last', 0, 'evicted', 0)
end
local number = redis.call('HINCRBY', KEYS[1], 'last', 1)
redis.call('RPUSH', KEYS[2], number .. ' ' .. ARGV[1])
while redis.call('LLEN', KEYS[2]) > tonumber(ARGV[2]) do
  redis.call('LPOP', KEYS[2])
  redis.call('HINCRBY', KEYS[1], 'evicted', 1)
end
redis.call('EXPIRE', KEYS[1], ARGV[3])
redis.call('EXPIRE', KEYS[2], ARGV[3])
local id = epoch .. '-' .. number
redis.call('PUBLISH', KEYS[3], id .. ' ' .. ARGV[1])
return id
"""

_DELETE_IF_EQUAL = """
if redis.call('GET', KEYS[1]) == ARGV[1] then return redis.call('DEL', KEYS[1]) end
return 0
"""

_INCR = """
local new = redis.call('EXISTS', KEYS[1]) == 0
redis.call('INCRBY', KEYS[1], ARGV[1])
if new and ARGV[2] ~= '' then redis.call('PEXPIRE', KEYS[1], ARGV[2]) end
return redis.call('GET', KEYS[1])  -- as text: Lua's floats are exact up to 2^53 only
"""


def connect(url: str) -> Any:
    """A client that fails at once: redis-py would connect again and hide that messages are missing.

    Commands wait for a free connection, as many of them may come at the same time.
    """
    pool = redis.BlockingConnectionPool.from_url(
        url, retry=Retry(NoBackoff(), 0), socket_connect_timeout=5, max_connections=50, timeout=None
    )
    return redis.Redis.from_pool(pool)


class RedisSubscription:
    def __init__(self, node: RedisPubSub, topics: Sequence[str], patterns: Sequence[str]) -> None:
        self._node = node
        self._topics, self._patterns = set(topics), tuple(patterns)
        self._queue: asyncio.Queue[ChannelMessage | Exception | None] = asyncio.Queue()
        self._pending: dict[bytes, list[asyncio.Future[None]]] = {}
        self._writing = asyncio.Lock()
        self._reader: asyncio.Task[None] | None = None
        self._ended = False

    async def __aenter__(self) -> RedisSubscription:
        self._pubsub = self._node.client.pubsub()
        await self._pubsub.connect()
        self._reader = asyncio.create_task(self._read())
        self._node.subscriptions.add(self)
        # Quote what is special in a Redis pattern; the last character is the "*".
        prefix = self._node.prefix
        patterns = [
            "".join(f"\\{c}" if c in "*?[]\\" else c for c in prefix + p[:-1]) + "*" for p in self._patterns
        ]
        await self._command("SUBSCRIBE", [prefix + topic for topic in self._topics])
        await self._command("PSUBSCRIBE", patterns)
        return self

    async def __aexit__(self, *exc: object) -> None:
        await self.aclose()

    def __aiter__(self) -> RedisSubscription:
        return self

    async def __anext__(self) -> ChannelMessage:
        item = await self._queue.get()
        if item is None or isinstance(item, Exception):
            self._queue.put_nowait(item)  # for the next call
            if item is None:
                raise StopAsyncIteration
            raise item
        return item

    async def _command(self, name: str, channels: list[str]) -> None:
        """Send a command and wait until Redis has confirmed it."""
        if not channels:
            return
        if self._ended:
            raise ConnectionError("the subscription has ended")
        waiting = []
        for channel in channels:
            future = asyncio.get_running_loop().create_future()
            self._pending.setdefault(name.lower().encode() + b" " + channel.encode(), []).append(future)
            waiting.append(future)
        async with self._writing:
            await self._pubsub.execute_command(name, *channels)
        await asyncio.gather(*waiting)

    async def _read(self) -> None:
        end: Exception | None = None
        prefix = len(self._node.prefix)
        try:
            while True:
                kind, *rest = await self._pubsub.parse_response(block=True)
                if kind == b"message" or kind == b"pmessage":
                    topic, body = rest[-2].decode()[prefix:], rest[-1]
                    if kind == b"pmessage" and not self._first(topic, rest[0]):
                        continue
                    number, _, raw = body.partition(b" ")
                    self._queue.put_nowait(ChannelMessage.from_wire(raw, id=number.decode()))
                else:
                    for future in self._pending.pop(kind + b" " + rest[0], []):
                        if not future.done():
                            future.set_result(None)
        except Exception as exc:
            end = exc
        finally:
            self._ended = True
            self._queue.put_nowait(end)
            for futures in self._pending.values():
                for future in futures:
                    if not future.done():
                        future.set_exception(ConnectionError("the subscription has ended"))

    def _first(self, topic: str, pattern: bytes) -> bool:
        """Redis sends a message once for every subscription that matches it; one is enough."""
        if topic in self._topics:
            return False
        matching = [p for p in self._patterns if topic.startswith(p[:-1])]
        plain = pattern.replace(b"\\", b"").decode()[len(self._node.prefix) :]
        return bool(matching) and matching[0] == plain

    async def add(self, *topics: str) -> None:
        new = [topic for topic in topics if topic not in self._topics]
        self._topics.update(new)
        await self._command("SUBSCRIBE", [self._node.prefix + topic for topic in new])

    async def remove(self, *topics: str) -> None:
        self._topics.difference_update(topics)
        await self._command("UNSUBSCRIBE", [self._node.prefix + topic for topic in topics])

    async def aclose(self) -> None:
        self._node.subscriptions.discard(self)
        if self._reader is not None:
            self._reader.cancel()
            await asyncio.gather(self._reader, return_exceptions=True)
            await self._pubsub.aclose()


class RedisPubSub:
    def __init__(self, url: str, prefix: str) -> None:
        self.node_id = uuid.uuid4().hex
        self.prefix = prefix + "ch:"
        self.subscriptions: set[RedisSubscription] = set()
        self._url, self._keys = url, prefix + "hist:"

    async def start(self) -> None:
        self.client = connect(self._url)
        await self.client.ping()

    async def close(self) -> None:
        for subscription in tuple(self.subscriptions):
            await subscription.aclose()
        await self.client.aclose()

    async def publish(self, message: ChannelMessage) -> str:
        number = uuid.uuid4().hex
        await self.client.publish(self.prefix + message.topic, number.encode() + b" " + message.to_wire())
        return number

    async def publish_retained(self, message: ChannelMessage, history: HistoryConfig) -> str:
        head, items = self._history(message.topic)
        keep = _KEEP if history.ttl is None else max(1, int(history.ttl))
        number = await self.client.eval(
            _RETAIN,
            3,
            *(head, items, self.prefix + message.topic),
            *(message.to_wire(), history.size, keep, uuid.uuid4().hex[:12]),
        )
        return str(number.decode())

    async def replay(self, topic: str, after: str) -> HistoryReplay:
        head, items = self._history(topic)
        async with self.client.pipeline(transaction=True) as pipe:
            pipe.hgetall(head)
            pipe.lrange(items, 0, -1)
            found, kept = await pipe.execute()
        epoch, _, digits = after.rpartition("-")
        if not found or epoch != found[b"epoch"].decode() or not digits.isdecimal() or len(digits) > 18:
            return HistoryReplay(gap=True)
        if not int(found[b"evicted"]) <= int(digits) <= int(found[b"last"]):
            return HistoryReplay(gap=True)
        messages = []
        for item in kept:
            number, _, raw = item.partition(b" ")
            if int(number) > int(digits):
                messages.append(ChannelMessage.from_wire(raw, id=f"{epoch}-{number.decode()}"))
        return HistoryReplay(tuple(messages))

    def _history(self, topic: str) -> tuple[str, str]:
        return f"{self._keys}{topic}:head", f"{self._keys}{topic}:items"

    def subscribe(self, *topics: str, patterns: Sequence[str] = ()) -> RedisSubscription:
        return RedisSubscription(self, topics, patterns)


def _ms(ttl: float | None) -> int | None:
    if ttl is None:
        return None
    if not 0 < ttl < float("inf"):
        raise ValueError("ttl must be a finite number > 0")
    return max(1, int(min(ttl * 1000, 2**53)))  # Redis refuses times near 2^63 ms


def _bytes(value: bytes) -> bytes:
    if not isinstance(value, (bytes, bytearray, memoryview)):
        raise TypeError(f"store values must be bytes; got {type(value).__name__}")
    return bytes(value)


class RedisStore:
    def __init__(self, url: str, prefix: str) -> None:
        self._url, self._prefix = url, prefix + "kv:"
        self.client = connect(url)

    async def aclose(self) -> None:
        await self.client.aclose()

    def _key(self, key: str) -> str:
        return self._prefix + key

    async def get(self, key: str) -> bytes | None:
        value: bytes | None = await self.client.get(self._key(key))
        return value

    async def set(self, key: str, value: bytes, *, ttl: float | None = None) -> None:
        await self.client.set(self._key(key), _bytes(value), px=_ms(ttl))

    async def delete(self, *keys: str) -> int:
        return int(await self.client.delete(*map(self._key, keys))) if keys else 0

    async def exists(self, key: str) -> bool:
        return bool(await self.client.exists(self._key(key)))

    async def expire(self, key: str, ttl: float) -> bool:
        return bool(await self.client.pexpire(self._key(key), _ms(ttl)))

    async def ttl(self, key: str) -> float | None:
        left = await self.client.pttl(self._key(key))
        return None if left < 0 else left / 1000

    async def incr(self, key: str, amount: int = 1, *, ttl: float | None = None) -> int:
        if isinstance(amount, bool) or not isinstance(amount, int):
            raise TypeError(f"amount must be an int; got {amount!r}")
        try:
            return int(await self.client.eval(_INCR, 1, self._key(key), amount, _ms(ttl) or ""))
        except redis.ResponseError as exc:
            raise ValueError(f"the value at {key!r} is not an integer") from exc

    async def set_if_absent(self, key: str, value: bytes, *, ttl: float | None = None) -> bool:
        return bool(await self.client.set(self._key(key), _bytes(value), nx=True, px=_ms(ttl)))

    async def delete_if_equal(self, key: str, expected: bytes) -> bool:
        return bool(await self.client.eval(_DELETE_IF_EQUAL, 1, self._key(key), _bytes(expected)))

    def namespace(self, prefix: str) -> PrefixedStore:
        return PrefixedStore(self, prefix)
