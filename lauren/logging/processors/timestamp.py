"""Timestamp processor.

The :class:`LogEvent` already carries a ``timestamp`` populated at
emit time. This processor normalises and projects that timestamp into
``record.extra`` under a configurable key, useful for backends (raw
streams, JSON aggregators) that want the ISO timestamp as a regular
extras field rather than a top-level metadata slot.
"""

from __future__ import annotations

from datetime import UTC, datetime

from ..backends import LogEvent


class TimestampProcessor:
    """Stamp ``record.extra[key]`` with the record's timestamp.

    Args:
        key: Extras key to write to. Default ``"@timestamp"`` —
            matches Elastic Common Schema and many SIEM tools.
        format: ``"iso"`` (default) writes
            ``2026-04-25T12:34:56.789012+00:00``. ``"epoch"`` writes
            seconds-since-epoch as a float. ``"epoch_ms"`` writes
            milliseconds as an integer.
        utc: When ``True`` (default) timestamps are converted to UTC
            before formatting. Setting to ``False`` preserves the
            original timezone — useful in tests but rarely correct
            for production aggregators.
    """

    __slots__ = ("_format", "_key", "_utc")

    def __init__(
        self,
        *,
        key: str = "@timestamp",
        format: str = "iso",
        utc: bool = True,
    ) -> None:
        if format not in ("iso", "epoch", "epoch_ms"):
            raise ValueError(
                f"TimestampProcessor.format must be 'iso', 'epoch', or 'epoch_ms'; got {format!r}"
            )
        self._key = key
        self._format = format
        self._utc = utc

    def __call__(self, record: LogEvent) -> LogEvent:
        ts: datetime = record.timestamp
        if self._utc and ts.tzinfo is not None:
            ts = ts.astimezone(UTC)
        if self._format == "iso":
            value: object = ts.isoformat()
        elif self._format == "epoch":
            value = ts.timestamp()
        else:  # epoch_ms
            value = int(ts.timestamp() * 1000)
        new_extra = {**record.extra, self._key: value}
        return record.evolve(extra=new_extra)


__all__ = ["TimestampProcessor"]
