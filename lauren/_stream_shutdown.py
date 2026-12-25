"""How an app's endless responses end when it stops: :class:`StreamShutdown` and the per-app registry.

A response that announces its length, or that is not server-sent events, is a download: it is
left alone and may finish within ``drain_timeout``. An event stream may never finish. It is
registered here while it is sent (``send_stream`` in ``_asgi/_lifetime.py``), and while a
``StreamingResponse[T]`` route waits for its first item. ``LaurenApp.close_connections()``
(called by ``shutdown()``) ends it.
"""

from __future__ import annotations

import asyncio
import logging
from collections.abc import AsyncIterator, Callable
from dataclasses import dataclass
from typing import Any, Protocol

from ._ws_shutdown import CANCEL_WAIT, check_seconds, fit, paced
from .exceptions import DecoratorUsageError

#: What ``on_shutdown=`` and ``StreamShutdown(event_streams=)`` accept.
CHOICES = ("end", "finish")
#: :meth:`OpenStreams.first` found no item.
NO_ITEM: Any = object()


class _Streaming(Protocol):
    """What this module needs of a ``Response`` (importing it, even for typing, would be a cycle)."""

    _on_shutdown: str | None

    @property
    def headers(self) -> Any: ...


@dataclass(frozen=True)
class StreamShutdown:
    """How open event streams end when the app shuts down (``stream_shutdown=``).

    * ``grace`` — seconds each stream has, from the moment it is told to end, to
      close its producer and send the final chunk. Its task is cancelled afterwards.
    * ``spread`` — tell the streams one after the other over this many seconds
      instead of all at once, so that the clients do not all reconnect together.
    * ``event_streams`` — ``"end"`` (default) or ``"finish"``: what happens to a
      ``text/event-stream`` response when neither the response nor its route says so
      with ``on_shutdown=``. Ending one that would have finished by itself, such as
      a generated answer, truncates it, and the client sees a normal end. Choose
      ``"finish"`` when that is what the app mostly streams.
    """

    grace: float = 5.0
    spread: float = 0.0
    event_streams: str = "end"

    def __post_init__(self) -> None:
        if self.event_streams not in CHOICES:
            raise DecoratorUsageError(
                f"StreamShutdown.event_streams must be 'end' or 'finish', got {self.event_streams!r}",
                detail={"decorator": "StreamShutdown", "field": "event_streams"},
            )
        for name in ("grace", "spread"):
            check_seconds("StreamShutdown", name, getattr(self, name))


class OpenStream:
    """One event stream being sent; :meth:`end` ends it, between two chunks."""

    __slots__ = ("ended", "waiting", "_task", "_cancelling", "_done")

    def __init__(self) -> None:
        self.ended = False
        #: ``True`` while the producer is asked for a chunk, ``False`` while one is sent.
        self.waiting = False
        self._task: asyncio.Task[Any] | None = asyncio.current_task()
        #: ``task.cancelling()`` before :meth:`end` cancelled the producer, until that is absorbed.
        self._cancelling: int | None = None
        self._done = asyncio.Event()

    def end(self) -> None:
        """Interrupt the producer if it is waiting; a chunk being sent goes out whole."""
        if self.ended:
            return
        self.ended = True
        if self.waiting and self._task is not None:
            # One ``CancelledError``, not an anyio scope: the producer's cleanup may then ``await``.
            self._cancelling = self._task.cancelling()
            self._task.cancel()

    def absorb(self) -> bool:
        """Take back the cancellation :meth:`end` made; ``False`` when somebody else cancelled too."""
        before, self._cancelling = self._cancelling, None
        if before is None or self._task is None:
            return False
        return self._task.uncancel() <= before

    def finished(self) -> None:
        self._done.set()

    async def wait(self, grace: float) -> None:
        """Wait until the stream has ended; cancel its request after ``grace`` seconds."""
        try:
            async with asyncio.timeout(grace):
                await self._done.wait()
        except TimeoutError:
            if self._task is None:
                return
            self._task.cancel()
            try:
                async with asyncio.timeout(CANCEL_WAIT):
                    await self._done.wait()
            except TimeoutError:
                pass  # it ignores its cancellation; ``drain_timeout`` still bounds the request


class OpenStreams:
    """The event streams one app is sending."""

    def __init__(self) -> None:
        self.policy = StreamShutdown()
        #: Set from the start of :meth:`close_all` until the app has stopped: a new stream ends at once.
        self.closing = False
        self._open: set[OpenStream] = set()

    def __len__(self) -> int:
        return len(self._open)

    def add(self) -> OpenStream:
        stream = OpenStream()
        stream.ended = self.closing
        self._open.add(stream)
        return stream

    def discard(self, stream: OpenStream) -> None:
        self._open.discard(stream)
        stream.finished()

    def ends(self, choice: str | None, event_stream: bool) -> bool:
        """Whether a stream is told to end, rather than given time to finish."""
        if choice is None:
            choice = self.policy.event_streams if event_stream else "finish"
        return choice == "end"

    def ends_response(self, response: _Streaming) -> bool:
        """:meth:`ends` for a streaming ``response``: its ``on_shutdown=``, else its media type.

        A body with a ``Content-Length`` always finishes: cut short, it would be a broken download.
        """
        headers = response.headers
        event_stream = (headers.get("content-type") or "").startswith("text/event-stream")
        return self.ends(response._on_shutdown, event_stream) and headers.get("content-length") is None

    async def first(self, iterator: AsyncIterator[Any]) -> Any:
        """The first item of a stream whose response has not started, or :data:`NO_ITEM`.

        There is none when the stream is empty or was told to end meanwhile.
        """
        opened = self.add()
        try:
            if opened.ended:
                return NO_ITEM
            opened.waiting = True
            try:
                item = await iterator.__anext__()
            except StopAsyncIteration:
                item = NO_ITEM
            except asyncio.CancelledError:
                if not opened.absorb():
                    raise
                return NO_ITEM
            except Exception:
                if not opened.absorb():
                    raise
                log_failed_cleanup()
                return NO_ITEM
            opened.absorb()
            return item
        finally:
            opened.waiting = False
            self.discard(opened)

    async def close_all(self, *, timeout: float | None = None, told: Callable[[], None]) -> None:
        """End every stream and wait for them, at most ``timeout`` seconds in all.

        ``told`` is called once the last stream was told to end.
        """
        self.closing = True
        grace, spread = fit(self.policy.grace, self.policy.spread, timeout)
        waits = []
        async for stream in paced(list(self._open), spread):
            if stream in self._open:
                stream.end()
                waits.append(asyncio.ensure_future(stream.wait(grace)))
        told()
        if waits:
            await asyncio.gather(*waits)


def log_failed_cleanup() -> None:
    """Report the exception of a producer that failed when it was interrupted."""
    logging.getLogger("lauren").exception("a stream failed while it was ended for the shutdown")


__all__ = ["CHOICES", "NO_ITEM", "OpenStream", "OpenStreams", "StreamShutdown", "log_failed_cleanup"]
