"""The HTTP transport: the same calls over httpx, in memory and over a real socket."""

from __future__ import annotations

import asyncio
import datetime
import socket
import threading
import time
from collections.abc import Iterator
from typing import Any

import pytest

from lauren.client import ApiClient, ClientContract, HttpxTransport, SyncApiClient, build_contract
from lauren.exceptions import ExtractorError
from lauren.testing import lifespan
from tests.integration.client_app import (
    CreateUser,
    FileController,
    StreamController,
    Tick,
    UserController,
    UserNotFound,
    UserOut,
    build_app,
)

httpx = pytest.importorskip("httpx")


@pytest.fixture
async def served() -> Any:
    """``(api, app)``: a client that reaches the app through httpx's ASGI transport."""
    app = build_app()
    async with lifespan(app):
        http = httpx.AsyncClient(transport=httpx.ASGITransport(app=app))
        client = ApiClient.http("http://testserver/", app=app, client=http)
        try:
            yield client, app
        finally:
            await client.aclose()
            await http.aclose()


async def test_the_same_calls_work_over_http(served: Any) -> None:
    api, _ = served
    assert await api.call(UserController.get_user, id=3) == UserOut(3, "user-3", datetime.date(2020, 1, 2))
    created = await api.call(UserController.create, body=CreateUser(name="Ada", tags=["x"]), x_trace="t")
    assert created.location == "/users/7" and created.value.name == "Ada"
    assert await api.call(UserController.list_users, dietary=["a,b", "c"]) == [
        UserOut(0, "a,b"),
        UserOut(1, "c"),
    ]
    with pytest.raises(UserNotFound):
        await api.call(UserController.get_user, id=999)
    with pytest.raises(ExtractorError) as invalid:
        await api.call(UserController.list_users, dietary=["a"], limit=0)
    assert invalid.value.issues[0].loc == ("query", "limit")


async def test_uploads_and_streams_work_over_http(served: Any) -> None:
    api, _ = served
    uploaded = await api.call(
        FileController.upload, file=("a.bin", b"\x00" * 10, None), title="T", tags=["z"]
    )
    assert uploaded["size"] == 10 and uploaded["tags"] == ["z"]
    stream = await api.call(StreamController.ticks, count=3)
    assert [t async for t in stream] == [Tick(0), Tick(1), Tick(2)]
    events = await api.call(StreamController.events, count=2)
    assert [e.data async for e in events] == ["hello-0", "hello-1"]


async def test_a_base_url_with_a_path_prefix_is_kept() -> None:
    seen: list[str] = []

    def handler(request: Any) -> Any:
        seen.append(str(request.url))
        return httpx.Response(200, json={"id": 1, "name": "x"})

    http = httpx.AsyncClient(transport=httpx.MockTransport(handler))
    async with ApiClient.http("https://api.example.com/v1/", app=build_app(), client=http) as api:
        await api.call(UserController.get_user, id=1)
    assert seen == ["https://api.example.com/v1/users/1"]
    await http.aclose()


async def test_the_transport_closes_only_the_client_it_created() -> None:
    mine = httpx.AsyncClient(transport=httpx.MockTransport(lambda r: httpx.Response(200)))
    async with HttpxTransport("http://x", client=mine):
        pass
    assert not mine.is_closed
    await mine.aclose()
    owned = HttpxTransport("http://x")
    await owned.aclose()
    assert owned.client.is_closed


async def test_transport_errors_propagate_unchanged() -> None:
    def refuse(request: Any) -> Any:
        raise httpx.ConnectError("refused", request=request)

    http = httpx.AsyncClient(transport=httpx.MockTransport(refuse))
    async with ApiClient.http("http://down", app=build_app(), client=http) as api:
        with pytest.raises(httpx.ConnectError):
            await api.call(UserController.get_user, id=1)
    await http.aclose()


async def test_a_contract_client_over_http(served: Any) -> None:
    api, app = served
    contract = ClientContract.from_json(build_contract(app).to_json())
    remote = ApiClient.http("http://testserver", contract=contract, client=api.transport.client)
    assert (await remote.call("UserController_get_user", id=2))["name"] == "user-2"
    stream = await remote.call("StreamController_ticks", count=2)
    assert [t["n"] async for t in stream] == [0, 1]


# -- a real socket --------------------------------------------------------------------------------


@pytest.fixture(scope="module")
def live_url() -> Iterator[str]:
    uvicorn = pytest.importorskip("uvicorn")
    app = build_app()
    with socket.socket() as probe:
        probe.bind(("127.0.0.1", 0))
        port = probe.getsockname()[1]
    server = uvicorn.Server(uvicorn.Config(app, host="127.0.0.1", port=port, log_level="warning"))
    thread = threading.Thread(target=lambda: asyncio.run(server.serve()), daemon=True)
    thread.start()
    deadline = time.monotonic() + 30
    while not server.started and thread.is_alive() and time.monotonic() < deadline:
        time.sleep(0.02)
    assert server.started, "uvicorn did not start"
    try:
        yield f"http://127.0.0.1:{port}"
    finally:
        server.should_exit = True
        thread.join(timeout=30)


def test_the_sync_client_over_a_real_socket(live_url: str) -> None:
    with SyncApiClient.http(live_url, app=build_app()) as sync:
        assert sync.call(UserController.get_user, id=8).id == 8
        with pytest.raises(UserNotFound):
            sync.call(UserController.get_user, id=999)
        assert [t.n for t in sync.call(StreamController.ticks, count=3)] == [0, 1, 2]
        assert sync.call(FileController.raw, data=b"abcd") == {"size": 4, "head": "abcd"}


async def test_the_async_client_over_a_real_socket(live_url: str) -> None:
    async with ApiClient.http(live_url, app=build_app()) as api:
        assert (await api.call(UserController.get_user, id=9)).id == 9
        created = await api.call(UserController.create, body={"name": "Ada"})
        assert created.location == "/users/7"
        events = await api.call(StreamController.events, count=2)
        assert [e.event async for e in events] == ["greeting", "greeting"]
