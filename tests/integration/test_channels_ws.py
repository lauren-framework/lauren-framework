"""``lauren.channels`` over WebSockets: membership, addressing, policies, presence, backpressure."""

from __future__ import annotations

import asyncio
import json
from typing import Any

import pytest

from lauren import (
    BroadcastGroup,
    Json,
    LaurenFactory,
    Path,
    WebSocket,
    controller,
    injectable,
    module,
    on_connect,
    on_disconnect,
    on_message,
    post,
    ws_controller,
)
from lauren.channels import Channels, ChannelsModule, InMemoryPresenceStore, PresenceConfig, TopicPolicy
from lauren.exceptions import LifecycleViolationError
from lauren.scheduling import ManualClock
from lauren.serialization import StdlibJSONEncoder
from lauren.testing import AsyncTestClient, WsReplyError, WsTestClient
from lauren.websockets import RawTextProtocol


@ws_controller("/chat/{room}")
class ChatGateway:
    """``?user=`` stands in for authentication."""

    def __init__(self, channels: Channels) -> None:
        self.channels = channels

    @on_connect
    async def joined(self, ws: WebSocket, room: Path[str]) -> None:
        user = ws.query_string.decode()
        if user:
            ws.state.set("user", user)
            await self.channels.identify(ws, user)
        await self.channels.join(ws, f"room:{room}")

    @on_message("send")
    async def send(self, ws: WebSocket, room: Path[str], body: Json[dict]) -> int:
        return await self.channels.broadcast(f"room:{room}", body, event="chat.new", exclude=ws)

    @on_message("join")
    async def join(self, ws: WebSocket, body: Json[dict]) -> None:
        await self.channels.join(ws, body["topic"])

    @on_message("leave")
    async def leave(self, ws: WebSocket, body: Json[dict]) -> None:
        await self.channels.leave(ws, body["topic"])

    @on_message("publish")
    async def publish(self, body: Json[dict]) -> int:
        return await self.channels.broadcast(body["topic"], 1, authorize=body.get("authorize", True))

    @on_message("track")
    async def track(self, ws: WebSocket, body: Json[dict]) -> None:
        await self.channels.presence.track(ws, body["topic"], key=body["key"], meta=body.get("meta"))

    @on_message("update")
    async def update(self, ws: WebSocket, body: Json[dict]) -> None:
        await self.channels.presence.update(ws, body["topic"], meta=body["meta"])

    @on_message("untrack")
    async def untrack(self, ws: WebSocket, body: Json[dict]) -> None:
        await self.channels.presence.untrack(ws, body["topic"])


@controller("/notify")
class NotifyController:
    def __init__(self, channels: Channels) -> None:
        self.channels = channels

    @post("/{user}")
    async def notify(self, user: Path[str]) -> dict:
        return {"sent": await self.channels.send_to_user(user, {"n": 1}, event="note")}


def make_app(
    *, controllers: tuple[type, ...] = (ChatGateway, NotifyController), encoder: Any = None, **options: Any
) -> Any:
    @module(imports=[ChannelsModule.for_root(**options)], controllers=list(controllers))
    class AppModule: ...

    return LaurenFactory.create(AppModule, json_encoder=encoder)


async def hub_of(app: Any) -> Channels:
    return await app.container.resolve(Channels)


async def assert_silent(ws: Any) -> None:
    """Nothing is waiting for this client (a reply proves the pipe is drained)."""
    await ws.request("leave", {"topic": "nowhere"})
    assert not ws._inbox()


# -- membership and addressing --------------------------------------------------------


async def test_a_broadcast_reaches_the_room_except_the_sender() -> None:
    client = WsTestClient(make_app())
    async with client.connect("/chat/1") as a, client.connect("/chat/1") as b, client.connect("/chat/2") as c:
        assert await a.request("send", {"text": "hi é"}) == 1

        assert await b.receive_event() == {"event": "chat.new", "data": {"text": "hi é"}}
        await assert_silent(a)
        await assert_silent(c)


async def test_leaving_stops_deliveries_and_disconnecting_empties_the_hub() -> None:
    app = make_app()
    hub, client = await hub_of(app), WsTestClient(app)
    async with client.connect("/chat/1", query_string="ann") as a, client.connect("/chat/1") as b:
        assert hub.local_count("room:1") == 2
        await b.request("leave", {"topic": "room:1"})
        assert await a.request("send", {}) == 0
        assert [ws.state.get("user") for ws in hub.local_members("room:1")] == ["ann"]

    assert hub.local_topics() == []
    assert hub._connections == {} and hub._tasks == set()


async def test_every_tab_of_a_user_gets_a_message_sent_from_http() -> None:
    app = make_app()
    ws = WsTestClient(app)
    async with AsyncTestClient(app) as http:
        async with (
            ws.connect("/chat/1", query_string="ann") as one,
            ws.connect("/chat/2", query_string="ann") as two,
        ):
            async with ws.connect("/chat/1", query_string="bob") as other:
                assert (await http.post("/notify/ann")).json() == {"sent": 2}
                for tab in (one, two):
                    assert await tab.receive_event() == {"event": "note", "data": {"n": 1}}
                await assert_silent(other)


async def test_messages_of_one_publisher_arrive_in_order() -> None:
    app = make_app()
    hub = await hub_of(app)
    async with WsTestClient(app).connect("/chat/1") as ws:
        for index in range(1000):  # more than an outbox holds
            await hub.broadcast("room:1", index)

        assert [(await ws.receive_event())["data"] for _ in range(1000)] == list(range(1000))


async def test_a_broadcast_is_encoded_once_whatever_the_audience() -> None:
    class Counting(StdlibJSONEncoder):
        calls = 0

        def encode_compact(self, value: Any) -> bytes:
            Counting.calls += 1
            return super().encode_compact(value)

    app = make_app(encoder=Counting())
    hub, client = await hub_of(app), WsTestClient(app)
    async with client.connect("/chat/1") as a, client.connect("/chat/1") as b, client.connect("/chat/1") as c:
        Counting.calls = 0
        await hub.broadcast("room:1", {"a": 1}, event='odd "name"')

        assert Counting.calls == 1
        for ws in (a, b, c):
            assert await ws.receive_event() == {"event": 'odd "name"', "data": {"a": 1}}


async def test_each_connection_gets_its_own_wire_protocol() -> None:
    @ws_controller("/raw", protocol=RawTextProtocol())
    class Raw:
        def __init__(self, channels: Channels) -> None:
            self.channels = channels

        @on_connect
        async def joined(self, ws: WebSocket) -> None:
            await self.channels.join(ws, "room:1")

    app = make_app(controllers=(ChatGateway, Raw))
    hub, client = await hub_of(app), WsTestClient(app)
    async with client.connect("/chat/1") as enveloped, client.connect("/raw") as raw:
        await hub.broadcast("room:1", {"a": 1})

        assert await enveloped.receive_event() == {"event": "message", "data": {"a": 1}}
        assert await raw.receive_text() == '{"a":1}'


async def test_identifying_as_somebody_else_leaves_the_first_user() -> None:
    @ws_controller("/id")
    class Identify:
        def __init__(self, channels: Channels) -> None:
            self.channels = channels

        @on_message("be")
        async def be(self, ws: WebSocket, body: Json[dict]) -> None:
            await self.channels.identify(ws, body["id"])

    app = make_app(controllers=(Identify,))
    hub = await hub_of(app)
    async with WsTestClient(app).connect("/id") as ws:
        await ws.request("be", {"id": 1})
        await ws.request("be", {"id": 2})
        assert hub.local_topics() == ["user:2"]
        await ws.send_event("be", {"id": None}, ref="x")
        assert (await ws.receive_event())["ok"] is False


async def test_a_join_that_the_backend_refuses_is_undone() -> None:
    app = make_app()
    hub = await hub_of(app)
    await app.startup()
    try:
        async with WsTestClient(app).connect("/chat/1") as ws:
            real_add = hub._subscription.add

            async def failing(*topics: str) -> None:
                raise ConnectionError("backend down")

            hub._subscription.add = failing
            with pytest.raises(WsReplyError):
                await ws.request("join", {"topic": "room:2"})
            assert hub.local_topics() == ["room:1"]

            hub._subscription.add = real_add
            await ws.request("join", {"topic": "room:2"})
            assert sorted(hub.local_topics()) == ["room:1", "room:2"]
    finally:
        await app.shutdown()


async def test_a_cancelled_join_leaves_a_consistent_hub() -> None:
    app = make_app()
    hub = await hub_of(app)
    await app.startup()
    try:
        async with WsTestClient(app).connect("/chat/1"):
            (ws,) = hub.local_members("room:1")
            join = asyncio.create_task(hub.join(ws, "room:2"))
            await asyncio.sleep(0)
            join.cancel()
            await asyncio.wait({join})
        assert hub.local_topics() == []
        assert hub._interest == set()
    finally:
        await app.shutdown()


# -- authorization -----------------------------------------------------------------------


@injectable()
class Members:
    allowed = {("ann", "1"), ("ann", "2")}


@injectable()
class RoomPolicy(TopicPolicy):
    pattern = "room:{room_id}"

    def __init__(self, members: Members) -> None:
        self.members = members

    async def can_join(self, ctx: Any, room_id: str) -> bool:
        return (ctx.connection.state.get("user"), room_id) in self.members.allowed

    def can_publish(self, ctx: Any, room_id: str) -> bool:
        return room_id != "2"


def policy_app(**options: Any) -> Any:
    @module(
        imports=[ChannelsModule.for_root(policies=[RoomPolicy], **options)],
        controllers=[ChatGateway, NotifyController],
        providers=[Members],
        exports=[Members],
    )
    class AppModule: ...

    return LaurenFactory.create(AppModule)


async def test_a_policy_refuses_a_join_with_a_correlated_forbidden_reply() -> None:
    app = policy_app()
    hub = await hub_of(app)
    async with WsTestClient(app).connect("/chat/1", query_string="ann") as ws:
        with pytest.raises(WsReplyError) as excinfo:
            await ws.request("join", {"topic": "room:9"})
        assert excinfo.value.code == "forbidden"
        assert excinfo.value.error["detail"] == {"reason": "topic_policy", "topic": "room:9"}
        assert "room:9" not in hub.local_topics()

        await ws.send_event("join", {"topic": "room:9"})  # without a ref: an error frame
        assert (await ws.receive_event())["error"]["code"] == "forbidden"


async def test_a_refused_join_in_on_connect_closes_with_1008() -> None:
    app = policy_app()
    async with WsTestClient(app).connect("/chat/1", query_string="eve") as ws:
        assert (ws.close_code, ws.close_reason) == (1008, "forbidden")
    assert (await hub_of(app))._connections == {}


async def test_can_publish_applies_to_websocket_hooks_only() -> None:
    app = policy_app()
    hub = await hub_of(app)
    async with WsTestClient(app).connect("/chat/2", query_string="ann") as ws:
        with pytest.raises(WsReplyError, match="forbidden"):
            await ws.request("publish", {"topic": "room:2"})
        assert await ws.request("publish", {"topic": "room:2", "authorize": False}) == 1
        assert await hub.broadcast("room:2", 1) == 1


@pytest.mark.parametrize("topic", ["user:bob", "conn:abc"])
async def test_a_client_cannot_join_the_private_topics_of_others(topic: str) -> None:
    async with WsTestClient(make_app()).connect("/chat/1", query_string="ann") as ws:
        with pytest.raises(WsReplyError, match="forbidden"):
            await ws.request("join", {"topic": topic})
        await ws.request("join", {"topic": "user:ann"})


async def test_default_deny_refuses_topics_without_a_policy() -> None:
    async with WsTestClient(policy_app(default_policy="deny")).connect("/chat/1", query_string="ann") as ws:
        with pytest.raises(WsReplyError, match="forbidden"):
            await ws.request("join", {"topic": "lobby"})
        await ws.request("join", {"topic": "room:2"})


async def test_a_connection_can_join_a_bounded_number_of_topics() -> None:
    async with WsTestClient(make_app(max_topics_per_connection=2)).connect("/chat/1") as ws:
        await ws.request("join", {"topic": "a"})
        with pytest.raises(WsReplyError) as excinfo:
            await ws.request("join", {"topic": "b"})
        assert excinfo.value.error["detail"]["reason"] == "topic_limit"
        await ws.request("leave", {"topic": "a"})
        await ws.request("join", {"topic": "b"})


async def test_a_bad_topic_from_a_client_is_a_bad_request() -> None:
    async with WsTestClient(make_app()).connect("/chat/1") as ws:
        with pytest.raises(WsReplyError) as excinfo:
            await ws.request("join", {"topic": "$internal"})
        assert excinfo.value.code == "bad_request"


# -- presence ----------------------------------------------------------------------------------


def _names(payload: dict[str, Any]) -> dict[str, int]:
    return {key: len(value["metas"]) for key, value in payload.items()}


async def test_presence_sends_the_roster_then_diffs() -> None:
    app = make_app()
    hub, client = await hub_of(app), WsTestClient(app)
    async with client.connect("/chat/1") as a, client.connect("/chat/1") as b:
        await a.request("track", {"topic": "room:1", "key": "ann", "meta": {"tab": 1, "ref": "spoof"}})
        state = await a.expect_event("presence.state")
        assert _names(state) == {"ann": 1}
        ref = state["ann"]["metas"][0]["ref"]
        assert state["ann"]["metas"] == [{"tab": 1, "ref": ref}] and ref != "spoof"
        assert await b.expect_event("presence.diff") == {"joins": state, "leaves": {}}

        await b.request("track", {"topic": "room:1", "key": "ann", "meta": {"tab": 2}})
        assert _names(await b.expect_event("presence.state")) == {"ann": 2}
        assert _names((await a.expect_event("presence.diff"))["joins"]) == {"ann": 1}

        await a.request("update", {"topic": "room:1", "meta": {"typing": True}})
        diff = await b.expect_event("presence.diff")
        assert diff["leaves"]["ann"]["metas"][0]["ref"] == ref
        assert diff["joins"]["ann"]["metas"][0].items() >= {"tab": 1, "typing": True}.items()

        await a.close()
        diff = await b.expect_event("presence.diff")
        assert diff["joins"] == {} and diff["leaves"]["ann"]["metas"][0]["typing"] is True
        assert [meta["tab"] for meta in (await hub.presence.list("room:1"))["ann"]] == [2]
        await b.request("untrack", {"topic": "room:1"})
        assert await hub.presence.list("room:1") == {}


async def test_leaving_a_topic_untracks() -> None:
    app = make_app()
    hub = await hub_of(app)
    async with WsTestClient(app).connect("/chat/1") as ws:
        await ws.request("track", {"topic": "room:1", "key": "ann"})
        await ws.request("leave", {"topic": "room:1"})
        assert await hub.presence.list("room:1") == {}


async def test_presence_needs_membership() -> None:
    async with WsTestClient(make_app()).connect("/chat/1") as ws:
        for event, body in (("track", {"key": "a"}), ("update", {"meta": {}})):
            with pytest.raises(WsReplyError, match="join 'room:secret'"):
                await ws.request(event, {"topic": "room:secret", **body})
        with pytest.raises(WsReplyError, match="not tracked"):
            await ws.request("update", {"topic": "room:1", "meta": {}})


async def test_a_diff_that_overtakes_the_roster_is_delivered_after_it() -> None:
    """A slow store: somebody joins while the roster of the first client is being read."""
    reading, resume = asyncio.Event(), asyncio.Event()

    class SlowList(InMemoryPresenceStore):
        async def list(self, topic: str) -> Any:
            entries = await super().list(topic)
            if not reading.is_set():
                reading.set()
                await resume.wait()
            return entries

    client = WsTestClient(make_app(presence=PresenceConfig(store=SlowList)))
    async with client.connect("/chat/1") as a, client.connect("/chat/1") as b:
        await a.send_event("track", {"topic": "room:1", "key": "ann"})
        await reading.wait()
        await b.request("track", {"topic": "room:1", "key": "bob"})
        resume.set()

        first, second = await a.receive_event(), await a.receive_event()

    assert (first["event"], _names(first["data"])) == ("presence.state", {"ann": 1})
    assert (second["event"], _names(second["data"]["joins"])) == ("presence.diff", {"bob": 1})


async def test_an_untrack_the_store_refused_is_retried() -> None:
    clock = ManualClock()
    failing = True

    class Flaky(InMemoryPresenceStore):
        async def untrack(self, topic: str, node_id: str, connection_id: str) -> None:
            if failing:
                raise ConnectionError("down")
            await super().untrack(topic, node_id, connection_id)

    app = make_app(presence=PresenceConfig(ttl=30, store=lambda: Flaky(clock=clock.monotonic), clock=clock))
    hub = await hub_of(app)
    await app.startup()
    try:
        async with WsTestClient(app).connect("/chat/1") as ws:
            await ws.request("track", {"topic": "room:1", "key": "ann"})
        assert await hub.presence.list("room:1") != {}
        failing = False
        await clock.advance(11)
        assert await hub.presence.list("room:1") == {}
    finally:
        await app.shutdown()


# -- backpressure ---------------------------------------------------------------------------------


class Peer:
    """A raw ASGI client that takes frames only while ``reading`` is set."""

    def __init__(self, app: Any, path: str) -> None:
        self.inbox: asyncio.Queue[dict[str, Any]] = asyncio.Queue()
        self.inbox.put_nowait({"type": "websocket.connect"})
        self.reading = asyncio.Event()
        self.reading.set()
        self.accepted = asyncio.Event()
        self.sent: list[dict[str, Any]] = []
        self.overlap = self.sending = False
        scope = {"type": "websocket", "path": path, "headers": [], "query_string": b""}
        self.task = asyncio.create_task(app(scope, self.inbox.get, self._send))

    async def _send(self, message: dict[str, Any]) -> None:
        self.overlap |= self.sending
        self.sending = True
        try:
            await self.reading.wait()
            self.sent.append(message)
            if message["type"] == "websocket.accept":
                self.accepted.set()
        finally:
            self.sending = False

    def events(self) -> list[tuple[str, Any]]:
        frames = [json.loads(m["text"]) for m in self.sent if m["type"] == "websocket.send"]
        return [(frame["event"], frame["data"]) for frame in frames]

    async def leave(self) -> None:
        self.inbox.put_nowait({"type": "websocket.disconnect", "code": 1000})
        await asyncio.wait_for(self.task, 2)


async def test_a_slow_client_loses_its_oldest_messages_and_is_told() -> None:
    app = make_app(outbox_size=3)
    hub = await hub_of(app)
    slow = Peer(app, "/chat/1")
    await slow.accepted.wait()
    async with WsTestClient(app).connect("/chat/1") as fast:
        slow.reading.clear()
        async with asyncio.timeout(2):  # the publisher never waits for the slow client
            for index in range(8):
                await hub.broadcast("room:1", index)
        assert [(await fast.receive_event())["data"] for _ in range(8)] == list(range(8))

        slow.reading.set()
        await asyncio.sleep(0.01)

    assert slow.events() == [
        ("message", 0),  # already being written
        ("channels.lagged", {"dropped": 4}),
        ("message", 5),
        ("message", 6),
        ("message", 7),
    ]
    await slow.leave()


async def test_the_close_policy_disconnects_a_slow_client() -> None:
    app = make_app(outbox_size=2, slow_consumer="close")
    hub = await hub_of(app)
    slow = Peer(app, "/chat/1")
    await slow.accepted.wait()
    slow.reading.clear()
    for index in range(4):
        await hub.broadcast("room:1", index)
    slow.reading.set()

    await asyncio.wait_for(slow.task, 2)  # the server ended it: the peer sent no disconnect

    assert slow.sent[-1] == {"type": "websocket.close", "code": 1013, "reason": "slow consumer"}
    assert hub.local_topics() == []


async def test_a_client_that_takes_nothing_is_dropped_after_the_send_timeout() -> None:
    app = make_app(send_timeout=0.05)
    hub = await hub_of(app)
    stuck = Peer(app, "/chat/1")
    await stuck.accepted.wait()
    stuck.reading.clear()
    await hub.broadcast("room:1", 1)

    await asyncio.wait_for(stuck.task, 5)  # even the close frame cannot be written

    assert hub.local_topics() == [] and hub._connections == {}


async def test_broadcasts_and_direct_sends_never_overlap_on_the_socket() -> None:
    app = make_app()
    hub = await hub_of(app)
    peer = Peer(app, "/chat/1")
    await peer.accepted.wait()
    peer.reading.clear()
    await hub.broadcast("room:1", 1)
    peer.inbox.put_nowait(
        {"type": "websocket.receive", "text": '{"event":"leave","data":{"topic":"x"},"ref":1}'}
    )
    await asyncio.sleep(0.01)
    peer.reading.set()
    await asyncio.sleep(0.01)
    await peer.leave()

    assert not peer.overlap
    assert len(peer.sent) == 3


async def test_messages_sent_before_the_handshake_completes_arrive_after_it() -> None:
    @ws_controller("/early")
    class Early:
        def __init__(self, channels: Channels) -> None:
            self.channels = channels

        @on_connect
        async def joined(self, ws: WebSocket) -> None:
            await self.channels.join(ws, "t")
            await self.channels.broadcast("t", "welcome")

    async with WsTestClient(make_app(controllers=(Early,))).connect("/early") as ws:
        assert await ws.receive_event() == {"event": "message", "data": "welcome"}


# -- BroadcastGroup facade ----------------------------------------------------------------------------


async def test_broadcast_group_keeps_its_interface_and_frames() -> None:
    @ws_controller("/group")
    class Group:
        def __init__(self, rooms: BroadcastGroup) -> None:
            self.rooms = rooms

        @on_connect
        async def joined(self, ws: WebSocket) -> None:
            await self.rooms.subscribe("my room", ws)

        @on_message("say")
        async def say(self, ws: WebSocket) -> None:
            await self.rooms.broadcast("my room", {"event": "x", "text": "é"}, exclude=ws)
            await self.rooms.broadcast("my room", "plain")
            await self.rooms.broadcast("my room", b"\x00\xff", as_bytes=True)

        @on_disconnect
        async def left(self, ws: WebSocket) -> None:
            await self.rooms.unsubscribe_all(ws)

    app = make_app(controllers=(Group,))
    rooms = await app.container.resolve(BroadcastGroup)
    async with WsTestClient(app).connect("/group") as a, WsTestClient(app).connect("/group") as b:
        assert (rooms.groups(), rooms.member_count("my room"), len(rooms.members("my room"))) == (
            ["my room"],
            2,
            2,
        )
        await a.send_event("say")

        assert await b.receive_event() == {"event": "x", "text": "é"}
        for ws in (a, b):
            assert await ws.receive_text() == "plain"
            assert await ws.receive_bytes() == b"\x00\xff"
        with pytest.raises(TypeError):
            await rooms.broadcast("my room", "text", as_bytes=True)
        await rooms.unsubscribe("my room", rooms.members("my room")[0])
        assert rooms.member_count("my room") == 1
    assert rooms.groups() == []


# -- shutdown --------------------------------------------------------------------------------------------


async def test_shutdown_releases_everything_and_later_use_is_an_error() -> None:
    app = make_app()
    hub = await hub_of(app)
    await app.startup()
    peer = Peer(app, "/chat/1")
    await peer.accepted.wait()
    frame = '{"event":"track","data":{"topic":"room:1","key":"ann"},"ref":1}'
    peer.inbox.put_nowait({"type": "websocket.receive", "text": frame})
    while not await hub.presence.list("room:1"):
        await asyncio.sleep(0.001)

    await app.shutdown(drain_timeout=0.01)  # cancels the connection that is still open
    await asyncio.wait({peer.task}, timeout=2)

    assert peer.task.done()
    assert hub.local_topics() == [] and hub._tasks == set()
    assert await hub.presence.list("room:1") == {}
    assert all(task.done() for task in hub._loops)
    with pytest.raises(LifecycleViolationError, match="channels are closed"):
        await hub.broadcast("room:1", 1)
