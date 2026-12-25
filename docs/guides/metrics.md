# Prometheus Metrics

`lauren.metrics` measures every request, serves the numbers in the format Prometheus scrapes, and
gives your code a registry for its own counters, gauges and histograms. It needs no extra package.

<!-- docs-contract: run -->
```python
from lauren import LaurenFactory, Scope, controller, get, injectable, module, post
from lauren.metrics import MetricsModule, MetricsRegistry
from lauren.testing import TestClient


@injectable(scope=Scope.SINGLETON)
class OrderMetrics:
    def __init__(self, metrics: MetricsRegistry) -> None:
        self.placed = metrics.counter("orders_placed", "Orders placed.", labels=["channel"])
        self.basket = metrics.histogram("order_items", "Items per order.", buckets=[1, 2, 5, 10, 50])


@controller("/orders")
class OrderController:
    def __init__(self, metrics: OrderMetrics) -> None:
        self._metrics = metrics

    @post("/")
    async def place(self) -> dict:
        self._metrics.placed.labels(channel="web").inc()
        self._metrics.basket.observe(3)
        return {"ok": True}

    @get("/{order_id}")
    async def show(self, order_id: int) -> dict:
        return {"id": order_id}


@module(imports=[MetricsModule.for_root()], providers=[OrderMetrics], controllers=[OrderController])
class AppModule: ...


with TestClient(LaurenFactory.create(AppModule)) as client:
    client.post("/orders")
    client.get("/orders/7")
    client.get("/orders/8")
    text = client.get("/metrics").text

assert 'http_requests_total{method="GET",route="/orders/{order_id}",status="200"} 2.0' in text
assert 'orders_placed_total{channel="web"} 1.0' in text
```

---

## What is measured

| Series | Type | Labels |
|---|---|---|
| `http_requests_total` | counter | `method`, `route`, `status` |
| `http_request_duration_seconds` | histogram | `method`, `route`, `status` |
| `http_response_body_bytes_total` | counter | `method`, `route`, `status` |
| `http_requests_in_flight` | gauge | `method` |
| `websocket_connections_total` | counter | `route` |
| `websocket_connections_open` | gauge | `route` |

* **`route` is the route template**, `/orders/{order_id}`, never the path. Everything that matched no
  route (404, 405, a trailing-slash redirect) shares `"<unmatched>"`, so a scanner cannot create series.
* **`method`** is one of the nine standard methods; any other is `"<other>"`.
* **A request ends with its last byte.** Duration and size include a streamed body; background tasks,
  which run afterwards, are not part of it.
* **`status="499"`** means the client left before a response started. Leave it out of error rates. A
  client that leaves in the middle of a stream counts under the status it was sent.
* **WebSocket** connections count once accepted; a rejected upgrade does not. A Socket.IO client counts once per
  [namespace](socketio.md#namespaces) it is in when a path serves several.
* Requests for the metrics endpoint are not measured. Requests to a [mounted](proxy-and-static-files.md#mounting-asgi-sub-applications)
  application are measured by *its* `MetricsModule`, not by the parent's: import one in each.

Useful queries:

```promql
# Requests per second, by route
sum by (route) (rate(http_requests_total[5m]))

# Share of server errors
sum(rate(http_requests_total{status=~"5.."}[5m])) / sum(rate(http_requests_total[5m]))

# 99th percentile latency, by route
histogram_quantile(0.99, sum by (le, route) (rate(http_request_duration_seconds_bucket[5m])))

# Average response size
sum by (route) (rate(http_response_body_bytes_total[5m])) / sum by (route) (rate(http_requests_total[5m]))
```

## Options

```python
MetricsModule.for_root(
    path="/internal/metrics",           # default "/metrics"
    guards=[ScraperTokenGuard],         # protect the endpoint
    buckets=[0.01, 0.05, 0.1, 0.5, 2],  # seconds; +Inf is implied
    max_series=2000,                    # per metric, default 1000
    is_global=True,                     # every module can inject MetricsRegistry
)
```

An application imports one configuration; two different ones fail startup, because both would provide
`MetricsRegistry`. A `global_prefix` applies to the path like to any other; pass
`global_prefix_exclude=["/metrics"]` to keep it at the root.

## Your own metrics

Inject `MetricsRegistry` and create metrics in the constructor of a singleton:

```python
metrics.counter(name, help, labels=[...])                  # .inc(amount=1)
metrics.gauge(name, help, labels=[...])                    # .set(v), .inc(), .dec()
metrics.histogram(name, help, labels=[...], buckets=[...]) # .observe(v)
```

A metric with labels needs `.labels(name=value, ...)` first; the series it returns can be kept, which
saves the lookup in a hot loop. Counter series end in `_total`, added when the name lacks it. Asking
again for an identical metric returns the same one; another definition under the same name, an invalid
name or wrong labels raise `ValueError`. Updates are safe from any thread, sync handlers included.

### Cardinality is bounded

Every distinct combination of label values is a time series that Prometheus keeps in memory, and a
histogram has one per bucket. A user id as a label can take down the monitoring system. Each metric
therefore holds at most `max_series` combinations. What comes after is not lost and does not raise:
it is recorded in one more series whose labels are all `"<overflow>"`, and the first time a warning
goes to the `lauren` logger.

<!-- docs-contract: run -->
```python
registry = MetricsRegistry(max_series=2)      # also works without an application
logins = registry.counter("logins", "Logins.", labels=["user"])
for user in ("ann", "bob", "cid", "dan"):
    logins.labels(user=user).inc()

assert 'logins_total{user="<overflow>"} 2.0' in registry.render()
```

Alert on `{route="<overflow>"}`: it means the limit is too low, or a label is wrong. The limit also
covers the request metrics, whose combinations number about routes × methods × statuses seen.

## Protecting the endpoint

Metrics reveal your routes and traffic. The endpoint is not marked public: your global guards apply
to it, and `guards=` adds more. Prometheus can send credentials (`authorization` or `basic_auth` in
the scrape configuration):

```yaml
scrape_configs:
  - job_name: orders
    authorization: {credentials_file: /etc/prometheus/orders-token}
    static_configs: [{targets: ["orders:8000"]}]
```

Not routing the path through the public proxy is a good second line.

## Several worker processes

!!! warning "Each process has its own numbers"
    With `uvicorn --workers 4`, a scrape is answered by whichever worker accepts the connection, with
    that worker's counts only. Counters seem to jump back and forth; Prometheus reads each drop as a
    restart, and rates come out **wrong**, not merely low.

Lauren does not merge processes. Give Prometheus one target per process instead:

* run one worker per container and scale the containers (what Kubernetes setups usually do), or
* start the workers as separate servers, each on its own port, and list every port as a target.

Prometheus then adds them up, and an `instance` label tells them apart. If you must keep several
workers behind one port, use `prometheus_client`'s
[multiprocess mode](https://prometheus.github.io/client_python/multiprocess/), which shares files
between the processes, and record from the [`RequestFinished`](signals.md) event yourself.

Numbers live in memory: a restart resets them, which Prometheus expects.

## Formats

The endpoint answers in the Prometheus text format 0.0.4. A scraper whose `Accept` header prefers
`application/openmetrics-text`, as Prometheus usually does, gets OpenMetrics 1.0. The difference is in the
metadata only; exemplars, units and `_created` series are not written.

### Why not `prometheus_client`?

The format is small, so Lauren writes it itself: no dependency, one registry per application rather
than a process-wide one (two apps, or two tests, never collide), and the series limit, which
`prometheus_client` does not have. The test suite reads the output back with `prometheus_client`'s
parsers. The two do not share a registry. If you already have `prometheus_client` metrics, or want its
process and garbage-collector collectors, serve `generate_latest()` from a route of your own and
add that path as a second scrape target.

## Cost

| In-process request with a no-op handler | CPU time per request |
|---|---|
| without metrics | 28–29 µs |
| the same two events with empty listeners | +4–5 µs |
| `MetricsModule` | +6–7 µs |

These are medians of two runs of `tests/benchmarks/test_metrics_bench.py`, where the applications take turns, on Python 3.12
on one machine; compare the rows, not the absolute numbers. A server and a real handler add far more
than that. A WebSocket message costs nothing extra, only opening and closing a connection does. A
scrape formats the text on the event loop: 500 histogram series (520 KiB) took 6 ms.

Without `lauren.metrics` imported, nothing is loaded and no event is built.

## See also

- [Request Context & Observability](observability.md): where `route` and `RequestFinished` come from
- [Health & Readiness Probes](health-checks.md)
- [Configurable & Global Modules](configurable-modules.md): `for_root` and `is_global`
- [Metrics reference](../reference/metrics.md)
