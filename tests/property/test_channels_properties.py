"""Channel invariants: the hub's indexes never drift and delivery matches membership."""

from __future__ import annotations

import asyncio
import json
from typing import Any

import pytest

pytest.importorskip("hypothesis")

from hypothesis import given, settings
from hypothesis import strategies as st

from lauren import LaurenFactory, WebSocket, module, ws_controller
from lauren.channels import ChannelMessage, ChannelsModule

SOCKETS = 3
TOPICS = ("a", "b", "c")

_ops = st.lists(
    st.tuples(
        st.sampled_from(["join", "leave", "leave_all", "disconnect", "broadcast"]),
        st.integers(0, SOCKETS - 1),
        st.sampled_from(TOPICS),
    ),
    max_size=30,
)


@ws_controller("/ws")
class Gateway: ...


@settings(max_examples=60, deadline=None)
@given(_ops, st.booleans())
def test_membership_and_delivery_follow_the_model(ops: list[tuple[str, int, str]], concurrent: bool) -> None:
    @module(imports=[ChannelsModule.for_root()], controllers=[Gateway])
    class AppModule: ...

    async def scenario() -> None:
        app = LaurenFactory.create(AppModule)
        await app.startup()
        hub = app._channels
        sent: list[list[Any]] = [[] for _ in range(SOCKETS)]
        sockets = [_open_socket(sent[index]) for index in range(SOCKETS)]
        model: dict[str, set[int]] = {topic: set() for topic in TOPICS}
        expected: list[list[int]] = [[] for _ in range(SOCKETS)]
        gone: set[int] = set()
        for number, (op, index, topic) in enumerate(ops):
            ws = sockets[index]
            if op == "broadcast":
                assert await hub.broadcast(topic, number) == len(model[topic])
                for member in model[topic]:
                    expected[member].append(number)
            elif index in gone:
                continue
            elif op == "join":
                if concurrent:
                    await asyncio.gather(hub.join(ws, topic), hub.join(ws, topic))
                else:
                    await hub.join(ws, topic)
                model[topic].add(index)
            elif op == "leave":
                await hub.leave(ws, topic)
                model[topic].discard(index)
            else:
                await asyncio.sleep(0)  # let queued frames out before the socket goes
                await (hub.leave_all(ws) if op == "leave_all" else ws._run_close_hooks())
                if op == "disconnect":
                    gone.add(index)
                for members in model.values():
                    members.discard(index)
            live = {name for name, members in model.items() if members}
            assert set(hub.local_topics()) == live == hub._interest
            for name in TOPICS:
                assert {sockets.index(ws) for ws in hub.local_members(name)} == model[name]
        for _ in range(3):
            await asyncio.sleep(0)
        assert sent == expected
        await app.shutdown()
        assert hub._connections == {} and hub._tasks == set() and hub.local_topics() == []

    asyncio.run(scenario())


def _open_socket(sent: list[Any]) -> WebSocket:
    async def send(message: dict[str, Any]) -> None:
        sent.append(json.loads(message["text"])["data"])

    ws = WebSocket(scope={}, receive=None, send=send, path_template="/", path_params={})  # type: ignore[arg-type]
    ws._state_code = ws.STATE_OPEN
    return ws


# A fixed alphabet: escaping, multi-byte text and separators, without hypothesis's slow Unicode table.
_text = st.text('aZ9:*,"\\\n\x00é日👋', min_size=1, max_size=20)


@settings(max_examples=100, deadline=None)
@given(
    topic=_text,
    event=st.none() | _text,
    data=st.binary(max_size=50),
    exclude=st.frozensets(_text, max_size=3),
    headers=st.dictionaries(_text, _text, max_size=3),
)
def test_any_message_survives_the_wire(
    topic: str, event: Any, data: bytes, exclude: Any, headers: Any
) -> None:
    message = ChannelMessage(
        topic, event, data, id="1", origin_node="n", exclude=exclude, headers=headers, format="bytes"
    )

    assert ChannelMessage.from_wire(message.to_wire()) == message
