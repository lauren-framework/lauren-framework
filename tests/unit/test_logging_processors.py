"""Processor pipeline + built-in processors."""

from __future__ import annotations

import time

import pytest

from lauren.logging import (
    ContextvarsProcessor,
    InMemoryBackend,
    LoggingConfig,
    LoggingService,
    LogLevel,
    RateLimit,
    RedactSecrets,
    Sampler,
    TimestampProcessor,
    bind_context,
    clear_context,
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
# Pipeline plumbing
# ---------------------------------------------------------------------------


class TestProcessorOrder:
    def test_processors_run_in_listed_order(self):
        backend = InMemoryBackend()

        def add_a(record):
            return record.evolve(extra={**record.extra, "a": 1})

        def add_b(record):
            return record.evolve(extra={**record.extra, "b": 2})

        cfg = LoggingConfig(backend=backend, level="DEBUG", processors=[add_a, add_b])
        svc = LoggingService(cfg)
        svc.info("hi")
        assert backend.records[0].extra == {"a": 1, "b": 2}

    def test_processor_returning_none_drops_record(self):
        backend = InMemoryBackend()

        def drop(record):
            return None

        cfg = LoggingConfig(backend=backend, processors=[drop], level="DEBUG")
        svc = LoggingService(cfg)
        svc.info("ignored")
        assert backend.records == []

    def test_failing_processor_is_skipped_and_warned(self, capsys):
        backend = InMemoryBackend()

        def boom(record):
            raise RuntimeError("oops")

        def add_x(record):
            return record.evolve(extra={**record.extra, "x": 1})

        cfg = LoggingConfig(backend=backend, processors=[boom, add_x], level="DEBUG")
        svc = LoggingService(cfg)
        svc.info("hi")
        # The faulty processor was skipped; subsequent processors ran.
        assert backend.records[0].extra == {"x": 1}
        assert "processor" in capsys.readouterr().err.lower()

    def test_invalid_processor_rejected_at_config_time(self):
        # A non-callable in the list must blow up at LoggingConfig
        # construction, not on the first emit.
        with pytest.raises(TypeError, match="not callable"):
            LoggingConfig(backend=InMemoryBackend(), processors=["not callable"])


# ---------------------------------------------------------------------------
# ContextvarsProcessor
# ---------------------------------------------------------------------------


class TestContextvarsProcessor:
    def setup_method(self):
        clear_context()

    def teardown_method(self):
        clear_context()

    def test_merges_context_into_extra(self):
        backend = InMemoryBackend()
        cfg = LoggingConfig(backend=backend, processors=[ContextvarsProcessor()], level="DEBUG")
        svc = LoggingService(cfg)
        bind_context(request_id="r-1", user_id=42)
        svc.info("hi")
        assert backend.records[0].extra == {"request_id": "r-1", "user_id": 42}

    def test_per_call_extras_win(self):
        backend = InMemoryBackend()
        cfg = LoggingConfig(backend=backend, processors=[ContextvarsProcessor()], level="DEBUG")
        svc = LoggingService(cfg)
        bind_context(user_id="anonymous")
        svc.info("hi", user_id=42)
        assert backend.records[0].extra == {"user_id": 42}

    def test_no_context_no_change(self):
        backend = InMemoryBackend()
        cfg = LoggingConfig(backend=backend, processors=[ContextvarsProcessor()], level="DEBUG")
        svc = LoggingService(cfg)
        svc.info("hi", a=1)
        assert backend.records[0].extra == {"a": 1}

    def test_prefix_applied_to_keys(self):
        backend = InMemoryBackend()
        cfg = LoggingConfig(
            backend=backend,
            processors=[ContextvarsProcessor(prefix="ctx.")],
            level="DEBUG",
        )
        svc = LoggingService(cfg)
        bind_context(request_id="r-1")
        svc.info("hi", a=1)
        assert backend.records[0].extra == {"ctx.request_id": "r-1", "a": 1}


# ---------------------------------------------------------------------------
# RedactSecrets
# ---------------------------------------------------------------------------


class TestRedactSecrets:
    def test_redacts_default_keys(self):
        rec = _record(
            password="hunter2",
            api_key="abc",
            user="alice",
            access_token="xyz",
            authorization="Bearer xxx",
        )
        out = RedactSecrets()(rec)
        assert out.extra["password"] == "[REDACTED]"
        assert out.extra["api_key"] == "[REDACTED]"
        assert out.extra["access_token"] == "[REDACTED]"
        assert out.extra["authorization"] == "[REDACTED]"
        assert out.extra["user"] == "alice"  # untouched

    def test_redacts_case_insensitively(self):
        rec = _record(Password="x", API_KEY="y")
        out = RedactSecrets()(rec)
        assert out.extra["Password"] == "[REDACTED]"
        assert out.extra["API_KEY"] == "[REDACTED]"

    def test_redacts_nested_dicts(self):
        rec = _record(user={"name": "a", "password": "x"})
        out = RedactSecrets()(rec)
        assert out.extra["user"] == {"name": "a", "password": "[REDACTED]"}

    def test_recurse_disabled(self):
        rec = _record(user={"password": "x"})
        out = RedactSecrets(recurse=False)(rec)
        assert out.extra["user"] == {"password": "x"}

    def test_redacts_bearer_token_in_message(self):
        rec = _record(message="logged in with Bearer abc123def456ghi789jkl0")
        out = RedactSecrets()(rec)
        assert "Bearer" not in out.message or "[REDACTED]" in out.message
        assert "abc123" not in out.message

    def test_redacts_jwt_in_message(self):
        rec = _record(message="received token eyJabc.eyJxyz.signaturevalue here")
        out = RedactSecrets()(rec)
        assert "eyJabc" not in out.message
        assert "[REDACTED]" in out.message

    def test_redacts_credit_card_digits(self):
        rec = _record(message="charged 4111111111111111 successfully")
        out = RedactSecrets()(rec)
        assert "4111111111111111" not in out.message
        assert "[REDACTED]" in out.message

    def test_custom_marker(self):
        rec = _record(password="x")
        out = RedactSecrets(marker="***")(rec)
        assert out.extra["password"] == "***"

    def test_custom_key_patterns(self):
        rec = _record(custom_secret="x", password="y")
        out = RedactSecrets(key_patterns=[r"custom_secret"])(rec)
        # Custom pattern catches custom_secret;
        # the default password pattern is replaced, so password is now untouched.
        assert out.extra["custom_secret"] == "[REDACTED]"
        assert out.extra["password"] == "y"

    def test_no_match_returns_same_instance(self):
        rec = _record(user="alice", id=1)
        out = RedactSecrets()(rec)
        # Hot-path optimisation: if nothing matched, the record passes
        # through without an evolve allocation.
        assert out is rec

    def test_disabled_message_patterns(self):
        rec = _record(message="Bearer abcdef0123456789012345")
        out = RedactSecrets(message_patterns=[])(rec)
        assert out.message == rec.message


# ---------------------------------------------------------------------------
# Sampler
# ---------------------------------------------------------------------------


class TestSampler:
    def test_rate_one_keeps_everything(self):
        s = Sampler(rate=1)
        for _i in range(10):
            assert s(_record(level=LogLevel.DEBUG)) is not None

    def test_rate_n_keeps_one_per_n(self):
        s = Sampler(rate=10)
        kept = sum(1 for _ in range(100) if s(_record(level=LogLevel.DEBUG)))
        assert kept == 10  # exactly 1 in 10

    def test_records_above_threshold_always_kept(self):
        s = Sampler(rate=1000, threshold=LogLevel.WARN)
        for _ in range(50):
            assert s(_record(level=LogLevel.ERROR)) is not None
            assert s(_record(level=LogLevel.WARN)) is not None
            assert s(_record(level=LogLevel.CRITICAL)) is not None

    def test_invalid_rate_rejected(self):
        with pytest.raises(ValueError):
            Sampler(rate=0)


# ---------------------------------------------------------------------------
# RateLimit
# ---------------------------------------------------------------------------


class TestRateLimit:
    def test_first_burst_passes(self):
        rl = RateLimit(burst=3, per_second=0.001)  # ~no refill
        for _i in range(3):
            assert rl(_record("same")) is not None
        # Bucket empty.
        assert rl(_record("same")) is None

    def test_separate_messages_have_separate_buckets(self):
        rl = RateLimit(burst=1, per_second=0.001)
        assert rl(_record("a")) is not None
        assert rl(_record("b")) is not None
        assert rl(_record("c")) is not None
        # Now each is empty:
        assert rl(_record("a")) is None
        assert rl(_record("b")) is None

    def test_separate_levels_have_separate_buckets(self):
        rl = RateLimit(burst=1, per_second=0.001)
        assert rl(_record("same", level=LogLevel.INFO)) is not None
        assert rl(_record("same", level=LogLevel.ERROR)) is not None

    def test_refill_replenishes(self, monkeypatch: pytest.MonkeyPatch):
        now = 100.0
        monkeypatch.setattr(time, "monotonic", lambda: now)
        rl = RateLimit(burst=1, per_second=2.0)
        assert rl(_record("hi")) is not None
        assert rl(_record("hi")) is None  # immediately rate-limited
        now += 0.25  # half a token
        assert rl(_record("hi")) is None
        now += 0.25  # the other half
        assert rl(_record("hi")) is not None
        assert rl(_record("hi")) is None

    def test_lru_eviction(self):
        rl = RateLimit(burst=1, per_second=0.001, cache_size=2)
        rl(_record("a"))
        rl(_record("b"))
        rl(_record("c"))  # evicts "a"
        # "a" was evicted, so it gets a fresh bucket again.
        assert rl(_record("a")) is not None

    def test_invalid_config_rejected(self):
        with pytest.raises(ValueError):
            RateLimit(burst=0)
        with pytest.raises(ValueError):
            RateLimit(per_second=0)
        with pytest.raises(ValueError):
            RateLimit(cache_size=0)


# ---------------------------------------------------------------------------
# TimestampProcessor
# ---------------------------------------------------------------------------


class TestTimestampProcessor:
    def test_iso_format_default_key(self):
        rec = _record()
        out = TimestampProcessor()(rec)
        assert "@timestamp" in out.extra
        assert out.extra["@timestamp"].endswith("+00:00") or "Z" in out.extra["@timestamp"]

    def test_epoch_format(self):
        rec = _record()
        out = TimestampProcessor(format="epoch")(rec)
        assert isinstance(out.extra["@timestamp"], float)

    def test_epoch_ms_format(self):
        rec = _record()
        out = TimestampProcessor(format="epoch_ms")(rec)
        assert isinstance(out.extra["@timestamp"], int)

    def test_custom_key(self):
        rec = _record()
        out = TimestampProcessor(key="ts")(rec)
        assert "ts" in out.extra

    def test_invalid_format_rejected(self):
        with pytest.raises(ValueError):
            TimestampProcessor(format="rfc822")


# ---------------------------------------------------------------------------
# Custom processor (docs/processors.md example)
# ---------------------------------------------------------------------------


class TestCustomProcessor:
    def test_custom_sync_processor_enriches_record(self):
        """A sync function returning LogEvent | None satisfies the processor protocol (docs/processors.md)."""
        from lauren.logging.backends import LogEvent as LR

        def my_processor(record: LR) -> LR | None:
            return record.evolve(extra={**record.extra, "env": "production"})

        rec = _record("event")
        result = my_processor(rec)
        assert result is not None
        assert result.extra["env"] == "production"

    def test_custom_processor_drops_record_on_none(self):
        """Returning None from a custom processor drops the record."""

        def drop_all(record):
            return None

        rec = _record("should be dropped")
        assert drop_all(rec) is None

    def test_custom_processor_integrated_in_pipeline(self):
        """A custom processor used in LoggingConfig enriches every emitted record."""
        backend = InMemoryBackend()

        def add_env(record):
            return record.evolve(extra={**record.extra, "env": "production"})

        cfg = LoggingConfig(backend=backend, level="DEBUG", processors=[add_env])
        svc = LoggingService(cfg)
        svc.info("deploy complete")

        assert backend.records[0].extra["env"] == "production"

    def test_custom_processor_evolve_does_not_mutate_original(self):
        """LogEvent.evolve() returns a new instance; original is unchanged."""
        rec = _record("original")
        enriched = rec.evolve(extra={**rec.extra, "env": "production"})
        assert enriched.extra["env"] == "production"
        assert enriched.message == "original"
        assert "env" not in rec.extra
