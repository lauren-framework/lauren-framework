"""Regression tests: what logging must survive, and what it must not let through."""

from __future__ import annotations

import io
import json
import logging
import multiprocessing
import os
import subprocess
import sys
import threading
import time
from typing import Any

import pytest

from lauren.logging import (
    ConsoleBackend,
    ContextvarsProcessor,
    ExceptionInfo,
    FanOutBackend,
    FileBackend,
    InMemoryBackend,
    LoggingConfig,
    LoggingModule,
    LoggingService,
    LogLevel,
    QueueBackend,
    RedactSecrets,
    RotatingFileBackend,
    StdlibBackend,
    scope,
)
from lauren.logging.backends import LogEvent


def _record(message: Any = "hi", *, name: str = "t", **extra: Any) -> LogEvent:
    return LogEvent(level=LogLevel.INFO, message=message, logger_name=name, extra=extra)


def _service(*processors: Any, **config: Any) -> tuple[LoggingService, InMemoryBackend]:
    backend = InMemoryBackend()
    return (
        LoggingService(LoggingConfig(backend=backend, processors=processors, **config)),
        backend,
    )


class Unprintable:
    def __str__(self) -> str:
        raise RuntimeError("no string for you")

    __repr__ = __str__


class BadError(Exception):
    def __str__(self) -> str:
        raise RuntimeError("no string for you")


# ---------------------------------------------------------------------------
# Log injection
# ---------------------------------------------------------------------------

FORGED = "ok\n12:00:00.000 ERROR    root forged\r\x1b[2J\u2028x"


@pytest.mark.parametrize("make", [ConsoleBackend, StdlibBackend])
def test_text_backends_write_one_line_per_record(make: Any, request: Any):
    stream = io.StringIO()
    backend = make(stream=stream)
    backend.emit(_record(FORGED, name=request.node.name, user=FORGED, **{"k\ney": "v\nv"}))
    out = stream.getvalue()
    assert out.count("\n") == 1
    assert out.endswith("\n")
    assert not {"\r", "\x1b", "\u2028"} & set(out)
    assert "\\n12:00:00.000" in out


@pytest.mark.parametrize("make", [ConsoleBackend, StdlibBackend])
def test_an_exception_message_cannot_forge_an_entry(make: Any, request: Any):
    stream = io.StringIO()
    config = LoggingConfig(backend=make(stream=stream), name=request.node.name)
    LoggingService(config).error("failed", exc=ValueError("x\nFORGED line\x1b[2J"))
    lines = stream.getvalue().rstrip("\n").split("\n")
    assert len(lines) > 1
    assert all(line.startswith("  ") for line in lines[1:])
    assert "\x1b" not in stream.getvalue()


# ---------------------------------------------------------------------------
# Redaction
# ---------------------------------------------------------------------------

TOKEN = "s3cr3t-Token-Value-0123456789"
CARD = "4111111111111111"


@pytest.mark.parametrize(
    "extra",
    [
        {"token": TOKEN},
        {"db_password": TOKEN},
        {"userPassword": TOKEN},
        {"headers": {"X-Api-Key": TOKEN, "Set-Cookie": TOKEN}},
        {"headers": {"Proxy-Authorization": TOKEN}},
        {"headers": [("authorization", TOKEN), ("accept", "*/*")]},
        {"headers": [(b"cookie", TOKEN.encode())]},
        {"users": [{"name": "a", "password": TOKEN}]},
        {"deep": ({"a": [{"client_secret": TOKEN}]},)},
        {"aws_secret_access_key": TOKEN},
        {"note": f"Authorization: Bearer {TOKEN}"},
        {"header": f"authorization: Basic {TOKEN}"},
        {"url": f"https://x.test/cb?code=1&access_token={TOKEN}&next=/"},
        {"url": f"/reset?token={TOKEN}"},
        {"dsn": f"postgresql://app:{TOKEN}@db:5432/app"},
        {"raw": f"token={TOKEN}".encode()},
    ],
    ids=lambda extra: next(iter(extra)),
)
def test_secrets_in_extra_are_redacted(extra: dict[str, Any]):
    cleaned = RedactSecrets()(_record(**extra))
    assert TOKEN not in repr(cleaned)
    assert "[REDACTED]" in repr(cleaned.extra)


@pytest.mark.parametrize(
    "extra",
    [
        {"token_count": 3, "password_hint": "blue", "keyboard": "us", "author": "a"},
        {"timestamp_ms": "1700000000123", "path": "/users?page=2&sort=name"},
        {"url": "https://example.test:8443/a@b", "tokens": 12},
    ],
)
def test_ordinary_fields_are_left_alone(extra: dict[str, Any]):
    record = _record(**extra)
    assert RedactSecrets()(record) is record


def test_url_and_query_keep_what_is_not_secret():
    out = RedactSecrets()(_record(url=f"postgresql://app:{TOKEN}@db/app?sslmode=require&token={TOKEN}&a=1"))
    assert out.extra["url"] == ("postgresql://app:[REDACTED]@db/app?sslmode=require&token=[REDACTED]&a=1")


def test_card_numbers_in_values_are_redacted_and_input_is_not_mutated():
    payload = {"items": [{"pan": CARD}]}
    out = RedactSecrets()(_record(order=payload))
    assert CARD not in repr(out.extra)
    assert payload == {"items": [{"pan": CARD}]}


def test_objects_are_checked_as_they_would_be_written():
    class Login:
        def __repr__(self) -> str:
            return f"Login(user='a', password={TOKEN})"

    assert TOKEN not in str(RedactSecrets()(_record(login=Login())).extra)


@pytest.mark.parametrize("format", ["text", "json"])
def test_secrets_in_an_exception_reach_no_backend(format: str, tmp_path: Any):
    stream, console = io.StringIO(), io.StringIO()
    file = FileBackend(tmp_path / "app.log")
    memory = InMemoryBackend()
    service = LoggingService(
        LoggingConfig(
            backend=FanOutBackend(
                [
                    StdlibBackend(format=format, stream=stream),
                    ConsoleBackend(stream=console),
                    file,
                    memory,
                ],
                fail_silently=False,
            ),
            processors=[RedactSecrets()],
            name=f"redact-exc-{format}",
            propagate_uncaught=False,
        )
    )
    try:
        raise ValueError(f"GET /cb?access_token={TOKEN} failed")
    except ValueError:
        service.exception("upstream")
    file.close()
    for text in (
        stream.getvalue(),
        console.getvalue(),
        (tmp_path / "app.log").read_text(),
    ):
        assert "ValueError" in text
        assert TOKEN not in text
    assert memory.records[0].exc_info is None


def test_an_exception_without_secrets_stays_live():
    service, backend = _service(RedactSecrets())
    error = ValueError("plain")
    service.error("x", exc=error)
    assert backend.records[0].exc_info is error


@pytest.mark.parametrize("unit", ["a-", "a_", "eyJ", "eyJa.", "http", "1", "Bearer ", "a://"])
def test_redaction_time_is_linear_in_the_input(unit: str):
    def cost(size: int) -> float:
        record = _record(unit * (size // len(unit)))
        # Not ``process_time``: it advances in 16 ms steps on Windows.
        started = time.perf_counter()
        RedactSecrets()(record)
        return time.perf_counter() - started

    # 16 times the input: linear matching takes about 16 times as long, quadratic
    # matching 256 times. The limit is far from both, because a busy machine is noisy.
    small = max(min(cost(10_000) for _ in range(5)), 0.0005)
    assert min(cost(160_000) for _ in range(5)) < small * 100


def test_cycles_do_not_defeat_redaction():
    loop: dict[str, Any] = {"password": TOKEN}
    loop["self"] = loop
    wide: list[Any] = []
    wide += [wide, wide]
    out = RedactSecrets()(_record(loop=loop, wide=wide))
    assert TOKEN not in repr(out.extra)
    assert json.dumps(out.extra)


def test_a_failing_redactor_withholds_the_record(capsys: Any):
    class Broken(RedactSecrets):
        def _scrub_text(self, text: str, **_: Any) -> str:
            raise RuntimeError(f"broke on {TOKEN}")

    service, backend = _service(Broken())
    service.warn("m", password=TOKEN)
    [record] = backend.records
    assert record.level is LogLevel.WARN
    assert "withheld" in record.message
    assert TOKEN not in repr(record)
    assert TOKEN not in capsys.readouterr().err


def test_text_patterns_can_be_limited_to_the_message():
    out = RedactSecrets(scrub_values=False)(_record(f"token={TOKEN}", url=f"/?token={TOKEN}", password=TOKEN))
    assert TOKEN not in out.message
    assert out.extra == {"url": f"/?token={TOKEN}", "password": "[REDACTED]"}


# ---------------------------------------------------------------------------
# Values that cannot be serialised
# ---------------------------------------------------------------------------


def _hostile() -> dict[str, Any]:
    cycle: list[Any] = []
    cycle.append(cycle)
    deep: Any = "end"
    for _ in range(5000):
        deep = [deep]
    return {
        "nan": float("nan"),
        "inf": float("inf"),
        "cycle": cycle,
        "deep": deep,
        "keys": {("a", 1): 1, None: 2},
        "bad": Unprintable(),
        "set": {1},
        "bytes": b"\xff",
        "surrogate": "\ud800",
        "event": "e",
        "exception": "mine",
    }


def _strict(line: str) -> dict[str, Any]:
    def reject(token: str) -> Any:
        raise AssertionError(f"not JSON: {token}")

    result: dict[str, Any] = json.loads(line, parse_constant=reject)
    return result


@pytest.mark.parametrize("make", [FileBackend, RotatingFileBackend])
def test_file_backends_write_strict_json_for_any_value(make: Any, tmp_path: Any):
    backend = make(tmp_path / "app.log")
    backend.emit(_record("one", **_hostile()))
    backend.emit(_record("two"))
    backend.close()
    one, two = (_strict(line) for line in (tmp_path / "app.log").read_text().splitlines())
    assert (one["message"], two["message"]) == ("one", "two")
    assert one["nan"] == "nan"
    assert one["cycle"] == ["<circular reference>"]
    assert "unprintable" in one["bad"]
    assert one["keys"] == {"('a', 1)": 1, "None": 2}


def test_other_backends_survive_any_value():
    stream, text = io.StringIO(), io.StringIO()
    StdlibBackend(format="json", stream=stream).emit(_record(name="any", **_hostile()))
    ConsoleBackend(stream=text).emit(_record(bad=Unprintable()))
    assert _strict(stream.getvalue())["nan"] == "nan"
    assert "unprintable" in text.getvalue()


def test_the_exception_field_does_not_replace_a_user_field(tmp_path: Any):
    backend = FileBackend(tmp_path / "app.log")
    error = ExceptionInfo.from_exception(ValueError("boom"))
    backend.emit(_record(exception="mine").evolve(exception=error))
    backend.close()
    payload = _strict((tmp_path / "app.log").read_text())
    assert payload["exception"]["type"] == "ValueError"
    assert payload["extra_exception"] == "mine"


def test_console_escapes_what_the_stream_cannot_encode():
    raw = io.BytesIO()
    stream = io.TextIOWrapper(raw, encoding="ascii")
    ConsoleBackend(stream=stream).emit(_record("caf\u00e9"))
    assert b"caf\\xe9" in raw.getvalue()


# ---------------------------------------------------------------------------
# Failures inside logging
# ---------------------------------------------------------------------------


def test_unprintable_messages_and_exceptions_do_not_raise():
    service, backend = _service(RedactSecrets())
    service.info(Unprintable())  # type: ignore[arg-type]
    service.info(123)  # type: ignore[arg-type]
    service.error("x", exc=BadError())
    assert backend.records[1].message == "123"
    assert backend.records[2].exception is not None


def test_failures_are_reported_once_and_survive_a_closed_stderr(capsys: Any, monkeypatch: Any):
    class Broken:
        def emit(self, record: LogEvent) -> None:
            raise OSError("disk full")

    service = LoggingService(LoggingConfig(backend=Broken()))
    for _ in range(5):
        service.info("x")
    assert capsys.readouterr().err.count("disk full") == 1

    closed = io.StringIO()
    closed.close()
    for stream in (closed, None):
        monkeypatch.setattr(sys, "stderr", stream)
        LoggingService(LoggingConfig(backend=Broken())).info("x")


# ---------------------------------------------------------------------------
# Stdlib: no duplicates, no broken neighbours
# ---------------------------------------------------------------------------


def test_two_stdlib_backends_do_not_duplicate_each_other():
    a, b = io.StringIO(), io.StringIO()
    fanout = FanOutBackend([StdlibBackend(stream=a), StdlibBackend(stream=b)])
    fanout.emit(_record("once", name="dup"))
    assert a.getvalue().count("once") == 1
    assert b.getvalue().count("once") == 1


def test_a_discarded_backend_leaves_no_handler():
    stream = io.StringIO()
    backend = StdlibBackend(stream=stream)
    backend.emit(_record(name="gone"))
    backend.close()
    assert logging.getLogger("gone").handlers == []
    backend = StdlibBackend(stream=stream)
    backend.emit(_record(name="gone"))
    del backend
    assert logging.getLogger("gone").handlers == []
    assert not stream.closed


def test_foreign_records_on_the_same_logger_are_formatted(capsys: Any):
    stream = io.StringIO()
    backend = StdlibBackend(stream=stream)
    backend.emit(_record(name="shared"))
    logging.getLogger("shared").warning("from %s", "elsewhere")
    assert "from elsewhere" in stream.getvalue()
    assert "Logging error" not in capsys.readouterr().err


def test_an_operator_handler_on_the_parent_logger_is_respected():
    stream = io.StringIO()
    parent = logging.getLogger("operator")
    handler = logging.StreamHandler(stream)
    parent.addHandler(handler)
    parent.setLevel(logging.WARNING)
    try:
        backend = StdlibBackend()
        backend.emit(_record("quiet", name="operator.child"))
        backend.emit(_record("loud", name="operator.child").evolve(level=LogLevel.ERROR))
        assert stream.getvalue() == "loud\n"
        assert logging.getLogger("operator.child").handlers == []
        assert parent.level == logging.WARNING
    finally:
        parent.removeHandler(handler)


def test_stdlib_json_includes_trace_ids():
    stream = io.StringIO()
    StdlibBackend(format="json", stream=stream).emit(
        _record(name="traced").evolve(trace_id="a" * 32, span_id="b" * 16)
    )
    payload = json.loads(stream.getvalue())
    assert (payload["trace_id"], payload["span_id"]) == ("a" * 32, "b" * 16)


# ---------------------------------------------------------------------------
# Queue
# ---------------------------------------------------------------------------


class Gate(InMemoryBackend):
    """A sink that blocks until ``open`` is set, and records ``close()``."""

    def __init__(self) -> None:
        super().__init__()
        self.open = threading.Event()
        self.entered = threading.Event()
        self.closed = False

    def emit(self, record: LogEvent) -> None:
        self.entered.set()
        self.open.wait(10)
        super().emit(record)

    def close(self) -> None:
        self.closed = True


def test_queued_values_are_written_as_they_were_logged():
    sink = Gate()
    queue = QueueBackend(sink)
    payload = {"items": [1]}
    queue.emit(_record(order=payload))
    payload["items"].append(2)
    payload.clear()
    sink.open.set()
    queue.close()
    assert sink.records[0].extra == {"order": {"items": [1]}}


def test_close_closes_the_wrapped_backend_and_counts_losses(capsys: Any):
    sink = Gate()
    queue = QueueBackend(sink, max_queue=5)
    queue.emit(_record("stuck"))
    assert sink.entered.wait(5)
    for i in range(3):
        queue.emit(_record(f"r{i}"))
    before = threading.active_count()
    assert queue.flush(timeout=0.01) is False
    assert threading.active_count() == before
    queue.close(drain_timeout=0.05)
    assert queue.dropped == 3
    assert "3 records unwritten" in capsys.readouterr().err
    assert sink.closed is False  # still in use by the stuck thread
    sink.open.set()

    sink = Gate()
    sink.open.set()
    queue = QueueBackend(FanOutBackend([sink]))
    queue.close()
    assert sink.closed is True


def test_queued_records_survive_interpreter_exit(tmp_path: Any):
    path = tmp_path / "app.log"
    script = (
        "import sys, time\n"
        "from lauren.logging import *\n"
        "class Slow(FileBackend):\n"
        "    def emit(self, record):\n"
        "        time.sleep(0.01)\n"
        "        super().emit(record)\n"
        "log = LoggingService(LoggingConfig(backend=QueueBackend(Slow(sys.argv[1]))))\n"
        "for i in range(20):\n"
        "    log.info('x')\n"
    )
    subprocess.run([sys.executable, "-c", script, str(path)], check=True, timeout=300)
    assert len(path.read_text().splitlines()) == 20


def _log_in_child(service: LoggingService) -> None:
    service.info("child")
    service.flush()
    os._exit(0)


@pytest.mark.skipif(not hasattr(os, "fork"), reason="needs os.fork")
@pytest.mark.filterwarnings("ignore:.*fork.*:DeprecationWarning")
def test_the_queue_works_in_a_forked_worker(tmp_path: Any):
    path = tmp_path / "app.log"
    queue = QueueBackend(FileBackend(path))
    service = LoggingService(LoggingConfig(backend=queue))
    service.info("parent")
    assert queue.flush()
    process = multiprocessing.get_context("fork").Process(target=_log_in_child, args=(service,))
    process.start()
    process.join(120)
    assert process.exitcode == 0
    queue.close()
    messages = [json.loads(line)["message"] for line in path.read_text().splitlines()]
    assert messages == ["parent", "child"]


# ---------------------------------------------------------------------------
# Files
# ---------------------------------------------------------------------------


def test_a_failed_rotation_does_not_stop_logging(tmp_path: Any, monkeypatch: Any, capsys: Any):
    path = tmp_path / "app.log"
    backend = RotatingFileBackend(path, max_bytes=200, backups=2)

    def refuse(*_: Any) -> None:
        raise PermissionError("in use")

    monkeypatch.setattr(os, "replace", refuse)
    for i in range(10):
        backend.emit(_record(f"r{i}"))
    backend.close()
    assert len(path.read_text().splitlines()) == 10
    assert capsys.readouterr().err.count("could not rotate") == 1


def test_records_after_close_are_discarded(tmp_path: Any):
    for backend in (
        FileBackend(tmp_path / "a.log"),
        RotatingFileBackend(tmp_path / "b.log"),
    ):
        backend.close()
        backend.emit(_record("late"))
    assert (tmp_path / "a.log").read_text() == ""


def test_rotation_keeps_the_newest_generations(tmp_path: Any):
    path = tmp_path / "app.log"
    backend = RotatingFileBackend(path, max_bytes=1, backups=2)
    for i in range(5):
        backend.emit(_record(f"r{i}"))
    backend.close()
    found = {p.name: json.loads(p.read_text())["message"] for p in sorted(tmp_path.iterdir())}
    assert found == {"app.log": "r4", "app.log.1": "r3", "app.log.2": "r2"}


# ---------------------------------------------------------------------------
# Configuration
# ---------------------------------------------------------------------------


def test_presets():
    development = LoggingConfig.for_development()
    assert isinstance(development.backend, ConsoleBackend)
    assert development.level is LogLevel.DEBUG

    sink = InMemoryBackend()
    production = LoggingConfig.for_production(sink, global_tags={"service": "api"})
    assert production.level is LogLevel.INFO
    assert production.propagate_uncaught is True
    with scope(authorization=TOKEN, request_id="r-1"):
        LoggingService(production).info("x")
    assert sink.records[0].extra == {
        "service": "api",
        "request_id": "r-1",
        "authorization": "[REDACTED]",
    }
    assert LoggingConfig.for_production(sink, processors=[]).processors == ()

    testing, backend = LoggingConfig.for_testing()
    assert testing.backend is backend
    assert testing.propagate_uncaught is False


def test_async_factory_does_not_replace_package_globals():
    from lauren.logging import module as module_file

    original = module_file.LoggingService
    impostor = type("LoggingService", (), {})
    LoggingModule.for_root_async(lambda _: LoggingConfig(backend=InMemoryBackend()), injects=[impostor])
    assert module_file.LoggingService is original


def test_service_flush_and_close_reach_the_backend(capsys: Any):
    calls: list[str] = []

    class Sink:
        def emit(self, record: LogEvent) -> None:
            calls.append("emit")

        def flush(self) -> None:
            calls.append("flush")

        def close(self) -> None:
            raise OSError("nope")

    service = LoggingService(LoggingConfig(backend=FanOutBackend([Sink()])))
    service.flush()
    service.close()
    assert calls == ["flush"]
    assert "nope" in capsys.readouterr().err

    strict = LoggingService(LoggingConfig(backend=Sink(), propagate_uncaught=False))
    with pytest.raises(OSError, match="nope"):
        strict.close()
    LoggingService(LoggingConfig(backend=InMemoryBackend())).close()


def test_flush_waits_for_the_queue():
    class Slow(InMemoryBackend):
        def emit(self, record: LogEvent) -> None:
            time.sleep(0.01)
            super().emit(record)

    sink = Slow()
    queue = QueueBackend(sink)
    for _ in range(5):
        queue.emit(_record())
    assert queue.flush(timeout=None)
    assert len(sink.records) == 5
    queue.close(drain_timeout=None)


def test_prefix_applies_to_every_merged_key():
    with scope(tenant="t"):
        out = ContextvarsProcessor(prefix="ctx.")(_record(a=1))
    assert out.extra == {"ctx.tenant": "t", "a": 1}


def _nested(depth: int) -> dict[str, Any]:
    value: dict[str, Any] = {"password": "hunter2-secret"}
    for _ in range(depth):
        value = {"next": value}
    return value


def test_nesting_beyond_the_limit_is_cut_not_leaked():
    redacted = RedactSecrets()(_record(data=_nested(500)))
    assert redacted is not None
    assert "hunter2" not in str(redacted.extra)


def test_the_queue_accepts_cyclic_and_deep_values():
    sink = InMemoryBackend()
    queue = QueueBackend(sink)
    cyclic: dict[str, Any] = {"a": 1}
    cyclic["self"] = cyclic
    queue.emit(_record(cyclic=cyclic, deep=_nested(500)))
    queue.close()
    [record] = sink.records
    assert record.extra["cyclic"]["a"] == 1
    assert record.extra["cyclic"]["self"] is not cyclic
    assert "hunter2" not in str(record.extra["deep"])


def test_file_json_includes_trace_ids(tmp_path: Any):
    path = tmp_path / "app.log"
    backend = FileBackend(path)
    assert backend.path == path
    backend.emit(_record().evolve(trace_id="t1", span_id="s1"))
    backend.close()
    line = json.loads(path.read_text(encoding="utf-8"))
    assert (line["trace_id"], line["span_id"]) == ("t1", "s1")


def test_logging_resumes_after_the_file_could_not_be_reopened(tmp_path: Any, monkeypatch: pytest.MonkeyPatch):
    from lauren.logging.backends import file

    path = tmp_path / "app.log"
    backend = RotatingFileBackend(path, max_bytes=1, backups=1)
    backend.emit(_record("first"))

    def refuse(*_: Any) -> Any:
        raise PermissionError("no")

    with monkeypatch.context() as patch:
        patch.setattr(file, "_open", refuse)
        with pytest.raises(PermissionError):
            backend.emit(_record("lost"))
    backend.emit(_record("second"))
    backend.close()
    assert json.loads(path.read_text(encoding="utf-8"))["message"] == "second"


def test_stdlib_flush_reaches_its_own_handler_only():
    class Stream(io.StringIO):
        flushed = 0

        def flush(self) -> None:
            self.flushed += 1

    mine, other = Stream(), Stream()
    first, second = StdlibBackend(stream=mine), StdlibBackend(stream=other)
    first.emit(_record(name="flush.shared"))
    second.emit(_record(name="flush.shared"))
    before = (mine.flushed, other.flushed)
    first.flush()
    assert (mine.flushed, other.flushed) == (before[0] + 1, before[1])
    first.close()
    second.close()


def test_stdlib_ignores_handlers_above_a_logger_that_does_not_propagate():
    parent = logging.getLogger("isolated")
    child = logging.getLogger("isolated.child")
    above = logging.StreamHandler(io.StringIO())
    parent.addHandler(above)
    child.propagate = False
    backend = StdlibBackend()
    try:
        backend.emit(_record(name="isolated.child"))
        # Nobody above would see the record, so the backend attached a handler.
        assert len(child.handlers) == 1
    finally:
        backend.close()
        parent.removeHandler(above)
    assert child.handlers == []


def test_foreign_exceptions_are_in_the_json_line():
    stream = io.StringIO()
    backend = StdlibBackend(format="json", stream=stream)
    backend.emit(_record("ours", name="foreign.json"))
    try:
        raise ValueError("theirs")
    except ValueError:
        logging.getLogger("foreign.json").exception("oops")
    backend.close()
    line = json.loads(stream.getvalue().splitlines()[-1])
    assert line["message"] == "oops"
    assert "ValueError: theirs" in line["exc_info"]


def test_bound_and_child_loggers_cover_every_level():
    service, backend = _service()
    bound = service.bind(a=1).getChild("sub")
    assert bound.is_enabled(LogLevel.DEBUG) is service.is_enabled(LogLevel.DEBUG)
    service.verbose("v")
    for name in ("debug", "verbose", "info", "warn", "error", "critical"):
        getattr(bound, name)(name)
    emitted = backend.records[-4:]
    assert [r.level.name for r in emitted] == ["INFO", "WARN", "ERROR", "CRITICAL"]
    assert {(r.logger_name, r.extra["a"]) for r in emitted} == {("lauren.sub", 1)}
    with pytest.raises(ValueError, match="non-empty"):
        bound.getChild("")
    assert service.backend is backend


def test_exceptions_in_colour_and_from_exc_info():
    stream = io.StringIO()
    ConsoleBackend(stream=stream, colour=True, show_timestamp=False).emit(
        _record().evolve(exc_info=ValueError("late"))
    )
    out = stream.getvalue()
    assert "ValueError: late" in out
    assert out.rstrip("\n").endswith("\x1b[0m")
