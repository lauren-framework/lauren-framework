"""How an app's endless responses end when it stops: :class:`StreamShutdown` and the per-app registry.

Any stream may finish within ``drain_timeout`` unless the app, its route or the response says
``"end"``, or the framework knows it to be endless (``channels.stream()``). One that ends is
registered here while it is sent (``send_stream`` in ``_asgi/_lifetime.py``), and while a
``StreamingResponse[T]`` route waits for its first item. ``LaurenApp.close_connections()``
(called by ``shutdown()``) ends it.
"""

from __future__ import annotations

import asyncio
import logging
from collections.abc import AsyncIterator, Callable, Iterator
from contextlib import contextmanager
from contextvars import ContextVar
from dataclasses import dataclass
from typing import Any, Protocol
from weakref import WeakKeyDictionary

from ._ws_shutdown import CANCEL_WAIT, check_seconds, fit, paced
from .exceptions import DecoratorUsageError

#: What ``on_shutdown=`` and ``StreamShutdown(event_streams=)`` accept.
CHOICES = ("end", "finish")
#: :meth:`OpenStreams.first` found no item.
NO_ITEM: Any = object()
#: ``True`` in the context that sends a response whose ``on_shutdown="finish"`` was chosen: the
#: ``channels.stream()`` its producer reads is then not ended either.
FINISHES: ContextVar[bool] = ContextVar("lauren_stream_finishes", default=False)
#: A task that only fetches the next item of a stream -> the task that sends the stream.
_FETCHERS: WeakKeyDictionary[asyncio.Task[Any], asyncio.Task[Any]] = WeakKeyDictionary()


class _Streaming(Protocol):
    """What this module needs of a ``Response`` (importing it, even for typing, would be a cycle)."""

    _on_shutdown: str | None
    _endless: bool

    @property
    def headers(self) -> Any: ...


@dataclass(frozen=True)
class StreamShutdown:
    """How open event streams end when the app shuts down (``stream_shutdown=``).

    * ``grace`` — seconds each stream has, from the moment it is told to end, to
      close its producer and send the final chunk. Its task is cancelled afterwards.
    * ``spread`` — tell the streams one after the other over this many seconds
      instead of all at once, so that the clients do not all reconnect together.
    * ``event_streams`` — ``"finish"`` (default) or ``"end"``: what happens to a
      ``text/event-stream`` response when neither the response nor its route says so
      with ``on_shutdown=``. ``"finish"`` lets it run on until ``drain_timeout`` and
      then cuts it off. ``"end"`` suits an app whose event streams are endless feeds;
      one that would have finished by itself, such as a generated answer, is truncated,
      and its client sees a normal end. A ``channels.stream()`` is known to be endless:
      it ends whatever this says.
    """

    grace: float = 5.0
    spread: float = 0.0
    event_streams: str = "finish"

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
        #: In debug mode, the routes :meth:`hint` has reported; ``None`` otherwise.
        self.hinted: set[str] | None = None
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

    def ends(self, choice: str | None, *, event_stream: bool, endless: bool) -> bool:
        """Whether a stream is told to end, rather than given time to finish."""
        if choice is not None:
            return choice == "end"
        return endless or (event_stream and self.policy.event_streams == "end")

    def ends_response(self, response: _Streaming) -> bool:
        """:meth:`ends` for a streaming ``response``.

        A body with a ``Content-Length`` always finishes: cut short, it would be a broken download.
        """
        ends = self.ends(
            response._on_shutdown, event_stream=_is_event_stream(response), endless=response._endless
        )
        return ends and response.headers.get("content-length") is None

    def hint(self, route: str, response: _Streaming) -> None:
        """The request of a streaming ``response`` was cancelled: name the option, in debug mode."""
        if self.hinted is None or not self.closing or route in self.hinted:
            return
        if response._on_shutdown is None and not response._endless and _is_event_stream(response):
            self.hinted.add(route)
            logging.getLogger("lauren").warning(
                "the event stream of %s held up the shutdown and was cut off. If it never ends by itself, "
                'give the route on_shutdown="end"; if it does, "finish" and a longer drain_timeout',
                route,
            )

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

    async def close_all(
        self,
        *,
        timeout: float | None = None,
        caller: asyncio.Task[Any] | None = None,
        told: Callable[[], None],
    ) -> None:
        """End every stream and wait for them, at most ``timeout`` seconds in all.

        The stream whose producer runs in the task ``caller`` is left out: it would have to
        wait for itself. ``told`` is called once the last stream was told to end.
        """
        self.closing = True
        grace, spread = fit(self.policy.grace, self.policy.spread, timeout)
        me = _FETCHERS.get(caller, caller) if caller is not None else None
        waits = []
        async for stream in paced([s for s in self._open if me is None or s._task is not me], spread):
            if stream in self._open:
                stream.end()
                waits.append(asyncio.ensure_future(stream.wait(grace)))
        told()
        if waits:
            await asyncio.gather(*waits)


def _is_event_stream(response: _Streaming) -> bool:
    return (response.headers.get("content-type") or "").startswith("text/event-stream")


@contextmanager
def finishing(choice: str | None) -> Iterator[None]:
    """Run the producer of a stream with this ``on_shutdown=``; see :data:`FINISHES`."""
    if choice != "finish":
        yield
        return
    token = FINISHES.set(True)
    try:
        yield
    finally:
        FINISHES.reset(token)


def fetching(task: asyncio.Task[Any]) -> asyncio.Task[Any]:
    """Note that ``task`` fetches an item for the current task, which sends the stream."""
    sender = asyncio.current_task()
    if sender is not None:
        _FETCHERS[task] = sender
    return task


def log_failed_cleanup() -> None:
    """Report the exception of a producer that failed when it was interrupted."""
    logging.getLogger("lauren").exception("a stream failed while it was ended for the shutdown")


__all__ = [
    "CHOICES",
    "FINISHES",
    "NO_ITEM",
    "OpenStream",
    "OpenStreams",
    "StreamShutdown",
    "fetching",
    "finishing",
    "log_failed_cleanup",
]
