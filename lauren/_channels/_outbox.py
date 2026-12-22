"""Bounded per-connection delivery (private module).

A publisher only appends to each member's :class:`Outbox`; a short-lived task
per connection with something to send does the writing. A slow client costs its
own buffer, never the publisher or the other members.
"""

from __future__ import annotations

import asyncio
import contextvars
import logging
from collections import deque
from collections.abc import Callable, Coroutine
from typing import Any

from ..websockets import WebSocket

logger = logging.getLogger("lauren")

#: WebSocket close code "try again later".
CLOSE_SLOW_CONSUMER = 1013
_SLOW = "slow consumer"

Frame = str | bytes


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
        "_size",
        "_close_on_overflow",
        "_timeout",
        "_lagged",
        "_frames",
        "_dropped",
        "_warned",
        "_task",
        "_closed",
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
        self._size = size
        self._close_on_overflow = policy == "close"
        self._timeout = send_timeout
        self._lagged = lagged
        self._frames: deque[Frame] = deque()
        self._dropped = 0
        self._warned = False
        self._task: asyncio.Task[None] | None = None
        self._closed = False

    def __len__(self) -> int:
        return len(self._frames)

    def put(self, frame: Frame) -> bool:
        """Queue ``frame``; ``False`` when the connection takes no more frames."""
        if self._closed or self._ws.connection_state == WebSocket.STATE_CLOSED:
            return False
        if len(self._frames) >= self._size:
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
        self.kick()
        return True

    def kick(self) -> None:
        """Start the writer when there is something to write and the socket is open."""
        if self._task is None and self._frames and not self._closed and self._ws.connected:
            self._task = spawn_detached(self._drain())

    async def _drain(self) -> None:
        try:
            while self._frames and self._ws.connected:
                if self._dropped:
                    frame, self._dropped = self._lagged(self._dropped), 0
                else:
                    frame = self._frames.popleft()
                async with asyncio.timeout(self._timeout):
                    await self._ws.send_frame(frame)
        except TimeoutError:
            self._closed = True
            self._frames.clear()
            logger.warning(
                "channels: closing connection %s: a frame was not taken within %.1fs",
                self._ws.connection_id,
                self._timeout,
            )
            await self._ws._abort(CLOSE_SLOW_CONSUMER, _SLOW)
        except Exception as exc:  # the socket went away; the frame loop reports the disconnect
            logger.debug("channels: delivery to %s stopped: %r", self._ws.connection_id, exc)
            self._closed = True
            self._frames.clear()
        finally:
            if self._task is asyncio.current_task():  # ``_fail`` may have replaced it
                self._task = None

    def _fail(self) -> None:
        self._closed = True
        self._frames.clear()
        logger.warning(
            "channels: closing connection %s: slow consumer (%d messages behind)",
            self._ws.connection_id,
            self._size,
        )
        self._task = spawn_detached(self._shut(self._task))

    async def _shut(self, writer: asyncio.Task[None] | None) -> None:
        if writer is not None:
            writer.cancel()  # it may hold the send lock
            await asyncio.wait({writer})
        await self._ws._abort(CLOSE_SLOW_CONSUMER, _SLOW)

    async def aclose(self) -> None:
        """Discard what is queued and stop writing."""
        self._closed = True
        self._frames.clear()
        task = self._task
        if task is not None and task is not asyncio.current_task():
            task.cancel()
            await asyncio.wait({task}, timeout=1.0)
