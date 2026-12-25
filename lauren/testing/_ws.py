"""In-process WebSocket test sessions (async API).

:class:`WsTestClient` / :class:`WebSocketTestSession` drive a WebSocket
connection through the ASGI protocol in the caller's event loop.
:meth:`lauren.testing.TestClient.websocket_connect` wraps the same session in
a synchronous API running on the client's own loop.
"""

from __future__ import annotations

import asyncio
import contextlib
import itertools
import json as jsonlib
from collections import deque
from typing import Any, Callable, Iterable, Iterator, Mapping

from .._ws_runtime import TEST_SESSION_KEY
from ._transport import asgi_paths


class WsReplyError(Exception):
    """A reply with ``ok: false`` — raised by :meth:`WebSocketTestSession.request`.

    ``error`` is the reply's error object (``{"code", "message", "detail"}``),
    ``frame`` the whole reply frame, ``event`` / ``ref`` the request it answers.
    """

    def __init__(self, event: str, ref: Any, frame: dict[str, Any]) -> None:
        self.event = event
        self.ref = ref
        self.frame = frame
        self.error: dict[str, Any] = dict(frame.get("error") or {})
        self.code: str | None = self.error.get("code")
        super().__init__(f"{event!r} (ref={ref!r}) failed: {self.code}: {self.error.get('message', '')}")


# ---------------------------------------------------------------------------
# WebSocket test client
# ---------------------------------------------------------------------------


class WebSocketTestSession:
    """In-process ASGI WebSocket session.

    The session drives a :class:`~lauren.LaurenApp` through the ASGI
    WebSocket protocol using two :class:`asyncio.Queue` instances as the
    client/server message channels — no sockets, no server, no timing
    flakiness. The public surface mirrors a tiny subset of the httpx /
    starlette clients.

    Typical usage::

        client = WsTestClient(app)
        async with client.connect("/chat/42") as ws:
            await ws.send_json({"event": "chat.send", "data": {"text": "hi"}})
            reply = await ws.receive_json()

    The session context manager guarantees the server task is awaited
    after the block exits, so any unhandled server-side exception
    propagates into the test harness.
    """

    __test__ = False  # pytest: not a test class

    #: Seconds ``request`` / ``expect_event`` wait by default (``timeout=`` of the client).
    _timeout: float = 2.0
    #: The connection was cut by the server (see ``_cut``); the app cannot send any more.
    _server_gone: bool = False
    #: The task currently reading the next server message into the inbox (see ``_advance``).
    _puller: asyncio.Future[None] | None = None

    def __init__(
        self,
        app: Any,
        path: str,
        *,
        headers: Mapping[str, str] | Iterable[tuple[str, str]] | None = None,
        subprotocols: Iterable[str] | None = None,
        query_string: str = "",
        server_timeout: float = 2.0,
        scheme: str = "ws",
        server: tuple[str, int] = ("testserver", 80),
        client: tuple[str, int] | None = ("127.0.0.1", 12345),
        timeout: float | None = None,
    ) -> None:
        self._app = app
        self._path = path
        self._query_string = query_string
        #: Seconds the session waits for the server coroutine to finish on exit.
        self._server_timeout = server_timeout
        #: Default seconds ``request`` / ``expect_event`` wait for their frame.
        self._timeout = server_timeout if timeout is None else timeout
        self._refs = itertools.count(1)
        self._scheme = scheme
        self._server = server
        self._client = client
        if headers is None:
            items: list[tuple[bytes, bytes]] = []
        elif isinstance(headers, Mapping):
            items = [(k.encode("latin-1"), str(v).encode("latin-1")) for k, v in headers.items()]
        else:
            items = [(k.encode("latin-1"), str(v).encode("latin-1")) for k, v in headers]
        self._headers = items
        self._subprotocols = tuple(subprotocols or ())
        # Queues: client → server and server → client. Using
        # ``asyncio.Queue`` means we get back-pressure for free and
        # avoid the race conditions a list+event pair would introduce.
        self._to_server: asyncio.Queue[dict[str, Any]] = asyncio.Queue()
        self._to_client: asyncio.Queue[dict[str, Any]] = asyncio.Queue()
        self._server_task: asyncio.Task[None] | None = None
        # State flags — the client side tracks accept / close so API
        # misuse produces clear errors rather than silent hangs.
        self._accepted = False
        self._closed = False
        self.close_code: int | None = None
        self.close_reason: str = ""
        self.accepted_subprotocol: str | None = None

    async def __aenter__(self) -> "WebSocketTestSession":
        scope: dict[str, Any] = {
            "type": "websocket",
            "asgi": {"version": "3.0"},
            "http_version": "1.1",
            "scheme": getattr(self, "_scheme", "ws"),
            "path": asgi_paths(self._path)[0],
            "raw_path": asgi_paths(self._path)[1],
            "query_string": self._query_string.encode("latin-1"),
            "headers": self._headers,
            "client": getattr(self, "_client", ("127.0.0.1", 12345)),
            "server": getattr(self, "_server", ("testserver", 80)),
            "subprotocols": list(self._subprotocols),
            # Asks the runtime to validate outbound events declared with ``@emits``.
            TEST_SESSION_KEY: True,
        }

        async def receive() -> dict[str, Any]:
            return await self._to_server.get()

        async def send(msg: dict[str, Any]) -> None:
            if self._server_gone:
                raise OSError("the server has closed this WebSocket")
            await self._to_client.put(msg)

        # Kick off the server-side coroutine immediately. ASGI
        # expects the first message the server awaits to be
        # ``websocket.connect``.
        async def run_app() -> None:
            try:
                await self._app(scope, receive, send)
            finally:
                # Ensure the client never blocks on a dead server.
                await self._to_client.put({"type": "__server_exit__"})

        self._server_task = asyncio.create_task(run_app())
        # Send the opening ``websocket.connect`` message and wait for
        # either ``websocket.accept`` or ``websocket.close``.
        await self._to_server.put({"type": "websocket.connect"})
        msg = await self._to_client.get()
        if msg["type"] == "websocket.accept":
            self._accepted = True
            self.accepted_subprotocol = msg.get("subprotocol")
            return self
        if msg["type"] == "websocket.close":
            self._closed = True
            self.close_code = msg.get("code")
            self.close_reason = msg.get("reason", "")
            await self._wait_server()
            return self
        raise RuntimeError(f"unexpected first server message: {msg.get('type')!r}")

    async def __aexit__(self, exc_type, exc, tb) -> None:
        if self._puller is not None:
            self._puller.cancel()
        # Initiate a client-side close if the connection is still open
        # so the server loop unblocks and the server task can finish.
        if self._accepted and not self._closed:
            try:
                await self._to_server.put({"type": "websocket.disconnect", "code": 1000})
            except Exception:
                pass
        await self._wait_server()

    # -- Emission ---------------------------------------------------------

    async def send_text(self, text: str) -> None:
        self._require_open()
        await self._to_server.put({"type": "websocket.receive", "text": text, "bytes": None})

    async def send_bytes(self, data: bytes) -> None:
        self._require_open()
        await self._to_server.put({"type": "websocket.receive", "text": None, "bytes": data})

    async def send_json(self, payload: Any) -> None:
        await self.send_text(jsonlib.dumps(payload))

    async def send_event(self, event: str, data: Any = None, *, ref: str | int | None = None) -> None:
        """Send Lauren's ``{"event": ..., "data": ...}`` message envelope (with a ``ref`` when given)."""
        frame: dict[str, Any] = {"event": event, "data": data}
        if ref is not None:
            frame["ref"] = ref
        await self.send_json(frame)

    async def request(
        self,
        event: str,
        data: Any = None,
        *,
        ref: str | int | None = None,
        timeout: float | None = None,
    ) -> Any:
        """Send ``event`` with a fresh ``ref`` and return the ``data`` of its reply.

        Waits for the reply carrying that ``ref``; frames that arrive meanwhile
        stay buffered for later ``receive*`` calls. A reply with ``ok: false``
        raises :class:`WsReplyError`; no reply within ``timeout`` seconds (the
        client's ``timeout=`` by default) raises :class:`TimeoutError`.
        """
        ref = str(next(self._refs)) if ref is None else ref
        await self.send_event(event, data, ref=ref)

        def is_reply(frame: dict[str, Any]) -> bool:
            return frame.get("ref") == ref and "ok" in frame

        frame = await self._expect(is_reply, timeout, f"a reply to {event!r} (ref={ref!r})")
        if not frame["ok"]:
            raise WsReplyError(event, ref, frame)
        return frame.get("data")

    async def expect_event(self, event: str, *, timeout: float | None = None) -> Any:
        """Wait for the server push ``event`` and return its ``data``.

        Frames of other events are skipped but stay buffered, so a following
        ``receive*`` still sees them in order. No such push within ``timeout``
        seconds raises :class:`TimeoutError`.
        """

        def is_push(frame: dict[str, Any]) -> bool:
            return frame.get("event") == event and "ok" not in frame

        frame = await self._expect(is_push, timeout, f"the {event!r} event")
        return frame.get("data")

    async def cancel(self, ref: str | int) -> None:
        """Ask the server to cancel the in-flight frame ``ref`` (the ``$cancel`` control frame)."""
        await self.send_json({"event": "$cancel", "ref": ref})

    async def _expect(
        self, matches: Callable[[dict[str, Any]], bool], timeout: float | None, what: str
    ) -> dict[str, Any]:
        """Return the first buffered-or-incoming JSON frame ``matches`` accepts, leaving the rest buffered.

        Several waiters may look at once (a ``request`` running in the background
        while the test waits for events): they share one buffer and one reader.
        """
        limit = self._timeout if timeout is None else timeout

        async def scan() -> dict[str, Any]:
            while True:
                inbox = self._inbox()
                for index, candidate in enumerate(inbox):
                    frame = _json_frame(candidate)
                    if frame is not None and matches(frame):
                        del inbox[index]
                        return frame
                if self._closed:
                    raise RuntimeError(f"the connection closed before {what} arrived")
                await self._advance()

        try:
            return await asyncio.wait_for(scan(), limit)
        except asyncio.TimeoutError:
            raise TimeoutError(f"no WebSocket frame for {what} within {limit} seconds") from None

    # -- Reception --------------------------------------------------------

    async def receive(self) -> dict[str, Any]:
        """Pull the next raw server-to-client message.

        Handles ``websocket.close`` by marking the session closed and
        returning the message so callers who care about close codes can
        inspect them without catching exceptions. Further ``receive()``
        calls after a close raise :class:`RuntimeError`. Messages that
        ``request`` / ``expect_event`` skipped come first, in arrival order.
        """
        while True:
            inbox = self._inbox()
            if inbox:
                return inbox.popleft()
            if self._closed:
                raise RuntimeError("session is closed")
            await self._advance()

    def _inbox(self) -> deque[dict[str, Any]]:
        """Frames received while looking for another one, in arrival order."""
        if not hasattr(self, "_buffer"):
            self._buffer: deque[dict[str, Any]] = deque()
        return self._buffer

    async def _advance(self) -> None:
        """Wait until one more message is in the inbox; exactly one waiter reads the transport."""
        puller = self._puller
        if puller is None:
            puller = self._puller = asyncio.ensure_future(self._buffer_next())
            # A reader nobody waits for any more must not log "exception was never retrieved".
            puller.add_done_callback(lambda done: done.cancelled() or done.exception())
        await asyncio.shield(puller)

    async def _buffer_next(self) -> None:
        try:
            self._inbox().append(await self._pull())
        finally:
            self._puller = None

    async def _pull(self) -> dict[str, Any]:
        """Take the next message off the server queue, noting a close."""
        msg = await self._to_client.get()
        if msg["type"] == "websocket.close":
            self._closed = True
            self.close_code = msg.get("code")
            self.close_reason = msg.get("reason", "")
        elif msg["type"] == "__server_exit__":
            # The server task ended without sending ``close`` — treat as
            # an abnormal closure so the test fails fast instead of hanging.
            self._closed = True
            self.close_code = 1006
            raise RuntimeError("server coroutine exited without sending websocket.close")
        return msg

    async def receive_text(self) -> str:
        msg = await self.receive()
        if msg["type"] != "websocket.send":
            raise RuntimeError(f"expected websocket.send, got {msg.get('type')!r}")
        if msg.get("text") is None:
            raise RuntimeError("expected text frame, got bytes")
        return msg["text"]

    async def receive_bytes(self) -> bytes:
        msg = await self.receive()
        if msg["type"] != "websocket.send":
            raise RuntimeError(f"expected websocket.send, got {msg.get('type')!r}")
        if msg.get("bytes") is None:
            raise RuntimeError("expected binary frame, got text")
        return msg["bytes"]

    async def receive_json(self) -> Any:
        return jsonlib.loads(await self.receive_text())

    async def receive_event(self) -> dict[str, Any]:
        """Receive the next JSON frame — Lauren's ``{"event", "data"}`` envelope — as a dict."""
        frame = await self.receive_json()
        if not isinstance(frame, dict):
            raise RuntimeError(f"expected a JSON object frame, got {type(frame).__name__}")
        return frame

    # -- Termination ------------------------------------------------------

    async def close(self, code: int = 1000) -> None:
        if self._closed:
            return
        await self._to_server.put({"type": "websocket.disconnect", "code": code})
        await self._wait_server()

    def _cut(self, code: int) -> None:
        """Close the connection as a server does that does not ask the app."""
        if not self._server_gone:
            self._server_gone = True
            self._to_client.put_nowait({"type": "websocket.close", "code": code, "reason": ""})
            self._to_server.put_nowait({"type": "websocket.disconnect", "code": code})

    async def wait_closed(self, *, timeout: float | None = None) -> int | None:
        """Wait until the server closes the connection and return the close code.

        ``1006`` stands for a connection that ended without a close frame. Frames the
        server sent before can still be received. Raises :class:`TimeoutError` after
        ``timeout`` seconds (default: as :meth:`request`).
        """
        limit = self._timeout if timeout is None else timeout

        async def closed() -> None:
            while not self._closed:
                await self._advance()

        try:
            await asyncio.wait_for(closed(), limit)
        except asyncio.TimeoutError:
            raise TimeoutError(f"the server did not close the WebSocket within {limit} seconds") from None
        except RuntimeError:
            if not self._closed:
                raise  # otherwise it ended without a close frame: that is what 1006 says
        return self.close_code

    # -- Internal ---------------------------------------------------------

    def _require_open(self) -> None:
        if self._closed:
            raise RuntimeError("cannot send on a closed session")
        if not self._accepted:
            raise RuntimeError("cannot send before the server has accepted the connection")

    async def _wait_server(self) -> None:
        if self._server_task is None:
            return
        timeout = getattr(self, "_server_timeout", 2.0)
        try:
            # Bounded so a stuck gateway cannot deadlock the test forever
            # (``server_timeout=`` on ``WsTestClient.connect``).
            await asyncio.wait_for(self._server_task, timeout=timeout)
        except asyncio.CancelledError:
            me = asyncio.current_task()
            if not self._server_task.cancelled() or (me is not None and me.cancelling()):
                raise
            # A shutdown cancelled the connection, not this test.
        except asyncio.TimeoutError:
            # ``wait_for`` already cancelled the task; wait for it without
            # re-raising its CancelledError into the test.
            self._server_task.cancel()
            await asyncio.wait({self._server_task})
            raise RuntimeError(f"WebSocket server task did not complete in time ({timeout}s)") from None
        finally:
            self._server_task = None


def _json_frame(msg: dict[str, Any]) -> dict[str, Any] | None:
    """The JSON object a ``websocket.send`` text message carries, else ``None``."""
    if msg.get("type") != "websocket.send" or msg.get("text") is None:
        return None
    try:
        frame = jsonlib.loads(msg["text"])
    except ValueError:
        return None
    return frame if isinstance(frame, dict) else None


class WsTestClient:
    """Factory for :class:`WebSocketTestSession` bound to an ASGI app.

    Mirrors the ergonomic pattern of :class:`TestClient` — one client
    instance per app, one :class:`WebSocketTestSession` per connection.
    ``timeout`` (seconds, default 2) bounds how long a session waits for the
    server to wind down on exit and for the reply / event ``request`` and
    ``expect_event`` look for. Sessions also ask the runtime to validate
    outbound events declared with ``@emits``. Use as::

        client = WsTestClient(app, timeout=5.0)
        async with client.connect("/chat/42", headers={...}) as ws:
            history = await ws.request("history.get", {"limit": 10})
    """

    __test__ = False

    def __init__(self, app: Any, *, timeout: float = 2.0) -> None:
        self._app = app
        self._timeout = timeout

    @contextlib.contextmanager
    def capture(self, *events: type) -> Iterator[list[Any]]:
        """Collect the lifecycle events (all when none are named) the app emits inside the block.

        Like ``TestClient.capture``; ``WebSocketConnected`` / ``WebSocketMessageHandled`` /
        ``WebSocketClosed`` are the events a WebSocket session produces. The app must be a
        ``LaurenApp`` (what ``LaurenFactory.create`` returns).
        """
        from ._client import _capture_on

        bus = getattr(self._app, "signals", None)
        if bus is None:
            raise TypeError("capture() needs a LaurenApp (the result of LaurenFactory.create)")
        with _capture_on(bus, events) as captured:
            yield captured

    def connect(
        self,
        path: str,
        *,
        headers: Mapping[str, str] | Iterable[tuple[str, str]] | None = None,
        subprotocols: Iterable[str] | None = None,
        query_string: str = "",
        server_timeout: float | None = None,
        timeout: float | None = None,
    ) -> WebSocketTestSession:
        """Open a session; ``server_timeout`` bounds the server's wind-down on exit.

        Both timeouts default to the client's ``timeout``; ``timeout`` here
        overrides the wait of ``request`` / ``expect_event`` for this session only.
        """
        return WebSocketTestSession(
            self._app,
            path,
            headers=headers,
            subprotocols=subprotocols,
            query_string=query_string,
            server_timeout=self._timeout if server_timeout is None else server_timeout,
            timeout=self._timeout if timeout is None else timeout,
        )


__all__ = ["WsTestClient", "WebSocketTestSession", "WsReplyError"]
