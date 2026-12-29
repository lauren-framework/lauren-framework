"""``SocketIORecovery(store=...)``: a client comes back after its worker was shut down."""

from __future__ import annotations

import asyncio
import json
import logging
import secrets
import sys
from collections import Counter
from typing import Any

import pytest

from lauren import LaurenFactory, module
from lauren.channels import Channels, ChannelsModule, HistoryConfig, InMemoryPubSub
from lauren.exceptions import DecoratorUsageError, StartupError
from lauren.socketio import SocketIOConnection, SocketIORecovery, socketio_controller
from lauren.stores import MemoryStore, StoresModule

from .test_socketio_recovery import Peer, settle
from .test_socketio_shared_recovery import Cluster, SharedStore, Worker, join_news, leave, start

HISTORY = {"news": HistoryConfig(size=20), "sport": HistoryConfig(size=20)}


@pytest.fixture
def cluster() -> Cluster:
    return Cluster()


async def at_once(name: str) -> None:
    """A store that answers immediately."""


def saving(store: Any, **options: Any) -> dict[str, Any]:
    """The options of workers that save their clients in ``store``."""
    defaults = {"store": "default", "history": HISTORY, "on_connect": join_news}
    return {**defaults, "imports": [StoresModule.for_root(default=store)], **options}


async def joined(*peers: Peer) -> None:
    """Wait for clients that connect; one that nobody knows waits ``ask_timeout`` for an answer."""
    async with asyncio.timeout(60):
        while not all(peer.texts[1:] for peer in peers):
            await asyncio.sleep(0.01)
    await settle()


def warnings(caplog: pytest.LogCaptureFixture) -> list[str]:
    return [r.getMessage() for r in caplog.records if r.levelno >= logging.WARNING]


async def test_a_client_comes_back_after_its_worker_was_stopped(
    cluster: Cluster, monkeypatch: pytest.MonkeyPatch
) -> None:
    # Random ids can look like the head of an event packet; here they always do.
    token = secrets.token_urlsafe
    monkeypatch.setattr(secrets, "token_urlsafe", lambda size: "42" + token(size)[2:])
    store = SharedStore(at_once)
    async with cluster.running(InMemoryPubSub.cluster(3), **saving(store)) as (a, b, c):
        first = await Peer(a.app).join()
        await a.channels.join(a.conn, "sport")
        a.conn.websocket.state.set("cart", [1, 2])
        await c.channels.broadcast("news", 1)
        await settle()
        claim = first.claim
        first.sent, seen = [m for m in first.sent if not m.get("text", "").startswith("42")], first.events
        await a.app.shutdown()
        assert first.task.done()  # and nobody told the client to stay away
        assert not any(text.startswith("41") for text in first.texts)
        for n, topic in enumerate(("news", "sport", "news"), 2):
            await c.channels.broadcast(topic, n)
        assert len(store) == 1

        second = start(b, **claim)
        await settle()
        await c.channels.broadcast("sport", 5)
        await settle()
        assert b.conn.recovered and b.conn.websocket.state.get("cart") == [1, 2]
        assert (second.hello["sid"], second.hello["pid"]) == (first.hello["sid"], claim["pid"])
        assert seen + second.events == [1, 2, 3, 4, 5]
        assert len(store) == 0

        # It goes on from there: to a running worker, although the one that issued its id is gone.
        third = start(c, **await second.drop())
        await settle()
        assert c.conn.recovered
        await b.channels.broadcast("news", 6)
        await settle()
        assert third.events == [6]
        await leave(third)


async def test_only_one_of_two_workers_restores_it(cluster: Cluster) -> None:
    both, reading = asyncio.Event(), Counter[str]()

    async def together(name: str) -> None:
        reading[name] += 1
        if name == "delete_if_equal":  # both have read the entry by now
            if reading[name] == 2:
                both.set()
            await both.wait()

    async with cluster.running(InMemoryPubSub.cluster(3), **saving(SharedStore(together))) as (a, b, c):
        first = await Peer(a.app).join()
        await a.app.shutdown()
        await b.channels.broadcast("news", 1)
        returns = [start(worker, **first.claim) for worker in (b, c)]
        await joined(*returns)
        assert reading["delete_if_equal"] == 2
        assert sorted(peer.hello["pid"] == first.hello["pid"] for peer in returns) == [False, True]
        assert sorted(peer.events for peer in returns) == [[], [1]]
        await leave(*returns)


@pytest.mark.parametrize("fault", ["replay fails", "backend fails", "too many events"])
async def test_a_restore_that_fails_is_a_new_connection_and_the_entry_is_gone(
    cluster: Cluster, fault: str, monkeypatch: pytest.MonkeyPatch
) -> None:
    store = SharedStore(at_once)
    async with cluster.running(**saving(store, max_events=5)) as (a, b):
        first = await Peer(a.app).join()
        await a.app.shutdown()
        if fault == "too many events":
            for n in range(6):
                await b.channels.broadcast("news", n)

        async def fails(*args: Any) -> Any:
            raise ConnectionError("no backend")

        with monkeypatch.context() as patch:
            if fault == "replay fails":
                patch.setattr(b.pubsub, "replay", fails)
            elif fault == "backend fails":
                patch.setattr(b.handover, "caught_up", fails)
            second = start(b, **first.claim)
            await joined(second)
        assert "delete_if_equal" in store.calls and len(store) == 0
        third = start(b, **first.claim)
        await joined(third)
        for peer in (second, third):
            assert peer.hello["pid"] != first.hello["pid"] and not peer.events
        assert b.channels.local_count("news") == 2  # as members only: nothing is left of the attempt
        await leave(second, third)


async def test_it_waits_while_the_old_worker_is_saving(cluster: Cluster) -> None:
    """The session is in the old worker's memory and on its way to the store: one of them wins."""
    release = asyncio.Event()

    async def slow(name: str) -> None:
        if name == "set":
            await release.wait()

    store = SharedStore(slow)
    async with cluster.running(InMemoryPubSub.cluster(3), **saving(store)) as (a, b, c):
        first = await Peer(a.app).join()
        stopping = asyncio.create_task(a.app.shutdown())
        await settle()
        assert store.calls == ["set"]
        returns = [start(worker, **first.claim) for worker in (b, c)]
        await settle()
        assert not any(peer.texts[1:] for peer in returns)
        await b.channels.broadcast("news", 1)
        release.set()
        await stopping
        await joined(*returns)
        assert sorted(peer.hello["pid"] == first.hello["pid"] for peer in returns) == [False, True]
        assert sorted(peer.events for peer in returns) == [[], [1]]
        assert len(store) == 0
        await leave(*returns)


async def test_it_goes_on_to_a_third_worker_while_the_first_still_saves_others(cluster: Cluster) -> None:
    release = asyncio.Event()

    async def slow(name: str) -> None:
        if store.calls.count("set") > 1:
            await release.wait()

    store = SharedStore(slow)
    async with cluster.running(InMemoryPubSub.cluster(3), **saving(store)) as (a, b, c):
        first, other = await Peer(a.app).join(), await Peer(a.app).join()
        stopping = asyncio.create_task(a.app.shutdown())
        await settle()
        store.hook = at_once
        second = start(b, **first.claim)
        await settle()
        assert b.conn.recovered
        third = start(c, **await second.drop())  # the first worker also hears the question
        await settle()
        assert c.conn.recovered and not stopping.done()
        release.set()
        await stopping
        fourth = start(c, **other.claim)
        await settle()
        assert c.conn.recovered
        await leave(third, fourth)


async def test_a_worker_that_still_drains_hands_it_over(cluster: Cluster) -> None:
    """Before anything is saved, a client that returns gets its session as from a running worker."""
    store, release = SharedStore(at_once), asyncio.Event()
    async with cluster.running(**saving(store)) as (a, b):
        a.app.on_shutdown(release.wait)
        first = await Peer(a.app).join()
        stopping = asyncio.create_task(a.app.shutdown())
        await settle()
        await b.channels.broadcast("news", 1)
        second = start(b, **first.claim)
        await settle()
        assert b.conn.recovered and second.events == [1]
        release.set()
        await stopping
        await settle()
        assert "set" not in store.calls and len(store) == 0
        await leave(second)


async def test_everybody_comes_back_at_once(cluster: Cluster) -> None:
    """The time limits are for one client. A crowd waits for its turn instead of using them up."""
    busy = most = 0

    async def counted(name: str) -> None:
        nonlocal busy, most
        busy += 1
        most = max(most, busy)
        await asyncio.sleep(0.001)
        busy -= 1

    store = SharedStore(at_once)
    async with cluster.running(**saving(store)) as (a, b):
        peers = [Peer(a.app) for _ in range(120)]
        await asyncio.gather(*(peer.join() for peer in peers))
        await a.app.shutdown()
        store.hook = counted
        returns = [start(b, **peer.claim) for peer in peers]
        await joined(*returns)
        assert [p.hello["pid"] for p in returns] == [p.hello["pid"] for p in peers]
        assert most <= 50
        for peer in returns:
            peer.disconnect()
        await asyncio.wait({peer.task for peer in returns})
        for recovery in tuple(b.store.known.values()):
            recovery.end()


async def test_other_credentials_leave_the_entry_alone(cluster: Cluster) -> None:
    store = SharedStore(at_once)
    async with cluster.running(**saving(store)) as (a, b):
        first = await Peer(a.app, {"cookie": "session=s3cret"}).join(token="hunter2")
        await a.app.shutdown()
        ((key, (raw, _)),) = store._map._data.items()
        for secret in (first.hello["pid"], first.hello["pid"].split(".")[1], "s3cret", "hunter2"):
            assert secret not in key and secret.encode() not in raw
        assert a.handover.name not in key

        thief = start(b, token="other", **first.claim)
        await joined(thief)
        assert thief.hello["pid"] != first.hello["pid"]
        second = Peer(b.app, {"cookie": "session=s3cret"})
        await second.join(token="hunter2", **first.claim)
        assert b.conn.recovered
        await leave(thief, second)


async def test_an_entry_lives_as_long_as_the_client_may_be_away(cluster: Cluster) -> None:
    store = SharedStore(at_once)
    async with cluster.running(**saving(store, max_disconnection=100.0)) as (a, _):
        away, connected, left = [await Peer(a.app).join() for _ in range(3)]
        await away.drop()
        (recovery,) = a.store._away.values()
        recovery.timer.cancel()  # as if it had been away for 60 seconds
        recovery.timer = asyncio.get_running_loop().call_later(40.0, recovery.end)
        await leave(left)
        await a.app.shutdown()
        ends = sorted(end - store._map.clock() for _, end in store._map._data.values())
        assert len(ends) == 2 and 30 < ends[0] <= 40 and 90 < ends[1] <= 100
        await leave(connected)


async def test_a_handler_that_is_running_at_shutdown(cluster: Cluster) -> None:
    release = asyncio.Event()

    async def busy(worker: Worker, conn: SocketIOConnection) -> None:
        await join_news(worker, conn)
        if worker.name == "a":
            await release.wait()
            await conn.emit("done", "late")

    async with cluster.running(**saving(SharedStore(at_once), on_connect=busy)) as (a, b):
        first = await Peer(a.app).join()
        stopping = asyncio.create_task(a.app.shutdown())
        await settle()
        release.set()
        await stopping
        second = start(b, **first.claim)
        await settle()
        assert b.conn.recovered and first.events + second.events == ["late"]
        await leave(second)


async def test_a_topic_without_history(cluster: Cluster, caplog: pytest.LogCaptureFixture) -> None:
    store = SharedStore(at_once)
    async with cluster.running(**saving(store)) as (a, b):
        first, other = await Peer(a.app).join(), await Peer(a.app).join()
        await a.channels.join(a.conn, "chat")
        await a.app.shutdown()
        (warning,) = warnings(caplog)
        assert "saved 1 of 2 clients" in warning and "'chat' has no history" in warning
        returns = [start(b, **peer.claim) for peer in (first, other)]
        await joined(*returns)
        assert [p.hello["pid"] == q.hello["pid"] for p, q in zip(returns, (first, other))] == [True, False]
        await leave(*returns)


async def test_more_was_sent_than_the_history_keeps(cluster: Cluster) -> None:
    async with cluster.running(**saving(SharedStore(at_once))) as (a, b):
        first = await Peer(a.app).join()
        await a.app.shutdown()
        for n in range(25):
            await b.channels.broadcast("news", n)
        second = start(b, **first.claim)
        await joined(second)
        assert second.hello["pid"] != first.hello["pid"] and second.events == []
        await leave(second)


# -- a store with faults ----------------------------------------------------------------


async def test_a_slow_store_does_not_hold_up_the_shutdown(
    cluster: Cluster, caplog: pytest.LogCaptureFixture
) -> None:
    async def stuck(name: str) -> None:
        await asyncio.Event().wait()

    store = SharedStore(stuck)
    async with cluster.running(**saving(store, save_timeout=0.05, ask_timeout=0.05)) as (a, b):
        peers = [await Peer(a.app).join() for _ in range(3)]
        await a.app.shutdown()
        (warning,) = warnings(caplog)
        assert "saved 0 of 3 clients" in warning and "longer than 0.05 seconds" in warning
        returns = [start(b, **peer.claim) for peer in peers]
        await joined(*returns)
        assert not any(p.hello["pid"] == q.hello["pid"] for p, q in zip(returns, peers))
        assert len(warnings(caplog)) == 2  # one more, for all that return
        await leave(*returns)


async def test_a_store_that_fails(cluster: Cluster, caplog: pytest.LogCaptureFixture) -> None:
    async def down(name: str) -> None:
        raise ConnectionError("store down")

    async with cluster.running(**saving(SharedStore(down))) as (a, b):
        peers = [await Peer(a.app).join() for _ in range(3)]
        await a.app.shutdown()
        assert len(warnings(caplog)) == 1 and "saved 0 of 3" in warnings(caplog)[0]
        returns = [start(b, **peer.claim) for peer in peers]
        await joined(*returns)
        assert not any(p.hello["pid"] == q.hello["pid"] for p, q in zip(returns, peers))
        assert len(warnings(caplog)) == 2 and "store down" in warnings(caplog)[1]
        await leave(*returns)


async def crowd(worker: Worker, size: int) -> list[Peer]:
    peers = [Peer(worker.app) for _ in range(size)]
    await asyncio.gather(*(peer.join() for peer in peers))
    return peers


async def gone(worker: Worker, peers: list[Peer]) -> None:
    for peer in peers:
        peer.disconnect()
    await asyncio.wait({peer.task for peer in peers})
    for recovery in tuple(worker.store.known.values()):
        recovery.end()


@pytest.mark.parametrize("line", ["one connection", "many connections"])
async def test_one_call_without_an_answer_costs_nobody_the_session(
    cluster: Cluster, line: str, caplog: pytest.LogCaptureFixture, monkeypatch: pytest.MonkeyPatch
) -> None:
    """With one connection, everybody who is waiting behind that call runs out of time as well."""
    monkeypatch.setattr("lauren._socketio_saved._PAUSE", 2.5)  # so that a slow machine has time enough
    connection = asyncio.Lock()

    async def call(name: str) -> None:
        if store.calls.count("get") == 1:
            await asyncio.Event().wait()

    async def in_line(name: str) -> None:
        async with connection:
            if not stuck:
                stuck.append(name)
                await asyncio.Event().wait()

    stuck: list[str] = []
    store = SharedStore(at_once)
    async with cluster.running(**saving(store, ask_timeout=1.5)) as (a, b):
        peers = await crowd(a, 100)
        await a.app.shutdown()
        store.hook = in_line if line == "one connection" else call
        returns = [start(b, **peer.claim) for peer in peers]
        await joined(*returns)
        assert [p.hello["pid"] for p in returns] == [p.hello["pid"] for p in peers]
        assert warnings(caplog) == []
        await gone(b, returns)


async def test_a_slow_answer_to_the_delete(cluster: Cluster) -> None:
    """The entry is gone by then, so a second try would find nothing."""
    store = SharedStore(at_once)
    delete = store.delete_if_equal

    async def slowly(key: str, expected: bytes) -> bool:
        deleted = await delete(key, expected)
        await asyncio.sleep(1.2)
        return deleted

    store.delete_if_equal = slowly  # type: ignore[method-assign]
    async with cluster.running(**saving(store, ask_timeout=1.0)) as (a, b):
        first = await Peer(a.app).join()
        await a.app.shutdown()
        second = start(b, **first.claim)
        await joined(second)
        assert second.hello["pid"] == first.hello["pid"]
        await leave(second)


async def test_a_question_that_cannot_be_sent_in_time(
    cluster: Cluster, monkeypatch: pytest.MonkeyPatch
) -> None:
    """A worker that is busy with a crowd: the old one has stopped anyway, and the store has the client."""
    async with cluster.running(**saving(SharedStore(at_once), ask_timeout=0.1)) as (a, b):
        first = await Peer(a.app).join()
        await a.app.shutdown()
        send = b.handover._send

        async def slowly(worker: str, /, **body: Any) -> None:
            if body["op"] == "ask":
                await asyncio.Event().wait()
            await send(worker, **body)

        monkeypatch.setattr(b.handover, "_send", slowly)
        second = start(b, **first.claim)
        await joined(second)
        assert second.hello["pid"] == first.hello["pid"]
        await leave(second)


async def test_a_timer_that_is_early_is_no_second_pause(
    cluster: Cluster, monkeypatch: pytest.MonkeyPatch
) -> None:
    store = SharedStore(at_once)
    async with cluster.running(**saving(store)) as (a, b):
        first = await Peer(a.app).join()
        await a.app.shutdown()
        loop = asyncio.get_running_loop()
        monkeypatch.setattr(loop, "_clock_resolution", 0.05)  # how early asyncio may call a timer
        b.store.saved._pause = loop.time() + 0.2
        second = start(b, **first.claim)
        await joined(second)
        assert second.hello["pid"] == first.hello["pid"] and store.calls.count("get") == 1
        await leave(second)


async def test_calls_that_fail_together_are_one_pause(
    cluster: Cluster, monkeypatch: pytest.MonkeyPatch
) -> None:
    monkeypatch.setattr("lauren._socketio_saved._PAUSE", 0.3)
    failing = 0

    async def one_after_the_other(name: str) -> None:
        nonlocal failing
        failing += 1
        if failing <= 3:
            await asyncio.sleep(failing * 0.1)
            raise ConnectionError("cut")

    store = SharedStore(at_once)
    async with cluster.running(**saving(store)) as (a, b):
        peers = await crowd(a, 3)
        await a.app.shutdown()
        store.hook = one_after_the_other
        returns = [start(b, **peer.claim) for peer in peers]
        await joined(*returns)
        assert [p.hello["pid"] for p in returns] == [p.hello["pid"] for p in peers]
        await gone(b, returns)


async def test_a_crowd_does_not_wait_one_after_the_other_for_a_store_that_is_down(
    cluster: Cluster, caplog: pytest.LogCaptureFixture
) -> None:
    async def down(name: str) -> None:
        raise ConnectionError("store down")

    store = SharedStore(at_once)
    async with cluster.running(**saving(store, ask_timeout=0.1)) as (a, b):
        peers = await crowd(a, 200)
        await a.app.shutdown()
        store.calls.clear()
        store.hook = down
        returns = [start(b, **peer.claim) for peer in peers]
        await joined(*returns)
        assert not {p.hello["pid"] for p in returns} & {p.hello["pid"] for p in peers}
        assert 0 < store.calls.count("get") <= 100  # two rounds of those that are served at once
        (warning,) = warnings(caplog)
        assert "store down" in warning
        await gone(b, returns)


async def test_a_running_worker_is_not_kept_waiting_by_a_busy_store(cluster: Cluster) -> None:
    """A crowd is in line for the store, and somebody returns whose old worker still runs."""
    release = asyncio.Event()

    async def busy(name: str) -> None:
        await release.wait()

    store = SharedStore(at_once)
    async with cluster.running(InMemoryPubSub.cluster(3), **saving(store, ask_timeout=14.0)) as (a, b, c):
        first, peers = await Peer(a.app).join(), await crowd(c, 60)
        await c.app.shutdown()
        store.hook = busy
        returns = [start(b, **peer.claim) for peer in peers]
        await settle()
        assert store.calls.count("get") == 50
        claim = await first.drop()
        second = start(b, **claim)
        await joined(second)
        assert second.hello["pid"] == claim["pid"] and not release.is_set()
        await a.channels.broadcast("news", 1)
        await settle()
        assert second.events == [1]
        release.set()
        await joined(*returns)
        assert [p.hello["pid"] for p in returns] == [p.hello["pid"] for p in peers]
        await gone(b, [second, *returns])


async def test_the_worker_stops_between_its_answer_and_the_take(
    cluster: Cluster, monkeypatch: pytest.MonkeyPatch
) -> None:
    store = SharedStore(at_once)
    async with cluster.running(**saving(store)) as (a, b):
        first = await Peer(a.app).join()
        hold = b.channels._hold

        async def stops(*args: Any) -> Any:
            rooms = await hold(*args)
            if not store.calls.count("set"):
                await a.app.shutdown()
            return rooms

        monkeypatch.setattr(b.channels, "_hold", stops)
        second = start(b, **await first.drop())
        await joined(second)
        assert second.hello["pid"] == first.hello["pid"] and len(store) == 0
        await leave(second)


@pytest.mark.parametrize("stopped", [False, True])
async def test_a_publisher_without_a_recovery_gateway(
    cluster: Cluster, stopped: bool, monkeypatch: pytest.MonkeyPatch
) -> None:
    """Its messages have no key. One that arrives twice at the new worker is still sent once."""

    @module(
        imports=[ChannelsModule.for_root(pubsub=(nodes := InMemoryPubSub.cluster(3))[2], history=HISTORY)]
    )
    class Publisher: ...

    async with cluster.running(nodes[:2], **saving(SharedStore(at_once))) as (a, b):
        app = LaurenFactory.create(Publisher)
        await app.startup()
        channels: Any = await app.container.resolve(Channels)
        first = await Peer(a.app).join()
        await channels.broadcast("news", 1)
        await settle()
        claim = await first.drop()
        if stopped:
            await a.app.shutdown()
        hold = b.channels._hold

        async def publishes(*args: Any) -> Any:
            rooms = await hold(*args)
            await channels.broadcast("news", 2)  # now the old worker or the history has it as well
            await settle()
            return rooms

        monkeypatch.setattr(b.channels, "_hold", publishes)
        second = start(b, **claim)
        await joined(second)
        await channels.broadcast("news", 3)
        await settle()
        assert b.conn.recovered and first.events + second.events == [1, 2, 3]
        await leave(second)
        await app.shutdown()


async def test_a_running_worker_that_has_it_needs_no_store(cluster: Cluster) -> None:
    async def down(name: str) -> None:
        raise ConnectionError("store down")

    async with cluster.running(**saving(SharedStore(down))) as (a, b):
        second = start(b, **await (await Peer(a.app).join()).drop())
        await settle()
        assert b.conn.recovered
        await leave(second)


# -- the markers ------------------------------------------------------------------------


async def test_nobody_sees_the_markers(cluster: Cluster) -> None:
    async with cluster.running(InMemoryPubSub.cluster(3), **saving(SharedStore(at_once))) as (a, b, c):
        leaves, member = await Peer(a.app).join(), await Peer(b.app).join()
        away = await Peer(c.app).join()
        claim = await away.drop()
        before = await b.pubsub.publish_retained(_message(b"0"), HISTORY["news"])
        live: list[Any] = []
        stream = b.channels.stream("news", "sport")
        reading = asyncio.create_task(_read(stream, live))
        await settle()

        await a.app.shutdown()
        await settle()
        (marker,) = (await b.pubsub.replay("news", before)).messages
        assert marker.headers  # it is there, for who reads the backend itself
        assert member.events == [0] and live == []

        await b.channels.broadcast("news", 1)
        await settle()
        assert member.events == [0, 1] and [event.data for event in live] == ["1"]
        assert marker.id not in live[0].id

        # Coming back with a position before the marker, or with that of the marker itself.
        for position in (before, marker.id):
            missed: list[Any] = []
            resumed = b.channels.stream("news", "sport", last_event_id=f"{position},")
            again = asyncio.create_task(_read(resumed, missed))
            await settle()
            assert [(event.event, event.data) for event in missed] == [(None, "1")]
            assert missed[0].id == live[0].id
            again.cancel()
        # Nothing but a marker was missed: neither an event nor a gap.
        quiet: list[Any] = []
        last = b.channels.stream("news", "sport", last_event_id=live[0].id)
        await b.pubsub.publish_retained(_message(b"", **marker.headers), HISTORY["news"])
        again = asyncio.create_task(_read(last, quiet))
        await settle()
        assert quiet == []
        again.cancel()
        reading.cancel()

        third = start(c, **claim)
        await settle()
        assert third.events == [0, 1]
        await leave(member, third)
        assert leaves.task.done()


def _message(data: bytes, **headers: str) -> Any:
    from lauren.channels import ChannelMessage

    return ChannelMessage(topic="news", event="message", data=data, headers=headers)


async def _read(stream: Any, into: list[Any]) -> None:
    async for event in stream:
        into.append(event)


async def test_a_marker_pushes_nothing_out_of_the_history(cluster: Cluster) -> None:
    async with cluster.running(**saving(SharedStore(at_once))) as (a, b):
        await Peer(a.app).join()
        first = await b.pubsub.publish_retained(_message(b"0"), HISTORY["news"])
        for n in range(1, 21):
            await b.channels.broadcast("news", n)
        await a.app.shutdown()
        replay = await b.pubsub.replay("news", first)
        assert not replay.gap and [m.data for m in replay.messages if not m.headers.get("lauren-marker")] == [
            str(n).encode() for n in range(1, 21)
        ]


@pytest.mark.skipif(sys.version_info < (3, 12), reason="asyncio has no eager tasks")
async def test_a_later_marker_waits_for_an_echo_of_its_own(
    cluster: Cluster, monkeypatch: pytest.MonkeyPatch
) -> None:
    """Else it could count as received while broadcasts from before it are still on their way."""
    async with cluster.running(**saving(SharedStore(at_once))) as (a, _):
        saved, caught_up, echoes = a.store.saved, a.handover.caught_up, []

        async def counted() -> None:
            echoes.append(len(a.pubsub._bus.rings))  # the topics with a marker by now
            await caught_up()

        monkeypatch.setattr(a.handover, "caught_up", counted)
        loop = asyncio.get_running_loop()
        loop.set_task_factory(asyncio.eager_task_factory)
        try:
            await saved._marker("news")
            await saved._marker("sport")
        finally:
            loop.set_task_factory(None)
        assert echoes == [1, 2]


async def test_markers_are_only_for_topics_with_a_client_to_save(cluster: Cluster) -> None:
    published: list[Any] = []

    class Counting(InMemoryPubSub):
        async def publish_retained(self, message: Any, history: Any) -> str:
            published.append(message.topic)
            return await super().publish_retained(message, history)

    async with cluster.running(Counting.cluster(2), **saving(SharedStore(at_once))) as (a, _):
        peers = [await Peer(a.app).join() for _ in range(3)]
        await a.channels.join(a.conn, "sport")
        await leave(peers[-1])
        await a.app.shutdown()
        assert published == ["news"]  # one for both clients, and none for the room that is empty


# -- settings and costs ------------------------------------------------------------------


async def test_the_store_is_not_used_while_the_worker_runs(cluster: Cluster) -> None:
    store = SharedStore(at_once)
    async with cluster.running(**saving(store)) as (a, b):
        peers = [await Peer(worker.app).join() for worker in (a, b)]
        await a.channels.broadcast("news", 1)
        await a.conn.emit("direct", 2)
        await settle()
        assert peers[0].events == [1, 2]
        await leave(*peers)
        assert store.calls == []


def test_settings() -> None:
    with pytest.raises(DecoratorUsageError, match="needs shared=True"):
        SocketIORecovery(store="default")
    with pytest.raises(DecoratorUsageError, match="save_timeout"):
        SocketIORecovery(shared=True, store="default", save_timeout=0)


@pytest.mark.parametrize(
    ("name", "stores", "history", "message"),
    [
        ("sessions", True, HISTORY, "sessions"),
        ("default", False, HISTORY, "StoresModule"),
        ("default", True, None, "history"),
    ],
)
def test_what_is_missing_is_reported_at_startup(name: str, stores: bool, history: Any, message: str) -> None:
    @socketio_controller("/sio/", recovery=SocketIORecovery(shared=True, store=name))
    class Gateway: ...

    imports = [ChannelsModule.for_root(pubsub=InMemoryPubSub.cluster(2)[0], history=history)]
    if stores:
        imports.append(StoresModule.for_root(default=MemoryStore(max_entries=10)))

    @module(controllers=[Gateway], imports=imports)
    class AppModule: ...

    with pytest.raises(StartupError, match=message):
        LaurenFactory.create(AppModule)


async def test_what_is_stored_is_json(cluster: Cluster) -> None:
    store = SharedStore(at_once)
    async with cluster.running(**saving(store)) as (a, _):
        await Peer(a.app).join()
        await a.app.shutdown()
        ((raw, _end),) = store._map._data.values()
        entry = json.loads(raw)
        assert set(entry) == {"who", "positions", "session"} and set(entry["positions"]) == {"news"}
