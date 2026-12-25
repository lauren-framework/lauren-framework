"""Prometheus metrics: request metrics, an endpoint and a registry for your own series.

Import ``MetricsModule.for_root(...)`` into the root module; inject
:class:`MetricsRegistry` to add application metrics::

    from lauren import Scope, injectable, module
    from lauren.metrics import MetricsModule, MetricsRegistry

    @injectable(scope=Scope.SINGLETON)
    class Orders:
        def __init__(self, metrics: MetricsRegistry) -> None:
            self._placed = metrics.counter("orders_placed", "Orders placed.", labels=["channel"])

        def place(self, channel: str) -> None:
            self._placed.labels(channel=channel).inc()

    @module(imports=[MetricsModule.for_root()], providers=[Orders])
    class AppModule: ...

``GET /metrics`` then serves the Prometheus text format, or OpenMetrics to a
scraper that prefers it. No extra dependency is needed. Nothing here is loaded,
and no request pays for it, unless this module is imported.
"""

from __future__ import annotations

from ._metrics import (
    DEFAULT_BUCKETS,
    OVERFLOW,
    Counter,
    Gauge,
    Histogram,
    MetricsModule,
    MetricsRegistry,
)

__all__ = [
    "DEFAULT_BUCKETS",
    "OVERFLOW",
    "Counter",
    "Gauge",
    "Histogram",
    "MetricsModule",
    "MetricsRegistry",
]
