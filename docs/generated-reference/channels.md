# Channels

Topics, presence and the pub/sub backplane for WebSocket and SSE clients.

## Module

### `ChannelsModule`

```python
class ChannelsModule
```

Real-time channels: import the module :meth:`for_root` returns, once, in any module.

#### `ChannelsModule.for_root`

```python
def for_root(cls, pubsub: PubSubSource = None, presence: PresenceConfig | None = None, history: Mapping[str, HistoryConfig] | None = None, policies: Sequence[type[TopicPolicy]] = (), default_policy: str = 'allow', slow_consumer: str = 'drop_oldest', outbox_size: int = 256, stream_buffer: int = 256, send_timeout: float = 10.0, max_topics_per_connection: int = 1000) -> type
```

Return the module that makes ``Channels``, ``Presence`` and ``PubSub`` injectable everywhere.

``pubsub`` is a :class:`PubSub` or a zero-argument factory called once
per app (default: a per-app :class:`InMemoryPubSub`, one process only).
``history`` keeps recent messages of matching topics (``"room:*"``) so SSE
clients can resume. ``policies`` are :class:`TopicPolicy` classes;
``default_policy="deny"`` refuses joins to topics none of them covers.

Memory per client is bounded: ``outbox_size`` messages per WebSocket,
``stream_buffer`` per SSE stream and ``max_topics_per_connection``.
``slow_consumer`` says what a full WebSocket outbox does:
``"drop_oldest"`` (then a ``channels.lagged`` event) or ``"close"`` (code
1013). A frame a client does not take within ``send_timeout`` seconds
closes its connection. Invalid arguments raise ``StartupError`` here.

### `HistoryConfig`

```python
class HistoryConfig(size: int = 100, ttl: float | None = 300.0)
```

How much of a topic is kept for resuming subscribers.

The last ``size`` messages, each for at most ``ttl`` seconds (``None``: no
age limit).

## Services

### `Channels`

```python
class Channels(pubsub: PubSub, policies: PolicyTable, history: GlobTable[HistoryConfig], presence: PresenceConfig, presence_store: PresenceStore, options: HubOptions)
```

Topic-addressed messaging to WebSocket and SSE clients on every worker.

Import ``ChannelsModule.for_root()`` and inject ``Channels``. A WebSocket
joins topics with :meth:`join`, an SSE response subscribes with
:meth:`stream`; :meth:`broadcast` reaches both, whichever node they are on.

Delivery is at most once and never waits for a client: every subscriber has
a bounded buffer. Messages that one task broadcasts to a topic one after
another arrive in that order. On a topic with ``history=`` every subscriber of
every node gets all messages in one order, that of the history. Order across
publishers is not defined on other topics, nor is order between broadcasts
and frames sent directly with ``ws.send_*``.

#### `Channels.join`

```python
def join(self, ws: AnyWebSocket, topic: str) -> None
```

Subscribe a WebSocket to ``topic``. Idempotent; undone automatically on disconnect.

The matching :class:`TopicPolicy` decides (``default_policy`` when none
matches); a refusal raises :class:`~lauren.ForbiddenError`, which the
client receives as a ``forbidden`` error (or close code 1008 from
``@on_connect``). ``user:`` and ``conn:`` topics other than the
connection's own always need a policy.

#### `Channels.leave`

```python
def leave(self, ws: AnyWebSocket, topic: str) -> None
```

Unsubscribe from ``topic`` and drop the connection from its roster. Idempotent.

#### `Channels.leave_all`

```python
def leave_all(self, ws: AnyWebSocket) -> None
```

Leave every topic. Runs by itself after ``@on_disconnect``.

#### `Channels.identify`

```python
def identify(self, ws: AnyWebSocket, user_id: Any) -> None
```

Record who the connection belongs to and join its ``user:{user_id}`` topic.

Call it with an id the server verified; it is not checked against a
policy. Identifying as somebody else leaves the previous user's topic.

#### `Channels.broadcast`

```python
def broadcast(self, topic: str, data: Any, event: str | None = None, exclude: AnyWebSocket | str | Iterable[AnyWebSocket | str] | None = None, authorize: bool = True) -> int
```

Send ``data`` as ``event`` (default ``"message"``) to every subscriber of ``topic``, on every node.

``data`` is encoded once with the app's JSON encoder. ``exclude`` skips
connections (sockets or connection ids) on every node. Called from a
WebSocket hook, the topic's policy must allow the client to publish;
pass ``authorize=False`` for a message the server sends on its own
account. Returns how many subscribers of *this* node the message was
queued for. Raises when the payload cannot be encoded or the backend is
unreachable (this node's members may have it by then). On a topic with history,
a backend that does not answer within 5 seconds is a ``TimeoutError``.

#### `Channels.send_to_user`

```python
def send_to_user(self, user_id: Any, data: Any, event: str | None = None, authorize: bool = True) -> int
```

Send to every connection identified as ``user_id``, on every node.

#### `Channels.stream`

```python
def stream(self, topic: str, topics: str = (), last_event_id: str | None = None) -> AsyncIterator[ServerSentEvent]
```

Subscribe an SSE response: ``EventStream(channels.stream("room:1"))``.

Yields one :class:`~lauren.sse.ServerSentEvent` per message, its data the
JSON text of the payload. The subscription starts with the iteration and
ends with it, so a client that disconnects leaves nothing behind. On a
topic with ``history=``, events carry an ``id``; pass the client's
``last_event_id`` to replay what it missed, or to get one ``channels.gap``
event when that is no longer known. A subscriber too slow for its buffer
gets ``channels.lagged`` with the number of lost messages, and the stream
ends when it does not catch up. No policy runs here: the route's guards
(or :meth:`authorize`) decide who may listen.

#### `Channels.authorize`

```python
def authorize(self, context: Any, topic: str, action: str = 'join') -> None
```

Apply the topic policies outside a WebSocket hook; raises :class:`~lauren.ForbiddenError`.

For SSE routes: ``await channels.authorize(ctx, f"room:{room_id}")``
before returning the stream. ``context`` is passed to the policy as
``ctx``; ``action`` is ``"join"`` or ``"publish"``.

#### `Channels.local_topics`

```python
def local_topics(self) -> list[str]
```

The topics with a member or stream on this node.

#### `Channels.local_members`

```python
def local_members(self, topic: str) -> list[WebSocket]
```

The WebSockets on ``topic`` connected to this node (see ``presence.list`` for all nodes).

#### `Channels.local_count`

```python
def local_count(self, topic: str) -> int
```

How many WebSockets and streams of this node are subscribed to ``topic``.

### `Presence`

```python
class Presence(hub: _Hub, config: PresenceConfig, store: PresenceStore, node_local: bool)
```

Tracks which users are on a topic, over all of their tabs and all nodes.

Inject it, or use ``channels.presence``. A tracked connection receives
``presence.state`` (everybody on the topic, itself included), then every
member receives ``presence.diff`` events (``{"joins": ..., "leaves": ...}``).
Both map a key to ``{"metas": [...]}``, one meta per connection, each with a
unique ``ref``: apply diffs by ``ref``, so a repeated one changes nothing.
A connection is untracked when it leaves the topic or disconnects.

#### `Presence.track`

```python
def track(self, ws: AnyWebSocket, topic: str, key: Any, meta: Mapping[str, Any] | None = None) -> None
```

List ``ws`` on ``topic`` (which it must have joined) under ``key``, usually the user id.

``meta`` is any JSON object clients should see. Tracking an already
tracked connection replaces its entry.

#### `Presence.update`

```python
def update(self, ws: AnyWebSocket, topic: str, meta: Mapping[str, Any]) -> None
```

Merge ``meta`` into the connection's entry and tell the topic.

#### `Presence.untrack`

```python
def untrack(self, ws: AnyWebSocket, topic: str) -> None
```

Remove the connection from the topic's roster. A no-op when it is not tracked.

#### `Presence.list`

```python
def list(self, topic: str) -> dict[str, builtins.list[dict[str, Any]]]
```

Everybody on ``topic`` over all nodes: ``{key: [meta, ...]}``, one meta per connection.

### `PresenceConfig`

```python
class PresenceConfig(ttl: float = 30.0, store: PresenceStore | Callable[[], PresenceStore] | None = None, clock: Clock | None = None)
```

Presence settings of ``ChannelsModule.for_root(presence=...)``.

``ttl`` bounds how long the users of a crashed node stay listed; each node
renews its entries every ``ttl / 3`` seconds. ``store`` is a
:class:`PresenceStore` or a zero-argument factory called once per app
(default: a per-app :class:`InMemoryPresenceStore`). ``clock`` replaces the
real clock in tests (:class:`lauren.scheduling.ManualClock`).

## Authorization

### `TopicPolicy`

```python
class TopicPolicy
```

Decides which clients may join, or publish to, the topics matching ``pattern``.

Subclass it, decorate it with ``@injectable()`` (singleton: constructor
dependencies are injected) and list it in
``ChannelsModule.for_root(policies=[...])``::

    @injectable()
    class RoomPolicy(TopicPolicy):
        pattern = "room:{room_id}"

        def __init__(self, rooms: RoomRepository) -> None:
            self.rooms = rooms

        async def can_join(self, ctx, room_id: str) -> bool:
            return await self.rooms.is_member(room_id, ctx.connection.state.get("user_id"))

``ctx`` is the connection's ``WsConnectionContext`` (or whatever was passed to
``Channels.authorize``); every ``{name}`` of the pattern is a keyword
argument. Both methods may be sync or async. Joining is denied unless
``can_join`` is overridden; publishing is allowed unless ``can_publish`` is.

#### `TopicPolicy.can_join`

```python
def can_join(self, ctx: Any, params: str = {}) -> Any
```

Whether this client may receive the topic's messages.

#### `TopicPolicy.can_publish`

```python
def can_publish(self, ctx: Any, params: str = {}) -> Any
```

Whether this client may publish to the topic.

## Backends

### `PubSub`

```python
class PubSub
```

A message backplane shared by every node (worker process) of an application.

Delivery is at most once. Messages one publisher awaits one after another
on one topic arrive in that order; nothing is promised across publishers
(see :class:`HistoryPubSub` for retained messages).
A node also receives its own messages back, with their ``headers``. ``publish`` never waits for subscribers and raises when
the backend is unreachable. A backend that is not shared between processes
sets ``distributed = False``.

#### `PubSub.start`

```python
def start(self) -> None
```

Open connections. Called once when the app starts, before any subscription.

#### `PubSub.close`

```python
def close(self) -> None
```

End every subscription and release connections. Called once at shutdown.

#### `PubSub.publish`

```python
def publish(self, message: ChannelMessage) -> str
```

Send ``message`` to the subscribers of its topic; return the id it was given.

#### `PubSub.subscribe`

```python
def subscribe(self, topics: str = (), patterns: Sequence[str] = ()) -> Subscription
```

Prepare a subscription to ``topics`` and to prefix ``patterns`` (``"room:*"``).

### `HistoryPubSub`

```python
class HistoryPubSub
```

A backend that can also keep recent messages (needed for ``history=``).

Ids are opaque printable ASCII without spaces, commas or newlines, and
increase along the topic's stream.

Every subscription receives the retained messages of a topic in the order of its
history, whichever node published them, its own included. Append and publish in one
atomic step (one Lua script on Redis): in two steps, messages of two nodes can swap
in between, and a client that resumes after the second never gets the first.

#### `HistoryPubSub.publish_retained`

```python
def publish_retained(self, message: ChannelMessage, history: HistoryConfig) -> str
```

Append ``message`` to its topic's history, trim it to ``history``, and publish it.

#### `HistoryPubSub.replay`

```python
def replay(self, topic: str, after: str) -> HistoryReplay
```

The retained messages after id ``after``, or a gap. ``after`` is untrusted input.

### `Subscription`

```python
class Subscription
```

An open interest in topics: an async iterator and an async context manager.

Topics are active once ``__aenter__`` returned; a topic added later is active
once :meth:`add` returned. Iteration ends after :meth:`aclose` and raises when
the connection to the backend is lost (the hub then resubscribes). All
methods are idempotent. A subscription buffers a bounded number of
messages and drops the oldest beyond it.

#### `Subscription.add`

```python
def add(self, topics: str = ()) -> None
```

#### `Subscription.remove`

```python
def remove(self, topics: str = ()) -> None
```

#### `Subscription.aclose`

```python
def aclose(self) -> None
```

### `ChannelMessage`

```python
class ChannelMessage(topic: str, event: str | None, data: bytes, id: str | None = None, origin_node: str = '', exclude: frozenset[str] = frozenset(), headers: Mapping[str, str] = dict(), format: PayloadFormat = 'json', attachments: tuple[bytes, ...] = ())
```

One message on a topic, as it travels through a :class:`PubSub` backend.

``data`` was encoded once, by the publisher; ``format`` says how to read it
(``"json"`` text, plain ``"text"``, raw ``"bytes"``, or ``"args"``: the JSON list of
an event's arguments, whose binary values are the ``attachments``). ``event`` is the name
clients receive; ``None`` marks a raw frame sent without an envelope (what
``BroadcastGroup.broadcast`` publishes). ``origin_node`` is the publishing
node, which delivers the message to its own members itself; ``exclude``
lists the connection ids every node skips. ``id`` is assigned by the backend.

#### `ChannelMessage.to_wire`

```python
def to_wire(self) -> bytes
```

Serialize for a network backend (compact JSON; :meth:`from_wire` reads it back).

#### `ChannelMessage.from_wire`

```python
def from_wire(cls, raw: bytes | str, id: str | None = None) -> ChannelMessage
```

Rebuild a message from :meth:`to_wire` output (``ValueError`` when malformed).

``id`` sets the message id for backends that assign it outside the
payload (in the entry of a log, for example).

### `HistoryReplay`

```python
class HistoryReplay(messages: tuple[ChannelMessage, ...] = (), gap: bool = False)
```

What a backend answers to "everything on this topic after that id".

``gap=True`` means the id is unknown or older than what is retained, so
messages may have been missed; ``messages`` is then empty.

### `InMemoryPubSub`

```python
class InMemoryPubSub(buffer: int = 10000, max_history_topics: int = 10000, clock: Callable[[], float] = time.monotonic, _bus: _MemoryBus | None = None)
```

The default backend: one process, no network, history included.

``buffer`` bounds each subscription and ``max_history_topics`` the number
of topics whose history is kept (the least recently used are forgotten).
:meth:`cluster` builds several linked nodes so a test can run two apps that
behave like two workers.

#### `InMemoryPubSub.cluster`

```python
def cluster(cls, n: int, buffer: int = 10000, max_history_topics: int = 10000, clock: Callable[[], float] = time.monotonic) -> list[InMemoryPubSub]
```

``n`` nodes sharing one in-process bus, each with its own ``node_id``.

#### `InMemoryPubSub.start`

```python
def start(self) -> None
```

#### `InMemoryPubSub.close`

```python
def close(self) -> None
```

#### `InMemoryPubSub.publish`

```python
def publish(self, message: ChannelMessage) -> str
```

#### `InMemoryPubSub.publish_retained`

```python
def publish_retained(self, message: ChannelMessage, history: HistoryConfig) -> str
```

#### `InMemoryPubSub.replay`

```python
def replay(self, topic: str, after: str) -> HistoryReplay
```

#### `InMemoryPubSub.subscribe`

```python
def subscribe(self, topics: str = (), patterns: Sequence[str] = ()) -> _MemorySubscription
```

### `PresenceStore`

```python
class PresenceStore
```

Where presence entries live; shared by every node in a multi-worker app.

Entries expire with their *node*: ``track`` and ``touch_node`` keep a node
alive for ``ttl`` seconds, and once that passes ``list`` no longer returns
its entries. A store that is not shared between processes sets
``distributed = False``. ``start()`` / ``close()``, when defined, run with the app.

#### `PresenceStore.track`

```python
def track(self, entry: PresenceEntry, ttl: float) -> None
```

Insert or replace the entry of ``(topic, node_id, connection_id)``; keep its node alive.

#### `PresenceStore.untrack`

```python
def untrack(self, topic: str, node_id: str, connection_id: str) -> None
```

Remove an entry; a no-op when it does not exist.

#### `PresenceStore.list`

```python
def list(self, topic: str) -> Sequence[PresenceEntry]
```

The live entries of ``topic``.

#### `PresenceStore.touch_node`

```python
def touch_node(self, node_id: str, ttl: float) -> bool
```

Keep a node's entries alive; ``False`` when the store holds nothing for that node.

#### `PresenceStore.expire`

```python
def expire(self) -> Sequence[PresenceEntry]
```

Remove the entries of dead nodes and return them, each to exactly one caller.

### `PresenceEntry`

```python
class PresenceEntry(topic: str, key: str, meta: Mapping[str, Any], ref: str, node_id: str, connection_id: str)
```

One tracked connection on one topic. ``(topic, node_id, connection_id)`` identifies it.

### `InMemoryPresenceStore`

```python
class InMemoryPresenceStore(clock: Callable[[], float] = time.monotonic, distributed: bool = False)
```

Presence entries in process memory.

Pass ``distributed=True`` when several nodes of an
``InMemoryPubSub.cluster`` share one store (tests).

#### `InMemoryPresenceStore.track`

```python
def track(self, entry: PresenceEntry, ttl: float) -> None
```

#### `InMemoryPresenceStore.untrack`

```python
def untrack(self, topic: str, node_id: str, connection_id: str) -> None
```

#### `InMemoryPresenceStore.list`

```python
def list(self, topic: str) -> Sequence[PresenceEntry]
```

#### `InMemoryPresenceStore.touch_node`

```python
def touch_node(self, node_id: str, ttl: float) -> bool
```

#### `InMemoryPresenceStore.expire`

```python
def expire(self) -> Sequence[PresenceEntry]
```
