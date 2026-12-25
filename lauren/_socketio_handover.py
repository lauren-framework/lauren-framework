"""Socket.IO recovery on another worker (private module): ``SocketIORecovery(shared=True)``.

The worker a client was connected to keeps its rooms, state and missed events in memory, and
gives them away when another worker asks. Both talk over the ``PubSub`` backend of ``Channels``:

1. The private session id names the worker that issued it. The new worker *asks* that one, which
   compares the credentials and answers with the client's topics.
2. The new worker joins these topics and holds back what arrives on them. Then it *takes* the
   session. The old one drops the client if it still counts as connected, waits for its
   ``disconnect`` handler, answers with the session and forgets it: whoever comes later gets nothing.
3. The backend delivers in one order. What was published before the *take* is in the answer, what
   came after the topics were joined was held back, and what is in both is dropped by its key.

Every failure ends in a plain new connection, and a session that was given away never comes back.
"""

from __future__ import annotations

import asyncio
import base64
import json
import logging
import re
import secrets
from collections import deque
from collections.abc import Callable, Mapping
from dataclasses import replace
from types import SimpleNamespace
from typing import Any

from ._channels._hub import Channels, _ParkedConnection
from ._channels._types import ChannelMessage
from ._socketio_recovery import _OLD_CONNECTION_WAIT, Recovery, RecoveryStore, SocketIORecovery
from ._wsproto import BinaryPacket
from .exceptions import StartupError

logger = logging.getLogger("lauren")

#: The topic of one worker, by its random name.
_TOPIC = "$sio:"
_NAME = re.compile(r"[A-Za-z0-9_-]{16}")
#: A private session id: the worker that issued it, and the secret.
_PID = re.compile(rf"({_NAME.pattern})\.[A-Za-z0-9_-]{{32}}")
#: The header with a message's key. The backend's own id is not known before it is published.
_KEY = "lauren-key"
#: How many clients of a worker may wait for others at once. Further ones connect as new.
_MAX_WAITING = 1000
#: How often a question is passed on to where the session went.
_MAX_HOPS = 5
#: How many broadcasts a client has are remembered, to recognise one that arrives late.
_MAX_SEEN = 1000
#: Longer offsets are none of ours.
_MAX_OFFSET = 64


class _Keyed(str):
    """The text of a frame, with the key of the message it was made from."""

    __slots__ = ("key",)
    key: str


class SharedRecoveryStore(RecoveryStore):
    """A :class:`RecoveryStore` that also gives its clients to other workers, and gets theirs."""

    def __init__(self, options: SocketIORecovery, prefix: str, internal: Callable[[str], bool]) -> None:
        super().__init__(options, prefix)
        #: The names in ``ws.state`` that belong to a connection.
        self.internal = internal
        #: Every client of this worker, connected or away.
        self.known: dict[str, Recovery] = {}
        self.key = ""
        self.warned = False

    def end(self, recovery: Recovery) -> None:
        super().end(recovery)
        if self.known.get(recovery.pid) is recovery:
            del self.known[recovery.pid]

    def find(self, pid: Any, offset: Any, identity: bytes) -> Recovery | None:
        """A client that may be taken over: nobody else has claimed it, and all it missed is there."""
        recovery = self.known.get(pid)
        if recovery is None or recovery.claimed or not secrets.compare_digest(recovery.identity, identity):
            return None
        return recovery if recovery.position(offset) is not None else None

    async def claim(
        self, pid: Any, offset: Any, identity: bytes, ws: Any = None
    ) -> tuple[Recovery, int] | None:
        assert self.handover is not None
        if not isinstance(pid, str) or not _PID.fullmatch(pid):
            return None
        offset = offset[:_MAX_OFFSET] if isinstance(offset, str) else None
        if pid not in self.known:
            found: tuple[Recovery, int] | None = await self.handover.fetch(self, pid, offset, identity, ws)
            return found
        recovery = self.find(pid, offset, identity)
        if recovery is None:
            return None
        recovery.claimed = True
        try:
            await self.drop(recovery)
        except BaseException:
            self.end(recovery)
            raise
        return await super().claim(pid, offset, identity)

    async def drop(self, recovery: Recovery) -> bool:
        """End the client's old connection, which it has given up; ``False`` when that takes too long."""
        member, transport = recovery.member, recovery.transport
        if transport.connected and not recovery.away:
            transport._lost = True
            member.session.closing = (1001, "recovered")
            member.session.abort()
        await asyncio.wait({member.task}, timeout=_OLD_CONNECTION_WAIT)
        return member.task.done() and not recovery.ended


class Handover:
    """What one worker says to the others. The hub treats it as a subscriber of the worker's topic."""

    #: Not one of the streams that end when a shutdown begins.
    finishes = True

    def __init__(self, hub: Channels, stores: Mapping[str, SharedRecoveryStore]) -> None:
        self.name = secrets.token_urlsafe(12)
        self._hub = hub
        self._stores = stores
        self._sequence = 0
        #: Broadcasts of this worker that the backend has not accepted yet.
        self._unsent: set[asyncio.Future[None]] = set()
        #: Questions without an answer.
        self._open: dict[str, asyncio.Future[dict[str, Any]]] = {}
        #: The private ids of the clients that wait for another worker.
        self._fetching: set[str] = set()
        #: Where the sessions went that were here, oldest first.
        self._moved: dict[str, str] = {}
        for key, store in stores.items():
            store.key, store.handover = key, self
        hub._listen(_TOPIC + self.name, self)

    def add(self, store: SharedRecoveryStore, recovery: Recovery) -> None:
        """A client starts a session here."""
        recovery.pid = f"{self.name}.{recovery.pid}"
        recovery.seen = deque(maxlen=_MAX_SEEN)
        store.known[recovery.pid] = recovery

    # -- Broadcasts of the hub --

    def sending(self, message: ChannelMessage) -> tuple[ChannelMessage, asyncio.Future[None]]:
        """Give a message its key; the future is to be resolved once the backend has it."""
        self._sequence += 1
        sent: asyncio.Future[None] = asyncio.get_running_loop().create_future()
        self._unsent.add(sent)
        sent.add_done_callback(self._unsent.discard)
        return replace(message, headers={**message.headers, _KEY: f"{self.name}:{self._sequence}"}), sent

    def keyed(self, protocol: Any, frame: Any, message: ChannelMessage) -> Any:
        """A frame of a room, marked when it is for clients that may move."""
        if not isinstance(getattr(protocol, "store", None), SharedRecoveryStore):
            return frame
        if isinstance(frame, BinaryPacket):
            return replace(frame, text=self.keyed(protocol, frame.text, message))
        if isinstance(frame, str):
            frame = _Keyed(frame)
            frame.key = message.headers.get(_KEY, "")
        return frame

    async def _settled(self) -> None:
        """Wait until the backend has the broadcasts that are on their way."""
        if self._unsent:
            await asyncio.wait(set(self._unsent))

    # -- Messages --

    async def _send(self, worker: str, /, **body: Any) -> None:
        await self._hub._pubsub.publish(
            ChannelMessage(
                topic=_TOPIC + worker,
                event=None,
                data=json.dumps(body, separators=(",", ":")).encode(),
                origin_node=self._hub.node_id,
                format="text",
            )
        )

    def offer(self, message: ChannelMessage) -> None:
        """A message of another worker, in the order of the backend."""
        try:
            body = json.loads(message.data)
            if body["op"] == "answer":
                question = self._open.pop(body["id"], None)
                if question is not None and not question.done():  # else late, repeated or not for us
                    question.set_result(body)
            elif _NAME.fullmatch(body["to"]) and isinstance(body["id"], str):
                store = self._stores.get(body["at"])
                if store is not None:
                    self._hub._spawn(self._asked(store, body))
        except (ValueError, KeyError, TypeError):
            logger.debug("Socket.IO recovery: ignored a malformed message", exc_info=True)

    def end(self) -> None:
        """The app shuts down. Its clients are forgotten elsewhere."""

    # -- The old worker --

    async def _asked(self, store: SharedRecoveryStore, body: dict[str, Any]) -> None:
        pid, worker = body["pid"], body["to"]
        answer: dict[str, Any] = {}
        try:
            recovery = store.find(pid, body["offset"], bytes.fromhex(body["who"]))
            if recovery is not None and body["op"] == "take":
                recovery.claimed = True  # before anything is awaited: nobody else gets it
                answer = await self._give(store, recovery, body)
            elif recovery is not None:
                topics, connection = self._topics(recovery)
                answer = {"topics": topics, "connection": connection.id if connection is not None else pid}
            elif pid not in store.known and self._moved.get(pid, worker) != worker:
                if body["hops"] < _MAX_HOPS:
                    await self._send(self._moved[pid], **{**body, "hops": body["hops"] + 1})
                    return
        except Exception:
            logger.warning("Socket.IO recovery: could not hand over a client", exc_info=True)
        try:
            await self._send(worker, op="answer", id=body["id"], worker=self.name, **answer)
        except Exception:
            logger.warning("Socket.IO recovery: could not answer another worker", exc_info=True)

    def _topics(self, recovery: Recovery) -> tuple[list[str], Any]:
        """The client's topics and its connection to the hub; some are parked while it is away or returns."""
        connection = self._hub._connections.get(recovery.member.ws.connection_id)
        topics = set(connection.topics) if connection is not None else set()
        for rooms in recovery.parked:
            if isinstance(rooms, _ParkedConnection):
                topics.update(rooms.topics)
                connection = rooms.connection
        return sorted(topics), connection

    async def _give(
        self, store: SharedRecoveryStore, recovery: Recovery, body: dict[str, Any]
    ) -> dict[str, Any]:
        try:
            if not await store.drop(recovery):
                return {}
            await self._settled()  # the backend may have one that was not delivered here yet
            position = recovery.position(body["offset"])
            state = _encode_state(store, recovery, body["keys"])
            if recovery.ended or position is None or state is None:
                return {}
            if not store.warned and any(
                not isinstance(rooms, _ParkedConnection) for rooms in recovery.parked
            ):
                store.warned = True
                logger.warning(
                    "Socket.IO recovery: a client went to another worker without its BroadcastGroup rooms, "
                    "which exist in one process only; rooms of ChannelsModule go along"
                )
            topics, connection = self._topics(recovery)
            session = {
                "sid": recovery.sid,
                "token": recovery._token,
                "position": position,
                "state": state,
                "topics": topics,
                "user": connection.user_id if connection is not None else None,
                "events": [
                    [kept.text, [base64.b64encode(a).decode() for a in kept.attachments], _key(kept.text)]
                    for kept in recovery._events
                    if kept.number > position
                ],
                # What the client has may still arrive at the other worker: a worker delivers its own
                # broadcasts before the backend has them, or when the backend has confirmed them.
                "seen": [
                    key
                    for key in (
                        *(recovery.seen or ()),
                        *(_key(kept.text) for kept in recovery._events if kept.number <= position),
                    )
                    if key
                ],
            }
            recovery.moved = True
            self._moved.pop(recovery.pid, None)
            self._moved[recovery.pid] = body["to"]
            if len(self._moved) > store.options.max_sessions:
                del self._moved[next(iter(self._moved))]
        finally:
            store.end(recovery)
        # The other worker must have the broadcasts in the answer before the answer.
        await self._settled()
        return {"session": session}

    # -- The new worker --

    async def _ask(self, worker: str, op: str, /, **body: Any) -> dict[str, Any]:
        question = secrets.token_urlsafe(12)
        answer = self._open[question] = asyncio.get_running_loop().create_future()
        try:
            await self._send(worker, op=op, id=question, to=self.name, hops=0, **body)
            return await answer
        finally:
            self._open.pop(question, None)

    async def fetch(
        self, store: SharedRecoveryStore, pid: str, offset: str | None, identity: bytes, ws: Any
    ) -> tuple[Recovery, int] | None:
        """Get a client from the worker that has it; ``None`` means a plain new connection."""
        worker = self._moved.get(pid) or pid.partition(".")[0]
        if worker == self.name or pid in self._fetching or len(self._fetching) >= _MAX_WAITING:
            return None
        about = {"at": store.key, "pid": pid, "who": identity.hex(), "offset": offset}
        recovery = Recovery(store, "", identity, None)
        found = None
        self._fetching.add(pid)
        try:
            async with asyncio.timeout(store.options.ask_timeout):
                answer = await self._ask(worker, "ask", **about)
            if "topics" in answer and _NAME.fullmatch(answer["worker"]):
                async with asyncio.timeout(_OLD_CONNECTION_WAIT + store.options.ask_timeout):
                    found = await self._take(store, recovery, answer, about, ws)
        except TimeoutError:
            logger.info("Socket.IO recovery: no answer in time; the client connects as new")
        except Exception:
            logger.warning("Socket.IO recovery: could not ask another worker", exc_info=True)
        finally:
            self._fetching.discard(pid)
            if found is None:
                store.end(recovery)
        if found is None:
            return None
        recovery.pid = pid  # the official client only counts as recovered with the id it had
        store.known[pid] = recovery
        self._moved.pop(pid, None)
        return recovery, found

    async def _take(
        self,
        store: SharedRecoveryStore,
        recovery: Recovery,
        answer: dict[str, Any],
        about: dict[str, Any],
        ws: Any,
    ) -> int | None:
        hub, topics = self._hub, answer["topics"]
        limit = store.options.max_events
        held: deque[Any] = deque(maxlen=limit + 1)
        # Stands in for the old connection, by whose id it is still excluded from broadcasts, until
        # the client is in its rooms with the new one.
        window = SimpleNamespace(keep=held.append)
        absent = SimpleNamespace(_protocol=ws._protocol, _recovery=window, connection_id=answer["connection"])
        rooms = await hub._hold(absent, topics, recovery.parked)
        subscription = hub._subscription
        # The old worker must get this worker's broadcasts from before that, which were not held back.
        await self._settled()
        keys = [key for key in ws.state._data if not store.internal(key)]
        session = (await self._ask(answer["worker"], "take", keys=keys, **about)).get("session")
        if session is None:
            return None
        await self._settled()  # one of this worker may be in the answer and not be delivered here yet
        if subscription is None or hub._subscription is not subscription:
            return None  # messages may be missing
        if len(held) > limit or not set(session["topics"]) <= set(topics):
            return None  # too much to keep, or the client joined another topic in between
        position: int = session["position"]
        recovery.sid, recovery._token = session["sid"], session["token"]
        recovery.state = SimpleNamespace(_data=session["state"])
        recovery._last = recovery._floor = recovery._lost_at = position
        recovery.replaying = True
        recovery.seen = deque(session["seen"], maxlen=_MAX_SEEN)
        seen = set(session["seen"])
        for text, attachments, key in session["events"]:
            recovery.record(text, tuple(base64.b64decode(item) for item in attachments))
            seen.add(key)
        for frame in held:
            key = _key(frame.text if isinstance(frame, BinaryPacket) else frame)
            if not key or key not in seen:
                recovery.keep(frame)
        if recovery.ended:  # more than may be kept
            return None
        absent._recovery = recovery
        rooms.connection.user_id = session["user"]
        _ParkedConnection(hub, rooms.connection, tuple(set(topics) - set(session["topics"]))).drop()
        rooms.topics = tuple(session["topics"])
        return position


def _key(text: Any) -> str:
    return getattr(text, "key", "")


def _encode_state(store: SharedRecoveryStore, recovery: Recovery, skip: list[str]) -> dict[str, Any] | None:
    """``ws.state`` as JSON, or ``None`` when a value would not be the same on the other worker.

    ``skip`` are the names the new connection's guards have set, which win anyway.
    """
    state = {
        key: value
        for key, value in (recovery.state._data.items() if recovery.state is not None else ())
        if key not in skip and not store.internal(key)
    }
    size = 0
    for key, value in state.items():
        try:
            text = json.dumps(value)
            same = json.loads(text) == value
        except (TypeError, ValueError, RecursionError):
            same = False
        if not same:
            logger.warning(
                "Socket.IO recovery: a client connects as new, because JSON cannot carry the value of "
                "%r in its state to another worker",
                key,
            )
            return None
        size += len(text)
    if size > store.options.max_bytes:
        logger.warning("Socket.IO recovery: a client connects as new, because its state is too large")
        return None
    return state


def connect_workers(hub: Channels | None, stores: Mapping[str, SharedRecoveryStore]) -> None:
    """Let the stores of an app reach those of its other workers."""
    if hub is None or not getattr(hub._pubsub, "distributed", True):
        raise StartupError(
            "SocketIORecovery(shared=True) needs ChannelsModule with a PubSub backend that connects the "
            "workers: ChannelsModule.for_root(pubsub=...)",
            detail={"reason": "socketio_shared_recovery"},
        )
    Handover(hub, stores)


__all__ = ["Handover", "SharedRecoveryStore", "connect_workers"]
