"""W3C Trace Context (Level 1): ``traceparent`` / ``tracestate`` parsing and propagation.

Core only *carries* the inbound context: it never creates spans, samples, or
exports. :meth:`TraceContext.parse` follows the specification exactly and answers
``None`` — never an error — for anything it does not accept, because a bad
header from a client must not be able to fail a request. :meth:`TraceContext.child`
and :meth:`TraceContext.to_headers` give code that calls another service (or
persists work for a job) the headers that continue the trace.

Exporters that need baggage, B3 or span creation belong in a companion package
(``lauren-otel``) built on the OpenTelemetry propagators; this module has no
dependencies.
"""

from __future__ import annotations

import re
import secrets
from dataclasses import dataclass

#: ``version "-" trace-id "-" parent-id "-" trace-flags`` — every field lowercase hex.
_VERSION = re.compile(r"[0-9a-f]{2}\Z")
_TRACE_ID = re.compile(r"[0-9a-f]{32}\Z")
_PARENT_ID = re.compile(r"[0-9a-f]{16}\Z")
_FLAGS = re.compile(r"[0-9a-f]{2}\Z")

_ZERO_TRACE_ID = "0" * 32
_ZERO_PARENT_ID = "0" * 16

#: The current (and only defined) version; a ``traceparent`` is always written as this.
TRACEPARENT_VERSION = "00"
#: Length of a version-``00`` ``traceparent`` (``2 + 1 + 32 + 1 + 16 + 1 + 2``).
_TRACEPARENT_LENGTH = 55

#: ``tracestate`` is passed through, never interpreted. The specification asks
#: implementations to propagate at least 512 characters and defines a printable
#: ASCII grammar; anything outside it is dropped rather than forwarded.
_MAX_TRACESTATE = 512
_TRACESTATE_CHARS = re.compile(r"[\x20-\x7e]+\Z")

#: The sampled bit of ``trace-flags``.
SAMPLED = 0x01


@dataclass(frozen=True, slots=True)
class TraceContext:
    """The inbound W3C trace context of one request (or the one to send onward).

    ``parent_id`` is the *caller's* span id. A service that makes an outgoing
    call (or persists a job) continues the trace with :meth:`child`, which keeps
    ``trace_id``, ``flags`` and ``tracestate`` and mints a fresh ``parent_id``.
    """

    #: 32 lowercase hex digits, not all zero.
    trace_id: str
    #: 16 lowercase hex digits, not all zero — the span that sent the request.
    parent_id: str
    #: The ``trace-flags`` byte; bit ``0x01`` is "sampled".
    flags: int
    #: The raw ``tracestate`` header value, or ``None`` when absent or invalid.
    tracestate: str | None = None

    @property
    def sampled(self) -> bool:
        """``True`` when the caller's ``sampled`` flag is set."""
        return bool(self.flags & SAMPLED)

    @classmethod
    def parse(cls, traceparent: str | None, tracestate: str | None = None) -> TraceContext | None:
        """Parse a ``traceparent`` header (and optional ``tracestate``); ``None`` if invalid.

        Version ``ff`` and an all-zero trace or parent id are invalid. A version
        above ``00`` is read by its first four fields (the specification's
        forward-compatibility rule) and any further data is ignored; a version
        ``00`` header must be exactly four fields. Hex digits must be lowercase.
        """
        if not isinstance(traceparent, str):
            return None
        value = traceparent.strip()
        if len(value) < _TRACEPARENT_LENGTH:
            return None
        version = value[0:2]
        if not _VERSION.match(version) or version == "ff":
            return None
        if value[2] != "-" or value[35] != "-" or value[52] != "-":
            return None
        trace_id = value[3:35]
        parent_id = value[36:52]
        flags = value[53:55]
        if version == TRACEPARENT_VERSION:
            if len(value) != _TRACEPARENT_LENGTH:
                return None
        elif len(value) > _TRACEPARENT_LENGTH and value[55] != "-":
            return None
        if not _TRACE_ID.match(trace_id) or trace_id == _ZERO_TRACE_ID:
            return None
        if not _PARENT_ID.match(parent_id) or parent_id == _ZERO_PARENT_ID:
            return None
        if not _FLAGS.match(flags):
            return None
        return cls(trace_id, parent_id, int(flags, 16), _clean_tracestate(tracestate))

    def child(self) -> TraceContext:
        """The context to propagate onward: same trace, a fresh ``parent_id`` (a new span)."""
        return TraceContext(self.trace_id, _new_span_id(), self.flags, self.tracestate)

    def to_headers(self) -> dict[str, str]:
        """``{"traceparent": ..., "tracestate": ...}`` (``tracestate`` only when there is one)."""
        headers = {"traceparent": f"{TRACEPARENT_VERSION}-{self.trace_id}-{self.parent_id}-{self.flags:02x}"}
        if self.tracestate:
            headers["tracestate"] = self.tracestate
        return headers


def _new_span_id() -> str:
    """16 random hex digits, never all zero (the specification reserves that value)."""
    span_id = secrets.token_hex(8)
    while span_id == _ZERO_PARENT_ID:  # pragma: no cover - 2**-64
        span_id = secrets.token_hex(8)
    return span_id


def _clean_tracestate(value: str | None) -> str | None:
    if not isinstance(value, str):
        return None
    value = value.strip()
    if not value or len(value) > _MAX_TRACESTATE or not _TRACESTATE_CHARS.match(value):
        return None
    return value


__all__ = ["SAMPLED", "TRACEPARENT_VERSION", "TraceContext"]
