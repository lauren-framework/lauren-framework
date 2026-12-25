# Metrics

Prometheus metrics (`lauren.metrics`).

## Module

### `MetricsModule`

Records request metrics, serves them, and provides :class:`MetricsRegistry`.

Import what :meth:`for_root` returns, not this class::

    @module(imports=[MetricsModule.for_root()], controllers=[OrderController])
    class AppModule: ...

## Registry

### `MetricsRegistry`

The metrics of one application; inject it to add your own.

``MetricsModule.for_root()`` provides one per app, already holding the
request metrics. It can also be built by hand, in a test or a script.
``max_series`` is the default bound on the series of each metric.

Asking twice for the same metric returns the same object, so a short-lived
provider can do it in its constructor. A different definition under a
name in use raises :class:`ValueError`, as an invalid name does. All
methods may be called from any thread.

### `Counter`

A value that only goes up. Create it with :meth:`MetricsRegistry.counter`.

### `Gauge`

A value that goes up and down. Create it with :meth:`MetricsRegistry.gauge`.

### `Histogram`

Observations counted in buckets. Create it with :meth:`MetricsRegistry.histogram`.
