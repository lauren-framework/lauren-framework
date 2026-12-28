"""Socket.IO recovery on another worker (private module): ``SocketIORecovery(shared=True)``.

The worker a client was connected to keeps its rooms, state and missed events in memory, and
gives them away when another worker asks. Both talk over the ``PubSub`` backend of ``Channels``:

1. The private session id names the worker that issued it. The new worker *asks* on that one's topic,
   where the worker that has the client by now listens too. It compares the credentials and answers
   with the client's topics.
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
from collections.abc import AsyncIterator, Callable, Mapping, Sequence
from contextlib import asynccontextmanager
from dataclasses import replace
from types import SimpleNamespace
from typing import Any

from ._channels._hub import Channels, _ParkedConnection
from ._channels._types import ChannelMessage
from ._socketio_recovery import _OLD_CONNECTION_WAIT, Recovery, RecoveryStore, SocketIORecovery
from ._wsproto import BinaryPacket

logger = logging.getLogger("lauren")

#: The topic of one worker, by its random name.
_TOPIC = "$sio:"
_NAME = re.compile(r"[A-Za-z0-9_-]{16}")
#: A private session id: the worker that issued it, and the secret.
_PID = re.compile(rf"({_NAME.pattern})\.[A-Za-z0-9_-]{{32}}")
#: The header with a message's key. The backend's own id is not known before it is published.
_KEY = "lauren-key"
#: How many clients of a worker may wait for others at once. Further ones connect as new.
_MAX_WAITING = 10_000
#: How many questions are sent at the same time, so that a crowd does not use up its time limit there.
_MAX_SENDING = 50
#: Seconds a client waits at most when many come back together.
_LONGEST = 15.0
#: How many broadcasts a client has are remembered, to recognise one that arrives late.
_MAX_SEEN = 1000
#: Longer offsets are none of ours.
_MAX_OFFSET = 64


class StoreFails(Exception):
    """The store did not answer, twice: there is no point in asking it again for this client."""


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
        #: Where sessions wait while no worker has them (``lauren._socketio_saved``).
        self.saved: Any = None
        self.warned = False

    def end(self, recovery: Recovery) -> None:
        super().end(recovery)
        if self.known.get(recovery.pid) is recovery:
            del self.known[recovery.pid]
            if self.saved is None or recovery.pid not in self.saved.writing:  # else it still answers
                self.handover.forget(recovery.pid)

    def clear(self) -> None:
        if self.saved is None or self.saved.done:
            super().clear()  # else the clients can still be handed over or saved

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
        self._sending = asyncio.Semaphore(_MAX_SENDING)
        #: The private ids of the clients that wait for another worker.
        self._fetching: set[str] = set()
        #: Sessions that were here and went to another worker, oldest first.
        self._moved: dict[str, None] = {}
        #: How many clients there are here of other workers, to answer for those that may be gone.
        self._adopted: dict[str, int] = {}
        for key, store in stores.items():
            store.key, store.handover = key, self
        hub._listen(_TOPIC + self.name, self)

    def add(self, store: SharedRecoveryStore, recovery: Recovery) -> None:
        """A client starts a session here."""
        recovery.pid = f"{self.name}.{recovery.pid}"
        recovery.seen = deque(maxlen=_MAX_SEEN)
        store.known[recovery.pid] = recovery

    async def _listen_for(self, worker: str) -> None:
        """Hear the questions about a client that ``worker`` issued the id of."""
        self._adopted[worker] = self._adopted.get(worker, 0) + 1
        self._hub._listen(_TOPIC + worker, self)
        try:
            await self._hub._sync_interest(_TOPIC + worker)
        except BaseException:
            self.forget(worker)
            raise

    def forget(self, pid: str) -> None:
        """A client is not here any more."""
        worker = pid.partition(".")[0]
        if worker in self._adopted:
            self._adopted[worker] -= 1
            if not self._adopted[worker]:
                del self._adopted[worker]
                self._hub._unlisten(_TOPIC + worker, self)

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
            # A worker without such a gateway sends no key. The backend's id is the same in the history.
            frame.key = message.headers.get(_KEY) or (f"{message.id} {message.topic}" if message.id else "")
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
                data=json.dumps(body, separators=(",", ":")).encode(),  # no origin: this worker gets it too
                format="text",
            )
        )

    def offer(self, message: ChannelMessage) -> None:
        """A message of another worker, in the order of the backend."""
        try:
            body = json.loads(message.data)
            if body["op"] in ("answer", "echo"):
                question = self._open.pop(body["id"], None)
                if question is not None and not question.done():  # else late, repeated or not for us
                    question.set_result(body)
            elif _NAME.fullmatch(body["to"]) and isinstance(body["id"], str):
                store = self._stores.get(body["at"])
                if store is not None:
                    self._hub._spawn(self._asked(store, body, message.topic == _TOPIC + self.name))
        except (ValueError, KeyError, TypeError):
            logger.debug("Socket.IO recovery: ignored a malformed message", exc_info=True)

    def end(self) -> None:
        """The app shuts down. Its clients are forgotten elsewhere."""

    # -- The old worker --

    async def _asked(self, store: SharedRecoveryStore, body: dict[str, Any], mine: bool) -> None:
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
            elif store.saved is not None and pid in store.saved.writing:
                if body.get("looked") and store.saved.writing[pid].done():
                    return  # somebody has taken it out of the ``Store``, and answers
                await asyncio.wait({store.saved.writing[pid]})
                answer = {"saved": True}
            elif pid not in store.known and (not mine or (body["op"] == "ask" and pid in self._moved)):
                return  # the worker that has it listens too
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
            session = self.pack(store, recovery, recovery.position(body["offset"]))
            if session is None:
                return {}
            self._moved.pop(recovery.pid, None)
            self._moved[recovery.pid] = None
            if len(self._moved) > store.options.max_sessions:
                del self._moved[next(iter(self._moved))]
        finally:
            store.end(recovery)
        # The other worker must have the broadcasts in the answer before the answer.
        await self._settled()
        return {"session": session}

    def pack(
        self, store: SharedRecoveryStore, recovery: Recovery, after: int | None
    ) -> dict[str, Any] | None:
        """The session as JSON, with the events that follow number ``after``. Nothing is added to it later."""
        if recovery.ended or after is None:
            return None
        if not store.warned and any(not isinstance(rooms, _ParkedConnection) for rooms in recovery.parked):
            store.warned = True
            logger.warning(
                "Socket.IO recovery: a client went to another worker without its BroadcastGroup rooms, "
                "which exist in one process only; rooms of ChannelsModule go along"
            )
        topics, connection = self._topics(recovery)
        state, lost = _encode_state(store, recovery)
        recovery.moved = True
        return {
            "sid": recovery.sid,
            "token": recovery._token,
            "after": after,
            "state": state,
            "lost": lost,
            "topics": topics,
            "connection": connection.id if connection is not None else recovery.pid,
            "user": connection.user_id if connection is not None else None,
            "events": [
                [kept.text, [base64.b64encode(a).decode() for a in kept.attachments], _key(kept.text)]
                for kept in recovery._events
                if kept.number > after
            ],
            # What the client has may still arrive at the other worker: a worker delivers its own
            # broadcasts before the backend has them, or when the backend has confirmed them.
            "seen": [
                key
                for key in (
                    *(recovery.seen or ()),
                    *(_key(kept.text) for kept in recovery._events if kept.number <= after),
                )
                if key
            ],
        }

    async def caught_up(self) -> None:
        """Wait until this worker has received everything the backend has accepted so far."""
        async with self._asking(self.name, "echo") as received:
            await received

    # -- The new worker --

    @asynccontextmanager
    async def _asking(
        self, worker: str, op: str, /, within: float | None = None, **body: Any
    ) -> AsyncIterator[asyncio.Future[Any]]:
        """Send a question, ``within`` some seconds; the future gets the answer."""
        question = secrets.token_urlsafe(12)
        answer = self._open[question] = asyncio.get_running_loop().create_future()
        try:
            async with self._sending, asyncio.timeout(within):
                await self._send(worker, op=op, id=question, to=self.name, **body)
            yield answer
        finally:
            self._open.pop(question, None)

    async def fetch(
        self, store: SharedRecoveryStore, pid: str, offset: str | None, identity: bytes, ws: Any
    ) -> tuple[Recovery, int] | None:
        """Get a client from the worker or the ``Store`` that has it; ``None``: a plain new connection."""
        worker = pid.partition(".")[0]
        gone = store.saved is None and worker == self.name and pid not in self._moved
        if gone or pid in self._fetching or len(self._fetching) >= _MAX_WAITING:
            return None
        found = None
        self._fetching.add(pid)
        try:
            async with asyncio.timeout(_LONGEST):
                found = await self._find(store, pid, offset, identity, ws)
            if found is not None and worker != self.name:
                await self._listen_for(worker)
        except TimeoutError:
            logger.info("Socket.IO recovery: no answer in time; the client connects as new")
        except Exception:
            logger.warning("Socket.IO recovery: could not get a client from another worker", exc_info=True)
            if found is not None:
                store.end(found[0])
                found = None
        finally:
            self._fetching.discard(pid)
        if found is not None:
            store.known[pid] = found[0]
            self._moved.pop(pid, None)
        return found

    async def _find(
        self, store: SharedRecoveryStore, pid: str, offset: str | None, identity: bytes, ws: Any
    ) -> tuple[Recovery, int] | None:
        """Ask the other worker, and look into the ``Store`` at the same time, as it may have stopped.

        A worker stops listening after it has saved its clients. So when a question is too late
        for it, the client is in the ``Store`` once the question has been sent. A client is never
        in both places, so whatever is found first is right.
        """
        usable, found = store.saved is not None, None
        looking: asyncio.Task[tuple[Recovery, int] | None] | None = None

        async def look() -> tuple[Recovery, int] | None:
            nonlocal usable
            try:
                return await store.saved.load(store, pid, offset, identity, ws) if usable else None
            except StoreFails:
                usable = False
                return None

        about: dict[str, Any] = {"at": store.key, "pid": pid, "who": identity.hex(), "offset": offset}
        answer: dict[str, Any] = {"saved": True}
        worker, limit = pid.partition(".")[0], store.options.ask_timeout
        try:
            try:
                for looked in (False, True):
                    if "saved" in answer:  # it can be on a third worker again
                        async with self._asking(worker, "ask", limit, looked=looked, **about) as asked:
                            looking = asyncio.create_task(look())
                            await asyncio.wait({asked, looking}, return_when=asyncio.FIRST_COMPLETED)
                            topics = asked.done() and "topics" in asked.result()
                            if topics and not looking.done() and pid not in store.saved.taking:
                                looking.cancel()  # it may be in line behind a crowd
                                await asyncio.wait({looking})
                            elif (found := await looking) is not None:
                                return found
                            else:
                                await asyncio.wait({asked}, timeout=limit)
                            answer = asked.result() if asked.done() else {}
            except TimeoutError:  # the question was not sent in time, but the ``Store`` may have the client
                if not usable:
                    raise
                answer = {}
            if "topics" in answer and _NAME.fullmatch(answer["worker"]):
                async with self.returning(store, pid, identity, answer, ws) as window:
                    # The old worker must get this worker's broadcasts from before that, which were not held back.
                    await self._settled()
                    async with self._asking(answer["worker"], "take", **about) as taken:
                        looking = asyncio.create_task(look())
                        await asyncio.wait({taken, looking}, return_when=asyncio.FIRST_COMPLETED)
                        if looking.done() and (found := looking.result()) is not None:
                            return found
                        session = (await taken).get("session")
                    if session is not None:
                        found = await self.unpack(window, session, offset, ws)
                        return found
                if (found := await looking) is not None:
                    return found
            found = await look()
            return found
        finally:
            if looking is not None:
                looking.cancel()
                await asyncio.wait({looking})
                if found is None and not looking.cancelled() and looking.exception() is None:
                    if (unused := looking.result()) is not None:
                        store.end(unused[0])

    @asynccontextmanager
    async def returning(
        self, store: SharedRecoveryStore, pid: str, identity: bytes, session: Mapping[str, Any], ws: Any
    ) -> AsyncIterator[_Window]:
        """Join a client's topics and hold back what arrives there, until ``unpack`` or a failure."""
        recovery = Recovery(store, "", identity, None)
        recovery.pid = pid  # the official client only counts as recovered with the id it had
        window = _Window(recovery, session, ws, store.options.max_events + 1)
        try:
            async with asyncio.timeout(_OLD_CONNECTION_WAIT + store.options.ask_timeout):
                window.rooms = await self._hub._hold(window, session["topics"], recovery.parked)
                window.subscription = self._hub._subscription
                yield window
        finally:
            if window._recovery is not recovery:
                store.end(recovery)

    async def unpack(
        self,
        window: _Window,
        session: dict[str, Any],
        offset: str | None,
        ws: Any,
        missed: Sequence[Any] = (),
    ) -> tuple[Recovery, int] | None:
        """Make the session this worker's; also returns the number of the last event the client got.

        ``missed`` are frames that go between those of the session and those that were held back.
        """
        await self._settled()  # one of this worker may be among them and not be delivered here yet
        hub, recovery = self._hub, window.recovery
        if window.subscription is None or hub._subscription is not window.subscription:
            return None  # messages may be missing
        if len(window.held) == window.held.maxlen or not set(session["topics"]) <= set(window.topics):
            return None  # too much to keep, or the client joined another topic in between
        lost = [key for key in session["lost"] if not ws.state.has(key)]
        if lost:
            logger.warning(
                "Socket.IO recovery: a client connects as new, because JSON cannot carry the value of "
                "%r in its state to another worker, or it is too large",
                lost[0],
            )
            return None
        recovery.sid, recovery._token = session["sid"], session["token"]
        recovery.state = SimpleNamespace(_data=session["state"])
        recovery._last = recovery._floor = session["after"]
        recovery.replaying = True
        recovery.seen = deque(session["seen"], maxlen=_MAX_SEEN)
        seen = set(session["seen"])
        for text, attachments, key in session["events"]:
            text = _Keyed(text)
            text.key = key
            recovery.record(text, tuple(base64.b64decode(item) for item in attachments))
            seen.add(key)
        for frame in (*missed, *window.held):
            key = _key(frame.text if isinstance(frame, BinaryPacket) else frame)
            if not key or key not in seen:
                recovery.keep(frame)
                seen.add(key)
        position = recovery.position(offset)
        if recovery.ended or position is None:  # more than may be kept
            return None
        window._recovery = recovery
        window.rooms.connection.user_id = session["user"]
        left = tuple(set(window.topics) - set(session["topics"]))
        _ParkedConnection(hub, window.rooms.connection, left).drop()
        window.rooms.topics = tuple(session["topics"])
        return recovery, position


class _Window:
    """Stands in for the old connection until the client is in its rooms with the new one.

    By its id the client is still excluded from broadcasts.
    """

    rooms: _ParkedConnection
    subscription: Any

    def __init__(self, recovery: Recovery, session: Mapping[str, Any], ws: Any, limit: int) -> None:
        self.recovery = recovery
        self.topics: list[str] = session["topics"]
        self.connection_id: str = session["connection"]
        self.held: deque[Any] = deque(maxlen=limit)
        self._protocol = ws._protocol
        self._recovery: Any = SimpleNamespace(keep=self.held.append)


def _key(text: Any) -> str:
    return getattr(text, "key", "")


def _encode_state(store: SharedRecoveryStore, recovery: Recovery) -> tuple[dict[str, Any], list[str]]:
    """What of ``ws.state`` JSON gives back unchanged, and the names of the rest.

    The rest does no harm when the guards of the new connection set it again.
    """
    state, lost, size = {}, [], 0
    for key, value in recovery.state._data.items() if recovery.state is not None else ():
        if store.internal(key):
            continue
        try:
            text = json.dumps(value)
            same = json.loads(text) == value
        except (TypeError, ValueError, RecursionError):
            same = False
        size += len(text) if same else 0
        if same and size <= store.options.max_bytes:
            state[key] = value
        else:
            lost.append(key)
    return state, lost


__all__ = ["Handover", "SharedRecoveryStore"]
