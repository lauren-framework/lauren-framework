"""Real-time channels: topics, presence and a pub/sub backplane for WebSocket and SSE clients.

::

    from lauren.channels import Channels, ChannelsModule

    @ws_controller("/chat/{room_id}")
    class ChatGateway:
        def __init__(self, channels: Channels) -> None:
            self.channels = channels

        @on_connect
        async def joined(self, ws: WebSocket, room_id: Path[str]) -> None:
            await self.channels.join(ws, f"room:{room_id}")

        @on_message("chat.send")
        async def send(self, ws: WebSocket, room_id: Path[str], body: Json[ChatIn]) -> None:
            await self.channels.broadcast(f"room:{room_id}", body, event="chat.new", exclude=ws)

    @module(imports=[ChannelsModule.for_root()], controllers=[ChatGateway])
    class AppModule: ...

The default backend serves one process. For several workers pass a networked
:class:`PubSub` (and a shared :class:`PresenceStore`); application code does
not change. Backends prove themselves with ``lauren.testing.channels_contract``.
"""

from __future__ import annotations

from ._channels._hub import Channels
from ._channels._module import ChannelsModule
from ._channels._policy import TopicPolicy
from ._channels._presence import (
    InMemoryPresenceStore,
    Presence,
    PresenceConfig,
    PresenceDiff,
    PresenceEntry,
    PresenceMetas,
    PresenceStore,
)
from ._channels._pubsub import HistoryPubSub, InMemoryPubSub, PubSub, Subscription
from ._channels._types import ChannelMessage, HistoryConfig, HistoryReplay

__all__ = [
    "ChannelMessage",
    "Channels",
    "ChannelsModule",
    "HistoryConfig",
    "HistoryPubSub",
    "HistoryReplay",
    "InMemoryPresenceStore",
    "InMemoryPubSub",
    "Presence",
    "PresenceConfig",
    "PresenceDiff",
    "PresenceEntry",
    "PresenceMetas",
    "PresenceStore",
    "PubSub",
    "Subscription",
    "TopicPolicy",
]
