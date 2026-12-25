"""Bounded per-connection delivery (private module).

A publisher appends to each member's :class:`Outbox`; a short-lived writer task
per connection with something to send does the writing. On Python 3.12+ the
writer's first step runs inside ``put``, so a frame the server takes at once
needs no turn of the event loop. A slow client costs its own buffer, never the
publisher or the other members, and an idle connection holds no task.
"""

from __future__ import annotations

import asyncio
import contextvars
import logging
from collections import deque
from collections.abc import Callable, Coroutine
from typing import Any

from .._eager import start_task
from .._wsproto import Frame
from ..websockets import WebSocket

logger = logging.getLogger("lauren")

#: WebSocket close code "try again later".
CLOSE_SLOW_CONSUMER = 1013
_SLOW = "slow consumer"


def spawn_detached(coro: Coroutine[Any, Any, None]) -> asyncio.Task[None]:
    """A task that does not inherit the publisher's context (its request, its trace)."""
    return asyncio.get_running_loop().create_task(coro, context=contextvars.Context())


class Outbox:
    """Frames waiting for one WebSocket: at most ``size``, oldest first.

    ``policy`` decides what a full buffer means: ``"drop_oldest"`` discards the
    oldest frame and tells the client how many it lost (``lagged(count)`` builds
    that frame), ``"close"`` closes the connection with 1013. A single frame the
    peer does not take within ``send_timeout`` seconds closes it in both cases.
    Frames queued before the handshake completes are sent after ``accept()``.
    """

    __slots__ = (
        "_ws",
        "size",
        "_close_on_overflow",
        "_timeout",
        "_lagged",
        "_frames",
        "_dropped",
        "_warned",
        "_task",
        "_closed",
        "_deadline",
        "_watchdog",
        "_expired",
    )

    def __init__(
        self,
        ws: WebSocket,
        *,
        size: int,
        policy: str,
        send_timeout: float,
        lagged: Callable[[int], Frame],
    ) -> None:
        self._ws = ws
        self.size = size
        self._close_on_overflow = policy == "close"
        self._timeout = send_timeout
        self._lagged = lagged
        self._frames: deque[Frame] = deque()
        self._dropped = 0
        self._warned = False
        self._task: asyncio.Task[None] | None = None
        self._closed = False
        #: When the frame being written must have been taken (loop time); ``None`` between frames.
        self._deadline: float | None = None
        #: One timer serves every frame: it checks the current deadline when it fires.
        self._watchdog: asyncio.TimerHandle | None = None
        #: The watchdog cancelled the writer.
        self._expired = False

    def __len__(self) -> int:
        return len(self._frames)

    def put(self, frame: Frame) -> bool:
        """Queue ``frame``; ``False`` when the connection takes no more frames."""
        if self._closed:
            return False
        if self._ws.connection_state == WebSocket.STATE_CLOSED:
            recovery = self._ws._recovery
            if recovery is None or not recovery.away:
                return False
            # Queued for :meth:`hand_over`: the client may come back for it.
        if len(self._frames) >= self.size:
            if self._close_on_overflow:
                self._fail()
                return False
            if not self._warned:
                self._warned = True
                logger.warning(
                    "channels: connection %s is a slow consumer; dropping its oldest messages",
                    self._ws.connection_id,
                )
            self._frames.popleft()
            self._dropped += 1
        self._frames.append(frame)
        if self._task is None and self._ws.connected:
            self._started(start_task(self._drain(), context=contextvars.Context()))
        return True

    def kick(self) -> None:
        """Start the writer when there is something to write and the socket is open.

        Called by ``accept()``: what waited for the handshake goes out after the
        caller's own next sends, so this writer does not start at once.
        """
        if self._task is None and self._frames and not self._closed and self._ws.connected:
            self._started(spawn_detached(self._drain()))

    def _started(self, task: asyncio.Task[None]) -> None:
        # A writer that already ran set ``_task`` itself, and cleared it if it is done.
        if self._task is None and not task.done():
            self._task = task

    async def _drain(self) -> None:
        # Set here too: a frame put while an eager writer is in its first step must only be queued.
        self._task = writer = asyncio.current_task()
        try:
            while self._frames and self._ws.connected:
                if self._dropped:
                    frame, self._dropped = self._lagged(self._dropped), 0
                else:
                    frame = self._frames.popleft()
                await self._send(frame)
        except TimeoutError:
            self._stop()
            logger.warning(
                "channels: closing connection %s: a frame was not taken within %.1fs",
                self._ws.connection_id,
                self._timeout,
            )
            await self._ws._abort(CLOSE_SLOW_CONSUMER, _SLOW)
        except Exception as exc:  # the socket went away; the frame loop reports the disconnect
            logger.debug("channels: delivery to %s stopped: %r", self._ws.connection_id, exc)
            self._stop()
        finally:
            if self._task is writer:  # ``_fail`` may have replaced it
                self._task = None

    async def _send(self, frame: Frame) -> None:
        """``asyncio.timeout(send_timeout)`` around the send, without a timer per frame.

        Nearly every frame is taken at once, so the timer of an earlier frame is left
        running and moved on when it fires, instead of being cancelled and set again.
        """
        loop = asyncio.get_running_loop()
        self._deadline = loop.time() + self._timeout
        if self._watchdog is None:
            self._watchdog = loop.call_at(self._deadline, self._check_deadline)
        try:
            await self._ws.send_frame(frame)
        except asyncio.CancelledError as exc:
            if self._end_send():
                raise TimeoutError from exc
            raise
        finally:
            self._end_send()

    def _check_deadline(self) -> None:
        """The watchdog fired: cancel a writer past its deadline, else look again when it is due."""
        self._watchdog = None
        if self._deadline is None:
            return  # idle: the next frame starts a new timer
        loop = asyncio.get_running_loop()
        if loop.time() < self._deadline:
            self._watchdog = loop.call_at(self._deadline, self._check_deadline)
        elif self._task is not None:
            self._expired = True
            self._task.cancel()

    def _end_send(self) -> bool:
        """The frame is done with; ``True`` when only the watchdog cancelled it."""
        self._deadline = None
        if not self._expired:
            return False
        self._expired = False
        task = asyncio.current_task()
        return task is not None and task.uncancel() == 0

    def _stop(self) -> None:
        """Take no more frames; whoever calls this ends the writer itself."""
        self._closed = True
        self._frames.clear()
        self._deadline = None
        if self._watchdog is not None:
            self._watchdog.cancel()
            self._watchdog = None

    def _fail(self) -> None:
        self._stop()
        logger.warning(
            "channels: closing connection %s: slow consumer (%d messages behind)",
            self._ws.connection_id,
            self.size,
        )
        self._task = spawn_detached(self._shut(self._task))

    async def _shut(self, writer: asyncio.Task[None] | None) -> None:
        if writer is not None:
            writer.cancel()  # it may hold the send lock
            await asyncio.wait({writer})
        await self._ws._abort(CLOSE_SLOW_CONSUMER, _SLOW)

    async def hand_over(self) -> list[Frame] | None:
        """Close, and return what was not written; ``None`` when messages were lost.

        For a connection whose client may come back. The caller must take over the
        connection's topics before it awaits anything.
        """
        task = self._task
        if task is not None:
            await asyncio.wait({task}, timeout=1.0)  # it still has to number the frame it holds
            if not task.done():
                await self.aclose()
        if self._closed:
            return None
        frames = list(self._frames)
        if self._dropped:
            frames.insert(0, self._lagged(self._dropped))
        self._stop()
        return frames

    async def aclose(self) -> None:
        """Discard what is queued and stop writing."""
        self._stop()
        task = self._task
        if task is not None and task is not asyncio.current_task():
            task.cancel()
            await asyncio.wait({task}, timeout=1.0)
