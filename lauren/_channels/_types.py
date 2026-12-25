"""Channel values: messages, topics, topic patterns and history settings (private module)."""

from __future__ import annotations

import base64
import json
from collections.abc import Iterable, Mapping
from dataclasses import KW_ONLY, dataclass, field
from typing import Any, Generic, Literal, TypeVar

from ..exceptions import BadRequestError, StartupError

#: Longest accepted topic name.
MAX_TOPIC_LENGTH = 512
#: Topics starting with this belong to the framework.
INTERNAL_PREFIX = "$"
#: The header of a message that only marks a place in a topic's history. No client sees it.
MARKER = "lauren-marker"
#: Topics of one user / one connection: clients only reach their own (or through a policy).
USER_PREFIX = "user:"
CONNECTION_PREFIX = "conn:"

#: Event name clients see when a broadcast names none (SSE's own default).
DEFAULT_EVENT = "message"
EVENT_LAGGED = "channels.lagged"
EVENT_GAP = "channels.gap"
EVENT_PRESENCE_STATE = "presence.state"
EVENT_PRESENCE_DIFF = "presence.diff"

PayloadFormat = Literal["json", "text", "bytes", "args"]
T = TypeVar("T")


@dataclass(frozen=True, slots=True)
class ChannelMessage:
    """One message on a topic, as it travels through a :class:`PubSub` backend.

    ``data`` was encoded once, by the publisher; ``format`` says how to read it
    (``"json"`` text, plain ``"text"``, raw ``"bytes"``, or ``"args"``: the JSON list of
    an event's arguments, whose binary values are the ``attachments``). ``event`` is the name
    clients receive; ``None`` marks a raw frame sent without an envelope (what
    ``BroadcastGroup.broadcast`` publishes). ``origin_node`` is the publishing
    node, which already delivered the message to its own members; ``exclude``
    lists the connection ids every node skips. ``id`` is assigned by the backend.
    """

    topic: str
    event: str | None
    data: bytes
    _: KW_ONLY
    id: str | None = None
    origin_node: str = ""
    exclude: frozenset[str] = frozenset()
    headers: Mapping[str, str] = field(default_factory=dict)
    format: PayloadFormat = "json"
    attachments: tuple[bytes, ...] = ()

    def to_wire(self) -> bytes:
        """Serialize for a network backend (compact JSON; :meth:`from_wire` reads it back)."""
        body: dict[str, Any] = {"v": 1, "t": self.topic, "f": self.format}
        if self.format == "bytes":
            body["b"] = base64.b64encode(self.data).decode("ascii")
        else:
            body["d"] = self.data.decode("utf-8")
        for key, value in (("e", self.event), ("i", self.id), ("n", self.origin_node)):
            if value:
                body[key] = value
        if self.exclude:
            body["x"] = sorted(self.exclude)
        if self.attachments:
            body["a"] = [base64.b64encode(item).decode("ascii") for item in self.attachments]
        if self.headers:
            body["h"] = dict(self.headers)
        return json.dumps(body, separators=(",", ":"), ensure_ascii=False).encode("utf-8")

    @classmethod
    def from_wire(cls, raw: bytes | str, *, id: str | None = None) -> ChannelMessage:
        """Rebuild a message from :meth:`to_wire` output (``ValueError`` when malformed).

        ``id`` sets the message id for backends that assign it outside the
        payload (in the entry of a log, for example).
        """
        try:
            body = json.loads(raw)
            if body["v"] != 1:
                raise ValueError(f"unsupported version {body['v']!r}")
            format_: PayloadFormat = body["f"]
            if format_ not in ("json", "text", "bytes", "args"):
                raise ValueError(f"unknown format {format_!r}")
            data = base64.b64decode(body["b"]) if format_ == "bytes" else body["d"].encode("utf-8")
            return cls(
                topic=body["t"],
                event=body.get("e"),
                data=data,
                id=id if id is not None else body.get("i"),
                origin_node=body.get("n", ""),
                exclude=frozenset(body.get("x", ())),
                headers=dict(body.get("h", {})),
                format=format_,
                attachments=tuple(base64.b64decode(item) for item in body.get("a", ())),
            )
        except (KeyError, TypeError, AttributeError, ValueError) as exc:
            raise ValueError(f"malformed channel message: {exc}") from exc


@dataclass(frozen=True, slots=True)
class PresenceEntry:
    """One tracked connection on one topic. ``(topic, node_id, connection_id)`` identifies it."""

    topic: str
    key: str
    meta: Mapping[str, Any]
    ref: str
    node_id: str
    connection_id: str


@dataclass(frozen=True, slots=True)
class HistoryConfig:
    """How much of a topic is kept for resuming subscribers.

    The last ``size`` messages, each for at most ``ttl`` seconds (``None``: no
    age limit).
    """

    size: int = 100
    ttl: float | None = 300.0

    def __post_init__(self) -> None:
        require_positive_int("HistoryConfig", "size", self.size)
        if self.ttl is not None:
            require_positive("HistoryConfig", "ttl", self.ttl)


@dataclass(frozen=True, slots=True)
class HistoryReplay:
    """What a backend answers to "everything on this topic after that id".

    ``gap=True`` means the id is unknown or older than what is retained, so
    messages may have been missed; ``messages`` is then empty.
    """

    messages: tuple[ChannelMessage, ...] = ()
    gap: bool = False


# ---------------------------------------------------------------------------
# Configuration errors
# ---------------------------------------------------------------------------


def config_error(message: str, *, reason: str = "channels_config", **detail: Any) -> StartupError:
    return StartupError(message, detail={"reason": reason, **detail})


def require_positive(where: str, name: str, value: Any) -> None:
    if isinstance(value, bool) or not isinstance(value, (int, float)) or not 0 < value < float("inf"):
        raise config_error(f"{where}({name}=...) must be a positive number, got {value!r}", option=name)


def require_positive_int(where: str, name: str, value: Any) -> None:
    if isinstance(value, bool) or not isinstance(value, int) or value < 1:
        raise config_error(f"{where}({name}=...) must be an integer >= 1, got {value!r}", option=name)


# ---------------------------------------------------------------------------
# Topics
# ---------------------------------------------------------------------------


def check_topic(topic: Any) -> str:
    """Return ``topic`` when it is a usable topic name, else raise :class:`BadRequestError`.

    Topic names often contain client input, so a bad one is a client error (400
    / a ``bad_request`` reply), never an internal one.
    """
    if not isinstance(topic, str) or not topic or len(topic) > MAX_TOPIC_LENGTH or not topic.isprintable():
        raise BadRequestError(
            f"invalid topic: expected 1 to {MAX_TOPIC_LENGTH} printable characters",
            detail={"reason": "invalid_topic"},
        )
    if topic.startswith(INTERNAL_PREFIX):
        raise BadRequestError(
            f"topic {topic!r} is reserved: names starting with {INTERNAL_PREFIX!r} belong to the framework",
            detail={"reason": "reserved_topic", "topic": topic},
        )
    return topic


def _pattern_error(pattern: Any, why: str) -> StartupError:
    return config_error(
        f"invalid topic pattern {pattern!r}: {why}", reason="invalid_topic_pattern", pattern=repr(pattern)
    )


def split_glob(pattern: Any) -> tuple[str, bool]:
    """``"room:*"`` → ``("room:", True)``; ``"lobby"`` → ``("lobby", False)``."""
    if not isinstance(pattern, str) or not pattern:
        raise _pattern_error(pattern, "expected a nonempty string")
    if pattern.startswith(INTERNAL_PREFIX):
        raise config_error(
            f"topic pattern {pattern!r} is reserved: names starting with {INTERNAL_PREFIX!r} belong to the framework",
            reason="reserved_topic",
            pattern=pattern,
        )
    wildcard = pattern.endswith("*")
    literal = pattern[:-1] if wildcard else pattern
    if "*" in literal:
        raise _pattern_error(pattern, "'*' is only allowed at the end")
    return literal, wildcard


class GlobTable(Generic[T]):
    """Topic globs (``"room:*"`` or an exact name) to values; the longest match wins."""

    __slots__ = ("_exact", "_prefixes", "patterns")

    def __init__(self, entries: Iterable[tuple[str, T]]) -> None:
        self._exact: dict[str, T] = {}
        prefixes: list[tuple[str, T]] = []
        names: list[str] = []
        for pattern, value in entries:
            literal, wildcard = split_glob(pattern)
            names.append(pattern)
            if wildcard:
                prefixes.append((literal, value))
            else:
                self._exact[literal] = value
        self._prefixes = tuple(sorted(prefixes, key=lambda item: -len(item[0])))
        self.patterns = tuple(names)

    def match(self, topic: str) -> T | None:
        hit = self._exact.get(topic)
        if hit is not None:
            return hit
        for prefix, value in self._prefixes:
            if topic.startswith(prefix):
                return value
        return None

    def __bool__(self) -> bool:
        return bool(self.patterns)


class TopicPattern:
    """A policy pattern: ``:``-separated segments, literal, ``{name}`` or a trailing ``*``.

    ``{name}`` matches one nonempty segment and passes it to the policy;
    ``*`` matches one or more remaining segments.
    """

    __slots__ = ("source", "segments", "rest", "names")

    def __init__(self, source: Any) -> None:
        if not isinstance(source, str) or not source:
            raise _pattern_error(source, "expected a nonempty string such as 'room:{room_id}'")
        if source.startswith(INTERNAL_PREFIX):
            split_glob(source)  # raises the reserved-namespace error
        parts = source.split(":")
        self.rest = parts[-1] == "*"
        if self.rest:
            parts.pop()
        segments: list[tuple[str, bool]] = []
        names: list[str] = []
        for part in parts:
            if part.startswith("{") and part.endswith("}"):
                name = part[1:-1]
                if not name.isidentifier() or name in names:
                    raise _pattern_error(source, f"{part!r} must be a unique Python identifier in braces")
                names.append(name)
                segments.append((name, True))
            elif not part or any(char in part for char in "{}*"):
                raise _pattern_error(
                    source, "segments are literal text, {name}, or a final '*', separated by ':'"
                )
            else:
                segments.append((part, False))
        self.source = source
        self.segments = tuple(segments)
        self.names = tuple(names)

    def match(self, topic: str) -> dict[str, str] | None:
        parts = topic.split(":")
        count = len(self.segments)
        if (len(parts) <= count) if self.rest else (len(parts) != count):
            return None
        params: dict[str, str] = {}
        for (text, is_param), part in zip(self.segments, parts):
            if is_param:
                if not part:
                    return None
                params[text] = part
            elif text != part:
                return None
        return params

    def _at(self, index: int) -> tuple[str, bool] | None:
        """The segment at ``index`` (``("*", True)`` inside the wildcard tail)."""
        if index < len(self.segments):
            return self.segments[index]
        return ("*", True) if self.rest else None

    def overlaps(self, other: TopicPattern) -> bool:
        """Whether some topic matches both patterns."""
        if not self.rest and not other.rest and len(self.segments) != len(other.segments):
            return False
        for index in range(max(len(self.segments) + self.rest, len(other.segments) + other.rest)):
            mine, theirs = self._at(index), other._at(index)
            if mine is None or theirs is None:
                return False
            if not mine[1] and not theirs[1] and mine[0] != theirs[0]:
                return False
        return True

    def within(self, other: TopicPattern) -> bool:
        """Whether every topic matching this pattern also matches ``other``."""
        if self.rest and not other.rest:
            return False
        if not other.rest and len(self.segments) != len(other.segments):
            return False
        if len(self.segments) + self.rest < len(other.segments) + other.rest:
            return False
        return all(
            is_param or (index < len(self.segments) and self.segments[index] == (text, False))
            for index, (text, is_param) in enumerate(other.segments)
        )

    @property
    def rank(self) -> tuple[int, bool, int]:
        """Sort key placing a pattern before every pattern it is ``within``."""
        literals = sum(1 for _, is_param in self.segments if not is_param)
        return (-literals, self.rest, -len(self.segments))
