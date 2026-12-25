"""``MetricsRegistry``: counters, gauges and histograms with bounded cardinality, and their text form."""

from __future__ import annotations

import logging
import math
import re
from bisect import bisect_left
from collections.abc import Callable, Iterable
from threading import Lock
from typing import Any, ClassVar, Generic, TypeVar

#: Default histogram bounds in seconds (``+Inf`` is implied).
DEFAULT_BUCKETS: tuple[float, ...] = (0.005, 0.01, 0.025, 0.05, 0.1, 0.25, 0.5, 1.0, 2.5, 5.0, 10.0)
#: The value of every label of the series that collects what exceeds ``max_series``.
OVERFLOW = "<overflow>"
DEFAULT_MAX_SERIES = 1000

TEXT_CONTENT_TYPE = "text/plain; version=0.0.4; charset=utf-8"
OPENMETRICS_CONTENT_TYPE = "application/openmetrics-text; version=1.0.0; charset=utf-8"

_NAME = re.compile(r"[a-zA-Z_:][a-zA-Z0-9_:]*")
_LABEL = re.compile(r"[a-zA-Z_][a-zA-Z0-9_]*")
_logger = logging.getLogger("lauren")


# ---------------------------------------------------------------------------
# Series: one per combination of label values
# ---------------------------------------------------------------------------


class CounterSeries:
    """One counter time series. Get it from :meth:`Counter.labels`; it may be kept and reused."""

    __slots__ = ("_lock", "_value")

    def __init__(self) -> None:
        self._lock = Lock()
        self._value = 0.0

    def inc(self, amount: float = 1) -> None:
        """Add ``amount`` (``>= 0``; a negative one raises :class:`ValueError`)."""
        if not amount >= 0:
            raise ValueError(f"a counter only goes up, got inc({amount!r}); use a gauge")
        with self._lock:
            self._value += amount


class GaugeSeries:
    """One gauge time series. Get it from :meth:`Gauge.labels`; it may be kept and reused."""

    __slots__ = ("_lock", "_value")

    def __init__(self) -> None:
        self._lock = Lock()
        self._value = 0.0

    def set(self, value: float) -> None:
        """Replace the value."""
        with self._lock:
            self._value = float(value)

    def inc(self, amount: float = 1) -> None:
        """Add ``amount``."""
        with self._lock:
            self._value += amount

    def dec(self, amount: float = 1) -> None:
        """Subtract ``amount``."""
        self.inc(-amount)


class HistogramSeries:
    """One histogram time series. Get it from :meth:`Histogram.labels`; it may be kept and reused."""

    __slots__ = ("_bounds", "_counts", "_lock", "_sum")

    def __init__(self, bounds: tuple[float, ...]) -> None:
        self._bounds = bounds
        self._counts = [0] * (len(bounds) + 1)  # per bucket; cumulated when rendered
        self._lock = Lock()
        self._sum = 0.0

    def observe(self, value: float) -> None:
        """Count ``value`` in its bucket (upper bounds are inclusive)."""
        if value != value:
            raise ValueError("a histogram cannot observe NaN")
        index = bisect_left(self._bounds, value)
        with self._lock:
            self._counts[index] += 1
            self._sum += value


# ---------------------------------------------------------------------------
# Metrics: a name, a help text, label names and their series
# ---------------------------------------------------------------------------

S = TypeVar("S", CounterSeries, GaugeSeries, HistogramSeries)


class _Metric(Generic[S]):
    kind: ClassVar[str]

    def __init__(
        self,
        name: str,
        help: str,
        label_names: tuple[str, ...],
        max_series: int,
        new_series: Callable[[], S],
    ) -> None:
        self.name = name
        self.help = help
        self.label_names = label_names
        self.max_series = max_series
        self._new_series: Callable[[], S] = new_series
        self._names = frozenset(label_names)
        self._series: dict[tuple[str, ...], S] = {}
        self._lock = Lock()
        # A metric without labels is one series, exposed from the start.
        self._only: S | None = None if label_names else self._create(())

    def labels(self, /, **values: object) -> S:
        """The series with these label values, created on first use.

        Every label must be given; values are converted with ``str``. Once the
        metric has ``max_series`` series, a new combination gets the shared
        overflow series, whose labels are all ``"<overflow>"``.
        """
        if values.keys() != self._names:
            raise ValueError(
                f"metric {self.name!r} has the labels {list(self.label_names)}, got {sorted(values)}"
            )
        key = tuple([str(values[name]) for name in self.label_names])
        found = self._series.get(key)
        return found if found is not None else self._create(key)

    def _create(self, key: tuple[str, ...]) -> S:
        with self._lock:
            if key not in self._series and len(self._series) >= self.max_series:
                key = (OVERFLOW,) * len(self.label_names)
            found = self._series.get(key)
            if found is not None:
                return found
            series = self._series[key] = self._new_series()
            overflowed = len(self._series) > self.max_series
        if overflowed:  # the overflow series was just created: once per metric
            _logger.warning(
                "Metric %r reached max_series=%d; further label combinations are recorded as %r. "
                "A label probably carries an unbounded value (an id, a raw path).",
                self.name,
                self.max_series,
                OVERFLOW,
            )
        return series

    def _single(self) -> S:
        if self._only is None:
            raise ValueError(f"metric {self.name!r} has labels; call .labels({', '.join(self.label_names)})")
        return self._only

    def _snapshot(self) -> list[tuple[tuple[str, ...], S]]:
        with self._lock:
            return list(self._series.items())

    def _definition(self) -> tuple[object, ...]:
        return (self.kind, self.help, self.label_names, self.max_series)

    def _sample_names(self) -> frozenset[str]:
        return frozenset({self.name})

    def _samples(self) -> Iterable[str]:
        raise NotImplementedError


class Counter(_Metric[CounterSeries]):
    """A value that only goes up. Create it with :meth:`MetricsRegistry.counter`."""

    kind = "counter"

    def inc(self, amount: float = 1) -> None:
        """Add ``amount`` to a counter without labels."""
        self._single().inc(amount)

    def _sample_names(self) -> frozenset[str]:
        return frozenset({self.name, f"{self.name}_total", f"{self.name}_created"})

    def _samples(self) -> Iterable[str]:
        for key, series in self._snapshot():
            yield f"{self.name}_total{_label_set(self.label_names, key)} {_number(series._value)}\n"


class Gauge(_Metric[GaugeSeries]):
    """A value that goes up and down. Create it with :meth:`MetricsRegistry.gauge`."""

    kind = "gauge"

    def set(self, value: float) -> None:
        """Replace the value of a gauge without labels."""
        self._single().set(value)

    def inc(self, amount: float = 1) -> None:
        """Add ``amount`` to a gauge without labels."""
        self._single().inc(amount)

    def dec(self, amount: float = 1) -> None:
        """Subtract ``amount`` from a gauge without labels."""
        self._single().dec(amount)

    def _samples(self) -> Iterable[str]:
        for key, series in self._snapshot():
            yield f"{self.name}{_label_set(self.label_names, key)} {_number(series._value)}\n"


class Histogram(_Metric[HistogramSeries]):
    """Observations counted in buckets. Create it with :meth:`MetricsRegistry.histogram`."""

    kind = "histogram"

    def __init__(
        self, name: str, help: str, label_names: tuple[str, ...], max_series: int, buckets: tuple[float, ...]
    ) -> None:
        self.buckets = buckets
        super().__init__(name, help, label_names, max_series, lambda: HistogramSeries(buckets))

    def observe(self, value: float) -> None:
        """Count ``value`` in a histogram without labels."""
        self._single().observe(value)

    def _definition(self) -> tuple[object, ...]:
        return (*super()._definition(), self.buckets)

    def _sample_names(self) -> frozenset[str]:
        return frozenset({self.name, *(f"{self.name}_{s}" for s in ("bucket", "count", "sum", "created"))})

    def _samples(self) -> Iterable[str]:
        names = (*self.label_names, "le")
        bounds = [*(_number(bound) for bound in self.buckets), "+Inf"]
        for key, series in self._snapshot():
            with series._lock:
                counts, total = list(series._counts), series._sum
            running = 0
            for bound, count in zip(bounds, counts):
                running += count
                yield f"{self.name}_bucket{_label_set(names, (*key, bound))} {running}\n"
            labels = _label_set(self.label_names, key)
            yield f"{self.name}_count{labels} {running}\n"
            yield f"{self.name}_sum{labels} {_number(total)}\n"


# ---------------------------------------------------------------------------
# Exposition
# ---------------------------------------------------------------------------


def _number(value: float) -> str:
    if value == math.inf:
        return "+Inf"
    if value == -math.inf:
        return "-Inf"
    return "NaN" if value != value else repr(float(value))


def _escape_help(text: str) -> str:
    return text.replace("\\", "\\\\").replace("\n", "\\n")


def _escape(text: str) -> str:
    return _escape_help(text).replace('"', '\\"')


def _label_set(names: tuple[str, ...], values: tuple[str, ...]) -> str:
    if not names:
        return ""
    return "{" + ",".join([f'{name}="{_escape(value)}"' for name, value in zip(names, values)]) + "}"


# ---------------------------------------------------------------------------
# The registry
# ---------------------------------------------------------------------------

M = TypeVar("M", bound="_Metric[Any]")


class MetricsRegistry:
    """The metrics of one application; inject it to add your own.

    ``MetricsModule.for_root()`` provides one per app, already holding the
    request metrics. It can also be built by hand, in a test or a script.
    ``max_series`` is the default bound on the series of each metric.

    Asking twice for the same metric returns the same object, so a short-lived
    provider can do it in its constructor. A different definition under a
    name in use raises :class:`ValueError`, as an invalid name does. All
    methods may be called from any thread.
    """

    def __init__(self, *, max_series: int = DEFAULT_MAX_SERIES) -> None:
        self._max_series = _checked_limit(max_series)
        self._metrics: dict[str, _Metric[Any]] = {}
        self._lock = Lock()
        #: Called before rendering: brings values that are computed on demand up to date.
        self._refresh: list[Callable[[], None]] = []

    def counter(
        self, name: str, help: str, *, labels: Iterable[str] = (), max_series: int | None = None
    ) -> Counter:
        """Create (or get) a counter. Its series is called ``name`` plus ``_total``, added when missing."""
        names = _checked(name, help, labels)
        limit = self._limit(max_series)
        return self._add(Counter(name.removesuffix("_total"), help, names, limit, CounterSeries))

    def gauge(
        self, name: str, help: str, *, labels: Iterable[str] = (), max_series: int | None = None
    ) -> Gauge:
        """Create (or get) a gauge."""
        names = _checked(name, help, labels)
        return self._add(Gauge(name, help, names, self._limit(max_series), GaugeSeries))

    def histogram(
        self,
        name: str,
        help: str,
        *,
        labels: Iterable[str] = (),
        buckets: Iterable[float] = DEFAULT_BUCKETS,
        max_series: int | None = None,
    ) -> Histogram:
        """Create (or get) a histogram with these upper bounds, in increasing order (``+Inf`` is implied).

        Each series is ``len(buckets) + 3`` lines of output.
        """
        names = _checked(name, help, labels)
        if "le" in names:
            raise ValueError(f"histogram {name!r}: the label 'le' is reserved for the bucket bound")
        return self._add(Histogram(name, help, names, self._limit(max_series), checked_buckets(buckets)))

    def render(self, *, openmetrics: bool = False) -> str:
        """Every metric in the Prometheus text format 0.0.4, or in OpenMetrics 1.0."""
        for refresh in self._refresh:
            refresh()
        with self._lock:
            metrics = list(self._metrics.values())
        out: list[str] = []
        for metric in metrics:
            # The formats differ in three details: what a counter's metadata is
            # called, the escaping of its help text, and the end marker.
            family = metric.name
            if metric.kind == "counter" and not openmetrics:
                family += "_total"
            help_text = _escape(metric.help) if openmetrics else _escape_help(metric.help)
            out.append(f"# HELP {family} {help_text}\n# TYPE {family} {metric.kind}\n")
            out.extend(metric._samples())
        if openmetrics:
            out.append("# EOF\n")
        return "".join(out)

    def _limit(self, max_series: int | None) -> int:
        return self._max_series if max_series is None else _checked_limit(max_series)

    def _add(self, metric: M) -> M:
        with self._lock:
            existing = self._metrics.get(metric.name)
            if existing is not None and existing._definition() == metric._definition():
                return existing  # type: ignore[return-value]
            wanted = metric._sample_names()
            for other in self._metrics.values():
                if not wanted.isdisjoint(other._sample_names()):
                    raise ValueError(
                        f"cannot register the {metric.kind} {metric.name!r}: the {other.kind} {other.name!r} "
                        "uses the same series name with another definition"
                    )
            self._metrics[metric.name] = metric
        return metric


def _checked(name: str, help: str, labels: Iterable[str]) -> tuple[str, ...]:
    if not isinstance(name, str) or not _NAME.fullmatch(name) or name == "_total":
        raise ValueError(f"invalid metric name {name!r}: use letters, digits, '_' and ':', not first a digit")
    if not isinstance(help, str):
        raise ValueError(f"metric {name!r}: help must be a string, got {help!r}")
    if isinstance(labels, str):
        raise ValueError(f"metric {name!r}: labels must be a list of names, got the string {labels!r}")
    names = tuple(labels)
    for label in names:
        if not isinstance(label, str) or not _LABEL.fullmatch(label) or label.startswith("__"):
            raise ValueError(
                f"metric {name!r}: invalid label name {label!r}: use letters, digits and '_', "
                "not first a digit or '__'"
            )
    if len(set(names)) != len(names):
        raise ValueError(f"metric {name!r}: duplicate label names in {list(names)}")
    return names


def _checked_limit(max_series: int) -> int:
    if not isinstance(max_series, int) or isinstance(max_series, bool) or max_series < 1:
        raise ValueError(f"max_series must be an int >= 1, got {max_series!r}")
    return max_series


def checked_buckets(buckets: Iterable[float]) -> tuple[float, ...]:
    """The finite upper bounds as floats; :class:`ValueError` unless they strictly increase."""
    try:
        bounds = tuple(float(bound) for bound in buckets)
    except (TypeError, ValueError):
        raise ValueError(f"buckets must be a list of numbers, got {buckets!r}") from None
    if bounds and bounds[-1] == math.inf:
        bounds = bounds[:-1]
    if not bounds or not all(map(math.isfinite, bounds)) or any(a >= b for a, b in zip(bounds, bounds[1:])):
        raise ValueError(f"buckets must be finite, strictly increasing and not empty, got {list(bounds)}")
    return bounds


__all__ = [
    "DEFAULT_BUCKETS",
    "DEFAULT_MAX_SERIES",
    "OPENMETRICS_CONTENT_TYPE",
    "OVERFLOW",
    "TEXT_CONTENT_TYPE",
    "Counter",
    "CounterSeries",
    "Gauge",
    "GaugeSeries",
    "Histogram",
    "HistogramSeries",
    "MetricsRegistry",
    "checked_buckets",
]
