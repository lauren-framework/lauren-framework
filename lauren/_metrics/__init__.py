"""Prometheus metrics (private; the public surface is :mod:`lauren.metrics`).

* ``_registry`` — ``MetricsRegistry``, the ``Counter`` / ``Gauge`` /
  ``Histogram`` families with bounded cardinality, and the text exposition.
* ``_module`` — ``MetricsModule.for_root``, the recorder that listens to the
  application's lifecycle events, and the generated endpoint.
"""

from ._module import MetricsModule
from ._registry import DEFAULT_BUCKETS, OVERFLOW, Counter, Gauge, Histogram, MetricsRegistry

__all__ = [
    "DEFAULT_BUCKETS",
    "OVERFLOW",
    "Counter",
    "Gauge",
    "Histogram",
    "MetricsModule",
    "MetricsRegistry",
]
