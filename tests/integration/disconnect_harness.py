"""A raw ASGI driver that behaves like uvicorn under HTTP spec 2.3.

The disconnect tests need a ``receive()`` that blocks after the request body
until the *test* decides the client leaves, and a ``send()`` that silently drops
data afterwards (spec 2.3 never raises, and servers never cancel the app). The
harness records what the app sent, what the server would have dropped, and how
often the app called ``receive()``. Nothing here depends on wall-clock time: the
disconnect is triggered by an event (``harness.disconnect()``) or by the
number of body chunks the app has sent (``disconnect_after_chunks=``).
"""

from __future__ import annotations

import asyncio
from typing import Any, Awaitable, Callable


class Harness:
    def __init__(
        self,
        app: Callable[..., Awaitable[None]],
        method: str = "GET",
        path: str = "/",
        *,
        body: bytes | list[bytes] = b"",
        content_length: bool = True,
        headers: list[tuple[bytes, bytes]] | None = None,
        disconnect_after_chunks: int | None = None,
        spec_version: str = "2.3",
        truncate_body_after: int | None = None,
    ) -> None:
        self.app = app
        self.chunks: list[bytes] = [body] if isinstance(body, bytes) else list(body)
        self.sent: list[dict[str, Any]] = []
        #: Messages the app sent after the client left (a spec 2.3 server drops them).
        self.dropped: list[dict[str, Any]] = []
        self.receive_calls = 0
        self.disconnect_after_chunks = disconnect_after_chunks
        #: Deliver this many body chunks, then ``http.disconnect`` instead of the rest.
        self.truncate_body_after = truncate_body_after
        self.body_chunks_sent = 0
        self._next_chunk = 0
        self._wake = asyncio.Event()
        self.gone = False
        self.response_complete = False
        headers = list(headers or [])
        # Real clients (browsers, httpx, requests) send ``Content-Length: 0`` for a body-less POST.
        if content_length and (any(self.chunks) or method in ("POST", "PUT", "PATCH")):
            headers.append((b"content-length", str(sum(map(len, self.chunks))).encode()))
        self.scope: dict[str, Any] = {
            "type": "http",
            "asgi": {"version": "3.0", "spec_version": spec_version},
            "http_version": "1.1",
            "method": method,
            "scheme": "http",
            "path": path,
            "raw_path": path.encode(),
            "query_string": b"",
            "root_path": "",
            "headers": [(b"host", b"testserver"), *headers],
            "client": ("127.0.0.1", 50000),
            "server": ("127.0.0.1", 8000),
        }
        self.task: asyncio.Task[None] | None = None

    # -- the server side -----------------------------------------------------

    def disconnect(self) -> None:
        """The client goes away: wake a blocked ``receive()``; later sends are dropped."""
        self.gone = True
        self._wake.set()

    async def receive(self) -> dict[str, Any]:
        self.receive_calls += 1
        if self.gone:
            return {"type": "http.disconnect"}
        if self._next_chunk < max(len(self.chunks), 1):
            if self.truncate_body_after is not None and self._next_chunk >= self.truncate_body_after:
                self.disconnect()
                return {"type": "http.disconnect"}
            data = self.chunks[self._next_chunk] if self.chunks else b""
            self._next_chunk += 1
            more = self._next_chunk < len(self.chunks)
            return {"type": "http.request", "body": data, "more_body": more}
        await self._wake.wait()
        return {"type": "http.disconnect"}

    async def send(self, message: dict[str, Any]) -> None:
        if self.gone:
            self.dropped.append(message)
            await asyncio.sleep(0)  # spec 2.3: send() on a closed connection returns
            return
        self.sent.append(message)
        if message["type"] == "http.response.body":
            self.body_chunks_sent += 1
            if not message.get("more_body", False):
                self.response_complete = True
                self._wake.set()  # uvicorn answers receive() with http.disconnect now
            if (
                self.disconnect_after_chunks is not None
                and self.body_chunks_sent >= self.disconnect_after_chunks
            ):
                self.disconnect()

    # -- running -------------------------------------------------------------

    def start(self) -> "Harness":
        self.task = asyncio.get_running_loop().create_task(self.app(self.scope, self.receive, self.send))
        return self

    async def run(self) -> "Harness":
        """Run the request to completion (the app returns; a spec 2.3 server would then close)."""
        self.start()
        assert self.task is not None
        await asyncio.wait_for(self.task, timeout=10)
        return self

    async def ticks(self, n: int = 20) -> None:
        """Let the event loop run ``n`` iterations (no wall-clock sleeping)."""
        for _ in range(n):
            await asyncio.sleep(0)

    @property
    def status(self) -> int | None:
        for message in self.sent:
            if message["type"] == "http.response.start":
                return int(message["status"])
        return None

    @property
    def body(self) -> bytes:
        return b"".join(m.get("body", b"") for m in self.sent if m["type"] == "http.response.body")
