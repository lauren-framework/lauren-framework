"""``MetricsModule.for_root`` end to end; the output is read with ``prometheus_client``'s parsers."""

from __future__ import annotations

import asyncio
from collections.abc import AsyncIterator
from typing import Any

import pytest
from prometheus_client.openmetrics.parser import text_string_to_metric_families as parse_openmetrics
from prometheus_client.parser import text_string_to_metric_families as parse_text

from lauren import (
    ExecutionContext,
    LaurenFactory,
    ModuleExportViolation,
    Scope,
    StartupError,
    controller,
    get,
    injectable,
    module,
    on_message,
    post,
    use_value,
    ws_controller,
)
from lauren.events import EventBus
from lauren.metrics import OVERFLOW, MetricsModule, MetricsRegistry
from lauren.testing import TestClient
from lauren.types import Response

OPENMETRICS = "application/openmetrics-text"
# What Prometheus 3 sends.
PROMETHEUS_ACCEPT = (
    "application/openmetrics-text;version=1.0.0;escaping=allow-utf-8;q=0.5,"
    "text/plain;version=0.0.4;q=0.2,*/*;q=0.1"
)


@controller("/items")
class Items:
    def __init__(self, metrics: MetricsRegistry) -> None:
        self._reads = metrics.counter("item_reads", "Items read.", labels=["parity"])

    @get("/{item_id}")
    async def read(self, item_id: int) -> dict:
        self._reads.labels(parity=item_id % 2).inc()
        return {"id": item_id}

    @get("/{item_id}/fail")
    async def fail(self, item_id: int) -> dict:
        raise RuntimeError("boom")

    @get("/{item_id}/stream")
    async def stream(self, item_id: int) -> Response:
        async def body() -> AsyncIterator[bytes]:
            for _ in range(4):
                await asyncio.sleep(0.02)
                yield b"x" * 10

        return Response.stream(body())

    @get("/{item_id}/endless")
    async def endless(self, item_id: int) -> Response:
        async def body() -> AsyncIterator[bytes]:
            while True:
                yield b"x"
                await asyncio.sleep(0.005)

        return Response.stream(body())

    @get("/{item_id}/slow", on_disconnect="cancel")
    async def slow(self, item_id: int) -> dict:
        await asyncio.sleep(30)
        return {}

    @post("/")
    async def create(self) -> dict:
        return {}


@ws_controller("/rooms/{room}")
class Rooms:
    @on_message("ping")
    async def ping(self) -> dict:
        return {}


def build(*, create: Any = None, **options: Any) -> Any:
    @module(imports=[MetricsModule.for_root(**options)], controllers=[Items, Rooms])
    class AppModule: ...

    return LaurenFactory.create(AppModule, **(create or {}))


def scrape(client: TestClient, path: str = "/metrics") -> dict[tuple[Any, ...], float]:
    """``{(sample name, sorted label values...): value}`` of the endpoint's text format."""
    response = client.get(path)
    assert response.status_code == 200
    return read(response.text)


def read(text: str) -> dict[tuple[Any, ...], float]:
    found: dict[tuple[Any, ...], float] = {}
    for family in parse_text(text):
        for sample in family.samples:
            key = (sample.name, *(value for _, value in sorted(sample.labels.items())))
            assert key not in found
            found[key] = sample.value
    return found


def requests(samples: dict[tuple[Any, ...], float]) -> dict[tuple[Any, ...], float]:
    return {key[1:]: value for key, value in samples.items() if key[0] == "http_requests_total"}


async def drive(app: Any, path: str, receive: Any, send: Any, kind: str = "http") -> None:
    scope = {
        "type": kind,
        "asgi": {"version": "3.0", "spec_version": "2.3"},
        "http_version": "1.1",
        "method": "GET",
        "scheme": "http",
        "path": path,
        "raw_path": path.encode(),
        "query_string": b"",
        "root_path": "",
        "headers": [(b"host", b"test")],
        "client": ("127.0.0.1", 1),
        "server": ("127.0.0.1", 80),
        "subprotocols": [],
    }
    await app(scope, receive, send)


async def rendered(app: Any) -> dict[tuple[Any, ...], float]:
    return read((await app.container.resolve(MetricsRegistry)).render())


# -- Labels ---------------------------------------------------------------


def test_requests_are_labelled_by_method_route_template_and_status() -> None:
    with TestClient(build()) as client:
        for item in (1, 2, 3):
            client.get(f"/items/{item}")
        client.get("/items/not-a-number")
        client.post("/items")
        samples = scrape(client)

    assert requests(samples) == {
        ("GET", "/items/{item_id}", "200"): 3,
        ("GET", "/items/{item_id}", "422"): 1,
        ("POST", "/items", "200"): 1,
    }
    assert samples["http_response_body_bytes_total", "GET", "/items/{item_id}", "200"] == 3 * len('{"id":1}')
    assert samples["http_request_duration_seconds_count", "GET", "/items/{item_id}", "200"] == 3
    assert samples["item_reads_total", "1"] == 2


def test_unmatched_paths_and_unknown_methods_share_their_label() -> None:
    with TestClient(build()) as client:
        for number in range(5):
            client.get(f"/nothing/{number}")
            client.request(f"VERB{number}", "/items/1")
        client.delete("/items/1")
        samples = scrape(client)

    assert requests(samples) == {
        ("GET", "<unmatched>", "404"): 5,
        ("<other>", "<unmatched>", "405"): 5,
        ("DELETE", "<unmatched>", "405"): 1,
    }


def test_unhandled_error_counts_as_500() -> None:
    with TestClient(build(), raise_server_exceptions=False) as client:
        client.get("/items/1/fail")
        samples = scrape(client)

    assert requests(samples) == {("GET", "/items/{item_id}/fail", "500"): 1}


def test_mounted_application_measures_itself() -> None:
    @module(imports=[MetricsModule.for_root()])
    class Parent: ...

    with TestClient(LaurenFactory.create(Parent, mounts={"/sub": build()})) as client:
        client.get("/sub/items/1")
        parent, child = scrape(client), scrape(client, "/sub/metrics")

    assert requests(parent) == {}
    assert requests(child) == {("GET", "/sub/items/{item_id}", "200"): 1}


def test_max_series_bounds_the_request_metrics() -> None:
    with TestClient(build(max_series=1)) as client:
        client.get("/items/1")
        client.get("/a")
        client.get("/items/1/stream")
        client.get("/items/1")
        samples = scrape(client)

    assert requests(samples) == {
        ("GET", "/items/{item_id}", "200"): 2,
        (OVERFLOW, OVERFLOW, OVERFLOW): 2,
    }


# -- Duration, streaming, disconnects, in-flight ------------------------------


def test_duration_and_size_cover_the_whole_stream() -> None:
    with TestClient(build(buckets=[0.05, 60])) as client:
        client.get("/items/1/stream")
        samples = scrape(client)

    labels = ("GET", "/items/{item_id}/stream", "200")
    bucket = {key[1]: value for key, value in samples.items() if key[0].endswith("_bucket")}
    assert bucket == {"0.05": 0, "60.0": 1, "+Inf": 1}
    assert samples["http_request_duration_seconds_sum", *labels] >= 0.07
    assert samples["http_response_body_bytes_total", *labels] == 40


async def test_in_flight_counts_until_the_client_leaves() -> None:
    app = build()
    await app.startup()
    left = asyncio.Event()
    asked = False

    async def receive() -> dict[str, Any]:
        nonlocal asked
        if not asked:
            asked = True
            return {"type": "http.request", "body": b"", "more_body": False}
        await left.wait()
        return {"type": "http.disconnect"}

    async def send(message: dict[str, Any]) -> None: ...

    tasks = [
        asyncio.create_task(drive(app, f"/items/1/{kind}", receive, send)) for kind in ("slow", "endless")
    ]
    await asyncio.sleep(0.05)
    during = await rendered(app)
    left.set()
    await asyncio.wait_for(asyncio.gather(*tasks), 10)
    after = await rendered(app)
    await app.shutdown()

    assert during["http_requests_in_flight", "GET"] == 2
    assert requests(during) == {}
    assert after["http_requests_in_flight", "GET"] == 0
    assert requests(after) == {
        ("GET", "/items/{item_id}/slow", "499"): 1,
        ("GET", "/items/{item_id}/endless", "200"): 1,
    }


async def test_cancelled_request_leaves_the_gauge() -> None:
    app = build()
    await app.startup()

    async def receive() -> dict[str, Any]:
        await asyncio.Event().wait()
        raise AssertionError

    async def send(message: dict[str, Any]) -> None: ...

    task = asyncio.create_task(drive(app, "/items/1/slow", receive, send))
    await asyncio.sleep(0.05)
    task.cancel()
    await asyncio.gather(task, return_exceptions=True)
    after = await rendered(app)
    await app.shutdown()

    assert ("http_requests_in_flight", "GET") not in after
    assert requests(after) == {("GET", "/items/{item_id}/slow", "499"): 1}


@pytest.mark.parametrize("ending", ["disconnect", "cancel"])
async def test_websocket_connections_open_and_total(ending: str) -> None:
    app = build()
    await app.startup()
    inbox: asyncio.Queue[dict[str, Any]] = asyncio.Queue()
    inbox.put_nowait({"type": "websocket.connect"})

    async def send(message: dict[str, Any]) -> None: ...

    task = asyncio.create_task(drive(app, "/rooms/7", inbox.get, send, kind="websocket"))
    await asyncio.sleep(0.05)
    during = await rendered(app)
    if ending == "disconnect":
        inbox.put_nowait({"type": "websocket.disconnect", "code": 1000})
    else:  # a server that cancels the connection's task: no ``WebSocketClosed`` is emitted
        task.cancel()
    await asyncio.wait([task], timeout=10)
    after = await rendered(app)
    await app.shutdown()

    assert during["websocket_connections_open", "/rooms/{room}"] == 1
    assert after["websocket_connections_open", "/rooms/{room}"] == 0
    assert after["websocket_connections_total", "/rooms/{room}"] == 1
    assert requests(after) == {}


# -- The endpoint -----------------------------------------------------------


def test_scrapes_are_not_measured_and_not_in_openapi() -> None:
    app = build()
    with TestClient(app) as client:
        scrape(client)
        client.request("HEAD", "/metrics")
        samples = scrape(client)

    assert requests(samples) == {}
    assert not [key for key in samples if key[0] == "http_requests_in_flight"]
    assert "/metrics" not in app.openapi()["paths"]


@pytest.mark.parametrize(
    ("accept", "expected"),
    [
        (None, "text/plain; version=0.0.4; charset=utf-8"),
        ("*/*", "text/plain; version=0.0.4; charset=utf-8"),
        ("text/html", "text/plain; version=0.0.4; charset=utf-8"),
        (f"{OPENMETRICS};q=0", "text/plain; version=0.0.4; charset=utf-8"),
        (PROMETHEUS_ACCEPT, "application/openmetrics-text; version=1.0.0; charset=utf-8"),
    ],
)
def test_content_negotiation(accept: str | None, expected: str) -> None:
    with TestClient(build()) as client:
        client.get("/items/1")
        response = client.get("/metrics", headers={"accept": accept} if accept else {})

    assert response.headers["content-type"] == expected
    assert response.headers["vary"] == "Accept"
    parse = parse_openmetrics if OPENMETRICS in expected else parse_text
    families = {family.name: family.type for family in parse(response.text)}
    assert families["http_requests"] == "counter"
    assert families["http_request_duration_seconds"] == "histogram"
    assert families["http_requests_in_flight"] == "gauge"


def test_path_follows_the_global_prefix() -> None:
    with TestClient(build(path="/internal/metrics", create={"global_prefix": "/api"})) as client:
        client.get("/api/items/1")
        samples = scrape(client, "/api/internal/metrics")

    assert requests(samples) == {("GET", "/api/items/{item_id}", "200"): 1}


def test_endpoint_can_stay_outside_the_global_prefix() -> None:
    create = {"global_prefix": "/api", "global_prefix_exclude": ["/metrics"]}
    with TestClient(build(create=create)) as client:
        assert requests(scrape(client)) == {}


class TokenGuard:
    async def can_activate(self, ctx: ExecutionContext) -> bool:
        return ctx.request.headers.get("authorization") == "Bearer t"


@pytest.mark.parametrize("options", [{"guards": [TokenGuard]}, {"create": {"global_guards": [TokenGuard]}}])
def test_guards_protect_the_endpoint(options: dict) -> None:
    with TestClient(build(**options)) as client:
        denied = client.get("/metrics")
        allowed = client.get("/metrics", headers={"authorization": "Bearer t"})

    assert denied.status_code == 403
    assert allowed.status_code == 200
    assert requests(read(allowed.text)) == {}


# -- Wiring -------------------------------------------------------------------


def test_each_application_has_its_own_registry() -> None:
    with TestClient(build()) as first, TestClient(build()) as second:
        first.get("/items/1")
        assert len(requests(scrape(first))) == 1
        assert requests(scrape(second)) == {}


def test_global_module_provides_the_registry_everywhere() -> None:
    @injectable(scope=Scope.SINGLETON)
    class Orders:
        def __init__(self, metrics: MetricsRegistry) -> None:
            metrics.counter("orders", "Orders.").inc()

    @module(providers=[Orders])
    class Feature: ...

    @module(imports=[MetricsModule.for_root(is_global=True), Feature])
    class AppModule: ...

    with TestClient(LaurenFactory.create(AppModule)) as client:
        assert scrape(client)[("orders_total",)] == 1


def test_two_configurations_in_one_application_are_rejected() -> None:
    @module(imports=[MetricsModule.for_root(), MetricsModule.for_root(path="/other")])
    class AppModule: ...

    with pytest.raises(ModuleExportViolation, match="MetricsRegistry"):
        LaurenFactory.create(AppModule)


async def test_replaced_event_bus_fails_startup() -> None:
    @module(providers=[use_value(provide=EventBus, value=EventBus())], exports=[EventBus], is_global=True)
    class Replaced: ...

    @module(imports=[Replaced, MetricsModule.for_root()])
    class AppModule: ...

    with pytest.raises(StartupError, match="own EventBus"):
        await LaurenFactory.create(AppModule).startup()
