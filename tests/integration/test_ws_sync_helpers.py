"""``TestClient.websocket_connect`` sessions: the synchronous request / expect_event / cancel helpers."""

from __future__ import annotations

import asyncio
from dataclasses import dataclass

import pytest

from lauren import (
    Json,
    LaurenFactory,
    NotFoundError,
    WebSocket,
    WsConcurrency,
    emits,
    module,
    on_message,
    ws_controller,
)
from lauren.testing import TestClient, WsReplyError


@dataclass
class Order:
    sku: str


@dataclass
class Shipped:
    sku: str


@emits(Shipped, event="shipped")
@ws_controller("/orders", concurrency=WsConcurrency(max_in_flight=2))
class Orders:
    @on_message("order.place")
    async def place(self, ws: WebSocket, body: Json[Order]) -> dict:
        await ws.emit(Shipped(sku=body.sku))
        return {"placed": body.sku}

    @on_message("order.missing")
    async def missing(self) -> None:
        raise NotFoundError("no such order")

    @on_message("order.wait")
    async def wait(self) -> None:
        await asyncio.Event().wait()


@module(controllers=[Orders])
class OrdersModule: ...


def test_request_returns_the_reply_and_expect_event_the_push() -> None:
    with TestClient(LaurenFactory.create(OrdersModule)) as client:
        with client.websocket_connect("/orders") as ws:
            assert ws.request("order.place", {"sku": "a1"}) == {"placed": "a1"}
            assert ws.expect_event("shipped") == {"sku": "a1"}


def test_request_raises_ws_reply_error_for_an_error_reply() -> None:
    with TestClient(LaurenFactory.create(OrdersModule)) as client:
        with client.websocket_connect("/orders") as ws:
            with pytest.raises(WsReplyError) as caught:
                ws.request("order.missing")

    assert caught.value.code == "not_found"


def test_send_event_takes_a_ref_and_cancel_ends_a_waiting_frame() -> None:
    with TestClient(LaurenFactory.create(OrdersModule)) as client:
        with client.websocket_connect("/orders") as ws:
            ws.send_event("order.wait", ref="w1")
            ws.cancel("w1")

            reply = ws.receive_json()

    assert reply["ref"] == "w1"
    assert reply["error"]["code"] == "cancelled"


def test_the_sync_timeout_applies_to_the_waiting_helpers() -> None:
    with TestClient(LaurenFactory.create(OrdersModule)) as client:
        with client.websocket_connect("/orders", timeout=0.05) as ws:
            with pytest.raises(TimeoutError):
                ws.expect_event("shipped")
