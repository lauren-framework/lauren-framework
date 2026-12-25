"""``MetricsRegistry``: definitions, bounded cardinality and the text exposition (``lauren.metrics``)."""

from __future__ import annotations

import logging
import math
import subprocess
import sys
import threading

import pytest
from prometheus_client.openmetrics.parser import text_string_to_metric_families as parse_openmetrics
from prometheus_client.parser import text_string_to_metric_families as parse_text

from lauren.exceptions import DecoratorUsageError, GuardConfigError
from lauren.metrics import DEFAULT_BUCKETS, OVERFLOW, MetricsModule, MetricsRegistry


def _parsed(registry: MetricsRegistry, *, openmetrics: bool = False) -> dict:
    parse = parse_openmetrics if openmetrics else parse_text
    return {family.name: family for family in parse(registry.render(openmetrics=openmetrics))}


def _samples(family) -> dict:
    return {(s.name, *sorted(s.labels.items())): s.value for s in family.samples}


def test_text_format_exactly() -> None:
    registry = MetricsRegistry()
    registry.counter("jobs", "Jobs.", labels=["kind"]).labels(kind="mail").inc(2)
    registry.gauge("depth", "Depth.").set(-1.5)
    registry.histogram("wait_seconds", "Wait.", buckets=[0.1, 1]).observe(0.1)

    assert registry.render() == (
        "# HELP jobs_total Jobs.\n"
        "# TYPE jobs_total counter\n"
        'jobs_total{kind="mail"} 2.0\n'
        "# HELP depth Depth.\n"
        "# TYPE depth gauge\n"
        "depth -1.5\n"
        "# HELP wait_seconds Wait.\n"
        "# TYPE wait_seconds histogram\n"
        'wait_seconds_bucket{le="0.1"} 1\n'
        'wait_seconds_bucket{le="1.0"} 1\n'
        'wait_seconds_bucket{le="+Inf"} 1\n'
        "wait_seconds_count 1\n"
        "wait_seconds_sum 0.1\n"
    )


def test_openmetrics_names_the_counter_family_without_total_and_ends_with_eof() -> None:
    registry = MetricsRegistry()
    registry.counter("jobs_total", "Jobs.").inc()

    assert registry.render(openmetrics=True) == (
        "# HELP jobs Jobs.\n# TYPE jobs counter\njobs_total 1.0\n# EOF\n"
    )


@pytest.mark.parametrize("openmetrics", [False, True])
def test_reference_parser_reads_back_awkward_text(openmetrics: bool) -> None:
    value = 'back\\slash "quote" new\nline \\n é {a="b"} #'
    registry = MetricsRegistry()
    registry.counter("odd", 'Help \\ "quoted"\nsecond line', labels=["v"]).labels(v=value).inc()

    (family,) = _parsed(registry, openmetrics=openmetrics).values()

    assert family.documentation == 'Help \\ "quoted"\nsecond line'
    assert [s.labels["v"] for s in family.samples] == [value]


@pytest.mark.parametrize("openmetrics", [False, True])
def test_reference_parser_reads_special_numbers(openmetrics: bool) -> None:
    registry = MetricsRegistry()
    gauge = registry.gauge("g", "G.", labels=["v"])
    for number in (math.inf, -math.inf, math.nan, 1e-7, 1e300, 2**60):
        gauge.labels(v=number).set(number)

    samples = _parsed(registry, openmetrics=openmetrics)["g"].samples

    assert [repr(s.value) for s in samples] == [
        "inf", "-inf", "nan", "1e-07", "1e+300", repr(float(2**60)),
    ]  # fmt: skip


@pytest.mark.parametrize("openmetrics", [False, True])
def test_histogram_buckets_are_cumulative_and_inclusive(openmetrics: bool) -> None:
    registry = MetricsRegistry()
    histogram = registry.histogram("h", "H.", labels=["l"], buckets=[1, 2, math.inf])
    for value in (0.5, 1, 1.5, 2, 99):
        histogram.labels(l="x").observe(value)

    samples = _samples(_parsed(registry, openmetrics=openmetrics)["h"])

    assert histogram.buckets == (1.0, 2.0)
    assert samples["h_bucket", ("l", "x"), ("le", "1.0")] == 2
    assert samples["h_bucket", ("l", "x"), ("le", "2.0")] == 4
    assert samples["h_bucket", ("l", "x"), ("le", "+Inf")] == 5
    assert samples["h_count", ("l", "x")] == 5
    assert samples["h_sum", ("l", "x")] == 104


def test_gauge_goes_up_and_down() -> None:
    registry = MetricsRegistry()
    gauge = registry.gauge("g", "G.")
    gauge.set(5)
    gauge.inc(2)
    gauge.dec()

    assert "\ng 6.0\n" in registry.render()


def test_series_beyond_the_limit_share_one_overflow_series(caplog: pytest.LogCaptureFixture) -> None:
    registry = MetricsRegistry(max_series=2)
    counter = registry.counter("c", "C.", labels=["a", "b"])

    with caplog.at_level(logging.WARNING, logger="lauren"):
        for number in range(10):
            counter.labels(a=number, b="x").inc()
        counter.labels(a=0, b="x").inc()  # an existing series keeps working
        counter.labels(a=OVERFLOW, b=OVERFLOW).inc()  # a caller cannot forge a duplicate series

    samples = [(s.labels["a"], s.labels["b"], s.value) for s in _parsed(registry)["c"].samples]
    assert samples == [("0", "x", 2.0), ("1", "x", 1.0), (OVERFLOW, OVERFLOW, 9.0)]
    (record,) = caplog.records
    assert "max_series=2" in record.getMessage()


def test_metric_limit_overrides_the_registry_default() -> None:
    registry = MetricsRegistry(max_series=1)
    counter = registry.counter("c", "C.", labels=["a"], max_series=3)
    for value in "xyz":
        counter.labels(a=value).inc()

    assert OVERFLOW not in registry.render()


def test_same_definition_returns_the_same_metric() -> None:
    registry = MetricsRegistry()

    assert registry.counter("c", "C.", labels=["a"]) is registry.counter("c_total", "C.", labels=["a"])


@pytest.mark.parametrize(
    "register",
    [
        lambda r: r.counter("taken", "Other help."),
        lambda r: r.counter("taken", "T.", labels=["a"]),
        lambda r: r.gauge("taken", "T."),
        lambda r: r.gauge("taken_total", "T."),
        lambda r: r.counter("h_count", "T."),
        lambda r: r.histogram("h", "H.", buckets=[1]),
    ],
)
def test_clashing_definition_is_an_error(register) -> None:
    registry = MetricsRegistry()
    registry.counter("taken", "T.")
    registry.histogram("h", "H.")

    with pytest.raises(ValueError, match="another definition"):
        register(registry)


@pytest.mark.parametrize(
    ("register", "message"),
    [
        (lambda r: r.counter("1st", "x"), "invalid metric name"),
        (lambda r: r.counter("with-dash", "x"), "invalid metric name"),
        (lambda r: r.counter("newline\n", "x"), "invalid metric name"),
        (lambda r: r.counter("_total", "x"), "invalid metric name"),
        (lambda r: r.counter("c", None), "help must be a string"),
        (lambda r: r.counter("c", "x", labels="abc"), "list of names"),
        (lambda r: r.counter("c", "x", labels=["a:b"]), "invalid label name"),
        (lambda r: r.counter("c", "x", labels=["__a"]), "invalid label name"),
        (lambda r: r.counter("c", "x", labels=["a", "a"]), "duplicate label names"),
        (lambda r: r.counter("c", "x", max_series=0), "max_series"),
        (lambda r: r.histogram("h", "x", labels=["le"]), "reserved"),
        (lambda r: r.histogram("h", "x", buckets=[]), "buckets must be"),
        (lambda r: r.histogram("h", "x", buckets=[2, 1]), "buckets must be"),
        (lambda r: r.histogram("h", "x", buckets=[1, math.nan]), "buckets must be"),
        (lambda r: r.histogram("h", "x", buckets=3), "buckets must be"),
    ],
)
def test_invalid_definition_is_an_error(register, message: str) -> None:
    with pytest.raises(ValueError, match=message):
        register(MetricsRegistry())


def test_misuse_is_an_error() -> None:
    registry = MetricsRegistry()
    labelled = registry.counter("c", "C.", labels=["a"])

    with pytest.raises(ValueError, match="has labels"):
        labelled.inc()
    with pytest.raises(ValueError, match=r"has the labels \['a'\], got \['b'\]"):
        labelled.labels(b=1)
    with pytest.raises(ValueError, match="only goes up"):
        labelled.labels(a=1).inc(-1)
    with pytest.raises(ValueError, match="NaN"):
        registry.histogram("h", "H.").observe(math.nan)


def test_updates_from_several_threads_are_not_lost() -> None:
    registry = MetricsRegistry()
    counter = registry.counter("c", "C.", labels=["a"])

    def work() -> None:
        for number in range(5000):
            counter.labels(a=number % 3).inc()

    threads = [threading.Thread(target=work) for _ in range(4)]
    for thread in threads:
        thread.start()
    for thread in threads:
        thread.join()

    assert sum(s.value for s in _parsed(registry)["c"].samples) == 20000


@pytest.mark.parametrize(
    "options",
    [
        {"path": "metrics"},
        {"path": "/metrics/{x}"},
        {"guards": dict},
        {"buckets": [1, 1]},
        {"max_series": 0},
    ],
)
def test_for_root_rejects_invalid_options(options: dict) -> None:
    with pytest.raises(DecoratorUsageError, match=next(iter(options))):
        MetricsModule.for_root(**options)


def test_for_root_rejects_a_guard_without_can_activate() -> None:
    with pytest.raises(GuardConfigError, match="can_activate"):
        MetricsModule.for_root(guards=[dict])


def test_the_module_is_a_namespace() -> None:
    with pytest.raises(TypeError, match="for_root"):
        MetricsModule()


def test_default_buckets_are_valid() -> None:
    assert MetricsRegistry().histogram("h", "H.").buckets == DEFAULT_BUCKETS


def test_importing_lauren_does_not_load_metrics() -> None:
    code = "import sys, lauren; print([m for m in sys.modules if 'metrics' in m and m.startswith('lauren')])"
    done = subprocess.run([sys.executable, "-c", code], capture_output=True, text=True, check=True)

    assert done.stdout.strip() == "[]"
