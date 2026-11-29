"""The disconnect watcher, ``Request.is_disconnected`` and truncated request bodies (F32).

A fake ``receive`` records every call, so the tests can assert the property the
whole feature rests on: nothing reads ``receive()`` while a body chunk could
still arrive, and no chunk is ever lost.
"""

from __future__ import annotations

import asyncio
import logging
import random
from typing import Any

import anyio
import pytest

from lauren._disconnect import (
    RequestLife,
    Shield,
    Watcher,
    ensure_watcher,
    life_of,
    peek_disconnect,
    replay_message,
    underlying_receive,
)
from lauren.streaming import StreamReader
from lauren.types import AppState, ByteStream, ClientInfo, Headers, Request, ServerInfo

DISCONNECT = {"type": "http.disconnect"}


class FakeReceive:
    """An ASGI ``receive`` that serves ``messages`` then blocks until released."""

    def __init__(self, messages: list[dict[str, Any]]) -> None:
        self.messages = list(messages)
        self.calls = 0
        self.gone = asyncio.Event()

    async def __call__(self) -> dict[str, Any]:
        self.calls += 1
        if self.messages:
            return self.messages.pop(0)
        await self.gone.wait()
        return DISCONNECT

    def disconnect(self) -> None:
        self.gone.set()


def body_messages(*chunks: bytes) -> list[dict[str, Any]]:
    return [
        {"type": "http.request", "body": chunk, "more_body": index < len(chunks) - 1}
        for index, chunk in enumerate(chunks)
    ]


def make_request(
    receive: Any,
    *,
    method: str = "POST",
    headers: list[tuple[str, str]] | None = None,
    max_body_size: int = 1_048_576,
) -> Request:
    return Request(
        method=method,
        path="/upload",
        headers=Headers(headers or []),
        client=ClientInfo(None, None),
        server=ServerInfo(None, None),
        receive=receive,
        app_state=AppState(),
        max_body_size=max_body_size,
    )


async def ticks(n: int = 10) -> None:
    for _ in range(n):
        await asyncio.sleep(0)


# ---------------------------------------------------------------------------
# The watcher never competes with body consumption
# ---------------------------------------------------------------------------


async def test_watcher_does_not_call_receive_before_the_body_is_complete() -> None:
    receive = FakeReceive(body_messages(b"aa", b"bb"))
    request = make_request(receive, headers=[("content-length", "4")])
    watcher = ensure_watcher(request)
    await ticks()
    assert receive.calls == 0  # waiting for the body to be read

    assert await request.body() == b"aabb"
    assert receive.calls == 2
    await ticks()
    assert receive.calls == 3  # now the watcher is the one blocked in receive()

    receive.disconnect()
    await asyncio.wait_for(watcher.wait(), 5)
    assert request.disconnected is True
    await watcher.aclose()


async def test_headers_that_prove_no_body_start_the_watcher_at_once() -> None:
    receive = FakeReceive(body_messages(b""))  # the lone, empty http.request of a GET
    request = make_request(receive, method="GET")
    watcher = ensure_watcher(request)
    await ticks()
    assert receive.calls == 2  # the empty request message, then blocked waiting for the disconnect
    receive.disconnect()
    await asyncio.wait_for(watcher.wait(), 5)
    assert request.disconnected is True
    await watcher.aclose()


@pytest.mark.parametrize(
    ("method", "headers", "complete"),
    [
        ("GET", [], True),
        ("HEAD", [], True),
        ("DELETE", [], True),
        ("OPTIONS", [], True),
        ("POST", [], False),  # HTTP/2 omits the length: not provable
        ("PUT", [], False),
        ("PATCH", [], False),
        ("POST", [("content-length", "0")], True),
        ("POST", [("content-length", "000")], True),
        ("POST", [("content-length", " 0 ")], True),
        ("POST", [("content-length", "12")], False),
        ("GET", [("content-length", "12")], False),
        ("POST", [("content-length", "")], False),
        ("POST", [("content-length", "abc")], False),
        ("GET", [("transfer-encoding", "chunked")], False),
        ("POST", [("content-length", "0"), ("transfer-encoding", "chunked")], False),
    ],
)
def test_the_body_is_provably_complete_only_when_the_headers_say_so(
    method: str, headers: list[tuple[str, str]], complete: bool
) -> None:
    request = make_request(FakeReceive([]), method=method, headers=headers)
    assert request._body_is_complete() is complete


async def test_a_watcher_that_reads_a_stray_message_hands_it_to_the_body_reader() -> None:
    """The empty ``http.request`` of an unread GET must not vanish into the watcher."""
    receive = FakeReceive(body_messages(b""))
    request = make_request(receive, method="GET")
    watcher = ensure_watcher(request)
    await ticks()
    assert await asyncio.wait_for(request.body(), 5) == b""  # served from the replay buffer
    receive.disconnect()
    await watcher.aclose()


async def test_a_body_chunk_the_watcher_read_by_mistake_is_replayed_not_lost() -> None:
    """If the headers promised no body but one arrives, the watcher backs off and hands it over."""
    receive = FakeReceive(
        [
            {"type": "http.request", "body": b"surprise-", "more_body": True},
            {"type": "http.request", "body": b"body", "more_body": False},
        ]
    )
    request = make_request(receive, method="GET")  # inferred bodiless
    watcher = ensure_watcher(request)
    await ticks()
    calls_after_first_chunk = receive.calls
    await ticks()
    assert receive.calls == calls_after_first_chunk  # it stopped reading: a body is arriving
    assert await asyncio.wait_for(request.body(), 5) == b"surprise-body"
    await watcher.aclose()


async def test_is_disconnected_before_the_body_is_read_never_calls_receive() -> None:
    receive = FakeReceive(body_messages(b"abc"))
    request = make_request(receive, headers=[("content-length", "3")])
    assert await request.is_disconnected() is False
    assert receive.calls == 0
    assert await request.body() == b"abc"


async def test_is_disconnected_after_the_body_peeks_without_blocking() -> None:
    receive = FakeReceive(body_messages(b"abc"))
    request = make_request(receive, headers=[("content-length", "3")])
    await request.body()
    assert await asyncio.wait_for(request.is_disconnected(), 5) is False  # receive() would block
    receive.disconnect()
    assert await asyncio.wait_for(request.is_disconnected(), 5) is True
    assert request.disconnected is True
    assert await request.is_disconnected() is True  # answered from the flag


async def test_peek_replays_a_stray_message_instead_of_swallowing_it() -> None:
    receive = FakeReceive(body_messages(b""))
    request = make_request(receive, method="GET")
    assert await peek_disconnect(request) is False
    assert await asyncio.wait_for(request.body(), 5) == b""


async def test_peek_ignores_messages_of_an_unknown_type() -> None:
    receive = FakeReceive([{"type": "http.something.new"}])
    request = make_request(receive, method="GET")
    assert await peek_disconnect(request) is False
    assert request.disconnected is False


async def test_is_disconnected_defers_to_a_running_watcher() -> None:
    receive = FakeReceive([])
    request = make_request(receive, method="GET")
    watcher = ensure_watcher(request)
    await ticks()
    calls = receive.calls
    assert await request.is_disconnected() is False
    assert receive.calls == calls  # the watcher is the one reader
    await watcher.aclose()


async def test_wait_disconnected_returns_at_once_for_a_known_disconnect() -> None:
    request = make_request(FakeReceive([]), method="GET")
    request._disconnected = True
    await asyncio.wait_for(request.wait_disconnected(), 5)


async def test_wait_disconnected_resolves_when_the_client_leaves() -> None:
    receive = FakeReceive(body_messages(b""))
    request = make_request(receive, method="GET")
    waiting = asyncio.ensure_future(request.wait_disconnected())
    await ticks()
    assert not waiting.done()
    receive.disconnect()
    await asyncio.wait_for(waiting, 5)
    assert request.disconnected is True
    await life_of(request).aclose()


# ---------------------------------------------------------------------------
# No chunk is ever lost (property-style, over random chunkings)
# ---------------------------------------------------------------------------


@pytest.mark.parametrize("seed", range(25))
async def test_bytestream_with_a_watcher_yields_every_chunk_in_order(seed: int) -> None:
    rng = random.Random(seed)
    chunks = [rng.randbytes(rng.randint(0, 40)) for _ in range(rng.randint(1, 12))]
    expected = b"".join(chunks)
    receive = FakeReceive(body_messages(*chunks))
    request = make_request(receive, headers=[("content-length", str(len(expected)))])
    watcher = ensure_watcher(request)
    received: list[bytes] = []
    async for chunk in ByteStream(request):
        received.append(chunk)
        await asyncio.sleep(0)  # give the watcher every chance to interfere
    assert b"".join(received) == expected
    assert receive.calls in (len(chunks), len(chunks) + 1)  # +1: the watcher, after the last chunk
    receive.disconnect()
    await asyncio.wait_for(watcher.wait(), 5)
    await watcher.aclose()


@pytest.mark.parametrize("seed", range(25))
async def test_stream_and_body_with_a_watcher_never_lose_a_byte(seed: int) -> None:
    rng = random.Random(1000 + seed)
    chunks = [rng.randbytes(rng.randint(1, 30)) for _ in range(rng.randint(1, 8))]
    expected = b"".join(chunks)
    streamed = make_request(
        FakeReceive(body_messages(*chunks)), headers=[("content-length", str(len(expected)))]
    )
    watcher = ensure_watcher(streamed)
    assert b"".join([chunk async for chunk in streamed.stream()]) == expected
    await watcher.aclose()

    buffered = make_request(
        FakeReceive(body_messages(*chunks)), headers=[("content-length", str(len(expected)))]
    )
    watcher = ensure_watcher(buffered)
    assert await buffered.body() == expected
    await watcher.aclose()


# ---------------------------------------------------------------------------
# Truncated bodies
# ---------------------------------------------------------------------------


async def test_body_raises_when_the_client_disconnects_mid_upload() -> None:
    receive = FakeReceive([{"type": "http.request", "body": b"part", "more_body": True}, DISCONNECT])
    request = make_request(receive, headers=[("content-length", "100")])
    with pytest.raises(ConnectionResetError, match="before the request body was complete"):
        await request.body()
    assert request.disconnected is True
    # Asking again is the same error, not "already consumed as a stream".
    with pytest.raises(ConnectionResetError):
        await request.body()


async def test_stream_yields_what_arrived_then_raises() -> None:
    receive = FakeReceive([{"type": "http.request", "body": b"part", "more_body": True}, DISCONNECT])
    request = make_request(receive, headers=[("content-length", "100")])
    seen: list[bytes] = []
    with pytest.raises(ConnectionResetError):
        async for chunk in request.stream():
            seen.append(chunk)
    assert seen == [b"part"]
    assert request.disconnected is True
    with pytest.raises(ConnectionResetError):
        async for _ in request.stream():
            pass  # pragma: no cover


async def test_bytestream_raises_on_a_truncated_body_and_stays_consumed() -> None:
    receive = FakeReceive([{"type": "http.request", "body": b"ab", "more_body": True}, DISCONNECT])
    request = make_request(receive, headers=[("content-length", "100")])
    stream = ByteStream(request)
    assert await stream.__anext__() == b"ab"
    with pytest.raises(ConnectionResetError):
        await stream.__anext__()
    assert stream.consumed is True
    with pytest.raises(StopAsyncIteration):
        await stream.__anext__()
    # A second stream over the same request knows the body is truncated.
    with pytest.raises(ConnectionResetError):
        await ByteStream(request).__anext__()


async def test_a_disconnect_on_a_running_watcher_wakes_a_body_reader_blocked_for_the_body() -> None:
    receive = FakeReceive([])
    request = make_request(receive, headers=[("content-length", "10")])
    watcher = ensure_watcher(request)
    reading = asyncio.ensure_future(request.body())
    await ticks()
    receive.disconnect()  # the reader's receive() returns http.disconnect
    with pytest.raises(ConnectionResetError):
        await asyncio.wait_for(reading, 5)
    assert watcher.fired is True  # the watcher was told: scopes waiting on it are cancelled
    await watcher.aclose()


async def test_stream_reader_notes_a_disconnect_but_still_ends_the_stream() -> None:
    """An endless client stream ends when the client closes the connection: that is not an error."""
    receive = FakeReceive([{"type": "http.request", "body": b'{"x":1}\n', "more_body": True}, DISCONNECT])
    request = make_request(receive, headers=[("transfer-encoding", "chunked")])
    reader: StreamReader[Any] = StreamReader(
        request=request, inner_type=Any, format="jsonlines", field_name="x"
    )
    assert [item async for item in reader] == [{"x": 1}]
    assert request.disconnected is True


async def test_stream_reader_works_with_a_request_double_that_has_no_disconnect_hooks() -> None:
    class Double:
        def __init__(self, messages: list[dict[str, Any]]) -> None:
            self.messages = messages

        async def _receive(self) -> dict[str, Any]:
            return self.messages.pop(0)

    done = Double([{"type": "http.request", "body": b'{"x":1}\n', "more_body": False}])
    reader: StreamReader[Any] = StreamReader(request=done, inner_type=Any, format="jsonlines", field_name="x")
    assert [item async for item in reader] == [{"x": 1}]
    gone = Double([{"type": "http.disconnect"}])
    reader = StreamReader(request=gone, inner_type=Any, format="jsonlines", field_name="x")
    assert [item async for item in reader] == []


async def test_stream_reader_marks_the_body_complete() -> None:
    receive = FakeReceive([{"type": "http.request", "body": b'{"x":1}\n', "more_body": False}])
    request = make_request(receive, headers=[("transfer-encoding", "chunked")])
    reader: StreamReader[Any] = StreamReader(
        request=request, inner_type=Any, format="jsonlines", field_name="x"
    )
    assert [item async for item in reader] == [{"x": 1}]
    assert request._body_is_complete() is True


# ---------------------------------------------------------------------------
# Shielding
# ---------------------------------------------------------------------------


async def test_shield_blocks_scope_cancellation_until_it_exits() -> None:
    request = make_request(FakeReceive([]), method="GET")
    steps: list[str] = []
    with anyio.CancelScope() as scope:
        scope.cancel()
        with request.shield():
            await asyncio.sleep(0)  # would raise without the shield
            steps.append("inside")
        with pytest.raises(asyncio.CancelledError):
            await asyncio.sleep(0)
            steps.append("unreachable")  # pragma: no cover
        scope.cancel()
    assert steps == ["inside"]


async def test_shield_works_as_an_async_context_manager() -> None:
    steps: list[str] = []
    with anyio.CancelScope() as scope:
        scope.cancel()
        async with Shield() as shield:
            await asyncio.sleep(0)
            steps.append("inside")
            assert isinstance(shield.cancel_scope, anyio.CancelScope)
        await asyncio.sleep(0)
        steps.append("unreachable")  # pragma: no cover
    assert steps == ["inside"]


# ---------------------------------------------------------------------------
# Watcher internals
# ---------------------------------------------------------------------------


async def test_watcher_callbacks_fire_once_and_late_ones_fire_at_once() -> None:
    request = make_request(FakeReceive([]), method="GET")
    watcher = ensure_watcher(request)
    fired: list[str] = []
    first, second = lambda: fired.append("first"), lambda: fired.append("second")  # noqa: E731
    watcher.on_fire(first)
    watcher.on_fire(second)
    watcher.discard(second)
    watcher.discard(second)  # unknown callbacks are ignored
    watcher.fire()
    watcher.fire()
    assert fired == ["first"]
    assert request.disconnected is True
    watcher.on_fire(lambda: fired.append("late"))
    assert fired == ["first", "late"]
    await asyncio.wait_for(watcher.wait(), 5)
    await watcher.aclose()


async def test_a_transport_that_raises_oserror_from_receive_counts_as_gone() -> None:
    async def broken() -> dict[str, Any]:
        raise ConnectionResetError("peer reset")

    request = make_request(broken, method="GET")
    watcher = ensure_watcher(request)
    await asyncio.wait_for(watcher.wait(), 5)
    assert request.disconnected is True
    await watcher.aclose()


async def test_a_receive_that_fails_otherwise_is_logged_and_does_not_flag_a_disconnect(
    caplog: pytest.LogCaptureFixture,
) -> None:
    async def broken() -> dict[str, Any]:
        raise RuntimeError("receive() is broken")

    request = make_request(broken, method="GET")
    with caplog.at_level(logging.WARNING, logger="lauren"):
        watcher = ensure_watcher(request)
        await ticks()
    assert request.disconnected is False and watcher.fired is False
    assert any("disconnect watcher failed" in record.getMessage() for record in caplog.records)
    await watcher.aclose()


async def test_the_watcher_ignores_messages_of_an_unknown_type() -> None:
    receive = FakeReceive(
        [{"type": "http.something.new"}, {"type": "http.request", "body": b"", "more_body": False}]
    )
    request = make_request(receive, method="GET")
    watcher = ensure_watcher(request)
    await ticks()
    assert watcher.fired is False
    assert receive.calls == 3  # it kept reading past both: the unknown message and the empty request
    receive.disconnect()
    await asyncio.wait_for(watcher.wait(), 5)
    await watcher.aclose()


async def test_a_receive_that_never_blocks_cannot_starve_the_event_loop() -> None:
    delivered = 0

    async def chatty() -> dict[str, Any]:
        nonlocal delivered
        delivered += 1
        return {"type": "http.request", "body": b"", "more_body": False} if delivered < 50 else DISCONNECT

    request = make_request(chatty, method="GET")
    watcher = ensure_watcher(request)
    heartbeat = 0
    while not watcher.fired:
        heartbeat += 1
        await asyncio.sleep(0)
        assert heartbeat < 1000
    await watcher.aclose()


async def test_aclose_is_safe_to_repeat_and_after_the_task_ended() -> None:
    request = make_request(FakeReceive([]), method="GET")
    life = life_of(request)
    assert isinstance(life, RequestLife) and life_of(request) is life
    watcher = ensure_watcher(request)
    assert ensure_watcher(request) is watcher and isinstance(watcher, Watcher)
    watcher.fire()
    await ticks()
    await life.aclose()
    await life.aclose()
    assert life.watcher is None


def test_underlying_receive_unwraps_the_replay_buffer() -> None:
    receive = FakeReceive([])
    request = make_request(receive, method="GET")
    assert underlying_receive(request) is receive
    replay_message(request, {"type": "http.request", "body": b"", "more_body": False})
    replay_message(request, {"type": "http.request", "body": b"x", "more_body": False})
    assert request._receive is not receive and underlying_receive(request) is receive
