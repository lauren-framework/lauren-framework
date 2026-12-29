"""The last record of a ``Stream[T]`` body: complete without a line end, an error when the client left inside it."""

from __future__ import annotations

from typing import Any

import pytest

from lauren import LaurenFactory, Request, Stream, controller, middleware, module, post
from lauren.exceptions import RequestBodyTooLarge

RECORDS = [{"n": 1}, {"n": 2, "s": "é"}]
ONE, TWO = '{"n": 1}', '{"n": 2, "s": "é"}'
#: Content type, first record, and a last one without its end.
BODIES = {
    "jsonlines": ("application/json+stream", f"{ONE}\n", TWO),
    "jsonlines-crlf": ("application/json+stream", f"{ONE}\r\n", TWO),
    "ndjson": ("application/x-ndjson", f"{ONE}\n\n", TWO),
    "sse": ("text/event-stream", f"data: {ONE}\n\n", f"id: 2\ndata: {TWO}"),
    "sse-line-end": ("text/event-stream", f"data: {ONE}\n\n", f"data: {TWO}\n"),
    "sse-crlf": ("text/event-stream", f"data: {ONE}\r\n\r\n", f"data: {TWO}\r\n"),
    "sse-two-lines": ("text/event-stream", f"data: {ONE}\n\n", 'data: {"n": 2,\ndata: "s": "é"}'),
}


class Upload:
    """Sends the body in the given chunks; ``complete=False`` leaves after them."""

    def __init__(self, content_type: str, chunks: list[bytes], *, complete: bool = True) -> None:
        self.seen: list[Any] = []
        self.error: BaseException | None = None
        self.request: Any = None
        self.status: int | None = None
        self._type = content_type
        self._messages = [{"type": "http.request", "body": chunk, "more_body": True} for chunk in chunks]
        if complete:
            self._messages[-1]["more_body"] = False
        self._messages.append({"type": "http.disconnect"})

    async def run(self, item: Any = dict, limit: int = 1000, middlewares: Any = ()) -> Upload:
        upload = self

        async def read(self: Any, request: Request, items: Any) -> dict[str, Any]:
            upload.request = request
            try:
                async for each in items:
                    upload.seen.append(each)
            except BaseException as exc:
                upload.error = exc
                raise
            return {}

        read.__annotations__["items"] = Stream[item]
        routes = controller("/")(type("Routes", (), {"read": post("/")(read)}))

        @module(controllers=[routes])
        class App: ...

        async def receive() -> Any:
            return self._messages.pop(0)

        async def send(message: Any) -> None:
            self.status = message.get("status", self.status)

        scope = {
            "type": "http",
            "method": "POST",
            "path": "/",
            "query_string": b"",
            "headers": [(b"content-type", self._type.encode())],
        }
        app = LaurenFactory.create(
            App, lazy_startup=True, max_body_size=limit, global_middlewares=list(middlewares)
        )
        await app(scope, receive, send)
        return self


@pytest.mark.parametrize("name", BODIES)
async def test_the_last_record_needs_no_line_end(name: str) -> None:
    """Whatever the place where the body is split into chunks."""
    content_type, first, last = BODIES[name]
    body = (first + last).encode()
    for at in range(len(body) + 1):
        upload = await Upload(content_type, [body[:at], body[at:]]).run()
        assert (upload.seen, upload.status) == (RECORDS, 200), f"split at {at}"


def _reads(how: str) -> Any:
    @middleware()
    class Reads:
        async def dispatch(self, request: Request, call_next: Any) -> Any:
            if how == "body":
                await request.body()
            else:
                async for _ in request.stream():
                    pass
            return await call_next(request)

    return Reads


@pytest.mark.parametrize("name", BODIES)
async def test_a_body_that_a_middleware_read(name: str) -> None:
    content_type, first, last = BODIES[name]
    upload = await Upload(content_type, [(first + last).encode()]).run(middlewares=[_reads("body")])
    assert (upload.seen, upload.status) == (RECORDS, 200)


async def test_a_body_that_a_middleware_read_as_a_stream_is_an_error() -> None:
    """It is gone. Waiting for more would last until the client leaves."""
    upload = await Upload("application/x-ndjson", [ONE.encode()]).run(middlewares=[_reads("stream")])
    assert (upload.seen, upload.status) == ([], 500)
    assert "already been consumed" in str(upload.error)


async def test_an_empty_body_that_a_middleware_read() -> None:
    upload = await Upload("application/x-ndjson", [b""]).run(middlewares=[_reads("body")])
    assert (upload.seen, upload.status) == ([], 200)


@pytest.mark.parametrize("name", BODIES)
async def test_a_body_may_come_byte_by_byte(name: str) -> None:
    content_type, first, last = BODIES[name]
    upload = await Upload(content_type, [bytes([byte]) for byte in (first + last).encode()]).run()
    assert upload.seen == RECORDS


async def test_the_final_chunk_may_be_empty() -> None:
    upload = await Upload("application/x-ndjson", [ONE.encode(), b""]).run()
    assert upload.seen == [{"n": 1}]


@pytest.mark.parametrize("tail", ["", "\n", "\r\n", " \n\n "])
async def test_what_ends_the_last_record_is_not_a_record(tail: str) -> None:
    upload = await Upload("application/x-ndjson", [(ONE + "\n" + tail).encode()]).run()
    assert (upload.seen, upload.status) == ([{"n": 1}], 200)


async def test_an_unfinished_event_without_data_is_not_a_record() -> None:
    upload = await Upload("text/event-stream", [f"data: {ONE}\n\n: bye".encode()]).run()
    assert (upload.seen, upload.status) == ([{"n": 1}], 200)


async def test_a_last_record_that_is_no_json_is_refused() -> None:
    upload = await Upload("application/x-ndjson", [f'{ONE}\n{{"n": '.encode()]).run()
    assert (upload.seen, upload.status) == ([{"n": 1}], 422)
    assert upload.error.detail["issues"][0]["loc"] == ["item", 1]  # type: ignore[union-attr]


@pytest.mark.parametrize("name", BODIES)
async def test_a_record_the_client_did_not_finish_is_an_error(name: str) -> None:
    """Cut anywhere after the first record, also where the rest happens to be valid JSON."""
    content_type, first, last = BODIES[name]
    for length in range(len(last.encode()) + 1):
        sent = first.encode() + last.encode()[:length]
        upload = await Upload(content_type, [sent], complete=False).run()
        assert upload.seen == RECORDS[:1], sent
        assert isinstance(upload.error, ConnectionResetError) is (length > 0), sent
        assert upload.request.disconnected


async def test_half_a_number_is_not_a_record() -> None:
    upload = await Upload("application/x-ndjson", [b"1\n12"], complete=False).run(int)
    assert upload.seen == [1]
    assert isinstance(upload.error, ConnectionResetError)


async def test_a_client_that_leaves_between_two_records_ends_the_stream() -> None:
    """That is how an endless feed ends."""
    upload = await Upload("application/x-ndjson", [f"{ONE}\n".encode()], complete=False).run()
    assert (upload.seen, upload.error) == ([{"n": 1}], None)


@pytest.mark.parametrize("name", BODIES)
@pytest.mark.parametrize("size", [1, 64])
async def test_one_record_may_not_exceed_the_body_limit(name: str, size: int) -> None:
    """Whether its end arrives or not. The stream as a whole may be longer: a feed has no end."""
    content_type, first, _ = BODIES[name]
    prefix = "data: " if name.startswith("sse") else ""
    body = (first * 5 + f'{prefix}{{"s": "{"x" * 60}"}}').encode()
    chunks = [body[at : at + size] for at in range(0, len(body), size)]
    upload = await Upload(content_type, chunks).run(limit=60)
    assert (upload.seen, upload.status) == ([{"n": 1}] * 5, 413)
    assert isinstance(upload.error, RequestBodyTooLarge)
