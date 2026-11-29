"""Property tests of the WebSocket envelope: ``ref`` correlation round-trips and ref-less frames stay silent."""

from __future__ import annotations

import asyncio
import json
from typing import Any

import pytest

pytest.importorskip("hypothesis")

from hypothesis import HealthCheck, given, settings
from hypothesis import strategies as st

from lauren import JsonEnvelopeProtocol, LaurenFactory, WebSocket, module, on_message, ws_controller
from lauren._wsproto import InboundFrame
from lauren.testing import WsTestClient

json_values = st.recursive(
    st.none()
    | st.booleans()
    | st.integers(min_value=-(2**53), max_value=2**53)
    | st.floats(allow_nan=False, allow_infinity=False)
    | st.text(max_size=12),
    lambda children: (
        st.lists(children, max_size=4) | st.dictionaries(st.text(max_size=8), children, max_size=4)
    ),
    max_leaves=12,
)
refs = st.text(min_size=1, max_size=64) | st.integers(min_value=-(2**53), max_value=2**53)
events = st.text(alphabet="abcdefghijklmnopqrstuvwxyz._-", min_size=1, max_size=20)

ENCODE = json.dumps


@given(event=events, data=json_values, ref=refs)
def test_a_ref_round_trips_through_decode_and_the_reply(event: str, data: Any, ref: str | int) -> None:
    protocol = JsonEnvelopeProtocol()

    frame = protocol.decode(json.dumps({"event": event, "data": data, "ref": ref}))

    assert isinstance(frame, InboundFrame)
    assert (frame.event, frame.data, frame.ref) == (event, data, ref)
    reply = json.loads(protocol.encode_reply(frame, ok=True, data=data, encode=ENCODE))
    assert reply == {"event": event, "ref": ref, "ok": True, "data": data}
    failure = json.loads(protocol.encode_reply(frame, ok=False, error={"code": "c"}, encode=ENCODE))
    assert failure == {"event": event, "ref": ref, "ok": False, "error": {"code": "c"}}


@given(event=events, data=json_values)
def test_a_frame_without_a_ref_never_gets_a_ref_in_its_reply(event: str, data: Any) -> None:
    protocol = JsonEnvelopeProtocol()

    frame = protocol.decode(json.dumps({"event": event, "data": data}))

    assert isinstance(frame, InboundFrame) and frame.ref is None
    assert "ref" not in json.loads(protocol.encode_reply(frame, ok=True, data=data, encode=ENCODE))


@given(
    ref=st.text(min_size=65, max_size=100) | st.floats() | st.lists(st.integers(), max_size=2) | st.booleans()
)
def test_invalid_refs_never_decode(ref: Any) -> None:
    from lauren.websockets import WebSocketValidationError

    with pytest.raises(WebSocketValidationError):
        JsonEnvelopeProtocol().decode(json.dumps({"event": "x", "ref": ref}, allow_nan=True))


def _app() -> Any:
    @ws_controller("/echo")
    class Gateway:
        @on_message("echo")
        async def echo(self, ws: WebSocket) -> None:
            return None

        @on_message("mirror")
        async def mirror(self, ws: WebSocket, frame: InboundFrame) -> Any:
            return frame.data

        @on_message("ping", reply="always")
        async def ping(self) -> str:
            return "pong"

    @module(controllers=[Gateway])
    class AppModule: ...

    return LaurenFactory.create(AppModule)


@settings(max_examples=25, deadline=None, suppress_health_check=[HealthCheck.too_slow])
@given(
    payloads=st.lists(st.dictionaries(st.text(max_size=6), json_values, max_size=3), min_size=1, max_size=4)
)
def test_frames_without_a_ref_produce_no_reply_under_auto(payloads: list[dict[str, Any]]) -> None:
    async def run() -> list[dict[str, Any]]:
        async with WsTestClient(_app()).connect("/echo") as ws:
            for payload in payloads:
                await ws.send_json({"event": "echo", "data": payload})
            await ws.send_json({"event": "ping"})  # reply="always": the first frame back is this one
            return [await asyncio.wait_for(ws.receive_json(), 5)]

    assert asyncio.run(run()) == [{"event": "ping", "ok": True, "data": "pong"}]


@settings(max_examples=25, deadline=None, suppress_health_check=[HealthCheck.too_slow])
@given(
    data=st.dictionaries(
        st.text(min_size=1, max_size=6).filter(lambda key: key != "ref"), json_values, max_size=3
    ),
    ref=refs,
)
def test_every_frame_with_a_ref_gets_exactly_one_correlated_reply(
    data: dict[str, Any], ref: str | int
) -> None:
    async def run() -> dict[str, Any]:
        async with WsTestClient(_app()).connect("/echo") as ws:
            await ws.send_json({"event": "mirror", "data": data, "ref": ref})
            await ws.send_json({"event": "ping"})
            first = await asyncio.wait_for(ws.receive_json(), 5)
            second = await asyncio.wait_for(ws.receive_json(), 5)
            assert second == {"event": "ping", "ok": True, "data": "pong"}  # nothing else was sent in between
            return first

    assert asyncio.run(run()) == {"event": "mirror", "ref": ref, "ok": True, "data": data}
