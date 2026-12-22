"""Token-bucket rate-limiting middleware.

Each key (by default the client's address) has a bucket of ``capacity`` tokens that
refills at a constant rate. A request takes one token; with an empty bucket the
middleware answers ``429 Too Many Requests`` with a ``Retry-After`` header.

Response headers:

* ``X-RateLimit-Limit``: the bucket capacity.
* ``X-RateLimit-Remaining``: whole tokens left after this request.
* ``X-RateLimit-Reset``: seconds until the bucket is full again; on a ``429``, seconds
  until the next request can succeed.

The client address is ``request.client``. Behind a reverse proxy, configure
``LaurenFactory.create(..., proxy=ProxyConfig(trusted=[...]))``; otherwise every client
shares the proxy's bucket. Forwarding headers are never read here, because a client can
write anything into them.
"""

from __future__ import annotations

import hashlib
import inspect
import ipaddress
import logging
import math
import threading
import time
from collections.abc import Awaitable, Callable
from typing import Any, Protocol, runtime_checkable

from ..decorators import middleware
from ..exceptions import MiddlewareOptionError
from ..types import CallNext, Request, Response
from ._support import error_response

logger = logging.getLogger("lauren.middlewares.rate_limit")

#: Longer keys are hashed, so a client-supplied key cannot fill the store with bytes.
_MAX_KEY_LENGTH = 128


@runtime_checkable
class RateLimitStore(Protocol):
    """Pluggable storage backend.

    ``consume`` must be atomic: two concurrent calls may never both take the last token.
    """

    async def consume(self, key: str, capacity: int, refill_per_second: float) -> tuple[bool, float, float]:
        """Try to take one token from the bucket of ``key``.

        Returns ``(allowed, remaining, reset_seconds)``. ``reset_seconds`` is the time
        until the bucket is full again when the request is allowed, and the time until
        one token is available when it is not.
        """
        ...


class InMemoryRateLimitStore:
    """Process-local token-bucket store with bounded memory.

    Every worker process has its own buckets, so ``N`` workers allow ``N`` times the
    limit. Use :class:`~lauren.middlewares.RedisRateLimitStore` to share them.

    Parameters
    ----------
    ttl_seconds:
        A bucket idle for longer than this is dropped once it has refilled. A full
        bucket behaves exactly like an absent one, so this never resets a limit.
    eviction_interval_seconds:
        How often, at most, a request pays for looking for such buckets.
    max_entries:
        Hard cap on the number of buckets. When it is reached the least recently used
        one is dropped, whatever its state.
    """

    def __init__(
        self,
        *,
        ttl_seconds: float = 3600.0,
        eviction_interval_seconds: float = 60.0,
        max_entries: int = 100_000,
    ) -> None:
        if not ttl_seconds >= 0 or not eviction_interval_seconds >= 0:
            raise MiddlewareOptionError(
                "InMemoryRateLimitStore ttl_seconds and eviction_interval_seconds must be ≥ 0"
            )
        if max_entries < 1:
            raise MiddlewareOptionError("InMemoryRateLimitStore max_entries must be ≥ 1")
        self._ttl = ttl_seconds
        self._interval = eviction_interval_seconds
        self._max_entries = max_entries
        # (tokens, last used, full again at), least recently used first. Limits that
        # differ get separate buckets, even when they share this store and the key.
        self._buckets: dict[tuple[str, int, float], tuple[float, float, float]] = {}
        self._last_eviction = time.monotonic()
        # Never held across an await. Unlike an asyncio.Lock it also covers an
        # application served from several event loops.
        self._lock = threading.Lock()

    async def consume(self, key: str, capacity: int, refill_per_second: float) -> tuple[bool, float, float]:
        """See :meth:`RateLimitStore.consume`."""
        bucket = (key, capacity, refill_per_second)
        with self._lock:
            now = time.monotonic()
            if now - self._last_eviction >= self._interval:
                self._evict(now)
            entry = self._buckets.pop(bucket, None)
            tokens = float(capacity)
            if entry is not None:
                tokens = min(tokens, entry[0] + (now - entry[1]) * refill_per_second)
            elif len(self._buckets) >= self._max_entries:
                del self._buckets[next(iter(self._buckets))]

            allowed = tokens >= 1.0
            if allowed:
                tokens -= 1.0
            until_full = _seconds_for(capacity - tokens, refill_per_second)
            self._buckets[bucket] = (tokens, now, now + until_full)
        return (
            allowed,
            tokens,
            until_full if allowed else _seconds_for(1.0 - tokens, refill_per_second),
        )

    def _evict(self, now: float) -> None:
        self._last_eviction = now
        idle = [
            bucket
            for bucket, (_, used, full_at) in self._buckets.items()
            if now - used > self._ttl and now >= full_at
        ]
        for bucket in idle:
            del self._buckets[bucket]


def _seconds_for(tokens: float, refill_per_second: float) -> float:
    return tokens / refill_per_second if refill_per_second > 0 else math.inf


def client_ip_key(request: Request) -> str:
    """The default rate-limit key: the client's address, or ``"anonymous"``.

    An IPv6 client usually controls a whole /64 network, so all of its addresses share
    one key. Call this from your own ``key`` function as the fallback for anonymous
    requests.
    """
    host = request.client.host
    if not host:
        return "anonymous"
    if ":" in host:
        try:
            address = ipaddress.IPv6Address(host.partition("%")[0])
        except ValueError:
            return host
        if address.ipv4_mapped is not None:
            return str(address.ipv4_mapped)
        return str(ipaddress.IPv6Network((int(address) >> 64 << 64, 64)))
    return host


def rate_limit(
    *,
    per_second: float | None = None,
    per_minute: float | None = None,
    per_hour: float | None = None,
    capacity: int | None = None,
    key: Callable[[Request], str | Awaitable[str]] = client_ip_key,
    store: RateLimitStore | None = None,
    exempt: Callable[[Request], bool | Awaitable[bool]] | None = None,
    name: str | None = None,
    fail_open: bool = False,
) -> type[Any]:
    """Build a configured rate-limit middleware class.

    Parameters
    ----------
    per_second, per_minute, per_hour:
        The sustained rate. Give exactly one.
    capacity:
        Bucket size, which is the largest burst. Defaults to the number in the rate.
    key:
        ``(request) -> str``, sync or async: requests with the same key share a bucket.
        Never build it from a header the client controls, unless it is authenticated.
    store:
        Where the buckets live. Defaults to a new :class:`InMemoryRateLimitStore`.
    exempt:
        ``(request) -> bool``, sync or async: ``True`` skips the limit.
    name:
        Prefix for the keys. Give two limits their own names when they share a store
        and have the same rate and capacity, but must count separately.
    fail_open:
        What to do when the store raises, for example because Redis is down. By default
        the error propagates and the request fails; ``True`` logs it and lets the
        request through without a limit.

    Examples
    --------
    A burst of 10 and one request per second, per user::

        rate_limit(
            per_second=1,
            capacity=10,
            key=lambda req: req.state.get("user_id") or client_ip_key(req),
        )
    """
    windows = [
        (rate, seconds)
        for rate, seconds in ((per_second, 1.0), (per_minute, 60.0), (per_hour, 3600.0))
        if rate is not None
    ]
    if not windows:
        raise MiddlewareOptionError("rate_limit requires exactly one of per_second / per_minute / per_hour")
    if len(windows) > 1:
        raise MiddlewareOptionError("rate_limit accepts only one of per_second / per_minute / per_hour")
    rate, seconds = windows[0]
    if not (math.isfinite(rate) and rate > 0):
        raise MiddlewareOptionError("rate_limit refill rate must be a finite number > 0")
    refill_per_second = float(rate) / seconds
    bucket_capacity = int(capacity) if capacity is not None else max(1, int(rate))
    if bucket_capacity < 1:
        raise MiddlewareOptionError("rate_limit capacity must be ≥ 1")

    backend: RateLimitStore = InMemoryRateLimitStore() if store is None else store
    prefix = f"{name}:" if name else ""

    async def dispatch(self: Any, request: Request, call_next: CallNext) -> Response:
        if exempt is not None:
            skip = exempt(request)
            if inspect.isawaitable(skip):
                skip = await skip
            if skip:
                return await call_next(request)

        found = key(request)
        if inspect.isawaitable(found):
            found = await found
        bucket = f"{prefix}{found}"
        if len(bucket) > _MAX_KEY_LENGTH:
            # Only shortens the key: the store sees the same information either way.
            digest = hashlib.sha256(bucket.encode("utf-8", "surrogatepass"), usedforsecurity=False)
            bucket = digest.hexdigest()

        try:
            allowed, remaining, reset = await backend.consume(bucket, bucket_capacity, refill_per_second)
        except Exception:
            if not fail_open:
                raise
            logger.warning("rate-limit store failed; request not limited", exc_info=True)
            return await call_next(request)

        if not allowed:
            # Rounded up: retrying a moment too early would be refused again.
            retry_after = max(1, math.ceil(reset))
            return error_response(
                429, "rate_limited", "rate limit exceeded", {"retry_after": retry_after}
            ).with_headers(
                {
                    "retry-after": str(retry_after),
                    "x-ratelimit-limit": str(bucket_capacity),
                    "x-ratelimit-remaining": "0",
                    "x-ratelimit-reset": str(retry_after),
                }
            )

        response = await call_next(request)
        return response.with_headers(
            {
                "x-ratelimit-limit": str(bucket_capacity),
                "x-ratelimit-remaining": str(int(remaining)),
                "x-ratelimit-reset": str(max(0, math.ceil(reset))),
            }
        )

    cls = type(
        "ConfiguredRateLimitMiddleware",
        (),
        {
            "dispatch": dispatch,
            "__doc__": "Rate-limit middleware configured by lauren.middlewares.rate_limit().",
            "_rate_limit_config": {
                "capacity": bucket_capacity,
                "refill_per_second": refill_per_second,
                "store": backend,
            },
        },
    )
    return middleware()(cls)


# Default-configured class — 60 requests per minute per client address.
RateLimitMiddleware = rate_limit(per_minute=60)
RateLimitMiddleware.__name__ = "RateLimitMiddleware"
RateLimitMiddleware.__qualname__ = "RateLimitMiddleware"
