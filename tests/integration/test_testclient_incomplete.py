"""``response.aborted``: a body that was never completed, for whatever reason."""

from __future__ import annotations

from collections.abc import AsyncIterator
from typing import Any

import pytest

from lauren import EventStream, LaurenFactory, Response, controller, get, module
from lauren.testing import AsyncTestClient, HTTPStatusAssertionError, TestClient


async def fails() -> AsyncIterator[bytes]:
    yield b"part"
    raise RuntimeError("the producer failed")


async def fails_as_events() -> AsyncIterator[str]:
    yield "part"
    raise RuntimeError("the producer failed")


async def ends() -> AsyncIterator[bytes]:
    yield b"part"


@controller("/")
class Bodies:
    @get("/fails")
    async def fails(self) -> Response:
        return Response.stream(fails())

    @get("/events-fail")
    async def events_fail(self) -> EventStream:
        return EventStream(fails_as_events())

    @get("/complete")
    async def complete(self) -> Response:
        return Response.stream(ends()).with_header("content-length", "4")

    @get("/short")
    async def short(self) -> Response:
        return Response.stream(ends()).with_header("content-length", "10")


@module(controllers=[Bodies])
class AppModule: ...


CASES = [("/fails", True), ("/events-fail", True), ("/short", True), ("/complete", False)]


@pytest.mark.parametrize(("path", "aborted"), CASES)
def test_the_sync_client(path: str, aborted: bool) -> None:
    with TestClient(LaurenFactory.create(AppModule)) as client:
        whole = client.get(path)
        with client.stream("GET", path) as response:
            response.read()
            assert response.aborted is aborted
        assert response.aborted is aborted
    assert (whole.status_code, whole.aborted) == (200, aborted)
    assert b"part" in whole.body and b"part" in response.body
    if aborted:
        with pytest.raises(HTTPStatusAssertionError, match="response aborted .*not completed"):
            whole.raise_for_status()


@pytest.mark.parametrize(("path", "aborted"), CASES)
async def test_the_async_client(path: str, aborted: bool) -> None:
    async with AsyncTestClient(LaurenFactory.create(AppModule)) as client:
        whole = await client.get(path)
        async with client.stream("GET", path) as response:
            await response.aread()
            assert response.aborted is aborted
    assert (whole.status_code, whole.aborted) == (200, aborted)


@pytest.mark.parametrize("path", ["/complete", "/short"])
def test_a_response_without_a_body_may_announce_a_length(path: str) -> None:
    with TestClient(LaurenFactory.create(AppModule)) as client:
        response = client.head(path)
    assert int(response.headers.get("content-length", "0")) >= 4
    assert (response.body, response.aborted) == (b"", False)


@pytest.mark.parametrize("status", [204, 304])
def test_a_status_without_a_body_may_announce_a_length(status: int) -> None:
    async def app(scope: Any, receive: Any, send: Any) -> None:
        headers = [(b"content-length", b"10")]
        await send({"type": "http.response.start", "status": status, "headers": headers})
        await send({"type": "http.response.body", "body": b""})

    with TestClient(app, lifespan="off") as client:
        assert client.get("/").aborted is False


def test_an_app_that_returns_without_the_last_chunk() -> None:
    async def app(scope: Any, receive: Any, send: Any) -> None:
        if scope["path"] == "/silent":
            return  # a server answers with a complete 500
        await send({"type": "http.response.start", "status": 200, "headers": []})
        await send({"type": "http.response.body", "body": b"part", "more_body": True})

    with TestClient(app, lifespan="off") as client:
        assert client.get("/").aborted is True
        silent = client.get("/silent")
        assert (silent.status_code, silent.aborted) == (500, False)
