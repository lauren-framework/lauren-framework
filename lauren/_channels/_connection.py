"""What the hub and presence share about one WebSocket (private module)."""

from __future__ import annotations

import asyncio
from collections import deque

from ..websockets import WebSocket
from ._outbox import Frame, Outbox
from ._types import PresenceEntry


class Connection:
    """What the hub knows about one WebSocket."""

    __slots__ = ("ws", "id", "topics", "user_id", "outbox", "lock", "closed", "presence", "held")

    def __init__(self, ws: WebSocket, outbox: Outbox) -> None:
        self.ws = ws
        self.id = ws.connection_id
        self.outbox = outbox
        self.topics: set[str] = set()
        self.user_id: str | None = None
        #: Serialises joins, leaves and presence changes of this connection.
        self.lock = asyncio.Lock()
        self.closed = False
        self.presence: dict[str, PresenceEntry] = {}
        #: Topics whose roster is being read: their diffs wait here.
        self.held: dict[str, deque[Frame]] = {}
