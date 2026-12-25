"""How an app's endless responses end when it stops: :class:`StreamShutdown` and the per-app registry.

A response that announces its length, or that is not server-sent events, is a download: it is
left alone and may finish within ``drain_timeout``. An event stream would never finish. It is
registered here while it is sent (``send_stream`` in ``_asgi/_lifetime.py``), and
``LaurenApp.close_connections()`` (called by ``shutdown()``) ends it.
"""

from __future__ import annotations

import asyncio
from collections.abc import Callable
from dataclasses import dataclass
from typing import TYPE_CHECKING, Any

from ._ws_shutdown import CANCEL_WAIT, check_seconds, fit, paced

if TYPE_CHECKING:
    from .types import Response


@dataclass(frozen=True)
class StreamShutdown:
    """How open event streams end when the app shuts down (``stream_shutdown=``).

    * ``grace`` — seconds each stream has, from the moment it is told to end, to
      close its producer and send the final chunk. Its task is cancelled afterwards.
    * ``spread`` — tell the streams one after the other over this many seconds
      instead of all at once, so that the clients do not all reconnect together.
    """

    grace: float = 5.0
    spread: float = 0.0

    def __post_init__(self) -> None:
        for name in ("grace", "spread"):
            check_seconds("StreamShutdown", name, getattr(self, name))


def ends_at_shutdown(response: Response) -> bool:
    """Whether a streaming ``response`` is told to end, rather than given time to finish.

    ``on_shutdown=`` of the response decides, else its media type. A body with a
    ``Content-Length`` always finishes: cut short, it would be a broken download.
    """
    headers = response.headers
    choice = response._on_shutdown
    if choice is None:
        choice = "end" if (headers.get("content-type") or "").startswith("text/event-stream") else "finish"
    return choice == "end" and headers.get("content-length") is None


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


__all__ = ["OpenStream", "OpenStreams", "StreamShutdown", "ends_at_shutdown"]
