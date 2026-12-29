"""The in-memory channel backends: the shared contract plus their own bounds."""

from __future__ import annotations

import asyncio
from dataclasses import replace
from typing import Any

import pytest

from lauren.channels import ChannelMessage, HistoryConfig, InMemoryPresenceStore, InMemoryPubSub
from lauren.testing.channels_contract import (
    HISTORY_CONTRACT_CHECKS,
    ORDER_CONTRACT_CHECKS,
    PRESENCE_CONTRACT_CHECKS,
    PUBSUB_CONTRACT_CHECKS,
    run_presence_store_contract,
    run_pubsub_contract,
)


class Clock:
    def __init__(self) -> None:
        self.now = 1000.0

    def __call__(self) -> float:
        return self.now

    def advance(self, seconds: float) -> None:
        self.now += seconds


def _message(topic: str, data: bytes = b"1") -> ChannelMessage:
    return ChannelMessage(topic=topic, event="e", data=data)


# -- contract ----------------------------------------------------------------


@pytest.mark.parametrize("check", PUBSUB_CONTRACT_CHECKS + HISTORY_CONTRACT_CHECKS + ORDER_CONTRACT_CHECKS)
async def test_in_memory_pubsub_contract(check: str) -> None:
    assert await run_pubsub_contract(InMemoryPubSub.cluster, checks=[check]) == [check]


@pytest.mark.parametrize("check", PRESENCE_CONTRACT_CHECKS)
async def test_in_memory_presence_store_contract(check: str) -> None:
    clock = Clock()
    await run_presence_store_contract(
        lambda: InMemoryPresenceStore(clock=clock), advance=clock.advance, checks=[check]
    )


async def test_contract_suites_reject_unknown_checks_and_skip_expiry_without_a_clock() -> None:
    with pytest.raises(ValueError, match="unknown contract checks"):
        await run_pubsub_contract(InMemoryPubSub.cluster, checks=["nope"])
    assert "expiry" not in await run_presence_store_contract(InMemoryPresenceStore)


class _Duplicating(InMemoryPubSub):
    async def publish(self, message: ChannelMessage) -> str:
        await super().publish(message)
        return await super().publish(message)


class _Swallowing(InMemoryPubSub):
    async def publish(self, message: ChannelMessage) -> str:
        return "1"


class _Sharded(InMemoryPubSub):
    """Every topic has its own connection to the broker, and some are slower."""

    async def publish(self, message: ChannelMessage) -> str:
        if message.topic == "t2":
            asyncio.get_running_loop().call_soon(lambda: self._bus.publish(message, None))
            return "1"
        return await super().publish(message)


def test_order_across_topics_is_only_asked_of_those_who_need_it() -> None:
    assert not set(ORDER_CONTRACT_CHECKS) & set(PUBSUB_CONTRACT_CHECKS)


async def test_a_sharded_backend_passes_everything_but_the_order_check() -> None:
    assert await run_pubsub_contract(_Sharded.cluster, checks=["publisher_order"])
    with pytest.raises(AssertionError, match="after another one was accepted"):
        await run_pubsub_contract(_Sharded.cluster, checks=ORDER_CONTRACT_CHECKS)


class _TwoSteps(InMemoryPubSub):
    """Appends to the history first and publishes afterwards."""

    async def publish_retained(self, message: ChannelMessage, history: HistoryConfig) -> str:
        subscriptions, self._bus.subscriptions = self._bus.subscriptions, []
        message_id = await super().publish_retained(message, history)
        self._bus.subscriptions = subscriptions
        if message.data.startswith(b"a"):  # the way to the broker is longer from here
            await asyncio.sleep(0)
        for subscription in subscriptions:
            subscription._offer(replace(message, id=message_id))
        return message_id


@pytest.mark.parametrize(
    ("backend", "check"),
    [(_Duplicating, "publisher_order"), (_Swallowing, "round_trip"), (_TwoSteps, "history_order")],
)
async def test_contract_suite_catches_a_broken_backend(backend: type[InMemoryPubSub], check: str) -> None:
    with pytest.raises(AssertionError, match="contract violated"):
        await run_pubsub_contract(backend.cluster, checks=[check], settle=0.2)


# -- bounds --------------------------------------------------------------------


class _HistoryWithoutHeaders(InMemoryPubSub):
    async def publish_retained(self, message: ChannelMessage, history: HistoryConfig) -> str:
        return await super().publish_retained(replace(message, headers={}), history)


class _HistoryWithoutOwn(InMemoryPubSub):
    """Skips own messages, as if the hub had delivered them already."""

    def subscribe(self, *topics: str, patterns: Any = ()) -> Any:
        subscription, offer = super().subscribe(*topics, patterns=patterns), None
        offer = subscription._offer
        subscription._offer = lambda m: None if m.origin_node == self.node_id else offer(m)  # type: ignore[method-assign]
        return subscription


@pytest.mark.parametrize("backend", [_HistoryWithoutHeaders, _HistoryWithoutOwn])
async def test_history_needs_own_messages_with_their_headers(backend: type[InMemoryPubSub]) -> None:
    """The hub waits for them: without, every broadcast on such a topic would time out."""
    with pytest.raises(AssertionError):
        await run_pubsub_contract(backend.cluster, checks=["history_live"], settle=0.1)


async def test_a_subscription_that_is_not_read_keeps_only_its_buffer() -> None:
    pubsub = InMemoryPubSub(buffer=3)
    async with pubsub.subscribe("t") as subscription:
        for index in range(10):
            await pubsub.publish(_message("t", str(index).encode()))

        received = [(await subscription.__anext__()).data for _ in range(3)]

    assert received == [b"7", b"8", b"9"]


async def test_history_keeps_the_most_recent_topics_only() -> None:
    pubsub = InMemoryPubSub(max_history_topics=2)
    keep = HistoryConfig(size=5, ttl=None)
    ids = {topic: await pubsub.publish_retained(_message(topic), keep) for topic in ("a", "b", "c")}

    assert (await pubsub.replay("a", ids["a"])).gap
    assert not (await pubsub.replay("b", ids["b"])).gap
    assert not (await pubsub.replay("c", ids["c"])).gap


async def test_expired_history_is_a_gap_only_for_clients_that_missed_it() -> None:
    clock = Clock()
    pubsub = InMemoryPubSub(clock=clock)
    keep = HistoryConfig(size=5, ttl=10)
    first = await pubsub.publish_retained(_message("t"), keep)
    second = await pubsub.publish_retained(_message("t"), keep)
    clock.advance(11)

    assert (await pubsub.replay("t", first)).gap
    assert not (await pubsub.replay("t", second)).gap


async def test_silent_topics_are_forgotten_when_others_publish() -> None:
    clock = Clock()
    pubsub = InMemoryPubSub(clock=clock)
    for index in range(20):
        await pubsub.publish_retained(_message(f"t{index}"), HistoryConfig(ttl=5))
    clock.advance(6)

    await pubsub.publish_retained(_message("new"), HistoryConfig(ttl=5))

    assert list(pubsub._bus.rings) == ["new"]


async def test_ids_of_another_process_are_a_gap() -> None:
    old, new = InMemoryPubSub(), InMemoryPubSub()
    stale = await old.publish_retained(_message("t"), HistoryConfig())
    await new.publish_retained(_message("t"), HistoryConfig())

    assert (await new.replay("t", stale)).gap


async def test_independent_instances_do_not_share_messages() -> None:
    one, two = InMemoryPubSub(), InMemoryPubSub()
    async with two.subscribe("t") as subscription:
        await one.publish(_message("t"))
        await two.publish(_message("t", b"mine"))

        assert (await subscription.__anext__()).data == b"mine"
    assert not one.distributed


async def test_a_closed_backend_refuses_to_publish() -> None:
    pubsub = InMemoryPubSub()
    await pubsub.start()
    await pubsub.close()

    with pytest.raises(RuntimeError, match="closed"):
        await pubsub.publish(_message("t"))


async def test_closing_the_backend_ends_its_subscriptions() -> None:
    pubsub = InMemoryPubSub()
    async with pubsub.subscribe("t") as subscription:
        reader = asyncio.ensure_future(subscription.__anext__())
        await asyncio.sleep(0)
        await pubsub.close()

        with pytest.raises(StopAsyncIteration):
            await reader


# -- wire format -----------------------------------------------------------------


@pytest.mark.parametrize(
    "message",
    [
        ChannelMessage("room:é", "e", '{"a":"é"}'.encode(), origin_node="n", exclude=frozenset({"x", "y"})),
        ChannelMessage("t", None, b"\x00\xff", format="bytes", headers={"k": "v"}, id="7"),
        ChannelMessage("t", None, b"plain", format="text"),
        ChannelMessage(topic="t", event="e", data=b"[1,2]", format="args", attachments=(b"\x00\xff", b"")),
    ],
)
def test_wire_round_trip(message: ChannelMessage) -> None:
    assert ChannelMessage.from_wire(message.to_wire()) == message


def test_wire_id_can_come_from_the_transport() -> None:
    assert ChannelMessage.from_wire(_message("t").to_wire(), id="1-0").id == "1-0"


@pytest.mark.parametrize(
    "raw",
    [
        b"",
        b"{}",
        b"[]",
        b"null",
        b"\xff",
        b'{"v":2}',
        b'{"v":1,"t":"t","f":"x"}',
        b'{"v":1,"t":"t","f":"json"}',
    ],
)
def test_malformed_wire_messages_raise_value_error(raw: bytes) -> None:
    with pytest.raises(ValueError):
        ChannelMessage.from_wire(raw)
