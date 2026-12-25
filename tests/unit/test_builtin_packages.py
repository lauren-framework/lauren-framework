"""How ``lauren.logging`` and ``lauren.middlewares`` fit into the framework: imports and names."""

from __future__ import annotations

import subprocess
import sys

import pytest

import lauren.logging as lauren_logging
from lauren.logging import LogEvent, LogLevel, LogRecord


def _run(code: str) -> str:
    result = subprocess.run([sys.executable, "-c", code], capture_output=True, text=True, timeout=120)
    assert result.returncode == 0, result.stderr
    return result.stdout.strip()


OPTIONAL = "('structlog', 'opentelemetry', 'redis', 'brotli', 'backports')"


def test_import_lauren_loads_neither_package():
    loaded = _run(
        "import sys, lauren\n"
        "print([m for m in sys.modules if m.startswith(('lauren.middlewares', 'lauren.logging.'))"
        f" or m.split('.')[0] in {OPTIONAL}])"
    )
    assert loaded == "[]"


def test_no_optional_library_is_imported_until_it_is_used():
    loaded = _run(
        "import sys, lauren.middlewares\n"
        "from lauren.logging import *\n"
        f"print([m for m in sys.modules if m.split('.')[0] in {OPTIONAL}])"
    )
    assert loaded == "[]"


@pytest.mark.parametrize("package", ["lauren.logging", "lauren.middlewares"])
def test_every_public_name_exists(package):
    module = sys.modules.get(package) or __import__(package, fromlist=["*"])
    assert len(module.__all__) == len(set(module.__all__))
    for name in module.__all__:
        assert getattr(module, name) is not None


def test_lazy_names_are_listed_and_cached():
    assert set(lauren_logging._LAZY) <= set(lauren_logging.__all__)
    assert set(lauren_logging.__all__) <= set(dir(lauren_logging))
    service = lauren_logging.LoggingService
    assert vars(lauren_logging)["LoggingService"] is service
    with pytest.raises(AttributeError, match="no attribute 'Nope'"):
        lauren_logging.Nope  # noqa: B018


def test_loggers_keep_their_identity():
    """Pickles, reprs and DI tokens name the module the loggers have always lived in."""
    for name in (
        "Logger",
        "ConsoleLogger",
        "JsonLogger",
        "NullLogger",
        "InMemoryLogger",
        "LogLevel",
        "LogRecord",
    ):
        assert getattr(lauren_logging, name).__module__ == "lauren.logging"


def test_the_level_is_shared_and_the_records_are_not():
    from lauren.logging.backends import LogEvent as BackendEvent
    from lauren.logging.service import LogLevel as ServiceLevel

    assert ServiceLevel is LogLevel
    assert BackendEvent is LogEvent
    assert LogEvent is not LogRecord
    assert not hasattr(lauren_logging.backends, "LogRecord")


def test_the_framework_loggers_know_critical():
    import io

    from lauren.logging import ConsoleLogger, default_logger

    stream = io.StringIO()
    ConsoleLogger(stream=stream, use_colour=True).log_record(LogRecord(LogLevel.CRITICAL, "down"))
    assert "CRIT" in stream.getvalue()

    logger = default_logger(level="critical", format="json", stream=stream)
    assert logger.level is LogLevel.CRITICAL
    before = stream.getvalue()
    logger.error("below the threshold")
    assert stream.getvalue() == before


def test_opentelemetry_missing_says_what_to_install(monkeypatch):
    monkeypatch.setitem(sys.modules, "opentelemetry.trace", None)
    with pytest.raises(ImportError, match=r"\[otel\] extra"):
        lauren_logging.OpenTelemetryProcessor()
