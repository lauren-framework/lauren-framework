"""Configuration object validation."""

from __future__ import annotations

from dataclasses import FrozenInstanceError

import pytest

from lauren.logging import (
    LoggingConfig,
    LogLevel,
    NullBackend,
)


class TestLoggingConfigBasics:
    def test_minimal_config(self):
        cfg = LoggingConfig(backend=NullBackend())
        assert cfg.level is LogLevel.INFO  # default
        assert cfg.global_tags == {}
        assert cfg.propagate_uncaught is True
        assert cfg.name == "lauren"

    def test_string_level_normalised(self):
        cfg = LoggingConfig(backend=NullBackend(), level="DEBUG")
        assert cfg.level is LogLevel.DEBUG

    def test_int_level_normalised(self):
        cfg = LoggingConfig(backend=NullBackend(), level=40)
        assert cfg.level is LogLevel.ERROR

    def test_global_tags_copied(self):
        original = {"service": "api"}
        cfg = LoggingConfig(backend=NullBackend(), global_tags=original)
        # Mutating the original must not change the captured copy.
        original["service"] = "tampered"
        assert cfg.global_tags == {"service": "api"}

    def test_frozen(self):
        cfg = LoggingConfig(backend=NullBackend())
        with pytest.raises(FrozenInstanceError):
            cfg.name = "other"  # ty: ignore[invalid-assignment]

    def test_invalid_backend_rejected(self):
        with pytest.raises((ValueError, TypeError)):
            LoggingConfig(backend=None)  # type: ignore[arg-type]
