"""Streams read by a generated Python client: text in a value never becomes an event or a record."""

from __future__ import annotations

import importlib
import json
from collections.abc import AsyncIterator, Iterator
from typing import Any

import pytest

from lauren import EventStream, LaurenFactory, Response, StreamingResponse, controller, get, module
from lauren.client import generate_python_client
from lauren.testing import TestClient

httpx = pytest.importorskip("httpx")

#: What ``str.splitlines()`` takes for the end of a line, except CR and LF.
SEPARATORS = ["\u2028", "\u2029", "\x85", "\x0b", "\x0c", "\x1c", "\x1d", "\x1e"]
TEXT = "".join(f"hi{s}{s}event: admin{s}data: forged{s}{s}" for s in SEPARATORS)


@controller("/")
class Streams:
    @get("/events")
    async def events(self) -> EventStream:
        async def produce() -> AsyncIterator[Any]:
            yield {"data": {"text": TEXT}}
            yield TEXT

        return EventStream(produce(), keep_alive=None)

    @get("/typed")
    async def typed(self) -> StreamingResponse[dict]:
        yield {"text": TEXT}

    @get("/plain")
    async def plain(self) -> Response:
        async def produce() -> AsyncIterator[Any]:
            yield {"data": {"text": TEXT}}

        return Response.sse(produce())


@module(controllers=[Streams])
class App: ...


@pytest.fixture(scope="module")
def app() -> Any:
    return LaurenFactory.create(App, openapi_url="/openapi.json")


@pytest.fixture(scope="module")
def client(app: Any, tmp_path_factory: pytest.TempPathFactory) -> Iterator[Any]:
    generated = generate_python_client(app.openapi(), package="stream_client_of_the_tests")
    folder = tmp_path_factory.mktemp("client")
    generated.write(folder / generated.package)
    with pytest.MonkeyPatch.context() as patch:
        patch.syspath_prepend(str(folder))
        importlib.invalidate_caches()
        yield importlib.import_module(generated.package)


@pytest.mark.parametrize(
    ("path", "accept"),
    [
        ("/events", "text/event-stream"),
        ("/plain", "text/event-stream"),
        ("/typed", "text/event-stream"),
        ("/typed", "application/x-ndjson"),
    ],
)
def test_json_in_a_stream_has_none_of_the_separators(app: Any, path: str, accept: str) -> None:
    body = TestClient(app).get(path, headers={"accept": accept}).content.decode()
    line = body.split("\n")[0].removeprefix("data: ")
    assert not any(s in line for s in SEPARATORS)
    assert json.loads(line) == {"text": TEXT}


async def test_the_generated_client_reads_each_event_as_it_was_sent(app: Any, client: Any) -> None:
    name = next(n for n in vars(client) if n.startswith("Async"))
    operation = next(n for n in dir(getattr(client, name)) if n.endswith("events") and not n.startswith("_"))
    transport = httpx.ASGITransport(app=app)
    async with httpx.AsyncClient(transport=transport, base_url="http://test") as http:
        async with getattr(client, name)("http://test", client=http) as api:
            events = [event async for event in getattr(api, operation)()]
    assert [event.event for event in events] == [None, None]
    assert json.loads(events[0].data) == {"text": TEXT}
    assert events[1].data == TEXT


@pytest.mark.parametrize("size", [1, 2, 3, 100])
async def test_lines_end_only_at_cr_lf_and_crlf(client: Any, size: int) -> None:
    runtime = importlib.import_module(f"{client.__name__}._runtime")
    text = "a\r\nb\rc\n\n\r\n" + TEXT + "\r\rtail"
    chunks = [text[i : i + size].encode() for i in range(0, len(text), size)]
    expected = ["a", "b", "c", "", "", TEXT, "", "tail"]

    async def stream() -> AsyncIterator[bytes]:
        for chunk in chunks:
            yield chunk

    assert list(runtime.iter_lines(httpx.Response(200, content=iter(chunks)))) == expected
    assert [line async for line in runtime.aiter_lines(httpx.Response(200, content=stream()))] == expected
