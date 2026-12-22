"""Tests for the new backends: Console, FanOut, Queue, File, RotatingFile."""

from __future__ import annotations

import io
import json
import time

import pytest

from lauren.logging import (
    ConsoleBackend,
    ExceptionInfo,
    FanOutBackend,
    FileBackend,
    InMemoryBackend,
    LogLevel,
    NullBackend,
    QueueBackend,
    RotatingFileBackend,
)
from lauren.logging.backends import LogEvent


def _record(message="hi", level=LogLevel.INFO, **extra) -> LogEvent:
    return LogEvent(
        level=level,
        message=message,
        logger_name="t",
        extra=dict(extra),
    )


# ---------------------------------------------------------------------------
# ConsoleBackend
# ---------------------------------------------------------------------------


class TestConsoleBackend:
    def test_writes_one_line_per_record(self):
        buf = io.StringIO()
        b = ConsoleBackend(stream=buf, colour=False)
        b.emit(_record("first"))
        b.emit(_record("second"))
        lines = buf.getvalue().rstrip("\n").split("\n")
        assert len(lines) == 2
        assert "first" in lines[0]
        assert "second" in lines[1]

    def test_includes_logger_and_level(self):
        buf = io.StringIO()
        b = ConsoleBackend(stream=buf, colour=False)
        b.emit(_record("x", level=LogLevel.WARN))
        out = buf.getvalue()
        assert "WARN" in out
        assert "t" in out  # logger name
        assert "x" in out

    def test_includes_extras(self):
        buf = io.StringIO()
        b = ConsoleBackend(stream=buf, colour=False)
        b.emit(_record("hi", user_id=42))
        assert "user_id=42" in buf.getvalue()

    def test_quotes_strings_with_spaces(self):
        buf = io.StringIO()
        b = ConsoleBackend(stream=buf, colour=False)
        b.emit(_record("hi", subject="hello world"))
        assert "subject='hello world'" in buf.getvalue()

    def test_colour_is_emitted_when_forced(self):
        buf = io.StringIO()
        b = ConsoleBackend(stream=buf, colour=True)
        b.emit(_record("hi"))
        # Some ANSI escape code should be present.
        assert "\033[" in buf.getvalue()

    def test_colour_off_when_forced(self):
        buf = io.StringIO()
        b = ConsoleBackend(stream=buf, colour=False)
        b.emit(_record("hi"))
        assert "\033[" not in buf.getvalue()

    def test_renders_exception_traceback(self):
        buf = io.StringIO()
        b = ConsoleBackend(stream=buf, colour=False)
        try:
            raise ValueError("boom")
        except ValueError as e:
            ei = ExceptionInfo.from_exception(e)
        b.emit(_record("oops").evolve(exception=ei))
        out = buf.getvalue()
        assert "ValueError" in out
        assert "boom" in out

    def test_show_logger_name_off(self):
        buf = io.StringIO()
        b = ConsoleBackend(stream=buf, colour=False, show_logger_name=False)
        b.emit(_record("x"))
        # The logger name "t" should not stand alone in the line.
        # (We can't test the negation perfectly but we can ensure the
        # configurable knob is honoured by checking the line is shorter.)
        with_name = io.StringIO()
        b2 = ConsoleBackend(stream=with_name, colour=False, show_logger_name=True)
        b2.emit(_record("x"))
        assert len(buf.getvalue()) < len(with_name.getvalue())


# ---------------------------------------------------------------------------
# FanOutBackend
# ---------------------------------------------------------------------------


class TestFanOutBackend:
    def test_emits_to_every_child(self):
        c1, c2, c3 = InMemoryBackend(), InMemoryBackend(), InMemoryBackend()
        f = FanOutBackend([c1, c2, c3])
        f.emit(_record("a"))
        for c in (c1, c2, c3):
            assert len(c.records) == 1
            assert c.records[0].message == "a"

    def test_failure_in_one_child_does_not_break_others(self, capsys):
        class Boom:
            def emit(self, r):
                raise RuntimeError("nope")

        c1 = InMemoryBackend()
        c2 = InMemoryBackend()
        f = FanOutBackend([c1, Boom(), c2])
        f.emit(_record("a"))
        # Healthy children still got it.
        assert len(c1.records) == 1
        assert len(c2.records) == 1
        # Stderr warned us.
        assert "FanOutBackend" in capsys.readouterr().err

    def test_failure_warned_only_once_per_child(self, capsys):
        class Boom:
            def emit(self, r):
                raise RuntimeError("nope")

        b = Boom()
        f = FanOutBackend([b])
        for _ in range(5):
            f.emit(_record("hi"))
        warnings = capsys.readouterr().err.count("Boom failed")
        assert warnings == 1

    def test_fail_silently_false_propagates(self):
        class Boom:
            def emit(self, r):
                raise RuntimeError("nope")

        f = FanOutBackend([Boom()], fail_silently=False)
        with pytest.raises(RuntimeError):
            f.emit(_record("a"))

    def test_empty_backend_list_rejected(self):
        with pytest.raises(ValueError):
            FanOutBackend([])

    def test_backends_property_is_read_only_view(self):
        c = InMemoryBackend()
        f = FanOutBackend([c])
        assert f.backends == (c,)
        # The tuple is read-only by virtue of being a tuple.
        with pytest.raises(AttributeError):
            f.backends = (NullBackend(),)  # ty: ignore[invalid-assignment]


# ---------------------------------------------------------------------------
# QueueBackend
# ---------------------------------------------------------------------------


class TestQueueBackend:
    def test_records_forwarded_after_flush(self):
        sink = InMemoryBackend()
        q = QueueBackend(sink)
        try:
            for i in range(5):
                q.emit(_record(f"r{i}"))
            assert q.flush(timeout=2.0)
            assert [r.message for r in sink.records] == ["r0", "r1", "r2", "r3", "r4"]
        finally:
            q.close()

    def test_drop_on_full(self, capsys):
        # Tiny queue + slow sink to force overflow.

        class SlowSink:
            def __init__(self):
                self.records = []

            def emit(self, r):
                time.sleep(0.05)
                self.records.append(r)

        slow = SlowSink()
        q = QueueBackend(slow, max_queue=2, drop_on_full=True)
        try:
            for i in range(20):
                q.emit(_record(f"r{i}"))
            # Some were dropped.
            assert q.dropped > 0
            # Stderr warned (once).
            err = capsys.readouterr().err
            assert "QueueBackend full" in err
            assert err.count("QueueBackend full") == 1
        finally:
            q.close(drain_timeout=2.0)

    def test_drop_on_full_false_blocks_or_raises(self):
        # With drop_on_full=False and a tiny put_timeout, a full queue
        # raises queue.Full. We use a slow sink to keep the queue full.
        import queue as _q

        class SlowSink:
            def emit(self, r):
                time.sleep(0.5)

        q = QueueBackend(
            SlowSink(),
            max_queue=1,
            drop_on_full=False,
            put_timeout=0.01,
        )
        try:
            q.emit(_record("first"))
            # Now the queue is full and the sink is sleeping.
            with pytest.raises(_q.Full):
                # Possibly need a couple of fast calls before the slow
                # sink acks the first item.
                for _ in range(20):
                    q.emit(_record("nope"))
        finally:
            q.close(drain_timeout=2.0)

    def test_close_is_idempotent(self):
        q = QueueBackend(InMemoryBackend())
        q.close()
        q.close()
        q.close()  # no error

    def test_emit_after_close_silently_drops(self):
        sink = InMemoryBackend()
        q = QueueBackend(sink)
        q.close()
        q.emit(_record("late"))  # must not raise
        assert "late" not in [r.message for r in sink.records]

    def test_failing_wrapped_backend_does_not_kill_drainer(self, capsys):
        class FlakySink:
            def __init__(self):
                self.calls = 0

            def emit(self, r):
                self.calls += 1
                if self.calls % 2 == 1:
                    raise RuntimeError("flake")

        flaky = FlakySink()
        q = QueueBackend(flaky)
        try:
            for i in range(4):
                q.emit(_record(f"r{i}"))
            assert q.flush(timeout=2.0)
            assert flaky.calls == 4
            assert "QueueBackend wrapped" in capsys.readouterr().err
        finally:
            q.close()

    def test_invalid_max_queue(self):
        with pytest.raises(ValueError):
            QueueBackend(InMemoryBackend(), max_queue=0)

    def test_qsize_visible(self):
        q = QueueBackend(InMemoryBackend())
        try:
            assert q.qsize >= 0
        finally:
            q.close()


# ---------------------------------------------------------------------------
# FileBackend
# ---------------------------------------------------------------------------


class TestFileBackend:
    def test_writes_one_json_line_per_record(self, tmp_path):
        path = tmp_path / "app.log"
        b = FileBackend(path)
        try:
            b.emit(_record("first", a=1))
            b.emit(_record("second", b=2))
        finally:
            b.close()
        lines = path.read_text().splitlines()
        assert len(lines) == 2
        r1 = json.loads(lines[0])
        assert r1["message"] == "first"
        assert r1["a"] == 1
        assert "ts" in r1
        assert r1["level"] == "info"

    def test_creates_parent_dirs(self, tmp_path):
        path = tmp_path / "deep" / "deeper" / "app.log"
        b = FileBackend(path)
        try:
            b.emit(_record("x"))
        finally:
            b.close()
        assert path.exists()

    def test_appends_across_instances(self, tmp_path):
        path = tmp_path / "app.log"
        b1 = FileBackend(path)
        try:
            b1.emit(_record("first"))
        finally:
            b1.close()
        b2 = FileBackend(path)
        try:
            b2.emit(_record("second"))
        finally:
            b2.close()
        assert len(path.read_text().splitlines()) == 2

    def test_serialises_exception(self, tmp_path):
        path = tmp_path / "app.log"
        b = FileBackend(path)
        try:
            try:
                raise ValueError("boom")
            except ValueError as e:
                ei = ExceptionInfo.from_exception(e)
            b.emit(_record("oops").evolve(exception=ei))
        finally:
            b.close()
        rec = json.loads(path.read_text().splitlines()[0])
        assert rec["exception"]["type"] == "ValueError"
        assert rec["exception"]["message"] == "boom"
        assert "ValueError" in rec["exception"]["traceback"]

    def test_close_is_idempotent(self, tmp_path):
        b = FileBackend(tmp_path / "x.log")
        b.close()
        b.close()


# ---------------------------------------------------------------------------
# RotatingFileBackend
# ---------------------------------------------------------------------------


class TestRotatingFileBackend:
    def test_rotates_at_threshold(self, tmp_path):
        path = tmp_path / "app.log"
        # Tiny threshold so we rotate after a few records.
        b = RotatingFileBackend(path, max_bytes=200, backups=3)
        try:
            for i in range(20):
                b.emit(_record(f"record number {i}", padding="x" * 50))
        finally:
            b.close()
        # The active log + at least one rotated file should exist.
        rotated = list(tmp_path.glob("app.log*"))
        assert len(rotated) >= 2
        # And the .1 file should be older / different from active.
        assert (tmp_path / "app.log.1").exists()

    def test_respects_backups_limit(self, tmp_path):
        path = tmp_path / "app.log"
        b = RotatingFileBackend(path, max_bytes=100, backups=2)
        try:
            for i in range(50):
                b.emit(_record(f"record {i}", padding="x" * 80))
        finally:
            b.close()
        # Exactly: app.log + app.log.1 + app.log.2 (no .3 because backups=2).
        assert (tmp_path / "app.log").exists()
        assert (tmp_path / "app.log.1").exists()
        assert (tmp_path / "app.log.2").exists()
        assert not (tmp_path / "app.log.3").exists()

    def test_zero_backups_truncates(self, tmp_path):
        path = tmp_path / "app.log"
        b = RotatingFileBackend(path, max_bytes=80, backups=0)
        try:
            for i in range(20):
                b.emit(_record(f"r{i}", padding="x" * 80))
        finally:
            b.close()
        # No backup files; just the active one.
        assert (tmp_path / "app.log").exists()
        assert not (tmp_path / "app.log.1").exists()

    def test_invalid_config(self, tmp_path):
        with pytest.raises(ValueError):
            RotatingFileBackend(tmp_path / "x", max_bytes=0)
        with pytest.raises(ValueError):
            RotatingFileBackend(tmp_path / "x", max_bytes=10, backups=-1)


# ---------------------------------------------------------------------------
# Composition smoke test (FanOut + Queue + File)
# ---------------------------------------------------------------------------


class TestCompositionStack:
    def test_console_plus_file_via_fanout(self, tmp_path):
        # Realistic dev-style stack: pretty terminal output + JSON file.
        buf = io.StringIO()
        path = tmp_path / "app.log"
        file_b = FileBackend(path)
        try:
            console_b = ConsoleBackend(stream=buf, colour=False)
            f = FanOutBackend([console_b, file_b])
            f.emit(_record("hello", user="alice"))
        finally:
            file_b.close()
        # Console got pretty form.
        assert "hello" in buf.getvalue()
        assert "user=alice" in buf.getvalue()
        # File got JSON form.
        on_disk = json.loads(path.read_text().splitlines()[0])
        assert on_disk["message"] == "hello"
        assert on_disk["user"] == "alice"

    def test_queue_in_front_of_file(self, tmp_path):
        path = tmp_path / "queued.log"
        file_b = FileBackend(path)
        q = QueueBackend(file_b)
        try:
            for i in range(5):
                q.emit(_record(f"r{i}"))
            assert q.flush(timeout=2.0)
        finally:
            q.close()
            file_b.close()
        lines = path.read_text().splitlines()
        assert len(lines) == 5
