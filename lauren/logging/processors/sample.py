"""Sampling and rate-limiting processors.

Two distinct shapes ship here, each addressing a different log-volume
problem:

* :class:`Sampler` — keep one in every N records at or below a chosen
  level. Useful at DEBUG/VERBOSE in high-throughput services where
  every record is expensive but the *signal* (anomalies, errors)
  doesn't need sampling.
* :class:`RateLimit` — a token-bucket that throttles repeated
  identical messages. Stops a hot loop spamming millions of identical
  ``error("kafka publish failed")`` lines during an incident.

Both are pure (no I/O), thread-safe, and deterministic-enough to
test without flakiness — :class:`Sampler` uses a counter instead of
``random`` so a unit test can pin the sample rate exactly.
"""

from __future__ import annotations

import threading
import time
from collections import OrderedDict
from typing import Any

from ..backends import LogEvent
from .. import LogLevel


class Sampler:
    """Keep 1 in every ``rate`` records below ``threshold``.

    Records *at or above* ``threshold`` (default ``WARN``) are always
    kept — sampling errors would defeat the point of having them.
    Records below the threshold are sampled deterministically: the Nth
    matching record is kept; the others are dropped (return ``None``).

    Args:
        rate: Sample 1 out of every ``rate`` matching records.
            ``rate=1`` keeps everything (no-op). Must be ``>= 1``.
        threshold: Records at this level or higher are *never* sampled
            and always kept. Default: :attr:`LogLevel.WARN`.
    """

    __slots__ = ("_counter", "_lock", "_rate", "_threshold")

    def __init__(
        self,
        *,
        rate: int,
        threshold: LogLevel = LogLevel.WARN,
    ) -> None:
        if rate < 1:
            raise ValueError(f"Sampler.rate must be >= 1, got {rate}")
        self._rate = int(rate)
        self._threshold = threshold
        self._counter = 0
        self._lock = threading.Lock()

    def __call__(self, record: LogEvent) -> LogEvent | None:
        if int(record.level) >= int(self._threshold):
            return record
        if self._rate == 1:
            return record
        with self._lock:
            self._counter += 1
            keep = self._counter % self._rate == 0
        return record if keep else None


class RateLimit:
    """Token-bucket rate-limit per ``(level, logger_name, message)`` triple.

    Every distinct triple gets its own bucket of capacity
    ``burst``. Once the bucket is empty, further records are dropped
    until tokens replenish at ``per_second``. The classic use case:
    during an outage, a hot loop logs the same ERROR thousands of
    times per second; this processor squashes the flood without
    losing the signal that something is wrong.

    The bucket cache is bounded — the LRU keeps at most
    ``cache_size`` distinct triples, so an attacker can't blow up
    memory by varying the message.

    Args:
        burst: Bucket capacity. Default 5 — enough to capture the
            initial flurry plus one repeat after refill.
        per_second: Refill rate (tokens / second). Default 1.0.
        cache_size: Maximum number of distinct buckets to track.
            Default 10 000.
    """

    __slots__ = (
        "_buckets",
        "_burst",
        "_cache_size",
        "_lock",
        "_per_second",
    )

    def __init__(
        self,
        *,
        burst: int = 5,
        per_second: float = 1.0,
        cache_size: int = 10_000,
    ) -> None:
        if burst < 1:
            raise ValueError("RateLimit.burst must be >= 1")
        if per_second <= 0:
            raise ValueError("RateLimit.per_second must be > 0")
        if cache_size < 1:
            raise ValueError("RateLimit.cache_size must be >= 1")
        self._burst = int(burst)
        self._per_second = float(per_second)
        self._cache_size = int(cache_size)
        # OrderedDict gives O(1) move-to-end so we can implement the
        # LRU eviction in constant time without pulling in functools.
        self._buckets: OrderedDict[tuple[Any, str, str], tuple[float, float]] = OrderedDict()
        self._lock = threading.Lock()

    def __call__(self, record: LogEvent) -> LogEvent | None:
        key = (record.level, record.logger_name, record.message)
        now = time.monotonic()
        with self._lock:
            tokens, last = self._buckets.get(key, (float(self._burst), now))
            # Replenish.
            elapsed = max(0.0, now - last)
            tokens = min(float(self._burst), tokens + elapsed * self._per_second)
            if tokens >= 1.0:
                tokens -= 1.0
                self._buckets[key] = (tokens, now)
                self._buckets.move_to_end(key)
                self._evict_if_needed()
                return record
            # Bucket empty — record dropped.
            self._buckets[key] = (tokens, now)
            self._buckets.move_to_end(key)
            self._evict_if_needed()
            return None

    def _evict_if_needed(self) -> None:
        # Called under ``self._lock``.
        while len(self._buckets) > self._cache_size:
            self._buckets.popitem(last=False)


__all__ = ["RateLimit", "Sampler"]
