# Stores

The async key-value `Store` behind sessions, revocation, the cache, idempotency keys and locks.

## The protocol

### `Store`

```python
class Store
```

Async key-value store with per-key TTLs (values are bytes, keys are str).

``ttl`` is seconds as a ``float``; ``None`` means "no expiry" and a
value ``<= 0``, infinite or NaN raises :class:`ValueError`. Any other TTL is
accepted; a backend may cut it to its own maximum, of 100 years or more.

Values are ``bytes`` (``bytearray`` and ``memoryview`` are copied); anything else,
such as ``str`` or ``int``, raises :class:`TypeError` instead of being converted.

Every backend must pass the shared contract suite in
:mod:`lauren.testing.store_contract`.

A backend may also define ``async def startup(self)`` and
``async def aclose(self)``; :class:`~lauren.stores.StoresModule` and
``SessionConfig(store=...)`` run them with the app's lifecycle.

Optional as well: ``async def expire_if_equal(self, key, expected, ttl) -> bool``
sets a new TTL only when the key holds ``expected``, atomically. ``Lock(renew=True)``
and ``@idempotent`` renew with it, and with ``get`` then ``expire`` without it.

#### `Store.get`

```python
def get(self, key: str) -> bytes | None
```

Return the value, or ``None`` when the key is absent or expired.

#### `Store.set`

```python
def set(self, key: str, value: bytes, ttl: float | None = None) -> None
```

Store ``value`` under ``key``, replacing any previous value and TTL.

#### `Store.delete`

```python
def delete(self, keys: str = ()) -> int
```

Remove the keys; return how many existed.

#### `Store.exists`

```python
def exists(self, key: str) -> bool
```

Return ``True`` when the key holds an unexpired value.

#### `Store.expire`

```python
def expire(self, key: str, ttl: float) -> bool
```

Set a new TTL on an existing key; ``False`` when the key is absent.

#### `Store.ttl`

```python
def ttl(self, key: str) -> float | None
```

Return the remaining seconds, or ``None`` when absent or without expiry.

#### `Store.incr`

```python
def incr(self, key: str, amount: int = 1, ttl: float | None = None) -> int
```

Atomically add ``amount`` (creating the key at ``0``); ``ttl`` applies only on creation.

Counters are signed 64-bit integers, stored as ``str()`` writes them. A value in another
form (``b"007"``) or a result out of range raises :class:`ValueError` and changes nothing.

#### `Store.set_if_absent`

```python
def set_if_absent(self, key: str, value: bytes, ttl: float | None = None) -> bool
```

Atomically store ``value`` only when the key is absent (``SET NX``).

#### `Store.delete_if_equal`

```python
def delete_if_equal(self, key: str, expected: bytes) -> bool
```

Atomically delete the key only when it holds ``expected`` (compare-and-delete).

#### `Store.namespace`

```python
def namespace(self, prefix: str) -> Store
```

Return a view whose keys are prefixed with ``"<prefix>:"``; views nest.

### `PrefixedStore`

```python
class PrefixedStore(store: Store, prefix: str)
```

A view of ``store`` whose keys are prefixed with ``"<prefix>:"``.

Views are cheap, share the underlying store's capacity, clock and
connection, and nest: ``PrefixedStore(s, "a").namespace("b")`` writes
``"a:b:<key>"``. A backend implements :meth:`Store.namespace` by
returning ``PrefixedStore(self, prefix)``.

#### `PrefixedStore.get`

```python
def get(self, key: str) -> bytes | None
```

#### `PrefixedStore.set`

```python
def set(self, key: str, value: bytes, ttl: float | None = None) -> None
```

#### `PrefixedStore.delete`

```python
def delete(self, keys: str = ()) -> int
```

#### `PrefixedStore.exists`

```python
def exists(self, key: str) -> bool
```

#### `PrefixedStore.expire`

```python
def expire(self, key: str, ttl: float) -> bool
```

#### `PrefixedStore.expire_if_equal`

```python
def expire_if_equal(self, key: str, expected: bytes, ttl: float) -> bool
```

Renew ``key`` while it holds ``expected``; atomic when the base store's method is.

#### `PrefixedStore.ttl`

```python
def ttl(self, key: str) -> float | None
```

#### `PrefixedStore.incr`

```python
def incr(self, key: str, amount: int = 1, ttl: float | None = None) -> int
```

#### `PrefixedStore.set_if_absent`

```python
def set_if_absent(self, key: str, value: bytes, ttl: float | None = None) -> bool
```

#### `PrefixedStore.delete_if_equal`

```python
def delete_if_equal(self, key: str, expected: bytes) -> bool
```

#### `PrefixedStore.namespace`

```python
def namespace(self, prefix: str) -> PrefixedStore
```

## In-process store

### `MemoryStore`

```python
class MemoryStore(max_entries: int, sweep_interval: float = 60.0, clock: Callable[[], float] | None = None)
```

Bounded, process-local :class:`~lauren.stores.Store`.

``max_entries`` is required (``ValueError`` when not a positive int): the
least recently used entries are evicted beyond it, so memory stays
bounded whatever the traffic. ``sweep_interval`` (seconds) bounds how
long expired-but-unread entries linger. ``clock`` is a zero-argument
callable returning seconds (``time.monotonic`` by default) — inject a
fake one to test TTLs without sleeping.

Fine for development, tests and single-worker deployments; share state
across workers with a networked backend (e.g. Redis) that
implements the same protocol.

#### `MemoryStore.sweep`

```python
def sweep(self) -> int
```

Remove every expired entry now; return how many were removed.

#### `MemoryStore.get`

```python
def get(self, key: str) -> bytes | None
```

#### `MemoryStore.set`

```python
def set(self, key: str, value: bytes, ttl: float | None = None) -> None
```

#### `MemoryStore.delete`

```python
def delete(self, keys: str = ()) -> int
```

#### `MemoryStore.exists`

```python
def exists(self, key: str) -> bool
```

#### `MemoryStore.expire`

```python
def expire(self, key: str, ttl: float) -> bool
```

#### `MemoryStore.expire_if_equal`

```python
def expire_if_equal(self, key: str, expected: bytes, ttl: float) -> bool
```

Set a new TTL only when the key holds ``expected`` (atomic).

#### `MemoryStore.ttl`

```python
def ttl(self, key: str) -> float | None
```

#### `MemoryStore.incr`

```python
def incr(self, key: str, amount: int = 1, ttl: float | None = None) -> int
```

#### `MemoryStore.set_if_absent`

```python
def set_if_absent(self, key: str, value: bytes, ttl: float | None = None) -> bool
```

#### `MemoryStore.delete_if_equal`

```python
def delete_if_equal(self, key: str, expected: bytes) -> bool
```

#### `MemoryStore.namespace`

```python
def namespace(self, prefix: str) -> PrefixedStore
```

Return a view whose keys are prefixed with ``"<prefix>:"``.

## Registration

### `StoresModule`

```python
class StoresModule
```

Register the app's key-value stores (import the module ``for_root`` returns).

#### `StoresModule.for_root`

```python
def for_root(cls, default: StoreSource = None, named: Mapping[str, StoreSource] | None = None) -> type
```

Return a module that provides ``default`` as ``Store`` and each named store.

Values are :class:`Store` instances or zero-argument factories called
once per app. ``default=None`` creates a per-app
``MemoryStore(max_entries=100_000)``.

### `StoreToken`

```python
class StoreToken(name: str)
```

DI token of a named store: ``Annotated[Store, Inject(StoreToken("local"))]``.

Two ``StoreToken`` objects with the same name are the same token.

### `StoreRegistry`

```python
class StoreRegistry(stores: Mapping[str, Store])
```

Name-to-store lookup for the stores ``StoresModule`` registered.

The default store is available as ``registry.get()`` (name ``"default"``).

#### `StoreRegistry.get`

```python
def get(self, name: str = DEFAULT_STORE_NAME) -> Store
```

Return the store registered as ``name`` (``LookupError`` when unknown).

#### `StoreRegistry.names`

```python
def names(self) -> tuple[str, ...]
```

## Locks

### `Lock`

```python
class Lock(store: Store, name: str, ttl: float, wait: float | None = None, poll_interval: float = 0.05, renew: bool = False)
```

Async context manager holding the store key ``"lock:<name>"`` for at most ``ttl`` seconds.

``wait`` (seconds) is how long :meth:`acquire` keeps retrying, with
capped exponential backoff starting at ``poll_interval``; ``None`` or
``0`` tries once. ``async with`` raises :class:`TimeoutError` when the
lock could not be acquired.

``renew=False``: the lease ends after ``ttl``, also while the holder still
works, so pick a ``ttl`` longer than the critical section. ``renew=True``
extends it every ``ttl / 3`` until :meth:`release` or the end of the
block; a holder that hangs then keeps the lock for as long as it hangs.
The lock can still be lost, for example when the store is unreachable or
the event loop is blocked for longer than ``ttl``. The holder keeps
running: check :attr:`lost` before a step that must not run twice.

#### `Lock.acquire`

```python
def acquire(self, wait: float | None | object = _UNSET) -> bool
```

Try to take the lock; return ``True`` on success.

``wait`` overrides the constructor's value for this call.

#### `Lock.release`

```python
def release(self) -> bool
```

Release the lock; ``False`` when it was not held or its lease had expired.

## Session adapters

### `StoreSessionStore`

```python
class StoreSessionStore(store: Store, namespace: str | None = 'session', serializer: SessionSerializer | None = None)
```

:class:`~lauren.sessions.SessionStore` over any :class:`~lauren.stores.Store`.

Session payloads are serialised with ``serializer`` (compact JSON by
default) and saved with ``ttl=max_age``. Keys live under
``"<namespace>:"`` (``"session"`` by default; ``None`` disables the
prefix).

#### `StoreSessionStore.new_id`

```python
def new_id(self) -> str
```

#### `StoreSessionStore.load`

```python
def load(self, session_id: str) -> dict[str, Any] | None
```

#### `StoreSessionStore.save`

```python
def save(self, session_id: str, data: dict[str, Any], max_age: int | None) -> None
```

#### `StoreSessionStore.delete`

```python
def delete(self, session_id: str) -> None
```

### `StoreRevocationStore`

```python
class StoreRevocationStore(store: Store, namespace: str | None = 'revocation')
```

:class:`~lauren.sessions.RevocationStore` over any :class:`~lauren.stores.Store`.

A revoked token is the key ``token:<id>``; a user cutoff is the key
``user:<id>`` holding the cutoff epoch. Both expire with their TTL, so
the index stays bounded by the backend. Keys live under
``"<namespace>:"`` (``"revocation"`` by default).

``revoke_user()`` ends the session of the calling request as well, also
after ``session.regenerate_id()``: a ``Store`` cannot tell reliably whether
another request has revoked the user at the same time.

#### `StoreRevocationStore.revoke_token`

```python
def revoke_token(self, token_id: str, ttl: int | None = None) -> None
```

#### `StoreRevocationStore.is_token_revoked`

```python
def is_token_revoked(self, token_id: str) -> bool
```

#### `StoreRevocationStore.revoke_user`

```python
def revoke_user(self, user_id: str, cutoff: float | None = None, ttl: int | None = None) -> None
```

#### `StoreRevocationStore.user_cutoff`

```python
def user_cutoff(self, user_id: str) -> float | None
```
