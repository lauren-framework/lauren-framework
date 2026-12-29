# WebSockets

First-class WebSocket support via `@ws_controller` gateways.

## Gateway decorators

### `ws_controller`

```python
def ws_controller(path: str = '', tags: list[str] | None = None, summary: str | None = None, description: str | None = None, host: str | None = None, name: str | None = None, protocol: WsProtocol | None = None, limits: WsLimits | None = None, heartbeat: float | None = None, on_message_denied: str = 'reply', strict_events: bool = False, validate_outbound: bool | None = None, concurrency: WsConcurrency | None = None) -> Callable[[C], C]
```

Mark a class as a WebSocket gateway mounted at ``path``.

The ``path`` may contain ``{name}`` parameters just like HTTP routes;
they're parsed out and made available via :attr:`WebSocket.path_params`.

Per the framework-wide rule, ``@ws_controller`` attaches metadata to
the decorated class only. Subclasses do **NOT** inherit gateway
status — they must be re-decorated. This is symmetric with
:func:`~lauren.controller` and keeps inheritance explicit.

``path`` is required in practice; passing an empty string is valid
and registers the gateway at the module root. The bare form
``@ws_controller`` (no parentheses) is rejected with
:class:`~lauren.exceptions.DecoratorUsageError`.

``host`` routes the gateway by the handshake's ``Host`` header, like
``@controller(host=...)``.
``name`` names the gateway for ``request.ws_url_for(...)`` (namespaced
by ``@module(name=...)``); without it the gateway is reachable by its
class name or by the class itself.

``protocol`` selects the wire format (a :class:`WsProtocol` instance; the
default is :class:`JsonEnvelopeProtocol`). ``limits`` (:class:`WsLimits`)
bounds frame size, rate and idleness per connection, and ``heartbeat`` sends
the protocol's heartbeat frame every N seconds. ``on_message_denied="close"``
closes the connection (1008) when a per-message guard denies a frame instead
of answering with an error. ``strict_events=True`` makes
:meth:`WebSocket.emit` reject events not declared with :func:`emits`;
``validate_outbound`` validates declared payloads before sending (default:
on under ``debug=`` and in :class:`~lauren.testing.WsTestClient`).
``concurrency`` (:class:`WsConcurrency`) opts in to handling several frames
of one connection at once, with ``$cancel`` and FIFO lanes.

### `on_connect`

```python
def on_connect(fn: F) -> F
```

Mark a method to run after the WebSocket handshake completes.

The marker lives on the function object itself
(``fn.__lauren_ws_on_connect__``). A subclass that overrides this
method without re-applying the decorator will NOT inherit the hook
— symmetric with how ``@get`` and ``@post`` work on HTTP
controllers.

Also accepts :class:`staticmethod` / :class:`classmethod`
descriptors so users can stack the decorator in either order
(``@on_connect`` above or below ``@staticmethod``) — the marker
lands wherever ``setattr`` will accept it.

### `on_message`

```python
def on_message(event: str, summary: str | None = None, description: str | None = None, reply: str = 'auto') -> Callable[[F], F]
```

Route one inbound frame event to this method.

The handler's signature declares what validated payload it expects::

    @on_message("chat.send")
    async def send(self, ws: WebSocket, body: Json[ChatMessage]) -> None: ...

During gateway compilation lauren inspects the signature once, picks
out the ``Json[...]`` / path / query / DI extractors, and builds an
immutable dispatch plan — request-time dispatch is pure lookup, no
reflection.

Multiple ``@on_message(...)`` decorators may stack on the same
method to handle several event names; each creates its own
:class:`WsMessageMeta` entry and its own dispatch-table row.

The wildcard event name ``"*"`` matches any event that has no
specific handler — useful for a catch-all logger. The special name
``"__binary__"`` captures binary frames (``bytes``) rather than
JSON-decoded text frames.

The handler's return value is the frame's reply. ``reply="auto"`` (the
default) answers a frame that carries a ``ref`` with exactly one correlated
frame — the value, an acknowledgement for ``None``, or the error — and sends
nothing for a frame without one; ``"always"`` also replies to frames
without a ``ref``; ``"never"`` never replies. Names starting with ``$`` are
reserved for framework control frames and are rejected at startup.

### `on_disconnect`

```python
def on_disconnect(fn: F) -> F
```

Mark a method to run when the connection closes.

Runs for both peer-initiated and server-initiated closures. The hook
is best-effort: exceptions raised here are logged but don't affect
the connection (which is already dead) or the response status of the
handshake.

### `on_error`

```python
def on_error(fn: F) -> F
```

Mark a method as the connection's error handler.

The runtime calls the decorated method with the raised exception
whenever a per-frame handler throws something other than
:class:`WebSocketDisconnect`. Returning normally resumes the
connection; raising closes it. Without ``@on_error`` lauren falls
back to sending a structured error frame and keeping the connection
open.

## WebSocket object

### `WebSocket`

```python
class WebSocket(scope: dict[str, Any], receive: Callable[[], Awaitable[dict[str, Any]]], send: Callable[[dict[str, Any]], Awaitable[None]], path_template: str, path_params: dict[str, str], app_state: Any = None, json_encoder: Any = None, connection: Any = None)
```

A live WebSocket connection.

Instances are constructed by the ASGI runtime and passed to
``@on_connect`` / ``@on_message`` / ``@on_disconnect`` handlers that
declare a ``ws: WebSocket`` parameter. User code never instantiates
this directly.

The object is intentionally thin: it wraps the ASGI ``receive`` /
``send`` callables and exposes the subset of surface that controller
authors actually need. Typed frame reception is mediated by the
dispatcher so handlers normally work with already-validated Pydantic
models rather than raw frames; the raw :meth:`receive_text` /
:meth:`receive_bytes` / :meth:`receive_json` helpers remain
available for advanced use.

#### `WebSocket.accept`

```python
def accept(self, subprotocol: str | None = None, headers: list[tuple[str, str]] | None = None) -> None
```

Complete the WebSocket handshake.

lauren's runtime calls this for you if ``@on_connect`` returns
normally — controllers therefore only need to call it explicitly
when they want to reject the connection or negotiate a specific
subprotocol before any application logic runs.

#### `WebSocket.receive`

```python
def receive(self) -> dict[str, Any]
```

Pull the next raw ASGI message from the peer.

Handles the ``websocket.disconnect`` message by raising
:class:`WebSocketDisconnect`, so callers that loop with
``while True: await ws.receive()`` automatically terminate on
peer close.

#### `WebSocket.receive_text`

```python
def receive_text(self) -> str
```

Await the next text frame, returning its string payload.

#### `WebSocket.receive_bytes`

```python
def receive_bytes(self) -> bytes
```

Await the next binary frame.

#### `WebSocket.receive_json`

```python
def receive_json(self) -> Any
```

Await the next text frame and JSON-decode it.

#### `WebSocket.send_text`

```python
def send_text(self, data: str) -> None
```

#### `WebSocket.send_bytes`

```python
def send_bytes(self, data: bytes) -> None
```

#### `WebSocket.send_json`

```python
def send_json(self, data: Any) -> None
```

Serialize ``data`` and send it as a text frame.

Handles Pydantic models (``model_dump(mode="json")``),
dataclasses, and standard JSON types via a permissive default
handler so rich domain objects can be sent without manual
coercion.

#### `WebSocket.send_frame`

```python
def send_frame(self, frame: str | bytes | BinaryPacket) -> None
```

Send an encoded protocol frame: text as a text frame, bytes as a binary one.

#### `WebSocket.emit`

```python
def emit(self, event: Any, data: Any = _NO_DATA) -> None
```

Push a server-to-client event through the gateway's wire protocol.

``await ws.emit(TokenUsage(...))`` sends the event ``@emits`` registered
for the object's type; ``await ws.emit("balance_changed", {...})``
names the event explicitly (declared payloads are validated when the
gateway validates outbound events; an undeclared name is refused under
``strict_events=True``). The frame is encoded exactly like a reply
(``{"event", "data"}`` for the default protocol).

#### `WebSocket.close`

```python
def close(self, code: int = 1000, reason: str = '') -> None
```

Initiate a server-side close.

Idempotent: calling :meth:`close` after the connection has
already terminated is a no-op, also when the client left and the
server has yet to read that. The close code / reason are
preserved on the instance for ``@on_disconnect`` hooks.

## Broadcast

### `BroadcastGroup`

```python
class BroadcastGroup()
```

A named set of :class:`WebSocket` connections.

Rooms (chat, presence, realtime dashboards) compose out of
:class:`BroadcastGroup` instances keyed by opaque group names.
Because the registry is a plain dict keyed by string, groups are
auto-created on first reference — no extra ceremony.

Usage::

    @ws_controller("/chat/{room_id}")
    class ChatGateway:
        def __init__(self, rooms: BroadcastGroup) -> None:
            self._rooms = rooms

        @on_connect
        async def joined(self, ws: WebSocket) -> None:
            rid = ws.path_params["room_id"]
            await self._rooms.subscribe(rid, ws)

An app with a WebSocket gateway gets one shared :class:`BroadcastGroup` to
inject; bind your own with ``@injectable(provides=[BroadcastGroup])`` or
``use_value`` to replace it. A connection leaves its groups when it closes.

Groups live in one process. Import ``ChannelsModule`` (:mod:`lauren.channels`)
and the injected :class:`BroadcastGroup` reaches every worker with no change
to the code using it; slow clients then no longer hold up a broadcast.

#### `BroadcastGroup.subscribe`

```python
def subscribe(self, group: str, ws: AnyWebSocket) -> None
```

Add ``ws`` to ``group``. Idempotent; a no-op once ``ws`` has disconnected.

Here and in the other methods, ``ws`` may be a ``SocketIOConnection``.

A member may subscribe before it is accepted. It gets what is sent after ``accept()``.

#### `BroadcastGroup.unsubscribe`

```python
def unsubscribe(self, group: str, ws: AnyWebSocket) -> None
```

Remove ``ws`` from ``group``. Safe to call if not a member.

#### `BroadcastGroup.unsubscribe_all`

```python
def unsubscribe_all(self, ws: AnyWebSocket) -> None
```

Remove ``ws`` from every group it's a member of.

Called automatically after ``@on_disconnect``; call it yourself only to
leave every group while staying connected, or to announce a departure to
the remaining members from ``@on_disconnect``.

#### `BroadcastGroup.broadcast`

```python
def broadcast(self, group: str, message: Any, as_bytes: bool = False, exclude: AnyWebSocket | None = None) -> int
```

Deliver ``message`` to every subscriber of ``group``.

Returns the count of frames actually sent — callers can use it
for basic observability. Dead connections (those whose send
raises) are detected and removed from the group automatically
so broadcast storms don't repeat doomed sends.

All members are sent to at the same time. The call returns when each has taken the
message, or after :attr:`send_timeout` seconds: who has not is disconnected.

A message that cannot be encoded raises before anybody gets it,
and nobody leaves the group.

``exclude`` lets a broadcaster skip echoing the message back to
the original sender, the common pattern for chat UIs.

A Socket.IO member receives ``message`` as the argument of a ``"message"``
event; :meth:`emit` names the event. Text that already is a Socket.IO packet
(``'42["news",1]'``) is sent as it is.

#### `BroadcastGroup.emit`

```python
def emit(self, group: str, event: str, args: Any = (), exclude: AnyWebSocket | None = None) -> int
```

Send ``event`` with ``args`` to every subscriber of ``group``; returns how many got it.

Each member receives it in the format of its own gateway. A Socket.IO client's
``socket.on(event, (...args) => ...)`` is called, in the namespace the member is in;
``bytes``, ``bytearray`` and ``memoryview`` values, at any depth, arrive as binary.
A plain WebSocket gets what ``ws.emit(event, data)`` sends, with several arguments as
a list. JSON cannot carry binary values, so such an event raises
:class:`WebSocketError` before anybody gets it when the group has a plain member.

The arguments are encoded once, whatever the number of members.

#### `BroadcastGroup.groups`

```python
def groups(self) -> list[str]
```

#### `BroadcastGroup.members`

```python
def members(self, group: str) -> list[WebSocket]
```

#### `BroadcastGroup.member_count`

```python
def member_count(self, group: str) -> int
```

## Socket.IO

### `socketio_controller`

```python
def socketio_controller(path: str, namespace: str = _proto.DEFAULT_NAMESPACE, ping_interval_ms: int = 25000, ping_timeout_ms: int = 20000, max_payload_bytes: int = 1000000, max_attachments: int = 10, recovery: SocketIORecovery | None = None, max_auth_bytes: int = _MAX_AUTH_BYTES) -> Callable[[type], type]
```

Mount a class as a Socket.IO endpoint at ``path``.

This is :func:`@ws_controller <lauren.ws_controller>` with
``protocol=SocketIOProtocol(...)`` plus the event mapping: the decorator

1. discovers every method marked with :func:`on_socketio_event` and reads
   each handler's arity once,
2. attaches the resulting event table to the class as metadata,
3. applies ``@ws_controller`` with the :class:`SocketIOProtocol`, so the
   WebSocket runtime (DI, lifecycle, heartbeat, limits) mounts the route
   like any hand-written gateway.

An inbound binary packet may carry up to ``max_attachments`` attachments and
``max_payload_bytes`` of them in total; a connection that sends more is closed.
``max_auth_bytes`` limits the ``auth`` payload a client connects with (64 KB of JSON): it is
kept while the client is connected. A client that sends more gets a ``connect_error``.

``namespace`` is the Socket.IO namespace the class serves. Controllers with the
same ``path`` form one endpoint: a client joins any of their namespaces over one
connection, and each stay in a namespace has its own ``sid``, guards, DI scope and
``connect`` / ``disconnect`` events. They must agree on the options below, which
belong to the connection. Two controllers with the same path and namespace fail
startup with :class:`~lauren.exceptions.RouterConflictError`.

``recovery=SocketIORecovery()`` restores a client that lost its connection for a short
time: its ``sid``, ``ws.state``, rooms, and the events it missed (Socket.IO's connection
state recovery). ``conn.recovered`` tells the ``"connect"`` handler. With ``shared=True``
it may come back to another worker.

The class gains metadata only, no methods. At startup the framework reads the
event table and supplies the ``@on_connect`` / ``@on_message("*")`` /
``@on_disconnect`` hooks that translate the protocol's connection lifecycle
and Socket.IO packets into calls of those handlers. A subclass must be
decorated itself to be a gateway. The runtime holds no Socket.IO special
case: the wire format arrives entirely through the protocol.

### `on_socketio_event`

```python
def on_socketio_event(event: str, summary: str | None = None) -> Callable[[F], F]
```

Mark a method as the handler for a Socket.IO ``event``.

Two reserved names route to lifecycle hooks instead of client
emits:

* ``"connect"`` -- invoked once after the Socket.IO handshake
  completes successfully. Useful for sending a welcome message,
  joining the connection to broadcast groups, or rejecting the
  connection by raising an exception.
* ``"disconnect"`` -- invoked once when the transport closes
  (peer- or server-initiated). Use this to clean up subscriptions
  or persistent state.

Every other event name is dispatched on inbound EVENT packets.
The handler signature determines what's injected:

* ``self`` -- the controller instance (DI-built).
* ``conn: SocketIOConnection`` -- the per-connection facade.
* **Positional payload args** -- the JSON args the client sent,
  in order, with binary values as ``bytes``. ``async def chat(self, conn, payload)`` matches a
  ``socket.emit("chat", {...})`` call from JS. A parameter annotated ``Json[ChatIn]`` is
  validated first, as in a plain gateway: a refused event does not reach the handler. Any
  other annotation is documentation only.
* **Return value** -- if the client supplied an ack callback, the
  handler's return value is forwarded as the ack args. Returning
  a tuple sends multiple ack args; returning a single value sends
  one; returning ``None`` sends a single ``null`` arg.

The decorator follows the framework convention: it attaches
metadata to the function via ``setattr`` and returns the original
object unchanged. Subclasses that override the handler without
re-applying the decorator do NOT inherit the marker.

### `SocketIOConnection`

```python
class SocketIOConnection(ws: WebSocket, sid: str, namespace: str = _proto.DEFAULT_NAMESPACE)
```

A live Socket.IO client connection.

Instances are constructed by the adapter once the Socket.IO
handshake succeeds and passed to every user event handler. The
object is intentionally small: it wraps the underlying
:class:`~lauren.WebSocket` and adds Socket.IO-aware send helpers
(:meth:`emit`, :meth:`call`, :meth:`send_ack`, :meth:`disconnect`).

On an endpoint with several namespaces a client has one of these per
namespace it joined.

Lifecycle
---------

* The handshake (Engine.IO OPEN, Socket.IO CONNECT) is completed
  before the connection is exposed to user code.
* The connection lives until either the peer disconnects, the
  server calls :meth:`disconnect`, or the underlying WebSocket is
  closed.
* The user's ``on_socketio_event("disconnect")`` handler is
  guaranteed to run once on closure, even if a previous event
  handler raised.

Concurrency
-----------

Outbound emits go through a per-connection ``asyncio.Lock`` to keep
frames atomic on the wire. Without the lock, two concurrent
``conn.emit(...)`` calls could interleave their bytes and confuse
the JS client.

#### `SocketIOConnection.emit`

```python
def emit(self, event: str, args: Any = ()) -> None
```

Emit a Socket.IO event to this client.

``args`` are sent as positional payload elements, mirroring the
JS client's ``socket.emit(event, ...args)`` signature. Values
plain JSON does not know (Pydantic models, dataclasses,
datetimes, ...) are encoded by the app's JSON encoder. ``bytes``, ``bytearray`` and
``memoryview`` values, at any depth, are sent as binary
attachments and reach a JS client as ``Buffer`` / ``ArrayBuffer``.

With ``recovery=``, a client that lost its connection gets the event when it is back.

#### `SocketIOConnection.call`

```python
def call(self, event: str, args: Any = (), timeout: float = 10.0) -> Any
```

Emit an event and return what the client acknowledges it with.

The counterpart of the JS client's ``socket.emitWithAck``. The client's handler
gets a callback as its last argument, and what it passes to it comes back here:
``None`` for no argument, the value for one, a ``tuple`` for several. Binary
values arrive as ``bytes``.

It may be called from any handler of this connection, or from another task: the
acknowledgement is read while the handler waits. The client's other events
still wait for the handler, so the client must not need an answer to one of
them before it acknowledges.

Raises :class:`SocketIOCallTimeout` (also a ``TimeoutError``) after ``timeout``
seconds, and :class:`SocketIOCallError` as soon as no acknowledgement can arrive.
A late one is ignored.

#### `SocketIOConnection.send_ack`

```python
def send_ack(self, ack_id: int, args: Any = ()) -> None
```

Send an ACK packet for an event the client previously emitted.

Most user code doesn't call this directly: returning a value
from an event handler triggers an automatic ACK reply. Exposed
for cases where the ack must be sent asynchronously (e.g.
after kicking off a background task). The values may be the
same as in :meth:`emit`.

#### `SocketIOConnection.disconnect`

```python
def disconnect(self) -> None
```

Initiate a graceful Socket.IO + transport closure.

On an endpoint with several namespaces the client leaves only this
one, and the transport stays open for the others.

Otherwise sends the Socket.IO ``DISCONNECT`` packet, then the Engine.IO
``CLOSE`` packet, then closes the underlying WebSocket. The
sequence matches what the official Socket.IO server does so
the JS client surfaces the disconnect cleanly.

## Exceptions

### `WebSocketError`

```python
class WebSocketError(message: str = '', close_code: int | None = None, detail: dict[str, Any] | None = None)
```

Base class for WebSocket-layer errors.

### `WebSocketDisconnect`

```python
class WebSocketDisconnect
```

Raised inside a handler when the peer closes the connection.

Handlers that loop over :meth:`WebSocket.receive_text` or the various
typed helpers may catch this to release resources; the runtime always
catches it as the normal end-of-connection signal and runs
``@on_disconnect`` hooks.

### `WebSocketValidationError`

```python
class WebSocketValidationError
```

Inbound frame failed validation against a Pydantic model.

Raised from the typed dispatcher; the runtime catches it, sends a
structured error frame back to the client, and continues the
connection (mismatched frames should not terminate the session).

#### `WebSocketValidationError.from_issues`

```python
def from_issues(cls, issues: Any, event: str | None = None, errors: list[Any] | None = None, message: str = 'validation error', include_input: bool = False) -> Self
```

Build the error frame for validation issues: ``detail = {"event", "issues", "errors"}``.

``issues`` are ``{"loc", "type", "msg", "ctx"?}`` dicts — the same shape
as an HTTP 422, with ``loc`` rooted at ``"frame"``. ``errors`` keeps the
1.x content (``"loc: msg"`` strings unless the caller passes the legacy
list).

### `WebSocketRouteNotFoundError`

```python
class WebSocketRouteNotFoundError
```

The handshake path doesn't match any registered ``@ws_controller``.
