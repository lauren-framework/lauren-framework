# Metrics

Prometheus metrics (`lauren.metrics`). See the [Prometheus Metrics guide](../guides/metrics.md) for the
series it records, cardinality, protecting the endpoint and several worker processes.

## Module

::: lauren.metrics.MetricsModule

## Registry

::: lauren.metrics.MetricsRegistry

::: lauren.metrics.Counter

::: lauren.metrics.Gauge

::: lauren.metrics.Histogram

`DEFAULT_BUCKETS` holds the default histogram bounds, `OVERFLOW` the label value (`"<overflow>"`) of
the series beyond `max_series`.
