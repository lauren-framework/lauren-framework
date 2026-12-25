"""``MetricsModule.for_root``: options, the lifecycle-event recorder and the generated endpoint."""

from __future__ import annotations

from collections import Counter as _Tally
from collections.abc import Iterable
from dataclasses import dataclass
from typing import Any, NoReturn

from .._codecs._accept import negotiate
from .._context import RequestContext
from .._di.custom import use_factory
from .._modules.configurable import ConfigurableModule, ModuleParts
from ..decorators import controller, get, injectable, module, post_construct, pre_destruct, use_guards
from ..events import EventBus
from ..exceptions import DecoratorUsageError, GuardConfigError, StartupError
from ..signals import RequestFinished, RequestReceived, SignalBus, WebSocketClosed, WebSocketConnected
from ..types import Headers, Request, Response, Scope
from ..versioning import VERSION_NEUTRAL, version as api_version
from ._registry import (
    DEFAULT_BUCKETS,
    DEFAULT_MAX_SERIES,
    OPENMETRICS_CONTENT_TYPE,
    OVERFLOW,
    TEXT_CONTENT_TYPE,
    CounterSeries,
    Gauge,
    HistogramSeries,
    MetricsRegistry,
    checked_buckets,
)

#: Marks the generated controller, whose requests are not measured.
METRICS_ENDPOINT = "__lauren_metrics_endpoint__"
#: The label of a method outside RFC 9110 / RFC 5789: clients choose it, so it is unbounded.
OTHER_METHOD = "<other>"
_METHODS = frozenset({"GET", "HEAD", "POST", "PUT", "PATCH", "DELETE", "OPTIONS", "TRACE", "CONNECT"})
_HELPER = "MetricsModule.for_root"


@dataclass(frozen=True, slots=True)
class MetricsOptions:
    path: str
    guards: tuple[type, ...]
    buckets: tuple[float, ...]
    max_series: int


@injectable(scope=Scope.SINGLETON)
class RequestRecorder:
    """Turns the application's lifecycle events into metrics.

    It subscribes when the app starts. Work in progress is kept as the set of
    live contexts and counted when somebody scrapes: that costs a request two
    dict operations, and a context whose end was never announced cannot leave a
    gauge too high.
    """

    def __init__(self, registry: MetricsRegistry, options: MetricsOptions, events: EventBus) -> None:
        self._registry = registry
        self._events = events
        self._signals: SignalBus | None = None
        labels = ("method", "route", "status")
        self._requests = registry.counter("http_requests", "HTTP requests finished.", labels=labels)
        self._duration = registry.histogram(
            "http_request_duration_seconds",
            "Seconds from receiving a request to its last response byte.",
            labels=labels,
            buckets=options.buckets,
        )
        self._bytes = registry.counter(
            "http_response_body_bytes", "Response body bytes handed to the server.", labels=labels
        )
        self._in_flight = registry.gauge(
            "http_requests_in_flight", "HTTP requests being served.", labels=("method",)
        )
        self._ws_total = registry.counter(
            "websocket_connections", "WebSocket connections accepted.", labels=("route",)
        )
        self._ws_open = registry.gauge(
            "websocket_connections_open", "WebSocket connections open.", labels=("route",)
        )
        #: ``(method, route, status)`` -> the three series a request updates.
        self._bound: dict[
            tuple[str | None, str, int], tuple[CounterSeries, HistogramSeries, CounterSeries]
        ] = {}
        self._active: dict[int, RequestContext] = {}
        self._connections: dict[int, RequestContext] = {}

    @post_construct
    def subscribe(self) -> None:
        # The app hands its SignalBus to its own EventBus; the bus itself is not injectable.
        signals = self._events._signals
        if signals is None:
            raise StartupError(
                "MetricsModule needs the application's own EventBus, but a provider replaces it; "
                "remove that EventBus binding",
                detail={"reason": "metrics_event_bus_replaced"},
            )
        self._signals = signals
        signals.on(RequestReceived)(self._received)
        signals.on(RequestFinished)(self._finished)
        signals.on(WebSocketConnected)(self._connected)
        signals.on(WebSocketClosed)(self._closed)
        self._registry._refresh.append(self._refresh)

    @pre_destruct
    def unsubscribe(self) -> None:
        if self._signals is not None:
            self._signals.off(RequestReceived, self._received)
            self._signals.off(RequestFinished, self._finished)
            self._signals.off(WebSocketConnected, self._connected)
            self._signals.off(WebSocketClosed, self._closed)

    def _received(self, event: Any) -> None:
        ctx = event.context
        if ctx is not None:  # ``app.handle()`` driven directly has no context, and never finishes
            self._active[id(ctx)] = ctx

    def _finished(self, event: Any) -> None:
        ctx = event.context
        self._active.pop(id(ctx), None)
        if _is_scrape(ctx):
            return
        key = (ctx.method, ctx.route, event.status)
        series = self._bound.get(key) or self._bind(key)
        series[0].inc()
        series[1].observe(event.duration_s)
        series[2].inc(event.bytes_sent)

    def _bind(self, key: tuple[str | None, str, int]) -> tuple[CounterSeries, HistogramSeries, CounterSeries]:
        method, route, status = key
        labels = {"method": _method(method), "route": route, "status": status}
        series = (
            self._requests.labels(**labels),
            self._duration.labels(**labels),
            self._bytes.labels(**labels),
        )
        # An unknown method, or a series beyond the limit, is not remembered: the client chose it.
        if method in _METHODS and series[0] is not self._requests._series.get((OVERFLOW,) * 3):
            self._bound[key] = series
        return series

    def _connected(self, event: Any) -> None:
        self._connections[id(event.context)] = event.context
        self._ws_total.labels(route=event.context.route).inc()

    def _closed(self, event: Any) -> None:
        self._connections.pop(id(event.context), None)

    def _refresh(self) -> None:
        active = [ctx for ctx in _live(self._active) if not _is_scrape(ctx)]
        _publish(self._in_flight, "method", _Tally(_method(ctx.method) for ctx in active))
        _publish(self._ws_open, "route", _Tally(str(ctx.route) for ctx in _live(self._connections)))


def _method(method: str | None) -> str:
    return method if method in _METHODS else OTHER_METHOD  # type: ignore[return-value]


def _is_scrape(ctx: RequestContext) -> bool:
    routed = ctx._routed
    return routed is not None and getattr(routed.controller_cls, METRICS_ENDPOINT, False)


def _live(contexts: dict[int, RequestContext]) -> list[RequestContext]:
    """The contexts still open; forgets the others.

    A safety net: ``RequestFinished`` and ``WebSocketClosed`` end every context, also when
    its task is cancelled, but a gauge must not stay too high if one ever went missing.
    """
    live = []
    for key, ctx in list(contexts.items()):
        if ctx._token is not None:
            live.append(ctx)
        else:
            contexts.pop(key, None)
    return live


def _publish(gauge: Gauge, label: str, counts: dict[str, int]) -> None:
    for _, series in gauge._snapshot():
        series.set(0)
    for value, count in counts.items():
        gauge.labels(**{label: value}).inc(count)


def _make_controller(options: MetricsOptions) -> type:
    """A fresh controller per configuration, carrying its path and guards."""

    @api_version(VERSION_NEUTRAL)
    @controller(options.path)
    class MetricsController:
        """Generated scrape endpoint (``lauren.metrics``); kept out of OpenAPI."""

        def __init__(self, registry: MetricsRegistry, recorder: RequestRecorder) -> None:
            self._registry = registry

        @get("/", include_in_schema=False)
        async def scrape(self, request: Request) -> Response:
            # A scraper that accepts neither still gets the text format, as Prometheus specifies.
            openmetrics = (
                negotiate(request.headers.get("accept"), ("text/plain", "application/openmetrics-text"))
                == "application/openmetrics-text"
            )
            return Response(
                # A lone surrogate in a label value must not fail the whole scrape.
                self._registry.render(openmetrics=openmetrics).encode("utf-8", "replace"),
                headers=Headers(
                    [
                        ("content-type", OPENMETRICS_CONTENT_TYPE if openmetrics else TEXT_CONTENT_TYPE),
                        ("vary", "Accept"),
                    ]
                ),
            )

    setattr(MetricsController, METRICS_ENDPOINT, True)
    if options.guards:
        use_guards(*options.guards)(MetricsController)
    return MetricsController


def _usage(message: str, option: str) -> DecoratorUsageError:
    return DecoratorUsageError(f"{_HELPER}: {message}", detail={"helper": _HELPER, "option": option})


@module()
class MetricsModule(ConfigurableModule[MetricsOptions]):
    """Records request metrics, serves them, and provides :class:`MetricsRegistry`.

    Import what :meth:`for_root` returns, not this class::

        @module(imports=[MetricsModule.for_root()], controllers=[OrderController])
        class AppModule: ...
    """

    validate_options = False  # ``for_root`` checks its arguments

    def __new__(cls) -> NoReturn:
        raise TypeError("MetricsModule is a namespace. Call MetricsModule.for_root(...) instead.")

    @classmethod
    def module_parts(cls, options: MetricsOptions) -> ModuleParts:
        registry = use_factory(
            provide=MetricsRegistry, factory=lambda: MetricsRegistry(max_series=options.max_series)
        )
        return ModuleParts(
            controllers=(_make_controller(options),),
            providers=(registry, RequestRecorder),
            exports=(MetricsRegistry,),
        )

    @classmethod
    def for_root(  # type: ignore[override]
        cls,
        *,
        path: str = "/metrics",
        guards: Iterable[type] = (),
        buckets: Iterable[float] = DEFAULT_BUCKETS,
        max_series: int = DEFAULT_MAX_SERIES,
        is_global: bool = False,
    ) -> type:
        """Return the module that measures the application and serves ``GET {path}``.

        ``guards`` protect the endpoint, after the application's global guards,
        which apply to it too. ``buckets`` are the upper bounds, in seconds, of
        ``http_request_duration_seconds``. ``max_series`` bounds the series of every
        metric that sets no limit of its own; what exceeds it goes to one
        ``"<overflow>"`` series, with a logged warning. ``is_global=True`` lets every
        module inject :class:`MetricsRegistry` without importing this one.

        The endpoint is kept out of OpenAPI and out of the request metrics. An
        application imports one configuration.
        """
        if not isinstance(path, str) or not path.startswith("/") or "{" in path:
            raise _usage(f'path={path!r} must be a static path starting with "/", e.g. "/metrics"', "path")
        if isinstance(guards, type) or not isinstance(guards, Iterable):
            raise _usage(f"guards={guards!r} must be a list of guard classes", "guards")
        guard_classes = tuple(guards)
        for guard in guard_classes:
            if not isinstance(guard, type) or not callable(getattr(guard, "can_activate", None)):
                raise GuardConfigError(
                    f"{_HELPER}: guard {guard!r} must be a class defining 'can_activate(context)'",
                    detail={"helper": _HELPER, "reason": "invalid_guard"},
                )
        try:
            bounds = checked_buckets(buckets)
            MetricsRegistry(max_series=max_series)
        except ValueError as exc:
            option = "buckets" if str(exc).startswith("buckets") else "max_series"
            raise _usage(str(exc), option) from None
        options = MetricsOptions(path, guard_classes, bounds, max_series)
        return cls.configure(options, is_global=is_global)


__all__ = ["METRICS_ENDPOINT", "OTHER_METHOD", "MetricsModule", "MetricsOptions", "RequestRecorder"]
