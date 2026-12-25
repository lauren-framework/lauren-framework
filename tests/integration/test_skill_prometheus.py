"""The ``prometheus-metrics`` skill: its ``prometheus_client`` recipe next to ``MetricsModule``.

``nox -s docs_contract`` runs the skill's other blocks, but has no ``prometheus_client``;
the module is covered by ``test_metrics_module.py``.
"""

from __future__ import annotations

from prometheus_client import CollectorRegistry, Counter

from lauren import LaurenFactory, controller, get, module
from lauren.metrics import MetricsModule
from lauren.signals import RequestFinished
from lauren.testing import TestClient


@controller("/orders")
class Orders:
    @get("/{order_id}")
    async def show(self, order_id: int) -> dict:
        return {"id": order_id}


@module(imports=[MetricsModule.for_root()], controllers=[Orders])
class AppModule: ...


def test_event_recipe_labels_by_route_template_and_agrees_with_the_module() -> None:
    app = LaurenFactory.create(AppModule)
    registry = CollectorRegistry()
    total = Counter("app_requests", "HTTP requests.", ["method", "route", "status"], registry=registry)

    @app.signals.on(RequestFinished)
    def count(event: RequestFinished) -> None:
        total.labels(event.context.method, event.context.route, event.status).inc()

    with TestClient(app) as client:
        for number in range(3):
            client.get(f"/orders/{number}")
        text = client.get("/metrics").text

    labels = {"method": "GET", "route": "/orders/{order_id}", "status": "200"}
    assert registry.get_sample_value("app_requests_total", labels) == 3
    assert 'http_requests_total{method="GET",route="/orders/{order_id}",status="200"} 3.0' in text
