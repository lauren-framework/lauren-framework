"""Unit tests for LogLevel parsing.

The level enum is the smallest piece of the public surface and
therefore the easiest to lock in completely. Every other component
that takes a level (``LoggingConfig``, ``LoggingService``, the
backends) routes through :meth:`LogLevel.parse`, so the matrix here
covers every entry point indirectly.
"""

from __future__ import annotations

import pytest

from lauren.logging import LogLevel


class TestParse:
    @pytest.mark.parametrize(
        "raw, expected",
        [
            ("DEBUG", LogLevel.DEBUG),
            ("debug", LogLevel.DEBUG),
            (" Info ", LogLevel.INFO),
            ("WARN", LogLevel.WARN),
            ("WARNING", LogLevel.WARN),
            ("ERR", LogLevel.ERROR),
            ("ERROR", LogLevel.ERROR),
            ("CRITICAL", LogLevel.CRITICAL),
            ("FATAL", LogLevel.CRITICAL),
            ("VERBOSE", LogLevel.VERBOSE),
            ("SILENT", LogLevel.SILENT),
        ],
    )
    def test_string_aliases(self, raw, expected):
        assert LogLevel.parse(raw) is expected

    @pytest.mark.parametrize(
        "raw, expected",
        [
            (10, LogLevel.DEBUG),
            (20, LogLevel.INFO),
            (30, LogLevel.WARN),
            (40, LogLevel.ERROR),
            (50, LogLevel.CRITICAL),
            (100, LogLevel.SILENT),
        ],
    )
    def test_int_values(self, raw, expected):
        assert LogLevel.parse(raw) is expected

    def test_unknown_string_falls_back_to_info(self):
        assert LogLevel.parse("nope") is LogLevel.INFO

    def test_unknown_int_falls_back_to_info(self):
        assert LogLevel.parse(99) is LogLevel.INFO

    def test_enum_passthrough(self):
        assert LogLevel.parse(LogLevel.WARN) is LogLevel.WARN

    def test_ordering(self):
        # Numeric ordering is what every backend filter uses; lock it in.
        assert LogLevel.DEBUG < LogLevel.VERBOSE < LogLevel.INFO
        assert LogLevel.INFO < LogLevel.WARN < LogLevel.ERROR < LogLevel.CRITICAL
        assert LogLevel.CRITICAL < LogLevel.SILENT
