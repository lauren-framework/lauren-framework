"""How open streaming responses end when the app shuts down (``stream_shutdown=``)."""

from __future__ import annotations

import asyncio
import gzip
import math
import time
from collections.abc import AsyncIterator
from contextlib import asynccontextmanager
from typing import Any

import pytest

from lauren import (
    AppLifecycleState,
    BackgroundTasks,
    DecoratorUsageError,
    EventStream,
    LaurenFactory,
    Response,
    StartupError,
    StreamingResponse,
    StreamShutdown,
    controller,
    get,
    get_all_routes,
    module,
    reflect_routes,
)
from lauren.channels import Channels, ChannelsModule
from lauren.middlewares import compression

from .disconnect_harness import Harness

log: list[str] = []


@pytest.fixture(autouse=True)
def _clear_log() -> None:
    log.clear()


async def feed(items: int = 2) -> AsyncIterator[dict[str, int]]:
    """``items`` events, then silence for good."""
    try:
        for n in range(items):
            yield {"data": n}
        await asyncio.sleep(3600)
        yield {"data": -1}
    except asyncio.CancelledError:
        log.append("interrupted")
        raise
    finally:
        await asyncio.sleep(0.01)  # cleanup may wait
        log.append("cleaned up")


async def download() -> AsyncIterator[bytes]:
    for _ in range(3):
        await asyncio.sleep(0.05)
        yield b"part "
    log.append("complete")


async def answer(delay: float = 0, step: float = 0.05) -> AsyncIterator[dict[str, int]]:
    """A finite answer, produced piece by piece."""
    try:
        for n in range(3):
            await asyncio.sleep(step if n else delay)
            yield {"token": n}
        log.append("complete")
    finally:
        log.append("closed")


async def stubborn() -> AsyncIterator[str]:
    try:
        yield "one"
        await asyncio.sleep(3600)
    finally:
        await asyncio.sleep(3600)


async def swallows() -> AsyncIterator[str]:
    yield "one"
    try:
        await asyncio.sleep(3600)
    except asyncio.CancelledError:
        yield "goodbye"
        yield "not sent any more"


async def fails_on_cleanup() -> AsyncIterator[str]:
    try:
        yield "one"
        await asyncio.sleep(3600)
    finally:
        raise RuntimeError("cleanup failed")


@controller("/")
class Streams:
    @get("/feed")
    async def feed(self) -> EventStream:
        return EventStream(feed())

    @get("/feed/keep-alive")
    async def feed_keep_alive(self) -> EventStream:
        return EventStream(feed(), keep_alive=30)

    @get("/feed/renamed")
    async def renamed(self) -> EventStream:
        return EventStream(feed()).with_header("x-feed", "1")

    @get("/raw/endless")
    async def raw_endless(self) -> Response:
        async def chunks() -> AsyncIterator[bytes]:
            async for event in feed():
                yield str(event["data"]).encode()

        return Response.stream(chunks(), on_shutdown="end")

    @get("/typed")
    async def typed(self) -> StreamingResponse[dict]:
        return feed()

    @get("/typed/answer", on_shutdown="finish")
    async def typed_answer(self) -> StreamingResponse[dict]:
        return answer()

    @get("/typed/late-answer", on_shutdown="finish")
    async def typed_late_answer(self) -> StreamingResponse[dict]:
        return answer(delay=0.05)

    @get("/typed/default")
    async def typed_default(self) -> StreamingResponse[dict]:
        return answer(step=0.5)  # a shutdown falls between two items on a slow machine too

    @get("/typed/silent")
    async def typed_silent(self) -> StreamingResponse[dict]:
        return feed(items=0)

    @get("/typed/silent/end", on_shutdown="end")
    async def typed_silent_end(self) -> StreamingResponse[dict]:
        return feed(items=0)

    @get("/typed/silent/fails")
    async def typed_silent_fails(self) -> StreamingResponse[str]:
        async def items() -> AsyncIterator[str]:
            try:
                await asyncio.sleep(3600)
                yield ""
            finally:
                raise RuntimeError("cleanup failed")

        return items()

    @get("/route-finish", on_shutdown="finish")
    async def route_finish(self) -> EventStream:
        return EventStream(download())

    @get("/response-wins", on_shutdown="finish")
    async def response_wins(self) -> EventStream:
        return EventStream(feed(), on_shutdown="end")

    @get("/download")
    async def download(self) -> Response:
        return Response.stream(download())

    @get("/answer")
    async def answer(self) -> EventStream:
        return EventStream(download(), on_shutdown="finish")

    @get("/sized")
    async def sized(self) -> Response:
        return Response.stream(download(), media_type="text/event-stream", on_shutdown="end").with_header(
            "content-length", "15"
        )

    @get("/stubborn")
    async def stubborn(self) -> EventStream:
        return EventStream(stubborn())

    @get("/swallows")
    async def swallows(self) -> EventStream:
        return EventStream(swallows())

    @get("/fails")
    async def fails(self) -> EventStream:
        return EventStream(fails_on_cleanup())

    @get("/background")
    async def background(self, tasks: BackgroundTasks) -> EventStream:
        async def later() -> None:
            await asyncio.sleep(0.05)
            log.append("background")

        tasks.add_task(later)
        return EventStream(feed())


@module(controllers=[Streams])
class AppModule: ...


SSE = [(b"accept", b"text/event-stream")]


@asynccontextmanager
async def streaming(app: Any, *paths: str, **options: Any) -> AsyncIterator[list[Harness]]:
    """Started ``app`` with one request per path; each has ended on exit."""
    await app.startup()
    requests = [Harness(app, path=path, **options).start() for path in paths]
    await asyncio.sleep(0.03)
    yield requests
    _, pending = await asyncio.wait([request.task for request in requests if request.task], timeout=5)
    assert not pending


def body(request: Harness) -> bytes:
    return b"".join(m["body"] for m in request.sent if m["type"] == "http.response.body")


@pytest.mark.parametrize(
    "path", ["/feed", "/feed/keep-alive", "/feed/renamed", "/raw/endless", "/typed", "/background"]
)
async def test_endless_streams_end_cleanly(path: str) -> None:
    app = LaurenFactory.create(AppModule)
    async with streaming(app, path, headers=SSE) as (request,):
        started = time.monotonic()
        await app.shutdown()

    assert time.monotonic() - started < 5  # it used to wait for the whole drain timeout
    assert request.response_complete  # with the final chunk
    assert b"0" in body(request) and b"1" in body(request)
    assert log == ["interrupted", "cleaned up", *(["background"] if path == "/background" else [])]
    assert app.lifecycle_state is AppLifecycleState.STOPPED


@pytest.mark.parametrize("path", ["/download", "/answer", "/sized"])
async def test_finite_streams_may_finish(path: str) -> None:
    app = LaurenFactory.create(AppModule)
    async with streaming(app, path) as (request,):
        await app.shutdown()

    assert request.response_complete
    assert body(request).count(b"part") == 3
    assert log == ["complete"]


# -- Answers that end by themselves, as ``StreamingResponse[T]`` -------------------

GZIP = (b"accept-encoding", b"gzip")


def app_with_gzip(**options: Any) -> Any:
    middleware = compression(algorithms=("gzip",), compressible_types=("text/event-stream",))
    return LaurenFactory.create(AppModule, global_middlewares=[middleware], **options)


def text(request: Harness) -> bytes:
    """The decoded body; raises when the compressed data is incomplete."""
    if (b"content-encoding", b"gzip") in request.sent[0]["headers"]:
        return gzip.decompress(body(request))
    return body(request)


@pytest.mark.parametrize("compressed", [False, True])
@pytest.mark.parametrize("trigger", ["shutdown", "close_connections"])
@pytest.mark.parametrize(
    ("path", "event_streams"),
    [
        ("/typed/answer", "end"),
        ("/typed/late-answer", "end"),  # still without an item when the shutdown begins
        ("/route-finish", "end"),
        ("/typed/default", "finish"),
    ],
)
async def test_an_answer_may_choose_to_finish(
    path: str, event_streams: str, trigger: str, compressed: bool
) -> None:
    app = app_with_gzip(stream_shutdown=StreamShutdown(event_streams=event_streams))
    headers = [*SSE, GZIP] if compressed else SSE
    async with streaming(app, path, headers=headers) as (request,):
        await getattr(app, trigger)()

    assert request.response_complete
    assert text(request).count(b"data: ") == 3
    assert "complete" in log
    await app.shutdown()


@pytest.mark.parametrize("compressed", [False, True])
async def test_an_answer_is_cut_short_by_default(compressed: bool) -> None:
    """The documented risk: nothing tells the client that this answer is incomplete."""
    app = app_with_gzip()
    headers = [*SSE, GZIP] if compressed else SSE
    async with streaming(app, "/typed/default", headers=headers) as (request,):
        await app.shutdown()

    assert request.response_complete
    assert text(request) == b'data: {"token":0}\n\n'
    assert log == ["closed"]


@pytest.mark.parametrize("compressed", [False, True])
@pytest.mark.parametrize("path", ["/typed/silent", "/typed/silent/end"])
async def test_a_typed_stream_without_an_item_yet_is_ended(path: str, compressed: bool) -> None:
    app = app_with_gzip()
    accept = [] if path.endswith("end") else SSE  # the route option also covers JSON Lines
    async with streaming(app, path, headers=[*accept, GZIP] if compressed else accept) as (request,):
        assert request.sent == []
        await app.close_connections()
        await request.ticks()
        assert request.response_complete

    assert request.sent[0]["status"] == 200  # an EventSource retries
    assert text(request) == b""
    assert log == ["interrupted", "cleaned up"]
    await app.shutdown()


async def test_a_failing_cleanup_before_the_first_item(caplog: pytest.LogCaptureFixture) -> None:
    app = LaurenFactory.create(AppModule)
    async with streaming(app, "/typed/silent/fails", headers=SSE) as (request,):
        await app.shutdown()

    assert request.sent[0]["status"] == 200
    assert "cleanup failed" in caplog.text


async def test_the_response_wins_over_its_route() -> None:
    app = LaurenFactory.create(AppModule)
    async with streaming(app, "/response-wins") as (request,):
        await app.close_connections()
        assert request.response_complete
    await app.shutdown()


async def test_a_typed_producer_is_closed_when_its_frames_are_never_read() -> None:
    """The first item was already taken: without ``aclose()`` its cleanup would wait for the GC."""
    app = LaurenFactory.create(AppModule)
    await app.startup()
    await Harness(app, method="HEAD", path="/typed/default", headers=SSE).run()
    assert log == ["closed"]
    await app.shutdown()


async def test_the_drain_timeout_bounds_a_finite_stream() -> None:
    app = LaurenFactory.create(AppModule)
    async with streaming(app, "/download") as (request,):
        await app.shutdown(drain_timeout=0.01)

    assert not request.response_complete  # the client sees a broken download, not a short one
    assert log == []


async def test_a_cleanup_that_outlives_the_grace_is_cancelled() -> None:
    app = LaurenFactory.create(AppModule, stream_shutdown=StreamShutdown(grace=0.05))
    async with streaming(app, "/stubborn") as (request,):
        started = time.monotonic()
        await app.shutdown()

    assert time.monotonic() - started < 5
    assert not request.response_complete


async def test_a_producer_may_say_goodbye() -> None:
    app = LaurenFactory.create(AppModule)
    async with streaming(app, "/swallows") as (request,):
        await app.shutdown()

    assert request.response_complete
    assert body(request) == b"data: one\n\ndata: goodbye\n\n"
    assert request.task is not None and not request.task.cancelled()
    assert request.task.cancelling() == 0


async def test_a_failing_cleanup_does_not_break_the_response(caplog: pytest.LogCaptureFixture) -> None:
    app = LaurenFactory.create(AppModule)
    async with streaming(app, "/fails") as (request,):
        await app.shutdown()

    assert request.response_complete
    assert body(request) == b"data: one\n\n"
    assert "cleanup failed" in caplog.text


async def test_streams_are_spread() -> None:
    app = LaurenFactory.create(AppModule, stream_shutdown=StreamShutdown(spread=0.4))
    ends: list[float] = []

    async with streaming(app, *["/feed"] * 4) as requests:
        for request in requests:
            assert request.task is not None
            request.task.add_done_callback(lambda _: ends.append(time.monotonic()))
        started = time.monotonic()
        await app.shutdown()

    offsets = [moment - started for moment in ends]
    assert len(offsets) == 4
    # Never early; how late depends on the machine.
    assert all(offset >= index * 0.1 - 0.01 for index, offset in enumerate(offsets))


async def test_the_drain_timeout_bounds_spread_and_grace() -> None:
    app = LaurenFactory.create(AppModule, stream_shutdown=StreamShutdown(grace=60, spread=60))
    async with streaming(app, "/feed", "/feed") as requests:
        started = time.monotonic()
        await app.shutdown(drain_timeout=0.3)

    assert time.monotonic() - started < 5
    assert all(request.response_complete for request in requests)


async def test_a_blocked_client_does_not_hold_up_the_shutdown() -> None:
    """The chunk being sent is not interrupted, until the grace is over."""
    app = LaurenFactory.create(AppModule, stream_shutdown=StreamShutdown(grace=0.05))
    await app.startup()

    class Blocked(Harness):
        async def send(self, message: dict[str, Any]) -> None:
            await super().send(message)
            if message.get("body"):
                await asyncio.sleep(3600)

    request = Blocked(app, path="/feed").start()
    await asyncio.sleep(0.03)
    await app.shutdown()

    assert request.task is not None and request.task.done()
    assert log == ["cleaned up"]


async def test_close_connections_leaves_downloads_and_ends_new_streams() -> None:
    """For a server that waits for its connections before ``lifespan.shutdown``."""
    app = LaurenFactory.create(AppModule)
    async with streaming(app, "/feed", "/download") as (events, download):
        await app.close_connections()

        assert events.response_complete
        assert not download.response_complete
        assert app.lifecycle_state is AppLifecycleState.DRAINING

        # An EventSource that reconnects too soon gets an empty stream, and will retry. It
        # would give up for good after an error status.
        early = await Harness(app, path="/feed").run()
        assert early.sent[0]["status"] == 200
        assert body(early) == b""
        assert early.response_complete

    assert download.response_complete
    await app.shutdown()


async def test_begin_draining_alone_leaves_streams_open() -> None:
    app = LaurenFactory.create(AppModule)
    async with streaming(app, "/feed") as (request,):
        app.begin_draining()
        await request.ticks()
        assert not request.response_complete
        await app.shutdown()


async def test_mounted_apps_are_included() -> None:
    child = LaurenFactory.create(AppModule)

    @module()
    class ParentModule: ...

    parent = LaurenFactory.create(ParentModule, mounts={"/child": child})
    async with streaming(parent, "/child/feed") as (request,):
        await parent.close_connections()
        assert request.response_complete
        await parent.shutdown()


async def test_a_client_that_leaves_first_is_an_ordinary_disconnect() -> None:
    app = LaurenFactory.create(AppModule)
    async with streaming(app, "/feed") as (request,):
        request.disconnect()
        app_stops = asyncio.create_task(app.shutdown())
        await app_stops

    assert log.count("interrupted") == 1


async def test_a_compressed_stream_gets_its_trailer() -> None:
    app = app_with_gzip()
    async with streaming(app, "/feed", headers=[(b"accept-encoding", b"gzip")]) as (request,):
        await app.shutdown()

    assert (b"content-encoding", b"gzip") in request.sent[0]["headers"]
    assert gzip.decompress(body(request)) == b"data: 0\n\ndata: 1\n\n"  # raises when truncated


async def test_channel_streams_are_spread_too() -> None:
    @controller("/")
    class Feed:
        def __init__(self, channels: Channels) -> None:
            self._channels = channels

        @get("/news")
        async def news(self) -> EventStream:
            return EventStream(self._channels.stream("news"))

    @module(controllers=[Feed], imports=[ChannelsModule.for_root()])
    class FeedModule: ...

    app = LaurenFactory.create(FeedModule, stream_shutdown=StreamShutdown(spread=0.3))
    async with streaming(app, "/news", "/news") as requests:
        stopping = asyncio.create_task(app.shutdown())
        await asyncio.sleep(0.05)
        assert sorted(request.response_complete for request in requests) == [False, True]
        await stopping

    assert all(request.response_complete for request in requests)


# -- Options -------------------------------------------------------------------


@pytest.mark.parametrize(
    ("field", "value"), [("grace", -1), ("grace", None), ("spread", math.nan), ("spread", True)]
)
def test_invalid_values_are_refused(field: str, value: Any) -> None:
    with pytest.raises(DecoratorUsageError, match=rf"StreamShutdown\.{field}"):
        StreamShutdown(**{field: value})


def test_event_streams_is_end_or_finish() -> None:
    with pytest.raises(DecoratorUsageError, match=r"StreamShutdown\.event_streams"):
        StreamShutdown(event_streams="later")


async def test_the_route_option_is_checked_and_reflected() -> None:
    with pytest.raises(DecoratorUsageError, match="on_shutdown must be 'end' or 'finish'") as caught:

        @get("/", on_shutdown="now")
        async def handler() -> None: ...

    assert caught.value.detail["reason"] == "invalid_on_shutdown"
    declared = {route.full_path: route.on_shutdown for route in reflect_routes(Streams)}
    app = LaurenFactory.create(AppModule)
    await app.startup()
    compiled = {route.full_path: route.on_shutdown for route in get_all_routes(app)}
    await app.shutdown()
    assert declared["/typed/answer"] == compiled["/typed/answer"] == "finish"
    assert declared["/feed"] is compiled["/feed"] is None


def test_the_factory_wants_a_stream_shutdown() -> None:
    with pytest.raises(StartupError, match="must be a StreamShutdown, got dict"):
        LaurenFactory.create(AppModule, stream_shutdown={"grace": 1})  # type: ignore[arg-type]


@pytest.mark.parametrize("build", [EventStream, Response.stream])
def test_on_shutdown_is_end_or_finish(build: Any) -> None:
    with pytest.raises(ValueError, match="'end' or 'finish'"):
        build(feed(), on_shutdown="now")
