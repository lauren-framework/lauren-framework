"""``conn.call`` answered by ``python-socketio``'s client, on both kinds of endpoint.

Skipped unless ``python-socketio``, ``aiohttp``, ``uvicorn`` and ``websockets`` are installed.
"""

from __future__ import annotations

import asyncio
from typing import Any

import pytest

from lauren import LaurenFactory, module
from lauren.socketio import SocketIOCallTimeout, SocketIOConnection, on_socketio_event, socketio_controller

from .test_socketio_namespaces_client import _free_port, _serve, socketio

pytestmark = pytest.mark.slow


def _gateway(namespace: str, greetings: list[Any]) -> type:
    class Gateway:
        @on_socketio_event("connect")
        async def hello(self, conn: SocketIOConnection) -> None:
            greetings.append(await conn.call("name", timeout=30))

        @on_socketio_event("relay")
        async def relay(self, conn: SocketIOConnection, *_: Any) -> Any:
            answers = [
                await conn.call("add", 1, 2, timeout=30),
                await conn.call("nothing", timeout=30),
                await conn.call("reverse", {"data": b"\x00\x01\xff"}, timeout=30),
            ]
            try:
                await conn.call("too slow", timeout=0.05)
            except SocketIOCallTimeout:
                answers.append("timeout")
            return answers

    return socketio_controller("/socket.io/", namespace=namespace)(Gateway)


@pytest.mark.parametrize("namespaces", [["/"], ["/", "/admin"]])
async def test_the_client_acknowledges_calls(namespaces: list[str]) -> None:
    greetings: list[Any] = []

    @module(controllers=[_gateway(namespace, greetings) for namespace in namespaces])
    class AppModule: ...

    port = _free_port()
    server, serving = await _serve(LaurenFactory.create(AppModule), port)
    client = socketio.AsyncClient(reconnection=False)

    async def too_slow() -> str:
        await asyncio.sleep(0.5)
        return "late"

    for namespace in namespaces:
        client.on("name", lambda namespace=namespace: namespace, namespace=namespace)
        client.on("add", lambda a, b: (a + b, "sum"), namespace=namespace)
        client.on("too slow", too_slow, namespace=namespace)
        client.on("nothing", lambda: None, namespace=namespace)
        client.on("reverse", lambda body: {"data": body["data"][::-1]}, namespace=namespace)
    try:
        async with asyncio.timeout(60):
            await client.connect(f"http://127.0.0.1:{port}", namespaces=namespaces, transports=["websocket"])
            for namespace in namespaces:
                answers = await client.call("relay", namespace=namespace, timeout=30)
                assert answers == [[3, "sum"], None, {"data": b"\xff\x01\x00"}, "timeout"]
            assert sorted(greetings) == namespaces
    finally:
        await client.shutdown()
        server.should_exit = True
        await serving
