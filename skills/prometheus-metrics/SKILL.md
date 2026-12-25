---
name: prometheus-metrics
description: Adds Prometheus metrics to a Lauren app with MetricsModule.for_root() — request rate, errors, duration, size and in-flight labelled by route template, a /metrics scrape endpoint, and an injectable MetricsRegistry for your own counters, gauges and histograms. Use when you need RED metrics for Prometheus and Grafana, or business metrics from application code.
---

> Use `codemap find "SymbolName"` to locate any symbol before reading — it gives
> exact file + line range and is faster than grep across the whole repo.

# Prometheus Metrics

`lauren.metrics` is built in and needs no extra package. Do not write a metrics
middleware: it stops measuring before a streamed body is sent and misses clients
that disconnect.

## Request metrics and your own

```python run
from lauren import LaurenFactory, Scope, controller, get, injectable, module, post
from lauren.metrics import MetricsModule, MetricsRegistry


@injectable(scope=Scope.SINGLETON)
class ShopMetrics:
    def __init__(self, metrics: MetricsRegistry) -> None:
        self.orders = metrics.counter("orders_placed", "Orders placed.", labels=["channel"])
        self.stock = metrics.gauge("stock_items", "Items in stock.")
        self.payment = metrics.histogram(
            "payment_seconds", "Payment provider latency.", buckets=[0.1, 0.5, 1, 5]
        )


@controller("/orders")
class OrderController:
    def __init__(self, metrics: ShopMetrics) -> None:
        self._metrics = metrics

    @post("/")
    async def place(self) -> dict:
        self._metrics.orders.labels(channel="web").inc()
        self._metrics.stock.set(41)
        self._metrics.payment.observe(0.3)
        return {"ok": True}

    @get("/{order_id}")
    async def show(self, order_id: int) -> dict:
        return {"id": order_id}


@module(imports=[MetricsModule.for_root()], providers=[ShopMetrics], controllers=[OrderController])
class AppModule: ...


app = LaurenFactory.create(AppModule)
```

`GET /metrics` serves `http_requests_total`, `http_request_duration_seconds`,
`http_response_body_bytes_total` (labels `method`, `route`, `status`),
`http_requests_in_flight`, `websocket_connections_total` and
`websocket_connections_open`, then your metrics. `route` is the template
(`/orders/{order_id}`), or `<unmatched>` for every 404 and 405.

## Options

```python fragment
MetricsModule.for_root(
    path="/internal/metrics",
    guards=[ScraperTokenGuard],   # on top of the global guards, which apply too
    buckets=[0.01, 0.05, 0.1, 0.5, 2],
    max_series=2000,              # label combinations per metric (default 1000)
    is_global=True,               # inject MetricsRegistry in every module
)
```

## Test it

```python run
from lauren.testing import TestClient

with TestClient(app) as client:
    client.post("/orders")
    client.get("/orders/1")
    client.get("/orders/2")
    text = client.get("/metrics").text

assert 'http_requests_total{method="GET",route="/orders/{order_id}",status="200"} 2.0' in text
assert 'orders_placed_total{channel="web"} 1.0' in text
```

## If you already use `prometheus_client`

Listen to `RequestFinished` and label by `event.context.route`. `request.path`
would create one time series per id.

```python
from prometheus_client import CollectorRegistry, Counter, generate_latest

from lauren.signals import RequestFinished

registry = CollectorRegistry()
requests_total = Counter(
    "app_requests", "HTTP requests.", ["method", "route", "status"], registry=registry
)


@app.signals.on(RequestFinished)
def count(event: RequestFinished) -> None:
    ctx = event.context
    method = ctx.method if ctx.method in {"GET", "HEAD", "POST", "PUT", "PATCH", "DELETE"} else "other"
    requests_total.labels(method, ctx.route, event.status).inc()
```

Serve `generate_latest(registry)` from a route of your own.

## Rules

- **Never label by an id, a raw path or user input.** Past `max_series`
  combinations a metric records into one `<overflow>` series and logs a warning.
- **One scrape target per process.** With `uvicorn --workers 4` each scrape reaches
  a random worker with its own numbers, and rates come out wrong. Run one worker
  per container, or give each its own port.
- `status="499"` is a client that left early; exclude it from error rates.
- Protect the endpoint with `guards=` or keep it off the public proxy: it reveals
  routes and traffic.
