"""Redis-backed rate-limit store, shared by every worker of an application.

Needs the ``redis`` extra (``redis>=5``) and a Redis 5.0 or later server.
"""

from __future__ import annotations

import math
from typing import Any

# One script call is atomic in Redis. The server's own clock is used, so workers whose
# clocks disagree still agree on the bucket. The key expires once the bucket is full
# again: from then on an absent bucket means exactly the same.
_CONSUME = """
local capacity = tonumber(ARGV[1])
local refill = tonumber(ARGV[2])
local time = redis.call('TIME')
local now = tonumber(time[1]) + tonumber(time[2]) / 1000000

local bucket = redis.call('HMGET', KEYS[1], 'tokens', 'ts')
local tokens = tonumber(bucket[1]) or capacity
local ts = tonumber(bucket[2]) or now
tokens = math.min(capacity, tokens + math.max(0, now - ts) * refill)

local allowed = 0
if tokens >= 1 then
    tokens = tokens - 1
    allowed = 1
end

redis.call('HSET', KEYS[1], 'tokens', string.format('%.17g', tokens))
redis.call('HSET', KEYS[1], 'ts', string.format('%.17g', now))
redis.call('PEXPIRE', KEYS[1], math.ceil((capacity - tokens) / refill * 1000) + 1000)
return {allowed, string.format('%.17g', tokens)}
"""


class RedisRateLimitStore:
    """A :class:`~lauren.middlewares.RateLimitStore` on a ``redis.asyncio`` client.

    Parameters
    ----------
    client:
        A ``redis.asyncio.Redis`` instance (or a compatible one). You own it: configure
        its timeouts, and close it on shutdown.
    key_prefix:
        Put in front of every key.
    """

    def __init__(self, client: Any, *, key_prefix: str = "rl:") -> None:
        self._client = client
        self._prefix = key_prefix
        # EVALSHA, loading the script again when the server does not know it.
        self._consume = client.register_script(_CONSUME)

    @classmethod
    def from_url(cls, url: str, *, key_prefix: str = "rl:", **options: Any) -> RedisRateLimitStore:
        """Create the client too; ``options`` go to its connection pool and the connections.

        With all ``max_connections`` (default: 50) in use, a request waits for a free one, for as
        long as the ``socket_timeout``, or 20 seconds without one.

        Raises :class:`ImportError` when the ``redis`` extra is not installed.
        """
        try:
            from redis.asyncio import BlockingConnectionPool, Redis
        except ImportError as exc:
            raise ImportError(
                "RedisRateLimitStore needs the 'redis' package: install lauren with its [redis] "
                "extra, or add redis>=5 to your dependencies"
            ) from exc
        # Not ``Redis.from_url``: since redis-py 8 its pool raises an error from the 101st request at once.
        options.setdefault("timeout", options.get("socket_timeout") or 20)
        pool = BlockingConnectionPool.from_url(url, **options)
        return cls(Redis.from_pool(pool), key_prefix=key_prefix)

    async def consume(self, key: str, capacity: int, refill_per_second: float) -> tuple[bool, float, float]:
        """See :meth:`lauren.middlewares.RateLimitStore.consume`."""
        if not (math.isfinite(refill_per_second) and refill_per_second > 0):
            raise ValueError("refill_per_second must be a finite number > 0")
        # Limits that differ get separate buckets, even when they share the key.
        allowed, left = await self._consume(
            keys=[f"{self._prefix}{capacity}:{refill_per_second:g}:{key}"],
            args=[capacity, repr(float(refill_per_second))],
        )
        tokens = float(left)
        wanted = capacity if int(allowed) else 1.0
        return bool(int(allowed)), tokens, max(0.0, wanted - tokens) / refill_per_second

    async def aclose(self) -> None:
        """Close the client."""
        await self._client.aclose()


__all__ = ["RedisRateLimitStore"]
