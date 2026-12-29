# Changelog

All notable changes to this project will be documented in this file.

The format follows [Keep a Changelog](https://keepachangelog.com/en/1.1.0/)
and this project uses [Semantic Versioning](https://semver.org/spec/v2.0.0.html).

## [Unreleased]

## [1.17.3]

### Security

- **A long list in a union of dataclasses could keep a worker busy for many seconds.** You are affected if a body,
  WebSocket message or stream item has a type such as `A | B` whose members have a list or dict of the same type,
  such as `items: list[A | B]`. If one value was wrong, every member read the whole list again, and nested once, as often
  as the number of members squared: a body of 1 MB took 6.5 seconds with two members, 26 seconds with four and 95 seconds
  with eight. With `"warn"` and `"legacy"`, valid WebSocket messages and stream items were slow too. Now a list or dict is
  read once for all members, and equal unions are decided once. The result and the issues are the same as before.
  For WebSocket messages and stream items with `"warn"` and `"legacy"`, Pydantic now gets each part of the value once
  for each member, however deep it is nested, unless code of yours runs in the type (see below). The value it chooses is
  the same.
  Affected: 1.11.0 to 1.17.2, with `stdlib_models="warn"`, the default, and `"enforce"`; with `"legacy"`, only WebSocket
  messages and stream items. Until you can upgrade, use `Discriminated[A | B, "kind"]` for each of these unions, the
  inner ones too, or a smaller `max_body_size`, and for WebSockets a smaller message size in the server.
- The same types could keep a worker busy with many objects that are nested a few levels and hold a value to convert, such
  as `"1"` for an `int`: with eight members a body of 50 KB took over 7 seconds, also a valid one. The locations of
  issues that nobody reads are not written any more, and `child: A | B | None` in each member is judged once.
- Dataclasses that refer to each other in a union and hold a Pydantic model, such as `model: Settings | None`, doubled
  the time of WebSocket messages and stream items with each level, with `"warn"` and `"legacy"`: 175 bytes with 16 levels
  took a second. Now each level is read once if the model is a plain one. It is not fixed for:
  - types in which code of yours runs: a `__post_init__` or `__new__` in one of the dataclasses, or a validator such as
    `AfterValidator`. It could see how often a value is read, so it runs as before
  - models with a model validator, a private attribute, `extra="allow"`, an `__init__` of their own, or a tuple, a
    dataclass or a union of models in their fields; `RootModel` and dataclasses of Pydantic
  - a model with other models in its fields that is a member of the union itself
  - dataclasses that have a model and also a tagged union, a tuple of fixed length with a model or dataclass in it, or a
    field with `AliasChoices`, `AliasPath` or `populate_by_name`
  - Pydantic before 2.8

  There, use `Discriminated` for the union or `stdlib_models="enforce"`.

## [1.17.2] - 2026-12-29

**What to do when you upgrade.** Look at this if you cache dataclasses or `TypedDict`s with a `SecretStr`,
`SecretBytes` or `lauren.config.Secret`, or such secrets themselves, and read them with `type=`: every such read is a
miss now, as it is for models since 1.17.1. Leave the secret out of what you cache.

### Security

- **Clients that reconnect while the presence store or the pub/sub backend is down could fill the memory.** You are
  affected if you use `channels.presence` with a store or backend on the network. Each visit during an outage left a
  record, about 0.2 KB with the store down and about 0.5 KB plus the `meta` of the user with the backend down, until the
  service was back. Now 10,000 such visits are remembered. Users who were listed before the outage and left during it
  are always removed from the list. After an outage with more visits than that, a visitor whose call failed but arrived
  all the same can stay listed. Affected: since 1.15.0 with the store down, since 1.17.0 with the backend down.

### Fixed

- **A `Stream[T]` got nothing if a middleware had read the body.** With a real server the handler even waited until the
  client left. Now it gets the records of a body that was read with `request.body()`, `text()` or `json()`. If the
  body was read with `request.stream()`, it is gone, and the handler gets a `RuntimeError`, as from `request.body()`.
  So does a handler with a `ByteStream`, which waited in the same way.
- **Users could be missing from presence after an outage of the store.** You are affected if the store lost its entries,
  or the outage was longer than `PresenceConfig(ttl=...)`. If a new user was tracked on a worker before its next
  heartbeat, the others on that worker were not listed again until they reconnected. Affected: since 1.15.0.
- **Sessions after a change to a serializer that compresses.** You are affected in 1.17.0 and 1.17.1 if your own session
  serializer uses `gzip` or `bz2` and users still have sessions that were stored without it. These users got a `503`
  until their session expired. Now they get a new session, as for all other data that cannot be decoded.
- **A session serializer that fetches its key with `httpx`** no longer logs users out if the key server drops the
  connection (`RemoteProtocolError`). They get a `503` for that request, as for other outages.
- **Typed reads of the cache** find models with aliases also inside a `NamedTuple` and among the extra values of a model
  with `__pydantic_extra__: dict[str, T]`. They came back with their defaults.
- **A masked secret in a cached dataclass or `TypedDict`**, or one that was cached by itself (`type=list[SecretStr]`), is
  a miss with a warning. It came back as a string of asterisks.
- The guide on proxies and static files said that a mounted app does not get the lifespan events. It does.

## [1.17.1] - 2026-12-29

**What to do when you upgrade.** Look at this if you cache models with a `SecretStr`, `SecretBytes` or
`lauren.config.Secret` and read them with `type=` or `cache.typed(...)`: every such read is a miss now, so
`get_or_set` computes the value each time. A warning in the log names the class. Leave the secret out of what you cache.

### Fixed

- **Typed reads of the cache could give the defaults of a model instead of the stored values.** You are affected if you
  read with `type=` or `cache.typed(...)` and the Pydantic model reads a field under another name (`alias=`,
  `validation_alias=` or `alias_generator=`) or the `msgspec.Struct` has `rename=`. Such a field came back as its
  default, without an error, also in models inside other models. If it had none, every read was a miss. Now the model
  you stored comes back. Entries that are already in the store can be read as well, and what a read without `type=`
  gives has not changed. Models with `populate_by_name=True` or only a `serialization_alias=` were not affected, nor
  were Structs with `MsgspecEncoder`. A field that is read from the end of a list (`AliasPath("x", -1)`) makes the entry a
  miss. Affected: 1.11.0 to 1.17.0. Until you can upgrade, set `populate_by_name=True`; for
  Structs use `MsgspecEncoder`.
- **A cached model came back with asterisks as its secret.** You are affected if you read a model with a `SecretStr`,
  `SecretBytes` or `lauren.config.Secret` with `type=`. An entry has the secret itself only if a serializer of
  yours writes it. Without it such a read is now a miss.
- Pydantic models with computed fields and `extra="forbid"` can be read from the cache with `type=`. Every read was a
  miss.

## [1.17.0] - 2026-12-28

**What to do when you upgrade.** Most apps need only the first two points. Everything that 1.17 no longer accepts
is listed here or under Changed and Fixed.

1. **Changes inside a session value are no longer saved by the in-memory store**, as with every other store. After
   `session["cart"].append(x)`, call `session.mark_modified()`. A warning in the log names the keys.
2. **Sessions while the store is down:** what uses the session gets a `503`. Let global middlewares and exception
   handlers that read the session catch `SessionUnavailableError`, and do not treat such visitors as logged out. If you
   wrote your own `SessionStore`, return `None` from `load` for data you cannot decode.
3. **Exception handlers and broken bodies:** a broken body read with `request.json()`, `text()` or `form()` now also
   matches a handler for `ExtractorError` or `HTTPError`. If you registered it before one for `ValueError` or
   `json.JSONDecodeError`, it runs instead, and its status is sent.
4. **Large forms:** `request.form()` answers 413 to more than 1000 fields, as `Form[...]` does. If yours have more, raise
   `MultipartConfig.max_fields`.
5. **`@interval` jobs with `exclusive=True` and a shared lock** no longer run when a worker starts, but at fixed times.
   Add a `@run_once` job if you need the run at the start.
6. **Socket.IO handlers that already mark arguments with `Json[...]`** start to validate them. A marker that cannot work,
   such as one on the `connect` handler or with a pipe, stops the app at startup.
7. **A `TypedDict` that inherits from another** may now require keys it did not, or the reverse. So may one with
   `Required` or `NotRequired` in a module with `from __future__ import annotations`.
8. **Your own `Store` or `HistoryPubSub`:** run the contract suites again; they have new checks.

**During the deploy**, workers with 1.16 and 1.17 can share a store. Two things hold only once all workers are updated: a
retried `@idempotent` logout always deletes the cookie, and a session whose logout met a failing store is refused
everywhere. Turn on `SocketIORecovery(store=...)` only after that.

### Security

- **`StaticFilesModule(precompressed=...)` could send a dotfile.** If `app.js.gz` is a symlink to a dotfile inside the
  served directory, a request for `app.js` got that file. Now the uncompressed `app.js` is sent, unless
  `dotfiles="allow"`. You are affected only if your directory contains such a link.

### Added

- Signed webhooks (`lauren.webhooks`): `@use_guards(webhook_guard(secret=...))` checks the signature of a request
  before its body is parsed and before the handler runs. It supports the Standard Webhooks format (`v1`) and, with
  `HmacScheme`, the HMAC headers of GitHub, Shopify, Slack, Stripe and others. Several secrets can be valid at once,
  signed timestamps have a tolerance, and every refusal is the same `401`. `scheme.sign(...)` signs outgoing webhooks
  and test requests. See the
  [Signed Webhooks guide](https://github.com/lauren-framework/lauren-framework/blob/main/docs/guides/signed-webhooks.md).
- Socket.IO event handlers can have their arguments validated: mark a parameter with `Json[...]`, as in a plain gateway
  (`docs/guides/socketio.md`). A refused event does not reach the handler. The client gets the issues in its
  acknowledgement and in an `error` event, and AsyncAPI lists the event with its types. Marked arguments are always
  enforced, whatever `ValidationPolicy(stdlib_models=...)` says. Parameters without the marker get what the client sent,
  as before. `Json[...]` had no effect there until now, so a handler that already uses it starts to validate.
- `lauren.testing.channels_contract.ORDER_CONTRACT_CHECKS`: an optional check that a `PubSub` backend delivers the
  messages of all topics in one order, which `shared=True` needs.
- `Lock(..., renew=True)` keeps a lock for as long as its block runs, so a job that takes longer than `ttl` is not
  started a second time. `lock.lost` tells the holder that the lock ended early, with or without `renew`
  (`docs/guides/caching.md`).
- Stores may define `expire_if_equal(key, expected, ttl)`, which renews a lock in one atomic step. `MemoryStore` has it.
  Stores without it work as before. The store contract has two new checks, `expire_if_equal` and `lock_renewal`.
- `StoreSchedulerLock(store)` makes `exclusive=True` jobs run on one worker when all workers share a store. While a job
  runs, the lock is renewed and no other worker starts the job's next fire, unless `max_instances` is above 1
  (`docs/guides/scheduling.md`). Custom `SchedulerLock` classes work as before and can add the optional `hold_running`
  method to get the same.
- `lauren.testing.sessions_contract`: `run_session_store_contract` and `run_revocation_store_contract` check a
  `SessionStore` or `RevocationStore` of your own against the rules lauren's stores follow, on types, copies, expiry,
  deletion, ids and parallel use.
- `session.mark_modified()` saves the session after a change the session cannot notice, such as
  `session["cart"].append(x)`.
- The contract suite for a `Store` has four new checks: `counter_range`, `counter_format`, `long_ttl` and `value_types`.
  If you wrote a store of your own, for example on Redis, it may fail them; the message says which rule is broken and
  what the store did instead. `run_store_contract(checks=...)` leaves checks out. The rules are in the table of the
  [caching guide](https://github.com/lauren-framework/lauren-framework/blob/main/docs/guides/caching.md).
- `InMemorySessionStore(strict=True)` treats session data like the shared stores and the cookie store: a `date` in the
  session is an error, a tuple comes back as a list. Use it in development and tests to notice this before production.
- When a session holds a value that JSON cannot store, the error names its place, such as `session['user']['born'] is a
  date`. It does not show the value.
- A startup warning for a `@cache_response` route behind a guard that has no `key=`. The cache does not know whom the
  guard let in, so with a guard that reads a cookie or an API key, one user's response is sent to all of them. Pass
  `key=`, or `allow_authenticated=True` if the response is the same for every caller; both silence the warning, as does
  `vary` on a header with credentials, such as `X-API-Key`.
- Three guides for setups that surprise: global middlewares such as `trusted_hosts`, `rate_limit` and `cors` do not run
  for mounted apps (`docs/guides/proxy-and-static-files.md`), a CDN in front of nginx makes `https` look like `http`
  (`docs/guides/urls-and-proxies.md`), and cached routes behind a guard (`docs/guides/caching.md`).
- `SocketIORecovery(shared=True)`: a Socket.IO client that lost its connection is also restored when it comes back to
  another worker, with its rooms, state and missed events, in order and once. It needs `ChannelsModule` with a `PubSub`
  backend that connects the workers, and the old worker must still be running (`docs/guides/socketio.md`).
- `SocketIORecovery(shared=True, store="default", save_timeout=5.0)`: clients are also restored after a deploy. A worker
  that shuts down saves them in a store of `StoresModule`, and the worker they reach next continues from there. Events
  sent in between come from the history of the topics, which every room needs. After a crash, clients still get a new
  connection.
- `HISTORY_CONTRACT_CHECKS` has a new check, `history_order`. A `HistoryPubSub` of your own has to pass it: every
  subscription gets the retained messages of a topic in the order of the history. On Redis that takes one Lua script
  that appends and publishes. `history_live` now also checks that a node gets its own retained messages back, with their
  `headers`. `broadcast()` waits for them, because they tell it the place of the message among the others. Without them
  the first broadcast on a topic with history takes 5 seconds, and clients that reconnect may get messages twice.

### Changed

- Many handlers with the same operation ID no longer take quadratic time at startup.
- Finding the mounted application for a request takes the same work for one mount and for a hundred. Before, every
  request tried each mount in turn. The same mount is chosen as before.
- Creating an instance of an injectable class no longer resolves its string annotations again. With
  `from __future__ import annotations`, resolving a request-scoped class with one dependency takes about half the time.
- `LaurenFactory.create` looks up string annotations by name instead of copying the variables of every calling
  function. They resolve to the same types.
- The signature of an injectable class is read once instead of for each instance. Building a request-scoped instance
  takes about a third of the time. An `__init__` that is replaced later still counts for the next instance.
  Changing `__signature__` or `__wrapped__` on the `__init__` function itself, or the code of a metaclass's `__call__`,
  no longer does once the signature was read.
- Building a request-scoped instance makes no `asyncio` future unless a second task asks for the same instance
  meanwhile, which saves about another quarter of the time.
- Middleware, guards and interceptors that are singletons, the default, cost less per request. With five global ones of
  each kind a small request takes about a fifth less time. Order, short-circuits and error handling are unchanged.
- With `versioning=` by header, query parameter, media type or a custom function, a refused request (404, 405, an
  unsupported version, a CORS preflight) no longer tries every API version. Its cost used to grow with the number of
  versions, up to about three times for 20 of them, and now stays the same. Responses are unchanged.
- `@interval` jobs with `exclusive=True` ran once per worker, because each worker counted from its own start. With a lock
  that workers share, they now fire at the multiples of the interval since 1970-01-01 UTC, so each fire runs once
  (`docs/guides/scheduling.md`). Jobs on the default in-memory lock, jobs without `exclusive` and `mode="fixed_delay"`
  still count from the start. What apps with a shared lock notice, also with a single worker:
    - The job no longer runs when a worker starts. Add a `@run_once` job if you need that.
    - The first fire can come at any time within one interval after the start (plus `initial_delay`). A daily job fires
      at 00:00 UTC.
- Every request takes about 1.7 to 3.4 µs less: about a fifth for a small JSON route, a 404 or a small JSON body. The
  request object sets fewer attributes, the dispatcher uses fewer coroutines, and the standard library JSON encoder
  makes fewer Python calls. Messages, logs, signals and the bytes of a response are unchanged. The app no longer calls
  `lease()` and `acquire_request()` of its `RequestArena`, so a subclass that overrides them has no effect.
- Path, query, header and cookie parameters reach the handler sooner: a request with four query parameters takes about
  a sixth less time, one with five parameters from all four places about the same. Values and error responses are
  unchanged.
- `InMemorySessionStore`, the default, no longer keeps changes made to a session value in place, such as
  `session["cart"].append(x)`. Call the new `session.mark_modified()` afterwards to save it. Other stores
  never kept such changes. The in-memory store did because requests shared the stored lists and dicts: a change stayed
  even when the request failed. It now copies plain dicts, lists, tuples and sets, nested ones too.
- With any store, a change in place that is not saved is logged as a warning, once per key name and without the value.
- A `filename*` in an upload must be in UTF-8 or ISO-8859-1, the charsets of RFC 5987; browsers send UTF-8. Any other is
  answered like other malformed forms. Until now the client could name any codec of Python, and some, such as
  `punycode`, take many times the CPU time.
- `MemoryStore.incr` follows the rules of Redis: a counter that would leave the range of 64 bits and a stored value like
  `b"007"` raise `ValueError`. It used to count on, and the same code then failed on Redis.
- `Response.file(filename=)` replaces a control character by `_`; until now it raised `ValueError`.
- `request.form()` answers 413 to more than `MultipartConfig.max_fields` fields, 1000 by default, as `Form[...]` does.
  Raise it with `LaurenFactory.create(..., content=ContentConfig(multipart=MultipartConfig(max_fields=...)))`.

### Fixed

- Schedulers that share one `InMemorySchedulerLock` in a process no longer run an exclusive job twice at the same time
  when it takes longer than its interval.
- During shutdown, a worker no longer deletes another worker's claim on an exclusive job when its own had run out.
- The Redis session store and the Redis scheduler lock in the guides and skills had the connection problem that 1.16.1
  fixed in `RedisRateLimitStore`. If you copied one, replace `redis.from_url(url)` with
  `redis.Redis.from_pool(redis.BlockingConnectionPool.from_url(url))`.
- A cache store that is down or full no longer turns cached routes into a `500`. `Cache.get` returns a miss, and
  `get_or_set` and `@cache_response` compute the result without storing it. The error is logged, at most once a minute.
  `set`, `delete` and `invalidate_tags` still raise, because the old data may still be there.
- **A presence store that did not answer stopped the heartbeat.** You are affected if a call to your `PresenceStore`
  can hang, for example on a connection without a timeout. One such call was enough: the worker did not renew its
  entries any more, and after a `ttl` all of its users were gone for everybody although they were connected. The
  heartbeat now gives up on a call after `ttl / 6` seconds and does not wait for the rest of the upkeep. When a client
  leaves, the store also has `ttl / 6` seconds, then the others are told and the removal is tried again later.
- `StaticFilesModule` sent `app.js.gz`, requested by that name, as `text/javascript`, although its content is gzip. Such
  files are now downloads with the type of the compressed file: `application/gzip` for `.gz` and `.tgz`,
  `application/x-brotli` for `.br`, and so on. `Response.file` without `media_type=` guesses the same types. `.svgz` stays
  `image/svg+xml`; `StaticFilesModule` now adds the `Content-Encoding: gzip` without which browsers do not show it. If you
  link to `app.js.gz` and add the `Content-Encoding` in a middleware, link to `app.js` and use `precompressed=("gzip",)`
  instead.
- A `204` had `Content-Length: 0`, which RFC 9110 forbids. The header is gone.
- A handler or middleware that responds with a `1xx` status now gets a `ValueError`, and the client a `500`. Such a status
  is never the final one, so the client went on waiting. `request.send_early_hints()` works as before.
- The `RedisStore` in the `redis-caching` skill. If you copied it, copy it again:
    - `incr` returned a wrong number above 2^53 (the stored one was right), and near 2^63 a negative one.
    - A very long `ttl` raised an error of Redis. With `incr`, the key was then left without any expiry.
    - A counter beyond 64 bits raises `ValueError` instead of an error of Redis.
    - `str`, `int` and `float` values raise `TypeError` as in `MemoryStore`. They used to be stored as text.
- **A broken body was answered with 500 by routes that read it themselves.** `request.json()`, `text()` and `form()` now
  raise the error the extractors raise: 422, or 400 with `ContentConfig(malformed_body_status=400)`. So does `Stream[T]`
  for a record that is not UTF-8 or has a number of more than 4300 digits; its other JSON errors were always 422 and now
  follow `malformed_body_status` too. Code that catches `json.JSONDecodeError`, `UnicodeDecodeError` or `ValueError`
  around them works as before.
- `Response.redirect` answered 500 for a target with characters such as `中`, and sent `é` as a byte that browsers can
  misread. Both are now percent-encoded as UTF-8.
- `request.url` and `request.full_url` percent-encode bytes outside ASCII that a client sent unencoded in the query. They
  were shown as latin-1 characters, so `é` in UTF-8 looked like `Ã©`.
- **A `TypedDict` got the wrong required keys.** In a module with `from __future__ import annotations`, a body without
  a `NotRequired` key was answered with 422, and one without a `Required` key of a `total=False` class was accepted.
  A class that inherits from another one gave its own `total=` to the inherited keys in every `Form[...]`, in the
  OpenAPI document, and in `Json[...]` with `ValidationPolicy(stdlib_models="enforce")`. All of them now follow the
  declaration, as in Pydantic. So a form or body that lacks a key its base class requires gets a 422 where it was
  accepted, and one that lacks only optional keys is accepted. `ReadOnly` of `typing_extensions` is known as well.
- When the session or revocation store fails, routes that do not use the session answer as usual instead of with a `500`.
  Every use of the session gives a `503` with the new `SessionUnavailableError` (`session_unavailable`), and so does a
  change that cannot be saved. The cause is logged, at most once a minute. See "When a store fails" in
  `docs/guides/sessions.md`.
- A logout that ran while the store failed could be undone: another request of the same session wrote it back, and then
  could not check whether it had ended. lauren now also looks for the note about an ended session when it loads one.
  What apps notice, with a `Store` such as Redis:
    - Each request with a valid session makes one more request to the store.
    - The note (`ended:<id>`) is kept for a day longer than a session lasts, 15 days by default, instead of for one day.
      Without `max_age` and `idle_timeout` it never expires, as the sessions themselves.
    - Workers with an older version do not look for the note when they load a session. If a logout on a new worker could
      write the note but not delete the session, the client is told that it worked, and the old cookie is still valid on
      the old workers, also after a downgrade.
- With the cookie store and a revocation store, `regenerate_id()` no longer revokes the old cookie when the new one would
  be too large to send.
- A stored session that cannot be decoded gives the visitor a new session. Before, every request of that visitor got a
  `500` until the stored session expired. A `SessionStore` of your own has to return `None` for such data: an error from
  `load` counts as a store that fails, a `503`. The Redis store in the guide did not do that; if you copied it, see
  `load` there.
- **A `Stream[T]` body could lose its last record.** You are affected if a client sends JSON Lines, NDJSON or SSE and
  does not end the last record with a line break (in SSE: a blank line). Such records were dropped without an error, so
  `{"a": 1}` alone gave an empty stream. They now reach the handler, and are refused like any other when they are
  invalid. SSE bodies with `\r\n` line ends, whose events never reached the handler, work now.
- A client that left in the middle of a `Stream[T]` record could leave a record behind: `12` of `123`. Iteration now
  raises `ConnectionResetError` then, as `ByteStream` does. A client that leaves between two records still ends the
  stream.
- **A retried logout did not delete the session cookie.** You are affected if a logout route has `@idempotent`. When the
  browser did not get the first response, the replayed one said that the logout had worked, but the browser kept its
  cookie. With the cookie store and no `revocation_store` the user was still logged in. Now a retry of a request that
  called `session.invalidate()`, or `session.clear()` without putting a user back in, ends the session and deletes the
  cookie. A retry that comes with another valid session gets a `422` (`idempotency_caller_mismatch`) and that session
  stays; until now it was told that the logout had worked. Responses stored before the upgrade are replayed as before.
  While workers with 1.16 and 1.17 share a store, a retry deletes the cookie only if both requests reach a worker with
  1.17.
- **An event stream could lose a message without a `channels.gap`.** You are affected if you use `history=` with several
  workers. When two workers published on a topic at the same moment, a client could get the second message first. If it
  lost its connection right then, it resumed after the second one and never got the first. Clients of all workers now get
  the messages of such a topic in the order of the history. What apps notice:
    - `broadcast()` on a topic with history returns when the message has come back from the backend, and delivers even
      when its caller is cancelled. If the message does not come back within 5 seconds, it is delivered without a place
      in the history. When a subscription that used to work delivers nothing at all for 30 seconds after that, the
      worker subscribes again.
    - A message whose `broadcast()` raised or was cancelled, but which was published all the same, now reaches the
      clients of this worker too. Only those of the other workers got it.
    - When the caller of `broadcast()` is cancelled, the backend has 5 more seconds to take the message. At most 1000
      such messages are waited for at a time.
    - After a lost subscription, streams on topics with history get a `channels.gap`, because messages of other workers
      may be missing. A client that reconnects before that gets everything since the last message whose place was known,
      so some messages may arrive twice.
- **Users who had left could stay in the list of a room.** You are affected if you use `channels.presence` and your
  pub/sub backend or presence store fails at times. The news that somebody left was sent once: when that failed, the
  clients of the other workers showed the user until they reloaded. The same happened to users of a crashed worker and
  to the old entry after `presence.update()`. Such changes are now announced again every `ttl / 3` seconds until it
  works. Two more faults of this kind are fixed: one entry that could not be removed stopped the heartbeat, so that
  after a `ttl` all users of the worker were gone; and after a restart of the store some users could stay missing.
  The news is sent in parts of 100 users.
- **A user who came back could be missing from the list of a room.** You are affected if your presence store fails at
  times. When it had refused to remove a user, and the user was tracked again on the same connection just when the
  removal was tried again, the new entry could be removed.
- Metadata without a hash stopped the app at startup with "unhashable type: 'dict'", for example in `size:
  Annotated[int, {"unit": "ms"}]` or `Query[list[Annotated[int, {"unit": "ms"}]]]`. Parameters without a marker and
  query, header, cookie, path and form parameters were affected; with `stdlib_models="enforce"` or
  `response_validation="filter"` or `"strict"` also `Json[...]`, `Stream[...]` and return types. Such types now work
  like the same type with other metadata.
- With `response_validation="filter"` or `"strict"`, a list, string or number where a `TypedDict` is declared was
  reported as an internal `TypeError`. It is now a `response_validation_error` with the place in the log, like for other
  models. In a union, a member that takes the value is used, such as the list in `A | B | list[int]`. Responses with
  `Discriminated` unions of `TypedDict`s always failed with a 500; they now work.
- A `Discriminated` union whose classes refer to the union itself, such as a tree with `child: Tree | None` and
  `Tree = Discriminated[Leaf | Branch, "kind"]`, refused every valid value with a 422: "Expected one of:
  ["ForwardRef('leaf')", ...]". You are affected if the tag is declared as `kind: Literal["leaf"]` and the reference is a
  string, as with `from __future__ import annotations`. Bodies, streams, WebSocket messages and checked responses
  failed, and the OpenAPI document showed the wrong tags. If the classes spelled the union out instead of using a name
  for it, the import of the module never ended. Both now work.

## [1.16.6] - 2026-12-28

**What to do when you upgrade.** Look at this if a handler returns a tuple, or if you use Socket.IO.

A handler that returns a tuple it got with the request, such as `return body.pair`, now sends that tuple as a list, with
the status any other list gets. Until now lauren read a tuple of two or three values with a number in second place as
`(body, status)`. Look at three cases:

- A dataclass or Struct with a field that is declared as a tuple and whose `default_factory` makes an answer, such as
  `({"error": "none"}, 404)`: returned by the handler, it is now data with status 200. A plain default and the factory
  of a Pydantic model keep the status.
- An answer that your own code puts in such a field or parameter: `self.answer = ({"error": "denied"}, 403)` in a
  `__post_init__` or a model validator, or a pipe that returns one for a parameter declared as a tuple. It is now data
  with status 200 as well. Raise an `HTTPError` there, or return a `Response`.
- A status outside 100-999 in a returned tuple, such as `("a", 1000)` or `("a", True)`, is now an error (500).
  Earlier versions passed such a number on to the server.

If you use Socket.IO's `conn.call()`: the call now also fails with `"too_many_events"` when more than 32 MB of the
client's other events wait for the handler that called, not only when 64 events do. If your clients send that much,
start a background task that calls, and let the handler end.

If your Socket.IO clients send an `auth` payload of more than 64 KB of JSON: they are refused now. Raise the limit with
`@socketio_controller(..., max_auth_bytes=)`.

### Security

- **Clients could choose the status and headers of a response.** You are affected if a handler returns a tuple that came
  with the request, such as `return body.pair` with `pair: tuple[str, int]`. lauren read it as `(body, status)` or
  `(body, status, headers)`. With `tuple[str, int, dict[str, str]]` the client set any header, `Content-Type` and
  `Set-Cookie` included, so another website could make a visitor's browser run its script on your origin. Affected: all
  versions up to 1.16.5. Until you can upgrade, return a list: `return list(body.pair)`.
    - **The complete fix is `response_tuples="data"`** (see Added): no returned tuple sets a status any more. It is off
      by default, because it changes what `return body, 404` means.
    - Without it, tuples in parameters and fields that are declared as tuples are sent as data. So are they as the body
      of another answer, as in `return body.pair, 201`, and when an exception handler or interceptor returns them.
    - **Other tuples with values of the client can still set the status.** Return a list for data. This concerns a tuple
      that a pipe makes or picks from the body, or a validator makes, for a parameter or field that is not declared as a
      tuple, and one that a codec such as MessagePack makes in a `dict` or `Any`. It also concerns tuples that your
      handler or a library makes, such as `tuple(body.items)`, `body.model_dump()["pair"]`, `d.popitem()` and
      `cursor.fetchone()`. "Tuples from the request" in `docs/guides/response-contracts.md` has the whole list.
- **A Socket.IO client could fill the memory while a handler was busy.** You are affected if a Socket.IO handler
  uses `conn.call()`, or if several namespaces share a path or use `recovery=`. While a handler ran, up to 64 events of
  the client waited, 16 without a pending `call`, however large they were, and for every namespace of the connection. A
  client could make the server keep up to 1 GB per namespace, with the 16 MB per message that uvicorn allows, and
  several times that where namespaces share a path, because their events waited in decoded form. With `call()` on an
  endpoint that serves only `/`, `WsLimits(max_message_bytes=...)` did not help either, because it was applied to an
  event only once the handler was done. Affected: 1.16.0 to 1.16.5. Until you can upgrade, lower the message size of
  the server, such as `uvicorn --ws-max-size 100000`; the limit is per message: choose it as low as your events allow.
  uvicorn's `websockets` implementation keeps up to 32 unread messages of its own; `--ws-max-queue` lowers that.
    - Once the waiting events of a connection take more than 32 MB of memory, attachments included, the server reads no
      further until a handler is done. One event alone may be larger. If the handler itself waits for a `call`, that
      call fails with `"too_many_events"`.
    - When a handler's call fails for that reason, the calls of background tasks are still answered. But while another
      handler is busy and that many events wait for it, the server reads nothing: a task's call can then time out, and
      a client that leaves is noticed only when the handler is done.
    - A message above `max_message_bytes` ends the reading. The events before it are handled, then the connection is
      closed (1009). A pending `call` fails with `"disconnected"`.
- **A Socket.IO client could keep a large `auth` payload in memory.** You are affected if you use
  `@socketio_controller` or `SocketIOProtocol`. The `auth` a client connects with had no size limit of its own, and it
  is kept in decoded form while the client is connected, once for each namespace: 8 MB sent over 8 namespaces held
  174 MB. With `recovery=` it is kept for up to `max_disconnection` seconds longer; lower `max_sessions` if that is too
  much. It may now have 64 KB of JSON, `max_auth_bytes=` changes that. A client that sends more gets a
  `connect_error` with the message `auth is too large`; an endpoint that serves only `/` also closes the connection
  (1009). Affected: 1.16.0 to 1.16.5. Until you can upgrade, lower the message size of the server, such as
  `uvicorn --ws-max-size 100000`.
- **A Socket.IO client could leave a binary event unfinished.** You are affected if you use `@socketio_controller` or
  `SocketIOProtocol`. A client could announce an event with an attachment and never send the attachment. The JSON of the
  event stayed in memory in decoded form, about 20 times its size, while the client was connected: 4.2 MB sent held
  95 MB. A large one now waits as text. Affected: 1.16.0 to 1.16.5. Until you can upgrade, lower the message size of the
  server, such as `uvicorn --ws-max-size 100000`.

### Added

- `LaurenFactory.create(..., response_tuples="data")` turns off the short form `return body, status` for this app;
  mounted apps have their own setting. Every returned tuple is then a JSON array, so a database row such as
  `("ann", 404)` can no longer set the status or headers of a response. Only a `Response`, a typed result such as
  `Created(...)` and `status_code=` do. This also holds for exception handlers and interceptors. The default,
  `"status"`, stays. Replace your `return body, status` before you switch: an annotation such as `-> tuple[User, int]`
  stops the app at startup, but without one `return {"error": "gone"}, 404` becomes a 200. A warning in the log, once
  for each route, names those that still return such a tuple. The
  [guide](https://github.com/lauren-framework/lauren-framework/blob/main/docs/guides/response-contracts.md) shows how.

### Fixed

- **A client that reads slowly could lose its connection.** You are affected with 1.16.4 and 1.16.5 on uvicorn without
  TLS if a client takes a large response, stream or WebSocket message slowly. `send_timeout`, 60 seconds by default, is
  for clients that take nothing, but lauren saw progress only when the system took more data from the server. With a
  full send buffer of 4 MB, the most Linux uses by default, that is once per megabyte or more: a client that read a
  steady 20 KB/s was cut off, and with `send_timeout=1` so was one with 500 KB/s. Until you can upgrade, raise
  `LaurenFactory.create(..., send_timeout=)`. On Linux everything the client receives counts now; on other systems
  nothing changes.
- **With Socket.IO namespaces, a background task's `conn.call()` could hold up the shutdown.** While a handler was busy
  and the client's events waited for it, the call ended only with the grace period, as `"disconnected"`. It now fails at
  once with `"shutdown"`, as it did on an endpoint that serves only `/`.

## [1.16.5] - 2026-12-28

**What to do when you upgrade.** Look at this if a route takes `Stream[T]`: one record larger than `max_body_size`, 1 MB
by default, is now answered with 413, or with an error record if the response has started. If your clients send larger
ones, raise it with `@post(..., max_body_size=)` or `LaurenFactory.create(..., max_body_size=)`.

### Security

- **A tiny body could keep a worker busy for minutes.** You are affected if a request body, WebSocket message or stream
  item has a type in which unions of models contain each other, such as a dataclass or `TypedDict` with the field
  `child: A | B | None` in both `A` and `B`. The work doubled with every level of nesting: 150 bytes with 12 levels took
  over a second, and each further level twice as long. Nothing else ran in that worker meanwhile. `TypedDict`s were
  affected by valid bodies too, and so were responses of such types with `response_validation=`. Affected: 1.11.0 to
  1.16.4, also with the default `ValidationPolicy`, which only logs what does not fit. Until you can upgrade, refuse
  bodies nested deeper than you need, about 8 levels, before such a route reads them. For JSON bodies,
  `ValidationPolicy(stdlib_models="legacy")` helps as well, but it turns their validation off.
  Each member of a union now judges the same part of a value once. What apps notice:
    - `lauren.validation.validate()` and request errors are the same as before. Only the checks of `app.reflect`
      can list fewer issues for a union: at most `max_issues`.
    - Unions take somewhat more time, up to about 40 % more; twice as long if their models have a `__post_init__`.
    - `__post_init__` runs less often: no longer again for every member that reads the same part. Code that counts its
      calls sees fewer of them. What it changes in a model that is then refused still never shows in the result.
    - A body is refused with 422 and "the value is nested too deeply" if several models of a union accept the same large
      part, their own `__post_init__` refuses it, and this repeats over about five levels or more. For such a body
      1.16.4 read that part hundreds of times. Small bodies are only refused when they are nested far deeper.
    - WebSocket messages and stream items of such types get the same value from Pydantic as before, also with the
      default `ValidationPolicy`. Only for a value that would need far more work than its size does lauren now ask
      Pydantic part by part. `detail.errors` of a refused one then lists what lauren found, at most `max_issues`
      entries. Beyond about 20 levels a very large one is refused with "the value is nested too deeply".
      If a model with strict fields is part of the same type, lauren cannot ask for a part: then a value is refused
      that way when it is large and nested deeper than about 10 levels, or fewer with many models in the union.
    - This release covers dataclasses, `TypedDict`s and `NamedTuple`s. For recursive unions that contain a Pydantic
      model or a dataclass from `pydantic.dataclasses`, or are part of one, put a discriminator on each of them
      (`Field(discriminator="kind")`) and limit how deeply a body may be nested.
- **One record of a `Stream[T]` body could fill the memory.** You are affected if a route takes `Stream[T]` and clients
  reach your app without a proxy that limits the size of a request body. `max_body_size` did not count for such routes: a
  client that never ended its record made the worker keep everything it sent. The work grew with the square of the size
  as well, because every chunk copied what was there already. Affected: all versions up to 1.16.4. Until you can
  upgrade, limit the size of request bodies in the proxy, or use the `body_size_limit` middleware (since 1.15.0). It
  limits POST, PUT and PATCH; if a route with `Stream[T]` has another method, name it in `methods_with_body=`. Both
  limit the stream as a whole.
    - One record may now be as large as `max_body_size` of the route or app. A larger one raises `RequestBodyTooLarge`:
      the client gets a 413, or an error record if the response has started. The stream as a whole still has no limit,
      because a feed may have no end.
    - A server-sent event counts as it was sent, up to the blank line: all of its lines, with field names, comments and
      the line breaks between them.
    - Server-sent events with `\r\n` line ends were never told apart, and the handler got none of them. Such a body now
      gets a 413 once it is larger than the limit; raising the limit does not help, sending `\n` does.
- **A cookie that was logged out was valid again just before it expired.** You are affected if you use the cookie store
  with a `revocation_store`. The entry that a cookie is revoked was removed up to a second before the cookie expired. In
  that time somebody with a copy of the cookie was logged in with it. The same holds for the old cookie after
  `session.regenerate_id()`.
    - Up to 1.16.2, with `rolling=True` or `idle_timeout`, they could have the cookie renewed in that second, and then
      stayed logged in.
    - In 1.16.3 and 1.16.4 only configurations without both are affected, and the cookie cannot be renewed beyond its
      expiry.
    - Affected: 1.8.1 to 1.16.4. Until you can upgrade, call `revoke_user()` at logout, which logs the user out
      everywhere. The entry now stays until the cookie has expired.
- **The body of a 204 could pass for the next response.** You are affected if a handler or middleware gives a response
  with status 204 a body that contains what a client sent, such as `Response(text, status=204)`, and the app runs on
  uvicorn with `httptools`, its default when that is installed. The body was sent although a 204 has none, and a client
  or proxy that keeps the connection could read it as the answer to its next request. Routes declared with
  `status_code=204` and a return type were already refused at startup. Affected: all versions up to 1.16.4. Until you
  can upgrade, return 204 without a body, or run uvicorn with `--http h11`. What apps notice:
    - The body or stream of a 204 or 304 is no longer sent; a stream is closed without being read. A
      `transfer-encoding` header that a handler set on such a response is dropped.
    - With `h11`, and for a 304 with `httptools`, such a response ended the connection with an error in the log. It is
      now a normal response.

### Fixed

- **A blank line or an SSE comment between the records of a `Stream[T]` body broke the stream.** You are affected if
  clients send such lines, for example `: ping` to keep the connection open. The request failed with a `RuntimeError` or
  `RecursionError`, or the handler got an `asyncio.Future` as an item, which was not checked against `T`. Blank lines and
  comments are now skipped.

## [1.16.4] - 2026-12-28

**What to do when you upgrade.** A client that takes nothing of what is sent to it for 60 seconds now loses its connection.
Clients that read slowly are not affected. If yours may pause for longer, such as phones that sleep during an event
stream, raise `LaurenFactory.create(..., send_timeout=)`; `None` brings back the waiting without a limit.

### Security

- **Clients that read nothing could hold connections open for ever.** You are affected if clients reach your app without
  a proxy that limits this (nginx does, after 60 seconds). A client that asked for an event stream or a download, or
  opened a WebSocket whose handler sends to it, and then stopped reading kept the handler, the request-scoped providers
  (such as a database session) and the connection for as long as it liked. 1.16.3 had solved this only for groups,
  channels and heartbeats. Affected: all versions up to 1.16.3. Until you can upgrade, put such a proxy in front, or set
  `TCP_USER_TIMEOUT` on the listening socket (Linux).
    - A WebSocket handler that waits for such a client gets a `ConnectionAbortedError`; `@on_disconnect` runs with `1013`.
    - With servers other than uvicorn everything of the app is released, but the socket stays open until the client reads
      or leaves.
    - A client that takes a little every minute can still keep its connection.

### Added

- `LaurenFactory.create(send_timeout=60.0)`, see above and "Clients that take nothing" in `docs/guides/websockets.md`.

## [1.16.3] - 2026-12-25

**What to do when you upgrade.** Look at this if you use `BroadcastGroup` without `ChannelsModule`: a client that does not
take a message of `broadcast()` or `emit()` within 20 seconds is now disconnected (code `1013`). Until now everybody who
wrote to the group waited for it. If your clients can need longer, for messages of several megabytes or on very slow
networks, provide a subclass with a higher `send_timeout`; `send_timeout = None` brings the old waiting back
(`docs/guides/websockets.md`). If you keep sessions in a `SessionStore` of your own, see the first entry below.

### Security

- **A logout could be undone.** You are affected if you keep sessions on the server (`InMemorySessionStore`, a `Store`
  such as Redis, or a `SessionStore` of your own), or if you use the cookie store with a `revocation_store` and call
  `session.regenerate_id()` outside the login. When a request of the same session was still running during the logout
  and then saved the session, the user was logged in again: with the old cookie in the first case, with a new one in the
  second. Somebody with a stolen cookie could provoke this with slow requests. A session that has ended now stays ended;
  what the slower request wrote is dropped. Affected: 1.8.0 to 1.16.2 (cookie store: from 1.8.1). Until you can upgrade,
  set a `revocation_store` and call `revoke_user()` at logout, which logs the user out everywhere. What apps notice:
    - `session.clear()` ends the session even if something is put into it afterwards, and so does taking the user
      (`user_id_key`) out of it. What is left moves to a new session id.
    - A `Store` gets one small key per ended session (`ended:<id>`), which expires after a day, and one more request
      each time a loaded session is saved.
    - With a `SessionStore` of your own, `load()` is called once more before a loaded session is saved. That covers a
      logout that is over by then, not one at the very same moment. For the full guarantee, use a `Store` with
      `StoreSessionStore`.
    - While workers with 1.16.2 and 1.16.3 share a store, the older ones can still bring a session back.
- **One client could stop a whole WebSocket room.** You are affected if you use `BroadcastGroup` without
  `ChannelsModule`. A client that stayed connected but stopped reading blocked `broadcast()` and `emit()` for good, and
  with them every handler that wrote to the room. All members are now sent to at the same time, and one that has not
  taken the message after `BroadcastGroup.send_timeout` (20 seconds) is disconnected. Such a client also outlived
  `idle_timeout`, the heartbeat timeout of Socket.IO and the disconnection of slow `channels.stream()` readers, because
  those waited for it as well. They now end the connection. Affected: all versions up to 1.16.2 (timeouts: from 1.14.0;
  `channels.stream()`: from 1.15.0). Until you can upgrade, import `ChannelsModule`, or set `TCP_USER_TIMEOUT` to 30
  seconds or more on the listening socket (Linux). What this does not change:
    - `await ws.send_json(...)` in a handler, other event streams and downloads still wait for their own client without a
      limit. The WebSocket guide shows how to set one.
    - Only uvicorn lets lauren end the TCP connection itself. With other servers everything of the app is released, but
      the socket stays open until the client reads or leaves.
- **A client that left could freeze the worker.** You are affected if a stream (`EventStream`, `StreamingResponse[T]`,
  `Response.stream`, `Response.sse`) or a WebSocket handler sends without ever waiting for anything else, such as a
  generator over data in memory or a synchronous source. When its client left, uvicorn's `send()` returned at once every
  time, nothing else ran in that worker any more, and nobody noticed that the client was gone: an endless producer froze
  the worker for good, a finite one until it was done. Streams now let other work run every 20 ms, WebSockets after every
  64 messages. Affected: all versions up to 1.16.2. Until you can upgrade, put `await asyncio.sleep(0)` into the loop.
- **"Log out everywhere" could lose against an older one.** You are affected if you call `revoke_user()` with a shared
  `Store` such as Redis. When two calls for one user overlapped, the earlier time could overwrite the later one. A
  session that began between them, for example the one of somebody who knew the password, then stayed valid. The time
  now never goes back. Affected: 1.11.0 to 1.16.2. There is no workaround. `revoke_user()` now takes a short lock
  (`lock:user:<id>`); if it cannot get it within 5 seconds, it writes without.

### Changed

- A `broadcast()` to very many clients takes somewhat longer, because each send is a task of its own: for 1,000 clients
  that all read, 1.0 instead of 0.4 ms on Python 3.12, 2.9 instead of 0.5 ms on 3.11.

## [1.16.2] - 2026-12-25

**What to do when you upgrade.** The change most likely to break an app that works today: `ProxyConfig` no longer reads the
host and port that a proxy forwards. If your proxy replaces the `Host` header and sends the public name in
`X-Forwarded-Host` (or as `host=` in `Forwarded`), check that it overwrites that header on every request, then pass
`ProxyConfig(trusted=[...], trust_host=True)`. If the public port comes only in `X-Forwarded-Port`, pass
`trust_port=True` on the same condition. Without these options, `trusted_hosts` answers `400`, routes with `host=`
answer `404`, and links and `https_redirect` show the internal name or lack the port; lauren logs one warning with both
names. Nothing changes for proxies that pass `Host` on.

### Security

- **`@cache_response` mixed up hosts.** You are affected if you use it in an app that answers under several host names,
  such as `host="{tenant}.example.com"`, or whose cached responses contain links (`url_for`, `request.host`). One tenant
  could get the cached response of another, and a request with a forged `Host` header could put links to that host into
  the response that others received. The key now has the scheme, host, port and `root_path`, also with `key=`. Affected:
  1.12.0 to 1.16.1. Until you can upgrade, pass `key=lambda ctx: ctx.request.host`, combined with your own key. What
  apps notice:
    - Responses cached before the upgrade are not used any more.
    - Every host name of an app has its own entries. Clients can create entries with made-up `Host` headers; use
      `trusted_hosts` against that (`docs/guides/caching.md`).
- **`@idempotent` mixed up hosts.** You are affected if you use it without `scope=` in an app that serves several
  tenants by host name. A retry at another host got the stored response of the first, for callers with the same
  credentials (or none), key and payload. It now gets a `422` (`idempotency_caller_mismatch`), and the handler does not
  run. Affected: 1.12.0 to 1.16.1. Until you can upgrade, pass a `scope=` that contains `ctx.request.host`. What apps
  notice:
    - 1.16.1 did not store the host. A retry of a request that it finished gets the same `422` until the stored response
      expires (`ttl`, one day by default). While workers with both versions share a store, no retry runs the handler a
      second time; a 1.16.1 worker still answers retries at any host.
    - `scope=` works as before: its result alone decides who shares a key. If ids are only unique per tenant, add
      `ctx.request.host` to it.
- **WebSocket connections that were never cleaned up.** You are affected if you have a WebSocket gateway on an ASGI
  server that raises when a message is sent to a client that is gone; uvicorn does with `wsproto` and
  `websockets-sansio`, its default when `websockets` is installed. When a client left while `@on_connect` ran, or before
  the handshake was finished, its socket stayed in its `BroadcastGroup`s and channel topics, its user stayed listed in
  presence, and its request-scoped providers (such as a database session) stayed open, all until the worker stopped. An
  attacker only needs to connect and drop the connection again and again, without logging in, if the gateway opens a
  resource or joins a group before it turns them away. All of it is now released however the connection ends. The log
  shows the error of the application, not the one from telling the client. Affected: all versions up to 1.16.1. Without
  an upgrade, wrap the app you give to the server. This does not help if the gateway's constructor raises:

    ```python
    def ignore_failed_close(app):
        async def wrapped(scope, receive, send):
            async def tolerant(message):
                try:
                    await send(message)
                except Exception:
                    if message["type"] != "websocket.close":
                        raise

            await app(scope, receive, tolerant if scope["type"] == "websocket" else send)

        return wrapped
    ```

- **A client could appear as the proxy itself.** You are affected if you use `ProxyConfig(headers="forwarded")` or
  `"both"` together with guards that let internal addresses in, or with rate limits per client. When a client sent a
  `Forwarded` header that cannot be parsed, for example with an open quote, `request.client` was the address of the
  proxy, even if the proxy had added the right one. The header is now read from the right, so nothing a client sends
  hides what the proxy adds. If the proxy's own element cannot be read, `request.client.host` is `"unknown"`. Affected:
  1.12.0 to 1.16.1. Until you can upgrade, let the proxy replace `Forwarded` instead of adding to it, or use the default
  `headers="x-forwarded"` if it sets those headers.
- **Clients could choose the public host.** You are affected if you use `ProxyConfig` and your proxy does not overwrite
  or remove `X-Forwarded-Host`, `X-Forwarded-Port` and `Forwarded`. Most proxies pass on headers they do not set, and
  lauren cannot see who wrote one, so a client could choose the host in links, redirects and host routing. The nginx
  example in the guide had this gap; it now removes these headers (`docs/guides/urls-and-proxies.md`). The host and port
  are now read only with `trust_host` and `trust_port`, see above. Affected: 1.12.0 to 1.16.1. Until you can upgrade,
  let the proxy overwrite or remove the three headers. Two settings now log a warning at startup:
    - `headers="both"`: a client can choose its own address with whichever header the proxy does not set. Name the one
      it sets.
    - `server_applied=True` without a `trust_` option, as it now reads nothing.
- **Emptying a cookie session did not log out.** You are affected if you use `SignedCookieSessionStore` without
  `rolling=True` and end sessions with `session.clear()` or by deleting the last key. The browser kept its cookie, and
  the next request had the old data again. The response now deletes the cookie, and with a `revocation_store` a copy of
  the old cookie is refused as well. Without one, a copy works until it expires, as it does after
  `session.invalidate()`. Use `session.invalidate()` for a logout: after `session.clear()` and a new flash message, a
  copy of the old cookie works until it expires, also with a `revocation_store`. Affected: 1.8.0 to 1.16.1. Not
  affected: `session.invalidate()` and server-side stores.
- **"Log out everywhere" did nothing for some user ids.** You are affected if you call `revoke_user()` with ids that are
  not strings, such as `42`, and use the default `InMemoryRevocationStore`; with a member of a `class Id(str, Enum)` and
  a `Store` such as Redis; or if a user has the id `0`, with any revocation store. The user's other sessions stayed
  logged in, without an error. Ids are now compared as text, a member of an enum counts as its `value`, and
  `revoke_user(None)` raises a `TypeError`. If you wrote a revocation store of your own, convert the id with `str()` in
  `revoke_user` and `user_cutoff`, and pass it the `value` of an enum. Affected: 1.8.1 to 1.16.1. Not affected: plain
  string ids. Cookies of the `SignedCookieSessionStore` from before you set a `revocation_store` still cannot be
  revoked; they work until they expire.
- **Models inside other types were not validated.** You are affected if you take JSON as `Json[list[Model]]`,
  `Json[Model | None]`, `dict[str, Model]`, a union, a tuple, or a dataclass or `TypedDict` with a model in a field,
  where the model is a Pydantic model or a `msgspec.Struct`. Under the default `ValidationPolicy(stdlib_models="warn")`
  an invalid value was logged and still reached the handler. It now gets a `422`, like a body that is the model itself.
  The same goes for WebSocket payloads and `Stream[T]` items with a Struct inside another type. Valid values reach the
  handler as before, as plain dicts. Affected: 1.0.0 to 1.16.1; before 1.11.0 there was no `ValidationPolicy` to turn
  this check on. Not affected:
    - `stdlib_models="enforce"`. (`"legacy"` still checks nothing inside such types.)
    - Types that are the model itself. For a Pydantic model that holds in every version, for a Struct since 1.1.0
      (`Json[Struct]` bodies) and since 1.5.0 (WebSocket payloads and stream items).

    This includes types that lauren cannot validate itself: `deque`, `Iterable`, `Collection`, `OrderedDict` and
    `defaultdict` of models, generic dataclasses such as `Page[Model]`, and dataclasses with a model beside a field of an
    unsupported type. Still not checked are models that only a container class of your own or of another library holds
    (`MyBox[Model]`), models in a union with a type that nobody can validate (`Model | MyClass`), and generic classes
    nested more than 10 deep. At startup the log names every parameter of such a type with the words "is not validated
    natively"; `stdlib_models="enforce"` refuses to start with one.

    A value nested so deeply that it cannot be checked now gets a `422`, even if it is valid: in bodies, where unions
    with a model stand directly in each other from about 150 levels; in WebSocket payloads and stream items that Pydantic
    does not validate, at Python's recursion limit. Accepting it would let a client switch the check off. Other bodies
    are checked at any depth.
- **WebSocket payloads and stream items were not validated without Pydantic.** You are affected if Pydantic is not
  installed and you use `body: Json[T]` in a gateway or `Stream[T]` with dataclasses, `TypedDict`, `NamedTuple`,
  scalars, enums or containers. Under the default policy, invalid values were logged and reached the handler. They are
  now refused, as they are with Pydantic. Valid values reach the handler as before, unconverted. What Pydantic accepts
  is not refused, such as a Unix timestamp for a `datetime` or `true` for an `int`. Affected: 1.0.0 to 1.16.1, except
  with `"enforce"`; `"legacy"` keeps the old behaviour. With Pydantic installed you are affected too for types that it
  does not validate:
    - `Discriminated[A | B, "key"]`, since 1.5.0, which added it. Only the tag was checked.
    - Types that contain a `msgspec.Struct`, in all their fields. For a dataclass with a Struct and a field
      `when: datetime`, `"when": "tomorrow"` reached the handler and is now refused.
    - Other types that Pydantic cannot handle and lauren can.

    Unchanged: JSON bodies made only of dataclasses, `TypedDict` and scalars are still only logged when invalid under
    the default policy; `stdlib_models="enforce"` refuses them.
- **Text could forge server-sent events.** You are affected if you send text from users to other clients in an event
  stream and not as JSON, take event names, ids or `kind` from users, or read streams with a Python client that lauren
  generated. Text with line breaks could add events with any
  name, data, `id` and `retry`. Affected: all versions up to 1.16.1, in these places:
    - `EventStream`, `ServerSentEvent` and `format_sse_event` with `str` or `bytes` as data or comment did not treat a
      carriage return (`\r`) as a line end. `channels.stream()` did the same with text sent by
      `BroadcastGroup.broadcast(str)`. Data that is encoded as JSON, such as that of `channels.broadcast(...)`, was
      safe for browsers.
    - `Response.sse(...)` wrote strings, and `event` and `id` of mappings, without looking for any line break.
    - `StreamingResponse[T]` wrote the item's `kind` into the `event:` line in the same way.
    - Generated Python clients also split lines at U+2028, U+2029 and U+0085, which JSON leaves as they are. Text from
      users could forge events for them inside JSON too, or make them raise an error. lauren now escapes the three
      characters in the JSON of streams, which protects clients you generated before. **Generate your Python clients
      again** if a stream sends text that is not JSON.

    Now `\r\n` and `\r` in data and comments count as line ends like `\n`, and the client reads each of them as `\n`. In
    event names and ids they are replaced or removed. Text that needs its `\r` must be sent as JSON. Without an upgrade,
    send text from users inside of JSON (`{"data": {"text": text}}`), or use `EventStream` and replace the line breaks
    first: `text.replace("\r\n", "\n").replace("\r", "\n")`. For `Response.sse(...)` replacing them does not help. Take
    event names, ids and `kind` from a fixed set of values. For generated Python clients, send
    `json.dumps(...)` as the text: it escapes the three characters by default.
- **Two redirects could lead to another site.** You are affected if you use `StaticFilesModule` at the prefix `/`, or
  `RoutingConfig(trailing_slash="redirect", match_raw_path=True)`. `Location` now starts with a single `/`, and a
  backslash is encoded.
    - `StaticFilesModule` answered `//evil.example/..%2fdocs` with `Location: //evil.example/../docs/` if `docs` was a
      directory with an index file. Affected: 1.14.0 to 1.16.1. A prefix such as `/static` is not affected. Until you
      can upgrade, pass `index=None` or use a prefix.
    - The routing options answered `/\evil.example/` with `Location: /\evil.example`. Affected: 1.12.0 to 1.16.1. Until
      you can upgrade, leave out one of the two.

### Fixed

- With `InMemoryRevocationStore`, `session.regenerate_id()` keeps this device logged in after `revoke_user()`, as the
  guide for "log out everywhere" says. Before, this device was logged out too. With a shared `Store` such as Redis, or a
  revocation store class of your own, `revoke_user()` still logs out this device; the guide now says so and shows how to
  send the user to the login (`docs/guides/sessions.md`).
- With a revocation store, a login in a browser with an anonymous session from before the user's last `revoke_user()`
  works if it calls `session.regenerate_id()`; it had no effect. Without that call it still has none.
- `InMemoryRevocationStore`: a second `revoke_user()` for the same user never moves the cutoff back or ends it sooner.
- `ProxyConfig`: a port such as `²` in a forwarded header is ignored. Before, the request failed with a `ValueError`.
- One fire of an `exclusive=True` job could run on two workers, in every version since 1.11.0. The claim on a fire
  lasted only for the job's `timeout`, else its period up to one hour. A worker that got to the fire later ran it again:
  with a `jitter` longer than that, after a blocked event loop or a suspended machine, from a queue, or with a clock a
  few seconds behind. The claim now lasts until after the next fire. What apps notice:
    - `SchedulerLock.acquire` gets a longer `ttl`. Custom locks need no change.
    - A queued fire that waited so long that its claim may have run out is skipped (`JobSkipped`, reason `"misfire"`).
    - Until every worker has this version, a fire that an older worker claimed can still run twice.
    - The scheduling guide lists what `exclusive` guarantees and what it does not.
- A WebSocket payload or stream item declared as `T | None` with a dataclass or `TypedDict` accepts `null` also without
  Pydantic installed, and when the type contains a `msgspec.Struct`.
- `StreamingResponse[T]`: when the response could not be started because the client had left, the producer's `finally`
  block did not run right away.

## [1.16.1] - 2026-12-25

### Changed

- `Accept` (on routes with `produces=`) and `Accept-Encoding` headers that repeat are parsed once. A small
  `produces=` route takes about half the CPU time for a browser's `Accept`, and the `compression` middleware itself about
  a sixth less. At most 256 results are kept for each, none for a header that comes only once or is longer than 256
  characters.

### Security

- `@idempotent` without `scope=` could answer one user with the stored response of another who had sent the same
  `Idempotency-Key` and the same payload, and did not run the second user's request. Callers are now told apart by
  their `Authorization` or API-key header and by their session (`docs/guides/caching.md`). What apps without `scope=`
  notice:
    - A retry with a renewed token, or after a new login, runs the handler again. Pass `scope=` with the user's id to
      avoid that.
    - Without a session or bearer token, a retry with other cookies gets a `422` (`idempotency_caller_mismatch`).
    - Responses stored before the upgrade do not say whose they are. A retry of such a request gets the same `422` until
      the stored response expires (`ttl`, one day by default); the handler does not run a second time.
    - `scope=` functions that return `None` or an empty string are treated the same way. Before, all their callers shared
      one set of keys.
    - While workers with 1.16.0 and 1.16.1 share a store, routes without `scope=` behave like this. A 1.16.0
      worker never sees what the new version stored: a retry that reaches it runs the handler again, and nobody gets
      another caller's response from there. The same goes for a rollback. A new worker answers a retry of a request that a
      1.16.0 worker finished with the `422` above. If the first request is still running on a worker with the other
      version, the retry runs the handler at the same time. 1.16.0 workers still mix up callers among themselves, until
      the last one is gone. Routes whose `scope=` returns an id work across both versions.

### Fixed

- `@idempotent`: a retry could run the handler again although the first request had finished or was still running. Now:
    - A retry of a streamed response, or of one the store rejected, gets a `409` (`idempotency_response_not_stored`).
      Before, the handler ran again.
    - A handler that runs longer than `lock_ttl` keeps its key.
    - A store that fails after the handler no longer turns its response into a `500`; the error is logged.
    - A time budget that runs out while the response is being stored no longer loses it.
- OpenAPI lists the key header of `@idempotent` routes and their `400`, `409` and `422` answers.
- `RedisRateLimitStore.from_url` with redis-py 8: from the 101st request at the same time, the store raised
  `MaxConnectionsError` and the request failed with a `500` (or passed without a limit with `fail_open=True`). Requests
  now wait for a free connection.

## [1.16.0] - 2026-12-25

### Added

- `ctx.stopping` and `await ctx.wait_stopping()` on `RequestContext`: a handler, stream producer, WebSocket handler,
  background task or job learns that the app is about to stop, and can end long work itself, for example with a last
  event that says where to resume (`docs/guides/server-sent-events.md`).
- `StaticFilesModule.for_root(cache=StaticFileCache(...))` keeps small static files in memory. `max_bytes` bounds the
  memory, and `check_interval` how long a change can go unnoticed (one second by default). Off by default
  (`docs/guides/proxy-and-static-files.md`).
- With `lauren.middlewares.compression`, files in a `StaticFileCache` are sent compressed. Each is compressed once per
  algorithm and kept in the cache, inside `max_bytes`. Other files are still sent as they are.
  When the cache is too small to keep the result, files are sent uncompressed instead of compressed on each request.
- With a `StaticFileCache`, `spa_fallback` answers deep links from memory. A file created at such a path shows after
  `check_interval` at most.
- `MergePatch[Model]` (`docs/guides/merge-patch.md`): JSON Merge Patch (RFC 7396) request bodies.
  `changes.apply(current)` returns a new, validated instance, and `fields_set` / `fields_removed` tell absent members
  from `null`. Works with Pydantic models, `msgspec.Struct`, dataclasses and `TypedDict`. Such a route accepts
  `application/merge-patch+json` and `application/json`, and OpenAPI describes a `<Model>Patch` body.
- `lauren.middlewares.compression` compresses responses with Zstandard, Brotli or gzip, whichever the client's
  `Accept-Encoding` prefers; the order of `algorithms` breaks ties. Unlike `gzip`, it also compresses streams, and
  flushes each chunk. Server-sent events and files are left alone. `gzip` is unchanged.
- `lauren.middlewares.decompression` accepts request bodies compressed with gzip, Brotli or Zstandard. They are decoded
  while they are read, and never beyond `max_body_size` or its own `max_bytes`, which count decompressed bytes. Other
  codings get a `415` that lists the supported ones.
- Extras `brotli` and `zstd` install the libraries for both (Python 3.14 has Zstandard built in). There is no new
  required dependency.
- Socket.IO binary events and acks (`docs/guides/socketio.md`). Buffers from the client reach `@on_socketio_event`
  handlers as `bytes`, and `bytes`, `bytearray` or `memoryview` values in `conn.emit`, `conn.send_ack` or a returned
  ack are sent as attachments. `max_attachments=` (default 10) and `max_payload_bytes=` bound the attachments of one
  inbound packet; a client that exceeds them or breaks the binary framing is disconnected.
- `await conn.call(event, *args, timeout=10.0)` on `SocketIOConnection` (`docs/guides/socketio.md`) emits a Socket.IO
  event and returns the client's acknowledgement, binary values included. It works inside a handler, whose
  connection otherwise handles one event at a time. `SocketIOCallTimeout` (a `TimeoutError`) is raised after
  `timeout`, and `SocketIOCallError` at once when the client leaves, the app shuts down or too much is pending.
- Socket.IO namespaces (`docs/guides/socketio.md`): `@socketio_controller(path, namespace="/admin")`. Controllers with
  the same path serve their namespaces over one connection. Each namespace a client joins has its own `sid`, `auth`
  payload (`conn.auth`, or `SocketIOAuth` in a guard), guards, interceptors, DI scope and `connect` / `disconnect`
  events. A refused namespace gets a `CONNECT_ERROR` and the others stay up. The same path and namespace twice fails
  startup.
  At shutdown the shared connection closes once, with the code of `ws_shutdown=`, and clients reconnect to all
  their namespaces.
- Socket.IO connection state recovery (`docs/guides/socketio.md`), off by default:
  `@socketio_controller(path, recovery=SocketIORecovery())`. A client that lost its connection for up to
  `max_disconnection` seconds gets back its `sid`, state, rooms and the events it missed, and `conn.recovered` is
  `True`. What is kept is limited by `max_events`, `max_bytes` and `max_sessions`, in one process. Guards run again, and
  a client with other credentials, or one that would miss something, gets a plain new connection.
- `await rooms.emit(group, event, *args, exclude=None)` on `BroadcastGroup` (`docs/guides/socketio.md`) sends a named
  event to a group, encoded once, in each member's wire format. Socket.IO clients get all arguments, binary ones
  included, in their namespace. With `ChannelsModule` it reaches every worker; all of them must run this version before
  you emit several arguments or binary values, because older ones cannot read such messages. A custom `PubSub` that does
  not use `ChannelMessage.to_wire()` must carry the new `attachments` field.
- `concurrency_limit` in `lauren.middlewares` (`docs/guides/middlewares.md`): runs at most `max_in_flight` requests at
  once in a process, lets `max_queue` more wait in line for up to `queue_timeout` seconds, and answers the others with a
  `503` (`overloaded`) and `Retry-After`. A slot is held until the response is over, streams included. `key=` gives every
  key a limit of its own.
- `lauren.metrics` (`docs/guides/metrics.md`): `MetricsModule.for_root()` records request count, duration, response size
  and requests in flight, plus WebSocket connections, labelled by method, route template and status, and serves them at
  `/metrics` in the Prometheus text format or OpenMetrics. `MetricsRegistry` is injectable for your own counters, gauges
  and histograms; each metric holds at most `max_series` label combinations. No new dependency, and no cost unless
  imported.
- `103 Early Hints`: `await request.send_early_hints(Link.preload("/app.css", as_="style"))` tells the browser what to
  load before the response is ready, and `@early_hints(...)` declares fixed links on a route, controller or module. It
  needs a server with the ASGI extension `http.response.early_hint`, such as Hypercorn over HTTP/2; elsewhere nothing is sent.
  `TestResponse.early_hints` lists what a response got (`docs/guides/early-hints.md`).
- `ws_shutdown=WsShutdown(code=1001, reason=..., grace=5.0, spread=0.0)` on `LaurenFactory.create` and `Lauren(...)`:
  how WebSocket connections end when the app shuts down. `app.close_websockets()` and
  `install_signal_handlers(app, hand_over=True)` do it before uvicorn cuts the connections
  (`docs/guides/websockets.md`).
- `on_shutdown="end"` on a route, `EventStream` or `Response.stream` ends an endless stream cleanly when the app shuts
  down: the producer is closed and the response completed, so `EventSource` clients reconnect. Without it a stream may
  finish until `drain_timeout`, as before. `stream_shutdown=StreamShutdown(event_streams="end", grace=5.0, spread=0.0)`
  chooses it for all event streams, and sets the pace. `channels.stream()` responses, which already ended at shutdown,
  follow that pace too (`docs/guides/server-sent-events.md`).
- `lauren.servers.serve_hypercorn(app, config, shutdown_delay=0.0)` runs an app under hypercorn and stops it gracefully:
  WebSockets and endless streams are ended first, other requests have `config.graceful_timeout` seconds, and a second
  signal skips the waiting. On Python 3.12.1 and newer, hypercorn alone waits for open connections without a limit.
  hypercorn stays an optional dependency (`docs/guides/websockets.md`).
- `client.shutdown(drain_timeout=10.0)` on `TestClient` and `AsyncTestClient` shuts the app down while WebSockets and
  streams are open, to test `@on_disconnect` and stream cleanup. `ws.wait_closed()` returns the close code, and
  `response.aborted` tells a stream that was cut off from a completed one (`docs/guides/testing.md`).
- `client.shutdown(server="uvicorn")` imitates uvicorn without `install_signal_handlers(hand_over=True)`: it closes every
  WebSocket with `1012` and waits for open responses before the app hears of the shutdown.
- `app.close_connections()` ends WebSocket connections and these streams before the server stops. uvicorn and hypercorn
  wait for open responses before they send `lifespan.shutdown`, so one open feed kept them running.
  `install_signal_handlers(app, hand_over=True)` calls it.
- Files answer a request for several ranges (`Range: bytes=0-99,200-299`) with a `206` `multipart/byteranges` response
  instead of the whole file, from `Response.file` and `StaticFilesModule`. The whole file is still sent when the parts
  would be at least as large, for more than 50 ranges, and for precompressed files (`docs/guides/file-responses.md`).
- Signal listeners that do not hold up the response: `signals.on(event, background=True)` runs each call in a task of
  its own. `app.shutdown()` waits for running calls within its `drain_timeout`; beyond `max_running` unfinished calls
  (default 1000) further events are dropped for that listener, with a warning. `timeout=` limits a listener, in the
  background or not. Listeners without these options work and cost what they did.

### Changed

- `LaurenFactory.create` takes 22-33 % less CPU time (100 routes with services, guards, Pydantic models and the OpenAPI
  document: median 69 to 54 ms, fastest 52 to 35 ms, on a busy machine) and makes 30 % fewer Python calls. Nothing moved
  to the first request, and the document is the same byte for byte. Handler annotations are resolved once instead of
  twice, Pydantic no longer searches for shorter schema names that were never used, and providers and schemas are no
  longer copied for every route. `python benches/startup.py` measures it.
- `ValidationPolicy(stdlib_models="warn")`, the default, no longer builds a second copy of every dataclass or `TypedDict`
  JSON body to find out whether it has issues. A check that builds nothing runs first; the validator runs when that check
  is not sure, so the same warnings are logged.
- Finding the route of a request with `host="{tenant}.eu.example.com"`-style patterns takes the same time however many
  patterns an app has. Every pattern used to be tried: with 100 of them the lookup took about 200 µs, now 2 µs. The
  matching order is unchanged. Paths and exact hosts were already independent of the number of routes.
- `response.aborted` of the test clients is `True` whenever the body was not completed, also when the producer failed
  midway or sent less than its `Content-Length`; `raise_for_status()` then raises. Such a response used to look complete.
- Files take fewer trips to a worker thread: a file of up to 256 KiB is opened, read and closed in one, where it took
  three. `Response.file` reads 256 KiB at a time instead of 64 KiB, which is also what one response holds in memory;
  `chunk_size=` still sets it. Under Uvicorn, a 50 MB file costs about 70 % less CPU time and a 1 KB file about a third less.
- JSON request bodies and model responses cost less CPU, with the same bytes on the wire. A Pydantic model (or a list of
  them) whose fields hold no floats or untyped values is written to JSON in one step (Pydantic 2.7+ and one of the
  built-in encoders); dataclasses and `msgspec.Struct` values are converted faster; and `Json[...]` parameters look up
  how to validate their type once instead of on every request.
- `app.shutdown()` closes WebSocket connections right away (`1001`), with `@on_disconnect`, and refuses new upgrades. It
  used to wait for the clients to leave until `drain_timeout` passed and then cancel the connections.
- The framework spends 28-36 % less CPU time per HTTP request. Median microseconds per in-process ASGI request
  (Python 3.13, stdlib JSON encoder, no server, `dev` and this change measured in alternating batches):

  | Route | Before | After | Change |
  |---|---|---|---|
  | plain `GET` returning a dict | 26.2 | 16.9 | -36 % |
  | path parameter and an injected singleton | 32.3 | 21.9 | -32 % |
  | JSON body `POST` (Pydantic model) | 36.8 | 26.6 | -28 % |
  | route guard and global middleware | 34.8 | 23.1 | -34 % |

  Function calls per request, which do not depend on machine load, went from 201 to 151, 231 to 179, 255 to 203 and
  256 to 185.

  The DI container picks the provider of a token once per module instead of on every resolution, the stdlib JSON
  encoders are built once instead of once per response, and stages a route does not use are skipped. Behaviour is
  unchanged.

- Signal listeners cost less. The bus works out who listens to an event class once instead of on every event, and
  request events are cheaper to build. A request with one listener each on `RequestReceived` and `RequestFinished`
  runs 290 more bytecode instructions than one without listeners instead of 440 (four listeners each: 362 instead of
  734), and 2.5 instead of 4.9 microseconds of CPU time (2.7 instead of 6.2). Without listeners nothing changes.
- WebSocket messages cost less CPU. Measured in process, without a network (`benches/ws_throughput.py`, CPU time per
  message, median of 12 interleaved runs on a busy machine, Python 3.12):

  | Message | Before | After | Throughput |
  |---|---|---|---|
  | JSON envelope, `dict` payload, reply | 11.0 us | 9.5 us | +16% |
  | Pydantic payload, reply | 10.3 us | 8.6 us | +20% |
  | msgspec payload, reply | 10.0 us | 8.3 us | +20% |
  | `dict` payload, per-message guard, reply | 13.9 us | 11.0 us | +26% |
  | `ws.emit` from a handler | 10.1 us | 8.8 us | +15% |
  | `WsConcurrency(max_in_flight=8)`, one ordered lane | 19.8 us | 18.8 us | +5%, within noise |
  | `Channels.broadcast` to 100 connections, per delivered frame | 6.1 us | 4.3 us | +44% |

  Handler arguments that come from the frame no longer pass through the extractor pipeline, a singleton or
  connection-scoped message guard is not looked up again for every frame, and the `send_timeout` of
  `lauren.channels` uses one timer per connection instead of one per frame. Behaviour is unchanged.
- A Socket.IO endpoint that serves only `/` answers a client that joins another namespace with `CONNECT_ERROR`
  (`Invalid namespace`), and ignores the other packets of that namespace. It used to repeat the root namespace's
  `CONNECT`, which left official clients waiting, and to pass such events to the root controller.

- Concurrent WebSocket frames, message interceptors and channel fan-out cost less CPU. Median of 12 interleaved runs of
  `benches/ws_throughput.py` (in process, no network, CPU time), on top of the change above:

  | Message | Python 3.13 before | after | Change | Python 3.11 before | after | Change |
  |---|---|---|---|---|---|---|
  | `WsConcurrency(max_in_flight=8)`, one ordered lane | 15.7 us | 9.4 us | -40% | 16.5 us | 15.4 us | -7% |
  | `WsConcurrency(max_in_flight=8)`, no lane | 14.9 us | 8.9 us | -41% | 15.4 us | 14.4 us | -7% |
  | `Channels.broadcast` to 100 connections, per frame | 2.76 us | 2.06 us | -25% | 3.5 us | 3.5 us | none |
  | one message interceptor | 10.6 us | 9.8 us | -8% | 12.1 us | 11.2 us | -7% |

  On Python 3.12+ a concurrent frame's handler, and the task that writes a broadcast to a connection, run at once up to
  their first wait instead of on the event loop's next turn. A handler that never waits has therefore answered before
  the next frame is read, so a `$cancel` sent right behind such a frame finds nothing to cancel. Order, limits,
  `send_timeout`, slow-consumer handling and shutdown are unchanged, and an idle connection still holds no writer task.
- `import lauren` no longer imports the subsystems an application may not use (channels, scheduling, health, cache,
  stores, sessions, configuration, commands, pagination, plugins, versioning strategies, WebSockets, Socket.IO,
  static files, `lauren.reflect`). Every public name still comes from `lauren` and loads on first use; a subsystem
  an app imports is loaded before its first request. On Python 3.13 without optional dependencies `import lauren`
  goes from 442 to 311 loaded modules and from 300 to 190 ms of CPU time (median of 25 interleaved runs on a busy
  machine, 10 ms resolution); importing, building a one-route app and serving one request goes from 447 to 316
  modules and from 310 to 200 ms, so the work is gone rather than postponed. Two things to know: a handler that is
  the first to touch a lazy name (`import lauren`, then `lauren.describe_app(...)` in its body) pays for that import
  once, and `typing.get_type_hints` on `LaurenFactory.create`, `Lauren.__init__` and `Lauren.add_plugin` now needs
  the option types passed as `localns`.
- `import lauren` no longer loads an installed pydantic. It loads when the app first needs it (its own models, a
  streamed response or `PydanticEncoder()`), and by the end of startup. With pydantic installed, `import lauren` goes
  from 362 to 311 loaded modules, from 157 to 132 dataclasses built and from 96,400 to 66,900 Python function calls;
  without pydantic the modules stay at 308 and the calls go from 72,700 to 69,300 (Python 3.13). A route with a form
  now loads the form parser at startup instead of on its first request.
- anyio's backend for the running event loop is loaded at startup instead of by the first streamed response: 24
  modules, about 20 ms of CPU time.

- WebSocket connections with `WsLimits(idle_timeout=...)`, or whose protocol waits for heartbeat acknowledgements
  (Socket.IO), cost less CPU per message: one timer and one future replace an `asyncio.wait` per frame. Median of 12
  interleaved runs of `benches/ws_throughput.py` with an idle timeout, Python 3.13 (8 runs on 3.11):

  | Message | Python 3.13 before | after | Change | Python 3.11 before | after | Change |
  |---|---|---|---|---|---|---|
  | the frame arrives while the server waits for it | 26.7 us | 17.4 us | -35% | 29.4 us | 18.7 us | -36% |
  | the frame is already there | 23.0 us | 9.0 us | -61% | 24.7 us | 16.2 us | -34% |

### Fixed

- A WebSocket that subscribed to a `BroadcastGroup` before `accept()` was taken for dead and removed by a broadcast sent
  in between. It stays a member now, and gets what is sent after `accept()`.
- The type hints of `BroadcastGroup`, `Channels` and `Presence` methods allow a `SocketIOConnection`, which they already
  accepted. If you override such a method, widen its parameter to `lauren.websockets.AnyWebSocket`.
- `conn.emit`, `conn.call`, `conn.send_ack` and returned Socket.IO acknowledgements accept what the app's JSON encoder
  can encode: Pydantic models, dataclasses, datetimes and the types of your own `default=`. They raised `TypeError`.
- `BroadcastGroup` methods accept a `SocketIOConnection` in place of its `websocket`, as `Channels` does. `subscribe`
  took one before, and the client was dropped at the first message.
- `BroadcastGroup.broadcast` with a message that cannot be encoded, or `as_bytes=True` without bytes, raises to the
  caller before anybody gets it. It used to remove every plain WebSocket member from the group instead.
- `ws.close()` is a no-op when the client is already gone. A Socket.IO client that left right after saying goodbye was
  logged as an unhandled error.
- `BroadcastGroup.broadcast(group, message)` disconnected every official Socket.IO client in the group, because it sent
  them plain JSON or text, which is not a Socket.IO packet. They now receive a `"message"` event with `message` as its
  argument, as from `Channels.broadcast`. Text that already is an encoded event (`'42["news",1]'`), `as_bytes=True` and
  what plain WebSocket members get are unchanged.
- A file that changes between the `stat` behind its headers and the read is sent whole with its current length, `ETag`
  and `Last-Modified`. The old `ETag` could go out with new content, and the old length could cut it off. A file that is
  gone by then is a `404`, and one that cannot be opened or read a logged `500`, instead of a broken response
  (`docs/guides/file-responses.md`).
- The producer of a `StreamingResponse[T]` is closed as soon as its response ends early. When the client left while an
  item was being sent, or for a `HEAD` request, its cleanup used to wait for the garbage collector.
- The official Socket.IO JavaScript client fired `connect` twice per connection on an endpoint that serves only `/`,
  because the server answered its `CONNECT` packet a second time.
- User input in a cookie can no longer add attributes to it, such as `Domain`. `with_cookie` and `delete_cookie` raise
  `ValueError` for a `;` in the value, path or domain, for `=`, `;` or whitespace in the name, for an empty name, a
  `max_age` that is not a whole number and an unknown `same_site`. A `SessionConfig` with such a cookie name, path or
  domain fails at startup (`docs/core-concepts/request-response.md`).
- Whether a strict Pydantic model accepts a JSON body no longer depends on `msgspec` being installed. JSON has no dates,
  so a `strict=True` model (or field) now takes the JSON form of `date`, `datetime`, `time`, `timedelta`, `Decimal`,
  `UUID`, enums, `bytes`, sets, tuples and non-string dict keys, as `model_validate_json` does. For apps without
  `msgspec`, or with `JsonCodec(backend="stdlib")`, such bodies got a 422 before. Strict models inside lists, dicts,
  unions, dataclasses, `Discriminated[...]` and `Stream[T]` items were refused in every installation.
  - The 422 of a strict model lists only what JSON rules refuse, and says why (`date_parsing` instead of `date_type`,
    `uuid_parsing` instead of `is_instance_of`). Lax models report what they did before.
  - Apps without `msgspec` read a `Decimal` sent as a JSON number like apps with it: `1.0` becomes `Decimal("1")`,
    not `Decimal("1.0")`, and validators see `info.mode == "json"`.
  - The `decode` of a `JsonCodec` subclass is no longer skipped for Pydantic bodies when `msgspec` is installed.
- Strict Pydantic models take the JSON form of dates, UUIDs, enums, sets, ... from WebSocket messages too, also inside
  unions, lists and dataclasses. Such messages were refused before, whatever was installed.
- A response header with an invalid name, a control character such as CR, LF or NUL, or a character outside latin-1 raises
  `ValueError` where it is set, and so do the headers and subprotocol of `WebSocket.accept`. Lauren used to pass them to
  the server. Uvicorn and Hypercorn refuse line breaks themselves, so no header could be injected there, but the client
  got a dropped connection or a bare `500`; other servers may be less strict. Errors raised with such headers follow the
  same rules. `Headers`, as used for requests, accepts what it did before.
- Async signal listeners started by `SignalBus.emit_sync` (a cancelled request, `begin_draining()`, a failed event
  handler) could be garbage collected before they finished, and their errors were not logged by the bus. The bus now
  keeps them and logs their failures, and `app.shutdown()` waits for them with what is left of `drain_timeout`, then
  cancels them.
- A gateway with `WsConcurrency(ordering_key=...)` kept a lock for every key a client had used until the connection
  closed, so a client sending ever new keys grew the server's memory. A lane now ends with its last frame.
- With `WsConcurrency`, `$cancel` for a `ref` that the client had reused while its first frame was still running could
  cancel the second frame too and leave the first one unanswered. It now cancels the older frame only.
- `install_signal_handlers(app)` warns (`RuntimeWarning`) when it replaces a server's signal handlers, as under uvicorn:
  the app stops on SIGTERM and the server keeps running. The warning names the fix, `hand_over=True`. With
  `hand_over=True`, the Ctrl-C handler of `asyncio.run()` is no longer taken for a server's.
- `@on_disconnect` runs exactly once for every WebSocket connection whose `@on_connect` completed. It was skipped when
  the connection's task was cancelled while a `WebSocketConnected` listener ran or while the upgrade was being accepted,
  and when an interceptor failed after `@on_connect`.
- A WebSocket frame that arrived at the very moment `idle_timeout` ran out was dropped and the connection closed. It
  is now handled, and the connection stays open.
- `lauren.channels` stopped delivering to a connection after its first message when the application's event loop used
  `asyncio.eager_task_factory`.
- `WebSocketClosed` is emitted exactly once for every `WebSocketConnected`. It was lost when the connection's task was
  cancelled while the connection was being cleaned up, as an anyio task group does, or while a listener ran. A
  cancelled connection now closes with `1001` (going away) instead of `1000`, and the event says so. A slow
  `WebSocketClosed` listener no longer holds up the cancellation: async listeners then run as tasks of their own.
- `@app.get` and the other route decorators of `Lauren` no longer modify a function whose first parameter is `self`. It
  was renamed and given the route's metadata, and registering it on two routes failed at startup with
  `RouterConflictError`.
- Static files with `precompressed=`: a client that refuses an encoding and accepts any other, such as
  `Accept-Encoding: gzip;q=0, *`, no longer gets the refused one.
- `@socketio_controller` attaches metadata only. It used to add `_sio_on_connect`, `_sio_on_message` and
  `_sio_on_disconnect` methods to the decorated class; the framework now supplies that dispatch when it compiles the
  gateway at startup. Socket.IO behaviour is unchanged.

## [1.15.2] - 2026-12-23

### Changed

- The list of our PyPI packages in the README, which is also the PyPI page, now includes the new `lauren-cli`
  and `lauren-di`.

## [1.15.1] - 2026-12-23

### Fixed

- The security warning in the README, which is also the PyPI page, listed only three of our five packages:
  `lauren-ai` and `lauren-mcp` are ours too. It now also says how to check any other `lauren-*` package.

## [1.15.0] - 2026-12-22

### Added

- `lauren.middlewares` (`docs/guides/middlewares.md`): `cors`, `rate_limit` (with `InMemoryRateLimitStore` and
  `RedisRateLimitStore`), `gzip`, `security_headers`, `request_id`, `trusted_hosts`, `request_log`, `https_redirect`,
  `body_size_limit` and `timeout`. Their refusals follow `error_format`, and an id chosen by `request_id` becomes
  `current_context().request_id`. An invalid option raises the new `MiddlewareOptionError` when the middleware
  is created.
- The logging pipeline in `lauren.logging` (`docs/guides/logging-pipeline.md`): `LoggingModule`, `LoggingConfig`,
  an injectable `LoggingService`, console / `logging` / structlog / file / queue / fan-out backends, processors for
  context, redaction, sampling and OpenTelemetry ids, `bind_context` / `scope`, and `request_logging`. The names load on
  first use; the framework loggers and their `LogRecord` are unchanged.
- Extras `redis`, `structlog` and `otel` for the optional parts. There is no new required dependency, and
  `import lauren` loads none of this.

  Both were developed as separate packages and are now built in; there will be no separate distributions. **The PyPI
  packages named `lauren-logging` and `lauren-middlewares` are not ours: never install them.** If you used our
  repositories, change the imports:

  | Old import | New import |
  |---|---|
  | `from lauren_middlewares import ...` | `from lauren.middlewares import ...` |
  | `from lauren_middlewares.ext.redis_rate_limit import RedisRateLimitStore` | `from lauren.middlewares import RedisRateLimitStore` |
  | `from lauren_logging import ...` | `from lauren.logging import ...` |
  | `from lauren_logging import LogRecord` | `from lauren.logging import LogEvent` |
  | `from lauren_logging import LogLevel` | `from lauren.logging import LogLevel` (now the framework's) |
  | `from lauren_logging.middleware import request_logging` | `from lauren.logging import request_logging` |
  | `from lauren_logging.processors import OpenTelemetryProcessor` (`None` without the library) | `from lauren.logging import OpenTelemetryProcessor` (raises `ImportError` when created without it) |

- Real-time channels (F27, `lauren.channels`, `docs/guides/channels.md`). `ChannelsModule.for_root()` makes `Channels`
  injectable: `join` / `leave`, `broadcast(topic, data, event=...)`, `identify` + `send_to_user`, and
  `stream(topic, last_event_id=...)`, which subscribes an SSE response to the same topics. Messages are encoded once,
  delivery is at most once and never waits for a client: each WebSocket and stream has a bounded buffer
  (`outbox_size`, `stream_buffer`, `slow_consumer="drop_oldest" | "close"`, `send_timeout`), and a client that lost
  messages gets a `channels.lagged` event.
- Presence: `Presence.track` / `update` / `untrack` / `list`, with `presence.state` and `presence.diff` events per
  connection, over all nodes; users of a crashed node expire (`PresenceConfig(ttl=...)`).
- `TopicPolicy` (`can_join`, `can_publish`) with `default_policy="allow" | "deny"`; `user:` and `conn:` topics of
  others always need a policy. A refusal is a `forbidden` error reply, or close code 1008 from `@on_connect`.
- `HistoryConfig`: recent messages per topic for `Last-Event-ID` replay, with a `channels.gap` event when they are gone.
- The `PubSub` / `HistoryPubSub` and `PresenceStore` protocols for networked backends, `InMemoryPubSub` (one process;
  `cluster(n)` links several nodes in tests), and the contract suites in `lauren.testing.channels_contract`. A
  networked backend comes from an extension package or your own implementation of the protocol.
- `lauren.reflect.get_channels(app)` and `WebSocket.connection_id`.
- API versioning and deprecation (F09, `lauren.versioning`, `docs/guides/api-versioning.md`).
  `LaurenFactory.create(versioning=...)` (and `Lauren(versioning=...)`) takes `Versioning.uri()`, `.header()`,
  `.query()`, `.media_type()`, `.vendor_media_type()`, `.custom()` or `.any_of()`, with `default`, `supported`,
  `report`, `deprecations` and `on_unsupported`. `@version("1")`, `@version("2", "3")` and
  `@version(VERSION_NEUTRAL)` on a route, controller or module (`@module(version=)`) declare what it serves; the
  closest declaration wins. Every version is its own route, chosen before guards. An unsupported version answers
  404, 400 or 406 (per strategy) with `detail.reason = "unsupported_version"` and the supported versions, and
  strategies that read headers set `Vary`. An app without `versioning=` routes as before.
- `ApiVersion` handler parameter, `Request.api_version`, `ExecutionContext.api_version` and `WebSocket.api_version`.
- `@deprecated(on=, sunset=, link=, successor=, after_sunset=)` on a route, controller or module, and `Deprecation`
  for a whole version: `Deprecation` (RFC 9745), `Sunset` (RFC 8594) and `Link` response headers, a
  `successor-version` link checked at startup, and 410 (`detail.reason = "sunset"`) after the sunset date with
  `after_sunset="gone"`. Works without `versioning=`.
- `{version}` in an OpenAPI document URL publishes one document per version, with matching docs pages. Operations
  carry `x-api-version` and `x-sunset`.
- `version=` on `url_for`, `url_path_for` and the `UrlBuilder` methods; `api_version=` on `ApiClient` and
  `SyncApiClient`; `version` and `deprecation` on `ReflectedRoute`; `version=` on `get_route_metadata` and
  `get_route_plan`; a `versioning` section in the application manifest. `@cache_response` and `@idempotent` keep
  the versions of a path apart.

### Changed

- `lauren.logging.LogLevel` has a `CRITICAL` member (50), also parsed from `"fatal"`. `LogLevel.parse("critical")` and
  `LAUREN_LOG_LEVEL=critical` used to mean `INFO`; they now hide everything below `CRITICAL`.
- An app with a WebSocket gateway provides one shared `BroadcastGroup`; injecting it no longer needs a registered
  subclass. A provider of your own still wins. With `ChannelsModule` imported, the injected group uses its backplane.

### Fixed

- A WebSocket leaves its `BroadcastGroup` groups after `@on_disconnect`, also when the connection is cancelled or a hook
  fails. Before, a gateway that did not call `unsubscribe_all` leaked every closed socket until the next broadcast to
  its groups. Calling it yourself remains valid.
- `subscribe` on a connection that has already ended is a no-op instead of a leak, and `unsubscribe_all` no longer
  scans every group.
- Cancelling the connection task during `@on_connect` tears down the connection's request scope.

## [1.14.1] - 2026-12-22

### Security

- The bundled `llms-full.txt` and the companion-package skill no longer tell readers to `pip install
  lauren-logging` or `pip install lauren-middlewares`. The distributions with those names on PyPI (0.1.0, uploaded
  2026-12-04) were not built from this project's repositories and have a different API; neither companion is on
  PyPI yet. If you installed them from PyPI, uninstall them. `lauren-guards` is not affected.
- The docs, skills, docstrings and the JSON-over-cookie-session startup warning no longer reference companion packages; the
  `using-companion-packages` skill is removed and `building-companion-packages` is now `building-extension-packages`.

## [1.14.0] - 2026-11-30

### Added

- Request context and observability hooks (F18, `docs/guides/observability.md`). Every HTTP request, WebSocket
  connection and background task runs under a `RequestContext` (request id, route template, handler, controller,
  module, W3C trace, `baggage`, `timings`, `deadline`, `client_disconnected`) read anywhere with `current_context()`
  / `require_context()`, injected as a `ctx: RequestContext` handler or WebSocket-hook parameter, and available on
  `ExecutionContext.request_context` / `WsConnectionContext.request_context`. It is one task-local slot set and
  reset per request (two apps never share a value; sync handlers, streamed bodies and background tasks see it) and
  never holds the pooled `Request`. `ctx.child(kind, **overrides)` derives contexts; background tasks run under a
  `"background"` child whose `parent` is the request's, and each WebSocket frame under a child with
  `baggage["event"]`. `app.context_scope("job", request_id=..., traceparent=...)` (sync and async) gives jobs and
  commands the same correlation.
- `LaurenFactory.create(observability=ObservabilityConfig(...))` (and `Lauren(observability=...)`): the request-id
  header, `trust_inbound_request_id` (a valid inbound id is adopted; anything else is replaced), `echo_request_id`,
  `request_id_factory`, `unmatched_route_label`, `phase_timings` and `server_timing="off" | "debug" | "always"`. Ids are
  minted lazily; an invalid config raises `StartupError` (`reason="observability_config"`). Defaults add no header and
  record no timing.
- `RequestRouted`, `RequestFinished` (exactly once per request, after the last byte, a disconnect or a timeout; reports
  `bytes_sent`, `streamed`, `client_disconnected`, `timed_out`, `499` for abandoned and `504` for timed-out requests),
  `WebSocketConnected`, `WebSocketMessageHandled` and `WebSocketClosed` events. `RequestReceived`, `RequestComplete`
  and the `BackgroundTask*` events gain a `context` field and `RequestComplete` a `route`; `SignalBus.wants(event_type)`
  lets the dispatcher skip building events nobody listens to.
- `TraceContext` (`parse`, `child`, `to_headers`): W3C Trace Context Level 1 parsing and propagation without dependencies;
  invalid headers are `None`, never an error.
- Phase timings (`routing`, `guards`, `extraction`, `handler`, `serialization`, `send`, `total`) and an opt-in
  `Server-Timing` header.
- `ModuleRef.resolve` of a `Scope.REQUEST` token now works inside a request or WebSocket connection (it returns the
  request's own instance, torn down with it); elsewhere it still raises `LifecycleViolationError`.
- `WsTestClient.capture(*events)`, like `TestClient.capture`.
- The per-request log line carries `route` and `request_id`.
- Plugins (F25). `LaurenFactory.create(AppModule, plugins=[...])` (and `Lauren(plugins=[...])` /
  `app.add_plugin(...)`) installs a companion package with one line. A `LaurenPlugin` (a `Protocol`: `name`,
  optional `requires`, `on_app_init(app: AppBuilder)`, optional `on_app_built(app)`) contributes global middlewares
  (positions `"outermost"` / `"outer"` / `"inner"` around the session engine and the user's list), guards,
  interceptors, exception handlers, WebSocket guards / interceptors, providers, modules (`is_global=` too), mounts,
  `on_startup` / `on_shutdown` callbacks, `extend_openapi(fn)` and `app.describe()` sections / advisories through
  a validated `AppBuilder`. Duplicate names, missing or misordered `requires`, conflicting exclusive setters
  (`set_json_encoder`, `set_error_format`) and exceptions inside a hook fail `create()` with a `StartupError`
  naming the plugin and phase (`detail["reason"]` is `duplicate_plugin`, `plugin_dependency`, `option_conflict`,
  `invalid_plugin` or `plugin_error`).
- `AppOptions`: one frozen options model shared by `LaurenFactory.create(options=...)` and `Lauren(options=...)`.
  `create` keeps its flat keywords; passing one option both ways raises `DecoratorUsageError`. `Lauren(...)` accepts
  every `AppOptions` field by construction (a parity test fails when `create` gains an option `AppOptions` lacks);
  `Lauren` also accepts `openapi_info=`, `openapi_servers=` and `openapi_security_schemes=` directly.
- `ConfigurableModule[Options]`: first-class dynamic modules. `for_root(options, is_global=)` validates struct options
  with the native engine and returns one memoised configured module per `(template, options)`;
  `for_root_async(use_factory=, injects=, imports=)` builds the options from DI (validated at startup);
  `feature_module(...)` and `module_parts(options) -> ModuleParts` cover per-feature and per-configuration pieces.
  Importing an unconfigured template fails startup (`reason="unconfigured_module"`); configuring one template twice
  with different options raises `ModuleExportViolation` with both `file:line` call sites. Overriding a template with
  `override_module` replaces every configured instance. `lauren.reflect.reflect_configured_module(cls)` reads the
  recorded configuration.
- `@module(is_global=True)`: a module's exports become visible to every module without an import;
  `app.describe().sections["global_modules"]` lists them.
- `app.mount(path, app, *, lifespan=True)` / `Lauren.mount(...)` accept `lifespan=False` to keep a foreign ASGI
  application out of the lifespan relay (see Fixed).
- Guides: Plugins & Application Options, Configurable & Global Modules; `building-companion-packages` skill chapter
  08.

- HTTP validators and automatic conditional requests (F17). `Response.with_etag`, `with_last_modified`,
  `with_cache_control` and `with_vary` set validators and caching headers; a `2xx` `GET` / `HEAD` response that
  carries `ETag` / `Last-Modified` is answered `304 Not Modified` (or `412 Precondition Failed` for a failed
  `If-Match` / `If-Unmodified-Since`) in RFC 9110 §13.2.2 order, after the interceptors and before per-route
  middlewares unwind. `request.preconditions.check(etag=..., last_modified=...)` is the explicit form for skipping
  expensive work, and also serves unsafe methods.
- `@cache_control(...)` and `@etag(auto=True | func=...)` declare a validated policy on a route or controller
  (closest wins, then `LaurenFactory.create(default_cache_control=...)`); `auto_etag=True` tags every untagged
  `GET`. A `public` policy on a route behind guards logs a startup warning unless it opts in with
  `allow_authenticated=True`. Errors never get cacheable headers.
- `IfMatch` extractor and `@require_if_match()` for optimistic concurrency: a stale tag is a `412`, a missing
  header a `428`. New `PreconditionRequiredError` (`428`, `precondition_required`) completes the HTTP error family.
- `FileResponse` (what `Response.file` returns): `Content-Length`, a stat-based `ETag`, `Last-Modified`,
  `Accept-Ranges`, single byte ranges (`206` / `416`, `If-Range`), `304` before the file is opened, a body-less
  `HEAD`, and `Response.file(..., etag=, last_modified=, accept_ranges=, max_age=)`. The ASGI
  `http.response.pathsend` extension is used when the server offers it.
- `StaticFilesModule.for_root(..., immutable=, index=, spa_fallback=, precompressed=, follow_symlinks=,
  check_dir=)`: fingerprinted-asset caching, directory indexes (with a `308` to the trailing slash), a single-page-app
  fallback for `text/html` navigations, `.br` / `.gz` / `.zst` siblings with `Vary: Accept-Encoding`, symlink refusal
  and startup directory checks (`check_dir=True` raises `StartupError`; the default `"warn"` logs).
- Guide: Conditional Requests & Cache-Control.

- Advanced dependency injection (`docs/guides/advanced-di.md`):
  - `ModuleRef`: a module-scoped facade for dynamic resolution — `refs.get(token)`
    (a constructed singleton), `await refs.resolve(token)` (singleton or transient),
    `await refs.create(cls)` (an unregistered class, dependencies resolved through the
    module) and `refs.strict(False)` (every module). It enforces module visibility and
    scope rules and replaces module-level global containers; inject it into a provider or
    a handler parameter.
  - `Lazy[T]` (resolved on first `await lazy.get()`, memoised, its edge excluded from
    construction-time cycle detection) and `Factory[T]` (a fresh transient per
    `await factory()`; a non-transient target fails startup with `DIScopeViolationError`).
  - Keyed providers: `@injectable(provides=[T], key="stripe")`, `key=` on `use_value` /
    `use_class` / `use_factory`, `Annotated[T, Keyed("stripe")]` and `dict[str, T]`
    strategy registries (registration order; duplicate keys raise `DuplicateBindingError`).
  - Optional injection `T | None` / `Optional[T]` for constructor and function-provider
    parameters, class-body fields and handler parameters; each optional that finds no
    provider is logged at `VERBOSE` level during startup.

- Client-disconnect detection on any ASGI server, including those that advertise spec 2.3 (uvicorn),
  which never cancel the app: `request.disconnected` (a plain flag), `await request.is_disconnected()`
  (non-blocking; never consumes body bytes), `await request.wait_disconnected()` and
  `request.shield()`. One watcher task per request that needs it reads `receive()` only after the
  request body is complete.
- `on_disconnect="continue" | "cancel"` on routes and controllers and
  `LaurenFactory.create(on_disconnect=...)` / `Lauren(on_disconnect=...)` (route > controller > app;
  `"continue"`, today's behaviour, stays the default). `"cancel"` cancels the guards, interceptors and
  handler of a request whose client left, sends nothing, discards its `BackgroundTasks` (handles
  `"cancelled"`) and reports `RequestComplete(status=499, client_disconnected=True)` plus an `INFO`
  log line. Sync handlers are abandoned, not interrupted (startup warning).
- `timeout=` (seconds) on routes and controllers and `default_timeout=` on the factory bound a route's
  request stage; expiry answers 504 `request_timeout` through the normal error pipeline
  (`RequestTimeoutError`). `timeout=None` opts a route out of the level above.
- `Deadline`, a handler parameter exposing the request's budget: `remaining()` (`math.inf` without a
  budget), `expires_at`, `expired`, `child(seconds)`, `shield()`, `as_header()` and `cancel_scope`.
  `trust_deadline_header=True` adopts an inbound `X-Request-Deadline-Ms` budget.
- `RequestComplete.client_disconnected`; `on_disconnect` / `timeout` on `ReflectedRoute`,
  `ManifestRoute` and `lauren routes`.
- Guide: `docs/guides/request-deadlines.md`.

- WebSocket request/reply: a frame with an optional `ref` (string up to 64
  characters, or integer) gets exactly one correlated reply — the handler's
  return value, an acknowledgement (`data: null`) for `None`, or an error
  (`{"event", "ref", "ok": false, "error": {...}}`; the connection stays open).
  `@on_message(..., reply="auto" | "always" | "never")` chooses when to reply
  and `WsReply(data, event=...)` names the reply's event. Frames without a
  `ref` behave exactly as before. Event names starting with `$` are reserved
  for control frames and fail startup (`StartupError`,
  `detail.reason="ws_reserved_event"`).
- Typed outbound events: `@emits(Model, event="...")` and `await ws.emit(obj)` /
  `await ws.emit("event", data)`; `@ws_controller(strict_events=True)` rejects
  undeclared events and `validate_outbound=` validates declared payloads (on by
  default under `debug=` and in `WsTestClient`). Duplicate declarations fail
  startup (`detail.reason="ws_duplicate_emit"`).
- `WsProtocol`, the wire-protocol seam of a gateway (`@ws_controller(protocol=...)`),
  with `JsonEnvelopeProtocol` (default), `RawTextProtocol` and
  `SocketIOProtocol`; `Sec-WebSocket-Protocol` negotiation (close 1002 when a
  required subprotocol is not offered). An invalid protocol fails startup
  (`detail.reason="ws_protocol_invalid"`).
- `WsLimits` (`@ws_controller(limits=...)`, app default `ws_limits=`): maximum
  frame size (1009), per-connection token-bucket rate limit (`rate_limited`
  error, then 1008), idle timeout (1001); `@ws_controller(heartbeat=...)` and
  `on_message_denied="close"`.
- `WsConcurrency` (`@ws_controller(concurrency=...)`): opt-in concurrent frame
  handling with a bounded number of in-flight frames, FIFO lanes (`ordered=`,
  `ordering_key=`), `$cancel` by `ref` and cancel-and-drain on disconnect.
- AsyncAPI 3.0: `app.asyncapi()` builds the document of every gateway once at
  startup from the compiled plans and the OpenAPI schema registry; `AsyncAPIConfig`
  (`asyncapi=`, or `asyncapi_url=` / `asyncapi_docs_url=`) serves it with an
  `ETag` and a CSP-safe docs page; `AsyncAPIConfig(strict=True)` raises
  `OpenAPISchemaError` at startup like `OpenAPIConfig(strict=True)`.
- `WsTestClient(app, timeout=...)`, `ws.request(event, data)`,
  `ws.expect_event(event)`, `ws.cancel(ref)` and `WsReplyError`; the same
  helpers on `TestClient.websocket_connect` sessions.
- `reflect_ws_messages` / `get_all_ws_gateways` report the real `payload_model`
  and the new `reply_model`, `reply`, `guards`, `interceptors` (messages) and
  `emits`, `protocol`, `limits` (gateways).
- A handler parameter annotated `InboundFrame` receives the decoded frame.
- `lauren.client` — typed API clients (F07). `ApiClient.in_process(app)` drives an app through ASGI on
  the current event loop and `await api.call(UserController.get_user, id=42)` calls a handler **by
  reference**, binding parameters by handler parameter name through the compiled extraction plan (list
  parameters repeat their key, header / cookie wire names, percent-encoded paths, projected model bodies,
  forms and multipart uploads), and returns the declared type: models, `Created` / `Accepted` / `Ok` /
  `NoContent` rebuilt from the response contract (the `Location` header becomes `.location`), streams as
  `ApiStream`, `ServerSentEvent`s for `EventStream` routes. Error envelopes (default, `rfc7807`,
  `rfc9457`) are re-raised as the server's own error class; an unknown code raises `ApiError`, which is
  not a `LaurenError`. `validate_params=True` validates arguments with the app's validators first.
- `ApiClient.http(base_url, app=...)` / `SyncApiClient` (`ApiClient.sync_in_process`) and
  `ApiClient.from_contract(...)`: the same calls over `httpx` (optional: `pip install "lauren[client]"`),
  from a blocking test, or for consumers that cannot import the server (`build_contract(app)` /
  `ClientContract`, with a stable SHA-256). `Transport` is one method, so retries and fakes are small
  wrappers.
- `lauren.reflect.get_route_plan(app, handler, route=None)` returns the read-only `RoutePlan` /
  `ParamPlan` / `BodyPlan` / `ResultPlan` of a route — wire names, body kind, declared results, `@raises`
  classes, server-filled parameters — before startup.
- `LaurenError.from_payload(payload, status=..., headers=...)` rebuilds an error from its default or RFC
  9457 / 7807 envelope without calling its `__init__`, restoring `MethodNotAllowedError.allow`,
  `retry_after` and `ExtractorError.issues`.
- `generate_python_client(app_or_document, package=..., models="dataclass" | "pydantic")` writes a
  standalone, `mypy --strict`-clean client package (sync and async over `httpx`, one error class per
  `x-lauren-error-codes` code, `py.typed`) and a `.lauren-client.json` whose `contract_sha256` feeds
  `GeneratedClient.check(directory)` drift detection. `lauren_extensions` is an `OpenAPIConfig`
  transformer adding `x-lauren-route-name` and `x-lauren-controller` to each operation.
- The `client` extra (`lauren[client]`) installs `httpx` for the HTTP transport.

- Module routing composition (F08). A module now owns a URL namespace and a policy stack:
  `@module(prefix="/admin", guards=[...], interceptors=[...], middlewares=[...], exception_handlers=[...],
  tags=[...], metadata={...}, on_disconnect=, timeout=)` prefixes every HTTP route and WebSocket gateway of the
  module's own controllers and wraps them in its policies, validated at decoration time like the `use_*`
  decorators. `LaurenFactory.create(global_prefix="/api", global_prefix_exclude=[...])` and
  `Lauren(global_prefix=...)` put the whole API under one prefix (documentation routes, `mounts=` and `HealthModule`
  probes stay absolute). The effective template is `global prefix + routing-tree path + module prefix + controller
  prefix + route path`.
- `RouterModule.register([Route(path, Module, children=[...])])` and `Route` (`lauren.routing`) declare an explicit
  routing tree: descendants inherit their ancestors' path and policies, `imports=` still never routes, and a module
  holds one position (`StartupError`, `reason="module_routed_twice"`). `Lauren.include_module(M, prefix=...)` is
  `Route(prefix, M)` in the root tree.
- One documented merge rule per concern (guards, interceptors, middlewares, exception handlers, metadata, OpenAPI
  tags, `on_disconnect=` / `timeout=`, `@cache_control` / `@etag` / `@require_if_match`): module policies sit
  outside the controller's and the route's and never replace them. `ReflectedRoute.owning_module`; the OpenAPI
  document documents path parameters a handler does not read (a module prefix parameter used only by a guard).
- Guide: Module Routing & Layered Policies.

### Changed

- Static files are streamed from disk with a stat-based `ETag` and `Last-Modified` instead of being read into
  memory and MD5-hashed on every request, and `text/*`, JavaScript, JSON, XML and SVG are sent with
  `charset=utf-8`. A buffered `304` no longer sends `Content-Length: 0`.

- A constructor or function-provider parameter annotated `T | None` (a provider token) no
  longer fails startup with `MissingProviderError` when `T` has no provider: it receives
  `None`. Ambiguity and scope violations still fail startup.
- A parameter such as `cache: Cache | None = None` now receives the registered `Cache`
  provider (the union used to be treated as an unresolvable token, so the default always won).
- The cycle hint of `CircularDependencyError` also suggests `Lazy[T]`.

- A request body that ends in `http.disconnect` before its last chunk now raises
  `ConnectionResetError` from `Request.body()`, `Request.stream()` and `ByteStream` instead of looking
  like a complete, shorter body (the dispatcher treats it as a vanished client: no response, status 499
  in telemetry). `StreamReader[T]` still ends its iteration on a disconnect.

- `socketio_controller` is now `@ws_controller(protocol=SocketIOProtocol(...))`
  plus the event mapping: the adapter no longer patches the WebSocket runtime at
  import time and reads each handler's signature once at decoration. The server
  now sends the Engine.IO `PING` every `pingInterval` and closes the connection
  (1001) when no `PONG` follows within `pingTimeout`, as Engine.IO v4 clients
  expect. A failing Socket.IO handler is reported to the client as an
  `error` event instead of a bare JSON frame the Socket.IO client cannot parse.
- WebSocket handler annotations are resolved with the framework's type-hint
  resolver (locally defined payload types work under `from __future__ import annotations`).

- A controller listed in two modules now fails startup with one clear error naming both modules
  (`StartupError`, `reason="controller_declared_twice"`) instead of an accidental route conflict; a route conflict
  after composition names both handlers and both modules in `RouterConflictError.detail`
  (`handlers`, `modules`).

### Fixed

- The `RequestComplete` documentation said "fired after the response has been fully sent"; it fires when the response
  object is produced, before it is sent (use the new `RequestFinished` for "the request is over"). Behaviour is unchanged.
- `Response.file(filename=...)` with a non-Latin-1 name (`報告書.txt`) no longer turns a successful download into a
  `500`; `Content-Disposition` is now RFC 6266 / 8187 (`filename*=UTF-8''...`) and quotes are escaped.
- Static files honour weak `If-None-Match` tags and `*`, `If-Modified-Since` and `Range`; `HEAD` works.

- A class-body field annotated `T | None` (`cache: Cache | None`) was silently skipped even
  when `T` had a provider, so the first access raised `AttributeError`; it is now injected
  (or `None`).
- A singleton was not single under concurrent first resolution: without a lifespan
  (`httpx.ASGITransport`, `lazy_startup=False`) an async factory hit by N concurrent first
  requests ran N times and each request received a different "singleton". Construction is now
  single-flight for singletons and, per request, for request-scoped providers: a failure
  reaches every waiter and clears the entry, and a cancelled caller never cancels the others.

- Streaming responses (`EventStream`, `StreamingResponse[T]`, `Response.stream`, `Response.file`) now
  stop producing when the client disconnects, as `lauren/sse.py` always documented: the producer is
  cancelled (its `finally` runs) instead of running to completion into a closed connection.

- Mounted sub-applications now share the parent's lifecycle: `startup()` starts every mounted `LaurenApp` /
  `Lauren` (their `@post_construct` hooks used to run only if a request happened to reach them, and their
  `@pre_destruct` hooks never) and `shutdown()` stops them before the parent's own hooks; a foreign ASGI
  sub-application receives the ASGI lifespan protocol (one that does not speak lifespan is tolerated). A sub-app that
  fails to start fails the parent with `StartupError(detail={"mount": prefix})`. A foreign ASGI test double that
  records every scope now also sees one `lifespan` scope.
- The imperative `@app.get(...)` silently dropped any per-route decorator added after a hand-written marker list
  (`@cache_control`, `@etag`, `@require_if_match`, `@cache_response`, `@idempotent`, `@openapi_security`, ...). It now
  carries every `__lauren_*` marker of the function.
- `Lauren(...)` no longer copies `LaurenFactory.create`'s parameter list by hand, so it cannot lack an option the
  factory has (see `AppOptions`).

### Security

- `StaticFilesModule` judges a path with a NUL byte or backslash separators like its `/` form (a traversal stays a
  `403`), and `follow_symlinks=False` refuses symlinks inside the served tree. Dotfiles stay hidden by default
  (D03); `dotfiles="allow"` now logs a warning naming the dotfiles at the top of the directory.

## [1.13.0] - 2026-11-29

### Added

- Python 3.15 is declared as a supported interpreter and exercised in CI.
- Deployment examples under `examples/deployment/` for Docker, Google Cloud Run, Azure Container
  Apps, AWS Lambda and Cloudflare Workers.
- `OpenAPIConfig` (`openapi=` on `LaurenFactory.create` and `Lauren`) builds the
  OpenAPI 3.1 document once at startup from the compiled route plans and serves
  cached bytes with an `ETag` (`If-None-Match` → 304). It configures `info`,
  `servers`, `tags`, security schemes, operation-id and component-name
  strategies, extra filtered documents (`OpenAPIDocument`), `WebhookSpec`
  webhooks, build-time transformers and the error-response mode
  (`"auto"` | `"declared"` | `"none"`). Document issues are kept on
  `app.openapi_issues`; `OpenAPIConfig(strict=True)` raises `OpenAPISchemaError`
  from `LaurenFactory.create` (off by default in 1.x). Mixing `openapi=` with the
  legacy `openapi_*` / `docs_url` / `redoc_url` options raises
  `OpenAPISchemaError(reason="conflicting_config")`.
- `DocsUI` selects Swagger UI, ReDoc, Scalar or Stoplight Elements pages;
  `DocsAssets` loads bundles from a CDN, explicit URLs or self-hosted files. Pages
  carry no inline script (a `data-*` body plus a served `init.js`), so a strict
  `script-src 'self'` CSP works.
- Routes accept `openapi_extra=` and `examples=`; typed inputs document the
  automatic `422` validation response and guards the `401`/`403` responses.

- Typed URL-encoded and multipart forms for scalars, lists, optional values,
  dataclasses, `TypedDict`, Pydantic models and msgspec structs, including mixed
  text/file models. `FormField` and `UploadField` declare aliases, defaults and
  upload size, media-type, sniffing and count constraints; typed forms always
  validate independently of the stdlib-model migration policy.
- `MultipartConfig`, nested under `ContentConfig.multipart`, bounds incremental
  parsing, part/field/file counts, text and header sizes, and per-file
  `SpooledTemporaryFile` storage. Undeclared files drain without spooling by
  default; disk operations are offloaded and partial uploads close on errors
  or cancellation.
- Immutable ordered `FormData` text/file multipairs through `Form[FormData]`
  and cached `Request.multipart()`. Uploads expose `file`, `safe_filename`,
  `seek`, `write`, `stream`, `save` and `close`, and remain open through response
  streams and `BackgroundTasks` before automatic cleanup.

### Changed

- Generated OpenAPI documents are now 3.1-faithful: `Optional[T]` is
  `type: [T, "null"]` (no `nullable`), unions are `anyOf`, `bytes` is
  `contentMediaType`, `Literal` carries `type` with `const` / `enum`, and
  `@raises` error responses pin the error `code`. Typed routes now list a `422`
  response. The Swagger UI / ReDoc pages no longer embed an inline initializer;
  they load `/docs/init.js` and `/redoc/init.js`. Set
  `OpenAPIConfig(error_responses="declared")` to keep only `@raises` errors.
- `OpenAPISchemaError` is now raised (invalid config, strict generation) instead of
  reserved.
- `UploadFile.read(size=-1)` now advances a file cursor. Call `await file.seek(0)`
  before rereading; `read_sync()` still returns a full-content snapshot without
  moving the cursor, and `UploadFile(data=...)` remains supported.
- File fields, including nested files, are rejected in JSON body models at
  startup; use forms instead. Raw `Form[dict]`, bare `Form`, `Request.form()`
  and the default 422 status for malformed multipart framing remain compatible.
- Routes combining forms/uploads with another explicit body-reading extractor
  buffer raw bytes once for replay; ordinary form/file-only routes stay
  incremental. A low-level `Request.body()` call after unbuffered multipart
  parsing raises a clear error instead of waiting on exhausted input.

## [1.12.0] - 2026-11-15

### Added

- Named HTTP and WebSocket routes with controller/module namespaces, immutable
  `URL` values, request/connection URL helpers and an injectable `UrlBuilder`.
  URL expansion uses compiled path converters, strict slashes and routed host
  patterns; manifests expose the full compiled names.
- `ProxyConfig` resolves public clients, schemes, hosts and prefixes only from
  trusted peers, consistently for HTTP, WebSocket and mounted applications.
  `public_base_url` supplies canonical out-of-request and pagination origins.
- Expiring, rotatable signed links through `UrlSigningConfig` and
  `ValidSignature`, reusing the shared signer. Signatures preserve routing and
  repeated-query semantics; missing signing configuration fails at startup.
- Generated Markdown references for routing, URLs, codecs and compiled app
  manifests, ready for the website's documentation sync.

- `RoutingConfig` groups automatic HEAD, opt-in OPTIONS, trailing-slash and
  slash-merging policies, raw-path matching, converter inference and custom
  typed path converters. `PathConverter` also formats values back into paths.
- `route(methods=...)` and `any_method()` decorators, typed path templates,
  controller/module/WebSocket host patterns and `HostParam` extraction.
- Host-aware app manifests and reflection keep host patterns separate from
  paths; `get_route_metadata(..., host=...)` selects an exact host route.

- Body codecs and content negotiation (`Codec`, `JsonCodec`, `MsgpackCodec`),
  registered per app through `ContentConfig(codecs=...)`. Structured request
  bodies share the native validation pipeline regardless of wire format.
- Route/controller `consumes=`, `produces=` and `max_body_size=` options,
  validated at startup and exposed in reflection and OpenAPI. Declared content
  types are enforced with 415 responses; response negotiation honors Accept
  quality values and adds `Vary: Accept` where required.
- `ContentConfig(strict_accept=True)` opts into 406 responses, and
  `malformed_body_status=400` opts into 400 for malformed bodies (422 remains
  the compatibility default). Per-route limits cover buffered and streamed
  reads; negotiated response caching isolates representations.

- Typed `MetadataKey`, `MetadataSetKey` and `StateKey` declarations, additive
  decorator composition (`compose`) and composition reflection. Metadata merge
  policies compile into read-only per-route mappings; state keys work for HTTP,
  WebSocket and app state, with optional startup provenance checks.
- `provides_state` and public `reject_bare_usage` helpers for extension authors.
  Typed keys marked `public=True` expose their values in app manifests while
  retaining nested `Secret` redaction.

- `describe_app(app)` / `app.describe()` return an `AppManifest` immediately after
  compilation, without lifecycle startup. Deterministic snapshots include
  resolved module imports, provider dependencies and scopes, effective HTTP/WS
  policy chains, mounts, redacted metadata and an OpenAPI fingerprint.
- Graph-aware startup diagnostics preserve existing exceptions while adding
  actionable hints, source locations, dependency paths, documentation links and
  PEP 678 traceback notes.
- `python -m lauren check`, `routes` and `openapi export` inspect an app without
  serving it. CI checks support JSON and GitHub annotation output.
- Compiled `ReflectedRoute` values expose `guards`, `interceptors` and
  `middlewares`; the existing readers still require startup.

### Changed

- Compiled HTTP and WebSocket metadata is read-only. Use request/connection
  state for mutable per-request values; typed collection keys merge by ordered
  union unless another policy is configured.

### Deprecated

- Missing name-based `StateExtractor` values warn before their default 422
  becomes 500; `ValidationPolicy(missing_state="error")` opts into that behavior.

### Fixed

- HTTP and WebSocket guards share read-only matched host parameters, retaining
  tenant labels safely across request-pool reuse.
- Decorating subclass metadata no longer silently copies a parent class's
  metadata; the own-class inheritance rule is preserved.
- GET routes answer HEAD with the same headers and no response body unless an
  explicit HEAD handler overrides them. Streaming HEAD responses are closed
  without emitting body frames, and `Allow` includes implicit methods.
- WebSocket route compilation uses an instance-owned method set instead of
  temporarily mutating the router's process-wide method constant.

- Preserve an orjson fallback callback's original policy rejection instead of
  replacing it with an error about the outer dictionary.

## [1.11.0] - 2026-11-05

### Added

- `OperationScope` and `app.scope(name="operation", *, values=None)` (also on
  `Lauren`): the request scope without a request, for scripts and background
  work. `Scope.REQUEST` providers get one instance per scope and are torn down on
  exit (`@pre_destruct`, then generator teardown, newest first); `values=` seeds
  framework values; teardown errors are collected on `scope.teardown_errors` and
  never raised.
- **Typed configuration** (`lauren.config`): settings classes (frozen dataclasses,
  pydantic models, `msgspec.Struct`, delegated pydantic-settings `BaseSettings`)
  registered with `ConfigModule.for_root(...)` (global) or
  `ConfigModule.for_feature(...)` (module-scoped), loaded from layered sources
  (`DotenvSource`, `TomlSource`, `YamlSource` via `lauren[yaml]`,
  `SecretsDirSource`, `EnvSource`, async `AsyncSource`) and validated inside
  `LaurenFactory.create` (Phase 2b). The environment always wins over files, and
  `os.environ` is never written.
- `ConfigValidationError` (`StartupError`, `code="config_validation"`): one error
  that lists every missing or invalid key across all settings classes, with the key,
  source and searched sources in `detail["errors"]`.
- `Secret[T]`: redacted in `repr`/`str`, logs, JSON encoding (also pydantic
  `SecretStr`/`SecretBytes`) and error messages; usable as a pydantic field.
- Profiles: `for_root(profile=...)` / `LAUREN_PROFILE`, validated against
  `profiles=`, `{profile}` substitution in source paths, injectable `Profile`.
- `load_settings(...)` / `aload_settings(...)` for values needed before the
  factory runs; `Env("NAME", ...)` field aliases; `overrides=` and `environ=` for
  tests. New optional extra `lauren[yaml]`.
- **Built-in HTTP errors:** `BadRequestError` (400), `NotFoundError` (404),
  `NotAcceptableError` (406), `ConflictError` (409), `GoneError` (410),
  `PreconditionFailedError` (412), `TooManyRequestsError` (429),
  `ServiceUnavailableError` (503) and `RequestTimeoutError` (504, code
  `request_timeout`). `RouteNotFoundError` now subclasses `NotFoundError`.
- Errors carry response headers: `headers=` on every error,
  `UnauthorizedError(challenge=...)` (`WWW-Authenticate`), `retry_after=` on
  429/503/504 (seconds, `timedelta` or an aware `datetime`), and
  `MethodNotAllowedError(allow=...)` sends `Allow` wherever it is raised. Invalid
  headers are rejected when the error is constructed.
- `HTTPError(..., status_code=, code=)` instance overrides; the `problem_type` and
  `problem_title` class attributes are documented.
- `error_format="rfc9457"`: RFC 9457 problem details with an `about:blank` default
  type, `instance`, `context` and a validation `errors` array with JSON Pointers,
  plus `problem_type_base=` on the factory and `Lauren`.
- Guard `deny_error` (an `HTTPError` subclass or a zero-argument factory),
  validated at startup; WebSocket denials use it for the error frame and as the
  1008 close reason. `apply_guards(on_denied=)`.
- **Debug error pages:** `LaurenFactory.create(debug=True | DebugConfig(...))` and
  `Lauren(debug=...)` render an HTML page or a JSON `debug` member for unhandled
  errors — loopback-only by default, redacted, announced at startup, and refused
  when the configuration profile is production.
- `lauren.reflect.error_catalog()` and `ReflectedError`.
- **Application event bus** (`lauren.events`): typed in-process domain events.
  `@on_event(event_type=None, *, mode="inline" | "concurrent" | "background",
  priority=0, errors="propagate" | "isolate", enabled=True)` on any provider
  method; the event class can be inferred from the annotation and base-class
  handlers receive subclasses. Handlers are discovered and validated in
  `LaurenFactory.create` (`UnresolvableParameterError` with `detail["reason"]`).
- `EventBus` (per-app singleton) and the request-scoped `EventPublisher` — inline
  handlers share the request's or WebSocket connection's DI scope, `background`
  handlers run after the response — plus `EmitResult`, `EventContext`,
  `emit(wait=True)`, `EventPublisher.emit_threadsafe()` and
  `EventPublisher.emit(after=TransactionPhase.COMMIT)` with the `UnitOfWork`
  protocol.
- `EventsModule.for_root(max_depth=16, drain_timeout=None)`; shutdown awaits, then
  cancels, running handler tasks after the request drain; emitting after shutdown
  raises `LifecycleViolationError`.
- `EventHandlerFailed` lifecycle signal, and test aids `bus.recording()`,
  `bus.drain()`, `bus.disabled()` and `bus.handlers_for()`.
- **Testing toolkit** (`lauren.testing`): `TestClient` keeps one persistent event
  loop per client and supports `with TestClient(app)` lifespan (startup on enter;
  drain → `on_shutdown` → `@pre_destruct` → generator teardown on exit), a
  browser-like `CookieJar`, `data=` / `files=` / streamed `content=`, `base_url` /
  `host` / `root_path`, `follow_redirects`, per-request `timeout`,
  `disconnect_after=` client aborts, `client.stream(...)` with
  `iter_bytes` / `iter_text` / `iter_lines` / `iter_sse`, `websocket_connect(...)`
  carrying the jar's cookies, `resolve()`, `capture()`, `set_session()`,
  `new_session()` and `raise_server_exceptions`.
- `AsyncTestClient` (the same surface on the caller's loop) and
  `lauren.testing.lifespan(app)` for third-party clients.
- `Test.create_testing_module(AppModule, ...)`: startup-validated provider, guard,
  interceptor, middleware, exception-handler and module overrides
  (`override_provider(X).use_value/use_class/use_factory/use_existing/use_values`,
  `.allow()` / `.deny()`, `.passthrough()`, `.with_module()`, `.optional()`, and a
  declarative `overrides=[...]`).
- Opt-in pytest plugin `lauren.testing.pytest_plugin` (`lauren_app`,
  `lauren_client`, `lauren_aclient`, `lauren_ws`, `lauren_capture`; ini options
  `lauren_app` and `lauren_client_scope`).
- `TestResponse` gains `content`, `cookies`, `is_success` / `is_redirect` /
  `is_client_error` / `is_server_error`, `raise_for_status()`
  (`HTTPStatusAssertionError`), `aborted`, `url`, `request`, `elapsed` and
  `history`; `ResponseHeaders` keeps the list shape and adds case-insensitive
  `get` / `getall` / `[]` / `keys` / `in`.
- `Request.extensions` (the read-only ASGI `scope["extensions"]`),
  `LaurenFactory.create(lazy_startup=True)` / `Lauren(lazy_startup=True)`, and
  `WsTestClient.connect(server_timeout=)` with `send_event()` / `receive_event()`.
- **Hosted services:** `@hosted_service()` long-running `run(ctx)` loops started
  after `@post_construct` in dependency order, supervised (restart `never` /
  `on-failure` / `always`, `max_restarts` within `restart_window`, exponential
  backoff with full jitter, `on_exhausted`), optionally awaited at startup
  (`wait_ready`), and stopped in reverse order after the request drain and before
  `@pre_destruct` (`stop_timeout`). `ServiceContext` offers `stop_requested`,
  `sleep()`, `wait_stopped()`, `mark_ready()` and `scope()`.
- **Scheduled jobs:** `@interval`, `@cron` and `@run_once` on singleton methods,
  enabled by `ScheduleModule.for_root(timezone=, lock=, enabled=, clock=,
  job_drain_timeout=)`: overlap `skip` / `queue` / `allow`, `max_instances`,
  `timeout`, `jitter`, misfire `coalesce` / `skip`, `exclusive`, and a fresh DI
  scope per run with `JobContext`. Misuse fails in `LaurenFactory.create` or at
  decoration time.
- `CronExpression`: five- or six-field cron with names, macros, IANA zones and a
  defined DST policy; `next_after()` / `iter_from()` preview schedules.
- `SchedulerRegistry` (`jobs`, `job`, `services`, `trigger`, `pause`, `resume`,
  `remove`, `add_interval`, `add_cron`), the `SchedulerLock` protocol with
  `InMemorySchedulerLock`, and `ManualClock` (`advance`, `jump`) for deterministic
  tests.
- `LaurenFactory.create(..., hosted_services=, scheduler=)` and the same options
  on `Lauren(...)`, to build an app without starting background work.
- Lifecycle events `HostedServiceStarted` / `HostedServiceStopped` /
  `HostedServiceFailed` and `JobStarted` / `JobCompleted` / `JobFailed` /
  `JobSkipped`.
- **Native validation engine:** dataclass, `TypedDict`, `NamedTuple`, enum,
  literal, numeric, temporal, UUID, `Decimal`, container, union, `Discriminated`
  and recursive types are validated without pydantic; nested models become real
  instances and `__post_init__` errors become issues.
- `lauren.validation`: constraint markers (`Ge`, `Gt`, `Le`, `Lt`, `MultipleOf`,
  `MinLen`, `MaxLen`, `Pattern`, `Strict`, `Alias`),
  `@validation_config(extra=, strict=, rename="camel")`, `TypeCompiler` /
  `CompiledType` (`validate`, `project`, `json_schema`), `validate()` and
  `ValidationFailed`.
- `ValidationPolicy` (`LaurenFactory.create(validation=...)` /
  `Lauren(validation=...)`) with `stdlib_models="legacy" | "warn" | "enforce"`,
  `json_mode`, `extra`, `include_input` and `max_issues`; `app.type_compiler` and
  `app.validation_policy`.
- `ValidationIssue`: every validation 422, WebSocket error frame and stream error
  carries `detail["issues"]` (`{loc, type, msg, ctx?, input?}`), and every failing
  parameter of a request is reported in one 422. `ExtractorError.from_issues()` and
  `WebSocketValidationError.from_issues()`.
- Marker constraints on bare parameters (`size: Annotated[int, Le(100)] = 10`) and
  unified `Query[Model]` / `Form[Model]` for dataclass, `TypedDict` and
  `NamedTuple` models.
- **Application lifecycle state:** `app.lifecycle_state` (`AppLifecycleState`:
  `CREATED`, `STARTING`, `READY`, `DRAINING`, `STOPPED`, `FAILED`), the
  `LifecycleStateChanged` signal and `app.begin_draining(reason=...)`, which fails
  readiness before the server stops accepting connections (also on `Lauren`).
- `install_signal_handlers(..., shutdown_delay=)`: SIGTERM/SIGINT call
  `begin_draining()`, keep serving for the delay, then shut down.
- **Health probes** (`lauren.health`): `HealthModule.for_root()` serves
  `/health/live`, `/health/ready`, `/health/startup` and a full report;
  `@health_check` methods on singletons are discovered and validated at startup
  and run concurrently with per-check timeouts, single-flight and `cache_ttl`;
  details policy (`never` / `always` / `when_authorized` plus a guard),
  `format="ietf"` (`application/health+json`), event-loop-lag, disk and memory
  indicators, and the `HealthChanged` signal.
- `PUBLIC_METADATA_KEY`: the well-known metadata key for public routes (set on the
  probe routes) that global guards can honour.
- **Standalone application contexts:** `LaurenFactory.create_context(AppModule,
  ...)`, `LaurenApp.context()` and `ApplicationContext.from_lauren()` run the app's
  DI graph and lifecycle without HTTP (`async with ... as ctx:` with `ctx.get`,
  `ctx.resolve`, `ctx.scope`, `ctx.run_command`, `ctx.commands`,
  `ctx.lifecycle_state` and `ctx.wait_for_shutdown_signal`). Hosted services and the
  scheduler are off unless enabled.
- **DI-aware commands** (`lauren.commands`): `@command("db:seed")` on any provider
  method, `Opt(short=, env=, help=)`, `CommandContext` (`echo`, `error`, `confirm`,
  `fail`, `log`), `CommandResult` and `CommandInfo`. Commands are discovered and
  validated in `LaurenFactory.create`, their arguments are derived from the
  signature and parsed with stdlib `argparse`, and each run gets its own
  `OperationScope`.
- `python -m lauren exec | commands | console` with `pkg.module:attr` /
  `$LAUREN_TARGET` targets (module class, `LaurenApp`, `Lauren`, context or
  factory), defined exit codes (0/1/2/3, 130/143) and graceful SIGINT/SIGTERM
  cancellation.
- `strict_request_scope=True` on `LaurenFactory.create` / `Lauren(...)`: resolving a
  `Scope.REQUEST` provider outside a request, WebSocket connection or `app.scope()`
  raises `DIScopeViolationError` (`reason="no_active_scope"`).
- Stores (`lauren.stores`): an async key-value `Store` protocol (bytes values, TTLs, atomic `incr` / `set_if_absent` / `delete_if_equal`, namespaces), the bounded `MemoryStore`, `PrefixedStore`, `Lock`, `StoresModule.for_root(default=..., named=...)` with lifecycle-managed per-app stores, `StoreToken` and `StoreRegistry`. Any `Store` works as `SessionConfig(store=..., revocation_store=...)` through `StoreSessionStore` / `StoreRevocationStore`.
- Caching (`lauren.cache`): `CacheModule.for_root()` and `Cache`, with `get_or_set` (single-flight, `lock=`, `stale_ttl=`), typed decoding (`type=`, `cache.typed(T)`) and O(1) tag invalidation.
- `@cache_response(ttl=..., vary=..., key=..., tags=..., query=..., allow_authenticated=...)`: server-side response caching for GET/HEAD. Guards run first. Responses with `Set-Cookie`, `private` / `no-store` / `no-cache`, streamed bodies or an uncovered `Vary` are never stored. Cached responses carry `Age` / `X-Cache`, and OpenAPI gets `x-cache-ttl`.
- `@idempotent(...)`: `Idempotency-Key` replay with `Idempotent-Replayed: true`. A request whose key is still in flight answers 409, a payload mismatch 422, and a missing key 400.
- `lauren.testing.store_contract.run_store_contract` for testing store backends.
- `StartupError` reasons `cache_module_missing`, `duplicate_store_name`, `invalid_store` and `conflicting_cache_options`.
- `status_code=` on every route decorator: plain return values are sent with it, `None` sends it with an empty body, and OpenAPI documents it.
- Typed results `Ok[T]`, `Created[T]` (`location=`), `Accepted[T]`, `NoContent` and the `Annotated[T, Status(code)]` marker. Unions document one response per member, and result bodies use the route's encoder.
- Response contracts: `response_validation="off" | "filter" | "strict"`, set on the factory, on `Lauren(...)` or per route. `filter` projects the returned value onto the declared type, so extra fields from a subclass, an ORM object or a dict never leave; `strict` also validates. A violation is a 500 `response_validation_error`, logged with structured issues. `StreamingResponse[T]` items are projected too.
- `@raises(*http_errors, description=)` documents error responses in OpenAPI and in `ReflectedRoute.raises`. With `debug=` on, an undeclared error raised by the handler logs one warning.
- `response_headers=` documents success-response headers.
- `json_fallback="dict" | "warn" | "error"` on the factory, and `fallback=` on the built-in encoders.
- `ReflectedResponse`; `ReflectedRoute.status_code`, `.responses_typed` and `.raises`; `LaurenApp.response_validation` and `.json_fallback`.
- Pagination (`lauren.pagination`, also exported from `lauren`): `OffsetPagination` (`?limit=&offset=`), `PageNumberPagination` (`?page=&per_page=`) and `CursorPagination[C]` (`?cursor=&limit=`) handler parameters, validated by the native engine with hard maxima (a 422 on `loc: ["query", "limit"]`). `Page[T]` / `CursorPage[T]` come with `Page.of`, `Page.from_rows` (the limit + 1 probe), `CursorPage.from_rows` and `paginate_sequence`.
- `PaginationConfig`, set app-wide (`LaurenFactory.create(pagination=...)`, `Lauren(pagination=...)`) or per parameter (`Annotated[OffsetPagination, PaginationConfig(...)]`). It covers defaults and maxima, parameter names, one envelope per app (`"items"`, JSON:API-style `"data"`, GitHub-style `"bare"`), snake/camel `meta` keys, `X-Total-Count`, `base_url`, `cursor_secret` (with rotation; `Secret` accepted) and `cursor_max_age`.
- RFC 8288 `Link` headers on page responses, built from the request URL (other query parameters keep their order, and the root path is included).
- Opaque, versioned, HMAC-signed cursors. A tampered, expired or outdated cursor answers 400 `invalid_cursor`; a `CursorPagination` route without a secret fails startup (`reason="pagination_secret_missing"`).
- OpenAPI: pagination parameters with minimum/maximum/default, named page components (`UserOutPage`, `UserOutNumberedPage`, `EventOutCursorPage`) and documented `Link` / `X-Total-Count` headers.
- Under `response_validation="filter"` / `"strict"` a `Page[T]` / `CursorPage[T]` stays a page: only its `items` are projected onto `T`, and a route's `status_code=` applies to the page response.

### Changed

- HTTP requests, WebSocket connections and operation scopes share one
  request-scope finaliser built on a provider index computed once at startup,
  instead of a provider map rebuilt on every request. Teardown error log messages
  now name the scope kind.
- `SessionConfig(secret=...)` accepts `Secret[str]` / `Secret[bytes]` (or a list of
  them).
- Settings that list an `AsyncSource` finish loading at the start of
  `LaurenApp.startup()`, before `@post_construct`.
- `Lauren(debug=True)` is no longer a reserved no-op; it is forwarded to the
  factory.
- The warning for an unknown `error_format` now says it will become a
  `StartupError` in 2.0.
- A `LaurenApp` that receives an HTTP or WebSocket request without ever seeing
  ASGI lifespan events (`httpx.ASGITransport`, `uvicorn --lifespan off`, mounted
  Lauren sub-apps) now runs `startup()` once and logs a warning; opt out with
  `lazy_startup=False`.
- `TestClient` runs startup, requests and shutdown on one event loop per client
  instead of a new loop per request, and `receive()` blocks after the body until
  the response completes, then reports `http.disconnect`. `lauren.testing` is now a
  package; import paths are unchanged.
- `LaurenApp.shutdown()` now stops the scheduler firing, drains requests, awaits
  (then cancels) scheduled runs, stops hosted services and drains event handlers
  before the `on_shutdown` callbacks and `@pre_destruct`.
- WebSocket payloads and `Stream[T]` items are validated by the app's compiled
  validators with the same issues as HTTP; the process-wide streaming adapter cache
  is gone.
- A pipe or custom-extractor `ExtractorError` becomes a `value_error` issue at the
  parameter's location, and RFC 9457 `errors` arrays are built from the issues.
- pydantic and msgspec `Query[Model]` / `Form[Model]` list fields read every
  repeated key; `FieldDescriptor` constraints that cannot apply log a startup
  warning.
- `startup()` called while startup is already running, or once shutdown has begun,
  raises `LifecycleViolationError` (with `detail["lifecycle_state"]`); retrying
  after a failed startup still works. A hosted service that fails to start marks
  the app `FAILED`.
- The application event bus follows `app.lifecycle_state` instead of keeping its
  own copy.
- Resolving a `Scope.REQUEST` provider outside any scope logs a one-time warning per
  provider (it still falls back to an untracked transient; 2.0 makes strict mode
  the default).
- `InMemorySessionStore` / `InMemoryRevocationStore` are bounded (`max_entries=100_000`), sweep expired entries, accept `clock=` and no longer hold an `asyncio.Lock` tied to one event loop. The revocation store logs a warning the first time it evicts a live entry.
- Pre-built singletons (value providers) start before any constructed provider and stop after them.
- OpenAPI documents declared statuses: `-> None` / `-> NoContent` as a 204 with no content, `-> Response` without a JSON body, `-> T | None` as T plus a 204, and a bare `dict` as `{"type": "object"}`. Return annotations are resolved at startup.
- `json_fallback` defaults to `"warn"`: serializing an object through its `__dict__` logs one warning per type.
- `response_model=` with the contract off logs one startup warning listing those routes.
- Status and type contradictions (a 204/304 route with a body type, `status_code=` disagreeing with a typed result, duplicate statuses) fail at startup with `DecoratorUsageError`.
- The session HMAC signer moved to a shared private module (`lauren/_signing.py`, with per-feature namespaces) used by sessions and cursors. Session cookies are unchanged.

### Deprecated

- `detail.type` on `internal_error` responses and `detail.guard` on guard denials:
  from 2.0 they are sent only when debug pages are enabled.
- The defaults `response_validation="off"` and `json_fallback="warn"` change to `"filter"` and `"error"` in 2.0.

### Fixed

- Module providers are registered in declaration order (imported modules first).
  The order used to follow set iteration, so `list[T]` multi-binding order and the
  lifecycle order of independent providers could change between runs.
- `@pre_destruct` now runs for multi-bound (`multi=True`) request-scoped providers
  at the end of a request or WebSocket connection.
- `MethodNotAllowedError` raised from a handler now sends `Allow`.
- `SocketIOError` has its own `socketio_error` code instead of inheriting
  `lauren_error`.
- Docs, skills and the tutorial no longer re-declare `NotFoundError` and friends or
  reference error classes that do not exist.
- `WebSocketTestSession` no longer leaks `CancelledError` when the server task
  misses its wind-down timeout.
- Every `@post_construct` / `@pre_destruct` hook of a class runs — base class
  first for `@post_construct`, subclass first for `@pre_destruct`, definition
  order within a class, including classes substituted by `use_class` test
  overrides. Additional hooks used to be silently ignored.
- Oversized `Json[T]`, `Bytes` and form bodies answer 413, not 422.
- msgspec bodies are decoded once instead of three times, and dataclass query
  models no longer resolve type hints on every request.
- A bare `Discriminated[...]` parameter no longer crashes at startup, and
  `TypedDict` `Required` / `NotRequired` are honoured under
  `from __future__ import annotations`.
- Docs: sync `@post_construct` hooks run inline on the event loop, not in a worker
  thread.
- `Lauren.on_startup` hooks run inside `LaurenApp.startup()`, after every
  `@post_construct` hook and before hosted services start, as documented; they
  used to run at compile time, before any singleton existed.
  `await lauren_app.startup()` on a `Lauren` app now only compiles it.
- A store passed as `SessionConfig(store=...)` / `revocation_store=` now gets its `@post_construct` / `@pre_destruct` (or `startup()` / `aclose()`) hooks run. The documented Redis recipe used to answer 500 on the first request.
- A `NamedTuple` return value is serialized instead of being read as a `(body, status)` pair.
- `CompiledType.project()` no longer emits a pydantic subclass's extra fields.
- Response contracts on older Pydantic releases read aliased fields by name without
  changing the model's input-validation configuration, including nested models;
  strict responses reject serializer type mismatches, and recursive schemas hoist
  their actual root definition.
- Regression tests cover msgspec's single-decode path without intercepting response
  parsing, app-owned streaming adapters, and Python 3.13's HTTP status titles.

## [1.10.0] - 2026-10-23

### Security

- **WebSocket message-level guards are enforced.** `@use_guards` on an
  `@on_message` handler used to be accepted and never run, so a "protected"
  event (`admin.*`, `billing.*`) was open to every connected client. Guards on
  `@on_message` handlers now run for every frame routed to the handler (after
  payload validation) with a new `WsMessageContext`; a denial answers with a
  `forbidden` error frame, skips the handler and keeps the connection open.
  `@use_interceptors` on `@on_message` handlers now wrap that handler, and
  guards/interceptors on `@on_connect` run after the gateway-level ones.
- **Unsupported placements fail at startup instead of being ignored:**
  `@use_middlewares` on any WebSocket hook (`MiddlewareConfigError`),
  `@use_guards` / `@use_interceptors` on `@on_disconnect` / `@on_error`
  (`GuardConfigError` / `InterceptorConfigError`), `@use_exception_handlers` /
  `@use_encoder` on any WebSocket hook (`ExceptionHandlerConfigError` /
  `DecoratorUsageError`), and guards, interceptors or middlewares on Socket.IO
  `@on_socketio_event` handlers.
- **`StaticFilesModule` no longer serves dotfiles** (except `/.well-known/`) by
  default: `/.env`, `/.git/config`, `/a/.hidden/b.txt` now answer an empty 404 —
  judged on both the request path and the resolved path, so paths that leave
  and re-enter the root (`/static/../public/.env`) and symlinks into
  dot-directories are covered.
  New `dotfiles=` option: `"allow_well_known"` (default), `"deny"`, or `"allow"`
  to restore the previous behaviour.
- **Content-type posture for cookie-session apps.** New
  `ContentConfig(strict_content_type=...)` (`LaurenFactory.create(content=...)`,
  `Lauren(content=...)`): with `True`, JSON body parameters reject non-JSON or
  missing `Content-Type`s with 415 before the body is read, closing the
  cross-site "simple request" CSRF path. Apps with `sessions=` default to
  `"warn"` (accept, log once per route and media type) and get a one-time
  startup warning until they set a policy explicitly; other apps default to no
  check.

### Added

- `ContentConfig` (`lauren`, `lauren.types`) and `UnsupportedMediaTypeError`
  (415, `code="unsupported_media_type"`), the 30th user-facing error class.
- `WsMessageContext` (`lauren`, `lauren.reflect`): the per-frame context passed
  to `@on_message` guards and interceptors (`event`, validated `payload`,
  merged class + method `@set_metadata`).

### Added — documentation contract and small API completions

- **Docs-as-tests:** `nox -s docs_contract` (`scripts/check_docs_contract.py`,
  also a prek hook and a CI job) compiles every fenced `python` block in
  `lauren/llms-full.txt`, `lauren/llms.txt`, `README.md`, `docs/` and `skills/`,
  executes the blocks marked `run` (55 canonical examples in `llms-full.txt`,
  including real `LaurenFactory.create` + `TestClient` round-trips), verifies
  the attribute claims listed in `docs_contract.toml`, lints the structure of
  `llms-full.txt`, and checks that generated fact regions are current.
- **Generated facts:** `scripts/sync_doc_facts.py` writes the error-catalog
  table and hierarchy (from the class docstrings in `lauren/exceptions.py`) into
  `docs/reference/errors.md` and `llms-full.txt`; `nox -s docs` runs it.
- **`TaskHandle`** gains the surface the docs promised: `done`, `cancel()` (for
  a task that has not started) and `await result()` (re-raises the task's
  exception; awaiting it from the request that queued the task raises
  `RuntimeError` instead of deadlocking), plus a `"cancelled"` status.
- **`Lauren(...)` parity with `LaurenFactory.create`:** `global_ws_guards`,
  `global_ws_interceptors`, `json_encoder`, `error_format`, `root_path`,
  `mounts`, `signals`, `arena`, `arena_capacity` (and `content`), and a
  buffered `Lauren.mount(path, asgi_app)`. `Lauren(debug=True)` now logs that
  the flag is reserved and has no effect yet.

### Fixed — framework behaviour found while auditing the docs

- `TestClient` now starts `Lauren` apps (on their first request, so routes
  added after creating the client still count) — it used to skip them, so
  singleton `@post_construct` hooks never ran under test. `Lauren.startup()`
  still only compiles the app and runs `on_startup` hooks.
- Interceptor chains of two or more interceptors on WebSocket gateways no
  longer recurse into themselves (`lauren.reflect.apply_interceptors` bound its
  loop variables late); class-level plus `@on_connect` interceptors compose.
- Guards, interceptors, middlewares, routes and metadata declared on *both*
  sides of `@staticmethod` / `@classmethod` now all apply; previously the ones
  above the wrapper were dropped when the function carried its own.
- A connect-time WebSocket guard that closes the socket itself no longer
  causes a second close frame.
- Request logging uses the public `Logger` protocol (`log_record`) and can no
  longer turn a response into a 500; a custom protocol-only logger used to
  break every 4xx/5xx response.
- Request-scoped dependencies are torn down after global middleware and outer
  error rendering finish, so a global exception handler never receives an
  already-closed (or never-closed) request-scoped instance.
- `handle()` always returns a rendered response: a handler result that cannot
  be encoded is reported as a handler failure (logged once, 500), an
  `HTTPError` whose `detail` cannot be encoded keeps its status and code, and
  a middleware that returns something other than a `Response` is a logged 500.
- Background-task handles serialize as `{"task_id", "status"}` (runtime state
  is no longer a dataclass field), pickle again, settle safely from worker
  threads, and are marked `"cancelled"` when the request ends before they run;
  `result()` on a cancelled task raises `concurrent.futures.CancelledError`.
- `@use_interceptors` and `@use_encoder` applied to an `@app.get(...)`-style
  route function are no longer silently dropped.
- A cancelled background-task run (shutdown, client disconnect) marks the
  interrupted and remaining handles `"cancelled"` instead of leaving them
  `"pending"` / `"running"`.
- `lauren.exceptions.__all__` now lists `InterceptorConfigError`,
  `DecoratorUsageError` and `UnsupportedMediaTypeError`; every exception class
  has a docstring.
- Startup-time type-hint resolution in the OpenAPI generator, the validation
  schema helpers and discriminator lookup goes through
  `lauren._typing.resolve_type_hints`.
- The Swagger UI page no longer hotlinks FastAPI's favicon.
- The `llms-full-txt-sync` prek hook now triggers on `lauren/llms-full.txt`.

### Fixed — documentation (the AI-facing reference)

- Corrected the false claims the docs audit found, among them: bare
  `@middleware`; `global_exception_filters=`; `TaskHandle`, `UploadFile` and
  `TestResponse` members; `Lauren.build()` (the app is the ASGI callable) and
  its parity with the factory; `response_model` "must be Pydantic"; the legacy
  extractor pattern; `httpx` / `python-multipart` requirements and orjson
  "auto-detection" (the default encoder is `StdlibJSONEncoder`); startup timing
  and idempotency; `application/json-seq` and the default stream format (JSON
  Lines); `RequestComplete` timing (emitted before the response is sent);
  `BroadcastGroup` wiring (subclass it with
  `@injectable(provides=[BroadcastGroup])`) and the non-existent automatic
  `unsubscribe_all`; 413 vs 422 for oversize bodies; `Form[T]` with multipart
  bodies; imports of exception classes that do not exist (`NotFoundError`,
  `BadRequestError`, `UnprocessableEntityError`, …); `@controller`'s default
  scope (singleton); sync `@post_construct` and the lifecycle page; the Redis
  session-store recipe; `@openapi_security` arguments; `format_sse_event` field
  order; companion-package middleware usage in the skills.
- `llms-full.txt` restructured: one table of contents generated from its
  headings, the sections appended after the old end marker folded into their
  parents, a single `_End of reference._` at the end, and the duplicated tail
  removed. `llms.txt` example links now point at real `llms-full.txt` anchors.
- Hard-coded error-class counts and file sizes are gone from the prose; the
  catalog table is generated.

### Fixed — WebSocket guards and interceptors resolve without a provider entry

- Guard and interceptor classes named in `@use_guards` / `@use_interceptors` on
  a gateway, or in `global_ws_guards` / `global_ws_interceptors`, are now
  registered with the DI container at startup, like HTTP route guards.
  Previously a guard not also listed in a module's `providers` raised
  `MissingProviderError` on every connection and the connection was rejected.
  `global_ws_guards` / `global_ws_interceptors` entries are also validated at
  startup (`GuardConfigError` / `InterceptorConfigError`).

### Fixed — Errors raised outside the route boundary are rendered, not dropped

- An `HTTPError` raised by a **global** middleware — before or after `call_next` —
  now renders its own status and envelope (e.g. `401 unauthorized`) instead of a
  `500 internal_error` with `Connection: close`. The same middleware now behaves
  identically whether it is registered globally, on a controller, or on a route.
- `global_exception_handlers` now apply to errors raised by global middleware and
  by the session engine (route- and controller-level handlers do not: those
  errors happen outside any route).
- An exception handler whose `catch` raises is logged together with the error it
  was handling (`origin="exception_handler"`) and answered with a
  `500 internal_error`. Previously, with no global middleware configured, the
  failure surfaced as an `UnboundLocalError` that was swallowed without any log.
- Unhandled errors are logged with their traceback and the component that raised
  them (`origin`, e.g. `global middleware ApiKeyAuth`); error log lines no longer
  name the wrong middleware.
- A route- or controller-level middleware that fails to resolve through DI is now
  handled by the route's exception handlers.
- `RequestComplete` and the request log line now fire for these requests too.

## [1.9.0] - 2026-10-13

### Fixed — Pooled `Request` no longer leaks attributes across requests

- `Request.reset()` now clears the instance's **entire** `__dict__` before
  re-populating its canonical fields, so **no attribute survives from one
  request to the next** on a pooled instance. Previously only a hand-maintained
  deny-list (`("__lauren_upload_cache__",)`) was cleared, so any attribute a
  middleware, handler, or extension set on `request` (e.g.
  `request.tenant_id = ...`) could be observed by an **unrelated** request
  served by the same pooled object — a silent cross-request data leak. This is
  a correctness fix: the whole attribute channel is now closed, with no
  per-contributor maintenance.
- As part of the same change, `reset()` assigns a **fresh** `path_params` dict
  instead of clearing the existing one in place, so a reference retained from a
  previous request (`req.path_params`) is no longer mutated on reuse.
- No public API change; `Request` remains non-slotted, so attaching attributes
  is still permitted — they are simply cleared on reuse.
- Docs (`docs/core-concepts/request-response.md`, `llms-full.txt`, `CLAUDE.md`)
  now state the pooling contract: don't retain a `Request`, use `request.state`
  for request-scoped data.

## [1.8.1] - 2026-06-29

### Added

- **Revocation (opt-in)** — pass `SessionConfig(revocation_store=...)` to make
  even the stateless `SignedCookieSessionStore` revocable. `invalidate()` /
  `regenerate_id()` deny-list the prior cookie token (a replayed cookie is
  rejected), and an injectable `RevocationStore.revoke_user(user_id)` provides
  "log out everywhere" / force-logout-on-password-change across the cookie store
  and server-side stores alike. `InMemoryRevocationStore` is the dev default;
  revocation stays off (and the cookie store truly stateless) unless enabled, and
  requires a finite `max_age`.
- New public symbols: `RevocationStore`, `InMemoryRevocationStore`.

### Changed

- **Stacked `@exception_handler` now accumulates** exception types instead of
  silently keeping only the outermost decorator's. `@exception_handler(A)`
  over `@exception_handler(B)` registers a handler for both `A` and `B`
  (de-duplicated, top-first), exactly like the single-call
  `@exception_handler(A, B)` form — aligning it with every other metadata
  decorator (route verbs, `@use_*`), which already accumulate when stacked.
  This is a behaviour change from the prior overwrite semantics (which
  dropped the inner types with no error).

### Fixed

- `@exception_handler` decorators stacked on one handler no longer silently
  discard all but the top one — the previous behaviour meant a handler
  written for, e.g., both `UnauthorizedError` and `ForbiddenError` only ever
  caught one of them. Reading the target's own metadata preserves the strict
  inheritance rule for class-form handlers. (Reported against 1.7.0.)

## [1.8.0] - 2026-06-27

### Added — First-class session management

- **Sessions** — `LaurenFactory.create(..., sessions=SessionConfig(...))`
  (and the `Lauren(sessions=...)` constructor kwarg) enables signed-cookie
  sessions with a pluggable, async `SessionStore`. Handlers receive a
  mutable, dict-like `session: Session` at zero per-request reflection cost
  (mirroring `ExecutionContext` injection); `request.state.session` is the
  non-injected equivalent for middleware/guards/interceptors.
- **Stores** — `InMemorySessionStore` (dev / single-worker) and the
  stateless `SignedCookieSessionStore` (the whole payload rides in the
  signed cookie); a Redis-backed store is a documented recipe. Backends are
  DI singletons, so connection setup/teardown rides the existing
  `@post_construct` / `@pre_destruct` machinery. The resolved store is
  registered as a global provider, so services may inject `SessionStore`.
- **`Session` object** — `MutableMapping[str, Any]` with dirty tracking, so
  a session is written back and the cookie re-issued only when
  new-with-content, modified, regenerated, invalidated, or (under
  `rolling`) refreshed. `regenerate_id()` is the session-fixation defence at
  login; `invalidate()` is logout. `SessionSerializer` (default compact
  JSON) is pluggable.
- **Security** — HMAC-SHA256 signed cookies (constant-time verify, multi-key
  rotation), `HttpOnly` / `Secure` / `SameSite=Lax` defaults, absolute
  `max_age` plus optional `idle_timeout` / `rolling` expiry, and
  `__Host-` / `__Secure-` prefix validation. Unsafe or contradictory configs
  (`SameSite=None` without `Secure`, missing secret, prefix misuse,
  non-positive lifetimes, or a `Session` injected with sessions disabled)
  are rejected inside `LaurenFactory.create` — at startup, never at runtime.
- New public symbols: `Session`, `SessionConfig`, `SessionStore`,
  `InMemorySessionStore`, `SignedCookieSessionStore`, `SessionSerializer`.

### Changed

- Error catalog grows to 29 user-facing classes with `SessionConfigError`
  (a `StartupError` subclass), joining the existing `*ConfigError` family.

## [1.7.0] - 2026-06-10

### Added — `lauren.reflect` full metadata introspection API

The `lauren.reflect` module was expanded from a narrow WS cross-cutting helper
into a comprehensive read-only metadata introspection API covering every
decorator in the framework.

#### Phase 1 — Static class readers

New functions in `lauren.reflect` (all read from `cls.__dict__` only, own-class
rule, return `None` / empty tuple for undecorated objects):

- `reflect_controller(cls)` → `ControllerMeta | None`
- `reflect_module(cls)` → `ModuleMeta | None`
- `reflect_injectable(cls)` → `InjectableMeta | None`
- `reflect_ws_controller(cls)` → `WsControllerMeta | None`
- `reflect_routes(cls)` → `tuple[ReflectedRoute, ...]` — folds controller prefix into `full_path`
- `reflect_ws_messages(cls)` → `tuple[ReflectedWsMessage, ...]`
- `reflect_exception_handlers(cls_or_fn)` → `tuple[Any, ...]` — reads `@use_exception_handlers`
- `get_controller_metadata(cls)` → `ReflectedController | None`
- `get_module_metadata(cls)` → `ReflectedModule | None`
- `reflect_user_metadata(obj, key=None, default=None)` — reads `@set_metadata` dict
- `reflect_encoder(cls_or_fn)` → encoder instance or `None`

#### Phase 2 — App-level readers

New `lauren.reflect._app_reader` module (no `_asgi` import at load time; uses
duck-typed `getattr` access; returns empty tuple / `None` before startup):

- `get_all_routes(app)` → `tuple[ReflectedRoute, ...]`
- `get_all_ws_gateways(app)` → `tuple[ReflectedWsGateway, ...]`
- `get_route_metadata(app, method, path)` → `ReflectedRoute | None`

#### New result types

New frozen dataclasses in `lauren.reflect._types` (all re-exported from
`lauren.reflect` and `lauren`):

- `ReflectedRoute` — `method`, `path`, `full_path`, `summary`, `response_model`, `tags`, `deprecated`, `handler`
- `ReflectedWsMessage` — `event`, `payload_model`, `summary`, `handler`
- `ReflectedController` — `cls`, `meta`, `guards`, `interceptors`, `middlewares`, `exception_handlers`, `routes`
- `ReflectedModule` — `cls`, `meta`
- `ReflectedWsGateway` — `cls`, `path_template`, `meta`, `guards`, `interceptors`, `middlewares`, `messages`, `owning_module`

---

### Added — `@propagate_metadata`

New decorator in `lauren.decorators` and re-exported from `lauren`:

```python
@propagate_metadata(
    source,
    *,
    guards=True,
    interceptors=True,
    middlewares=True,
    exception_handlers=True,
    encoder=True,
    user_metadata=True,
)
```

Copies Lauren's `@use_*` decorator metadata from `source` to the decorated
target — the `functools.wraps` equivalent for Lauren annotations.

- **List-based metadata** (guards, interceptors, middlewares, exception
  handlers): source entries are prepended before the target's own entries so
  that propagated behaviour runs as the outermost layer.
- **Encoder**: source encoder is copied only when the target has no
  encoder of its own.
- **User metadata** (`@set_metadata` key/value pairs): source dict is merged
  in; target's existing keys take precedence on conflict.
- `source` may be any class or callable decorated with Lauren's `@use_*`
  family.

---

## [1.6.0] - 2026-06-10

### Added — `lauren.reflect`: native guard & interceptor support for WebSocket gateways

Prior to this release, `@use_guards` and `@use_interceptors` had no effect on
`@ws_controller` classes. Applying them required a manual guard loop inside
`@on_connect`, and extension packages (e.g. `lauren-mcp`) had to ship their own
workaround middleware. This release closes that gap by teaching the WS runtime
to read and execute these decorators natively.

#### New module: `lauren.reflect`

- **`lauren/_ws_runtime.py`** — defines `WsConnectionContext` and
  `WsUpgradeRequest` as frozen dataclasses alongside the other WS runtime types.
  These are the context objects passed to guards and interceptors at connection
  time, duck-typed against `ExecutionContext` / `Request` so the same guard class
  works on both HTTP routes and WebSocket gateways without modification.
- **`lauren/reflect/__init__.py`** — new public sub-package with four public
  readers and the two context types re-exported from `_ws_runtime`:
  - `WsConnectionContext` — context object for WS guards/interceptors
  - `WsUpgradeRequest` — read-only view of the HTTP upgrade request
  - `reflect_guards(cls)` — reads `__lauren_use_guards__` from `cls.__dict__` only
  - `reflect_interceptors(cls)` — reads `__lauren_use_interceptors__`
  - `reflect_middlewares(cls)` — reads `__lauren_use_middlewares__`
  - `reflect_all(cls)` → `ReflectedMeta(guards, interceptors, middlewares)` NamedTuple
- **`lauren/reflect/_reader.py`** — own-class-only metadata readers (no inheritance)
- **`lauren/reflect/_composer.py`** — `apply_guards(...)` and
  `apply_interceptors(...)` helpers; used internally by the WS runtime and
  available for extension packages that build custom transports

#### Changes to existing modules

- **`lauren/_ws_runtime.py`** — `compile_gateways()` now populates
  `CompiledGateway.guards`, `.interceptors`, `.middlewares` via `reflect_guards`
  etc.; `handle_websocket()` runs guard checks and wraps `@on_connect` in the
  interceptor chain *before* accepting the connection — any rejection happens with
  close code 1008, before the MCP/WS handshake begins
- **`lauren/_asgi/__init__.py`** — `LaurenFactory.create()` and `LaurenApp`
  accept two new keyword arguments: `global_ws_guards` and
  `global_ws_interceptors`, which prepend to the effective chain for every
  gateway in the application

#### Breaking changes

None. The metadata attributes (`__lauren_use_guards__` etc.) set by
`@use_guards` / `@use_interceptors` on `@ws_controller` classes were previously
ignored at connection time; they are now executed. Code that relied on these
decorators silently doing nothing on WS gateways must be reviewed.

---

## [1.5.0] - 2026-06-07

This release completes a seven-phase initiative to make pydantic an **optional**
dependency of the framework rather than a hard requirement. `pip install lauren`
no longer pulls in `pydantic`, `pydantic-core`, or any Rust-compiled binary.
Users who want pydantic-backed validation install `pip install "lauren[pydantic]"`.

### Phase 1 — Dependency declaration

- **`pydantic>=2.0` moved from `dependencies` to `optional-dependencies`** in
  `pyproject.toml`. `pip install lauren` now installs only `anyio`. Three extras
  are provided:
  - `pip install "lauren[pydantic]"` — adds `pydantic>=2.0`
  - `pip install "lauren[msgspec]"` — adds `msgspec>=0.18`
  - `pip install "lauren[full]"` — installs both

### Phase 2 — Validation abstraction layer

- **`lauren/_validation.py`** — new internal module providing the framework's
  single, uniform interface for struct-type detection, validation dispatch, and
  JSON Schema generation. Requires zero third-party imports at module load time;
  all library imports are lazy inside function bodies.
  - `is_pydantic_model(tp)`, `is_msgspec_struct(tp)`, `is_dataclass(tp)`,
    `is_typeddict(tp)`, `is_json_body_type(tp)` — type-detection predicates
  - `validate_as(tp, data, *, field)` — unified dispatcher; routes to the correct
    backend (pydantic → `model_validate`, msgspec → `msgspec.convert`, dataclass →
    field-by-field construction, TypedDict → key validation + dict passthrough)
  - `json_schema_for(tp)` — delegates to `model_json_schema()` / `msgspec.json.schema()`
    / stdlib dataclass/TypedDict schema builders as appropriate
  - All validation failures raise `ExtractorError` with a `{"field": ..., "errors": [...]}` detail
    dict — callers never see pydantic-specific exception types

### Phase 3 — File-by-file pydantic call-site replacement

Seven framework source files migrated from direct pydantic calls to
`_validation.py`:

- **`lauren/extractors.py`** — `_validate_json()` rewritten to call `validate_as()`;
  direct pydantic `TypeAdapter` construction replaced; `_is_pydantic_model_type()`
  delegates to `is_pydantic_model()`
- **`lauren/streaming.py`** — `_build_adapter()` replaced with `_validation`-based
  detection; stream item serialisation works for all four struct backends; the
  `_PYDANTIC_AVAILABLE` flag is set at import time by probing `sys.modules`
- **`lauren/serialization.py`** — `PydanticEncoder` now raises `RuntimeError` with
  a clear install hint when pydantic is absent, rather than failing at module load;
  `auto_encoder()` correctly falls back to `StdlibJSONEncoder` when neither orjson
  nor msgspec is available
- **`lauren/_asgi/__init__.py`** — request body coercion path uses `validate_as()`;
  `_coerce_streaming_response` uses `encoder.encode_compact()` directly for
  non-pydantic item types
- **`lauren/_asgi/_openapi.py`** — schema generation for request/response models
  delegates to `json_schema_for()`; pydantic `$defs` blocks are flattened into
  `components/schemas` consistently regardless of backend
- **`lauren/_ws_runtime.py`** — WebSocket frame validation uses `validate_as()`
- **`lauren/websockets.py`** — `Json[T]` body extraction in `@on_message` handlers
  uses the unified dispatcher

### Phase 4 — Pydantic-free discriminated unions

- **`Discriminated[A | B, "key"]`** — new public type (exported from `lauren`) that
  routes tagged-union JSON bodies to the correct variant class using only stdlib.
  No pydantic required. Supported variant types: `@dataclass`, `TypedDict`,
  `msgspec.Struct`, and `pydantic.BaseModel`.
  - **Missing discriminator field** → 422 `"missing discriminator field 'key'"`
  - **Unknown tag value** → 422 `"unknown discriminator value '...'"` 
  - **Non-dict payload** → 422 `"expected a JSON object"`
  - Auto-promotion: bare `body: Animal` (no `Json[…]`) is recognised and promoted
    to a JSON body parameter
- **`lauren/_discriminated.py`** — internal module owning `_DiscriminatorMarker`,
  `is_discriminated_union()`, the validation dispatcher, and the OpenAPI schema
  builder for native discriminated unions
- **OpenAPI output**: `oneOf` array + `discriminator.propertyName` +
  `discriminator.mapping` — generated without pydantic for all variant types

### Phase 5 — OpenAPI schema generation without pydantic

- **`GET /openapi.json` now produces complete, valid OpenAPI 3.1 output** for
  endpoints whose models are `@dataclass`, `TypedDict`, `msgspec.Struct`, or
  `Discriminated[…]` — all without pydantic installed.
- Nested model `$ref` deduplication handles both pydantic's embedded `$defs`
  format and the flat-reference format produced by stdlib schema builders.
- Recursive / self-referential dataclass schemas no longer cause infinite
  recursion during spec build.
- `openapi-spec-validator` added to the `test` extra; every OpenAPI test asserts
  the spec is structurally valid.

### Phase 6 — `msgspec` as the preferred pydantic alternative

- **Full feature parity** for `msgspec.Struct` across all framework integration
  points:
  - Request body validation via `msgspec.convert()` with informative error messages
  - Response serialisation via `msgspec.to_builtins()` and `msgspec.json.encode()`
  - `StreamingResponse[T]` item serialisation for `Struct` item types
  - `Stream[T]` / `StreamReader[T]` item validation via `msgspec.convert()`
  - WebSocket payload validation (`@on_message` with `Json[MyStruct]`)
  - OpenAPI schema generation via `msgspec.json.schema()` (requires msgspec>=0.18)
- **`MsgspecEncoder`** — new `JSONEncoder` subclass backed by `msgspec.json.encode`.
  Serialises any Python value; is selected by `auto_encoder()` when msgspec is
  available and orjson is not.

### Phase 7 — Test strategy

- **Four new test tiers** with 50+ tests covering the validation dispatch layer
  across all extras combinations:
  - `tests/unit/test_pydantic_import_guard.py` — verifies every Lauren submodule
    imports cleanly when pydantic and msgspec are absent; confirms `_PYDANTIC_AVAILABLE`
    is `False` in that environment
  - `tests/integration/test_pydantic_optional.py` — module-scoped integration
    tests with pydantic explicitly blocked; covers dataclass endpoints,
    discriminated-union routing, and OpenAPI generation without pydantic
  - `tests/integration/test_pydantic_regression.py` — regression guard: pydantic
    validation, 422 responses, and native discriminated-union dispatch must work
    correctly when pydantic IS installed and after another test module has blocked it
  - `tests/e2e/test_full_stack_e2e.py` — full-stack end-to-end tests driving all
    validator backends (pydantic, dataclass, TypedDict, discriminated unions) in
    one app via `TestClient`
  - `tests/property/test_validation_properties.py` — Hypothesis property tests for
    `validate_as` invariants; skipped gracefully when hypothesis is absent
  - `tests/conftest.py` (repo root) — session-scoped `_preload_lauren` autouse
    fixture that pre-imports Lauren's core modules before any test blocks optional
    dependencies, preventing `_PYDANTIC_AVAILABLE` contamination across modules;
    registers custom pytest markers (`pydantic`, `msgspec`, `dataclass`,
    `typeddict`, `slow`)
- **`hypothesis>=6.0`** added to the `dev` optional-dependency group
- **`test` dependency group** in `pyproject.toml` for CI extras-matrix installs
- **New nox sessions** — `tests_e2e` and `tests_property`; the `tests` session
  now covers all four tiers
- **CI jobs** — `e2e` (Python 3.11–3.14), `property`, and `extras-matrix`
  (bare / pydantic / msgspec / full × Python 3.11–3.13)

## [1.4.2] - 2026-05-28

### Changed

- **`CallHandler.handle()` now always returns a coerced `Response`** —
  Previously interceptors received the raw handler return value (dict, Pydantic
  model, tuple, `None`, etc.) and had to replicate the full `_coerce_to_response`
  dispatch table to work robustly.  The innermost `CallHandler` now wraps a
  coercing shim so every layer of the interceptor chain — including the outermost
  interceptor — always receives a `Response` from `handle()`.  Interceptors can
  safely call `.status_code`, `.body`, `.headers`, `.with_header()`, etc. without
  any `isinstance` guard.

  **Migration:** interceptors that checked `isinstance(result, dict)` or
  `isinstance(result, Response)` before acting must be updated.  To modify JSON
  body content: `json.loads(result.body)` → mutate → `result.with_body(...)`.
  Interceptors that only pass the result through (`return await ch.handle()`) are
  unaffected.

### Fixed

- **Non-callable custom descriptors now work as route handlers: Part 2** —
  Preventive cyclic `__wrapped__` calls in `_unwrap_handler_descriptor`.

## [1.4.1] - 2026-05-22

### Fixed

- **Non-callable custom descriptors now work as route handlers** —
  `_unwrap_handler_descriptor` previously required `callable(descriptor)` to be
  `True`, silently dropping any descriptor that omitted `__call__` (e.g. a
  caching or retry wrapper that only implements `__get__`).  The function now
  walks the full `__wrapped__` chain (set by `functools.update_wrapper` /
  `functools.wraps`) until it finds the innermost callable; that callable is
  used for route-metadata and signature inspection while `__get__` is still
  used for dispatch.  This handles both a single non-callable descriptor and
  arbitrarily deep stacks of them (e.g. `@cache_a` on top of `@cache_b` on top
  of `@get`).  Descriptors that implement `__call__` are unaffected.

## [1.4.0] - 2026-05-21

### Added

- **Generator function providers** — `@injectable()`-decorated generator and
  async generator functions now support a FastAPI-style lifecycle: code before
  `yield` acts as `post_construct` (setup) and code after `yield` acts as
  `pre_destruct` (teardown). The yielded value is the resolved dependency.
  Teardown is invoked automatically when the scope ends:
  - `SINGLETON` — at shutdown via `LifecycleScheduler.run_pre_destruct()`.
  - `REQUEST` — after response is sent via existing ASGI/WS cleanup (`aclose()`
    protocol).
  - `TRANSIENT` — disallowed; raises `StartupError` at registration because
    transient instances are not tracked for cleanup.
  Both sync and async generators are supported. Use `try/finally` in the
  generator for unconditional teardown even when a handler raises.

## [1.3.0] - 2026-05-14

### Added

- **`PydanticEncoder`** — fourth pluggable JSON encoder backed by
  `pydantic-core`'s Rust serializer. Calls `model.model_dump_json()` /
  `TypeAdapter.dump_json(items)` directly, skipping the intermediate Python
  dict produced by `model_dump(mode="json")`. Honours every Pydantic
  serialization rule (`@field_serializer`, `model_config`, `AliasGenerator`).
  Falls back to `StdlibJSONEncoder` transparently for non-Pydantic values.

- **`@use_encoder(encoder_instance)`** — per-route and per-controller encoder
  override. Applies to handler return-value coercion, `EventStream` framing,
  `Response.sse()` dict events, and error responses within the route. Method
  level wins over controller level, which wins over the app-level encoder set
  at `LaurenFactory.create` time. Validated at decoration time: must be called
  with parentheses; passing a non-`JSONEncoder` instance raises
  `DecoratorUsageError` immediately.

### Fixed

- **JSON encoder gaps — all four output paths now use the configured encoder.**
  Previously, `StdlibJSONEncoder` was always used for:
  - *HTTP error responses* — `_error_response()` now receives and passes
    `encoder=` at every call site.
  - *WebSocket `send_json()`* — `WebSocket.__init__` gains `json_encoder=`
    parameter; the `_ws_runtime` passes `app._json_encoder`; `_encode_json()`
    uses the encoder.
  - *SSE events* — `_encode_data()`, `format_sse_event()`,
    `ServerSentEvent.encode()`, and `_frame_event_stream()` each gain an
    optional `encoder=` parameter. `EventStream` injects the app encoder via
    a new `_reframe(encoder)` method called from `_coerce_to_response()`.
  - *`Response.sse()` dict payloads* — the `_wrap()` generator now uses the
    provided encoder or `get_active_encoder()` instead of raw `json.dumps`.

- **`EventStream._clone()` dropped custom attributes** — builder methods such
  as `with_header()` returned a new `EventStream` without `_source`,
  `_keep_alive`, `_keep_alive_comment`, or `_encoder`, causing
  `AttributeError` when `_reframe` was subsequently called. Fixed by
  overriding `_clone()` in `EventStream` to copy these extra fields.

- **`@pre_destruct` sync hooks blocked the event loop indefinitely** — sync
  `@pre_destruct` methods ran inline on the event loop thread; a blocking
  shutdown operation (DB disconnect, file flush, socket close) would freeze
  the entire server with no way for the timeout to intervene. Sync hooks now
  run in a thread pool via `asyncio.to_thread`, keeping the event loop
  responsive and giving `asyncio.wait_for` a real cancellation point. Both
  sync and async hooks now receive identical timeout protection.

- **`Response` subclassing: `__slots__` removed** — `Response` declared
  `__slots__` which prevented subclasses from adding instance attributes
  without declaring their own `__slots__`. Removed to make subclassing
  friction-free; the small per-instance memory trade-off is negligible for
  short-lived response objects.

- **`Response._clone()` preserved subclass type** — `_clone()` hardcoded
  `Response.__new__(Response)`, silently downgrading any subclass instance to
  plain `Response` after a `with_*` builder call. Changed to
  `type(self).__new__(type(self))` so the concrete subclass type is preserved
  through any chain of builder methods.

### Changed

- **`ExtractionMarker` class vars** — `source` and `reads_body` are now
  annotated explicitly as `ClassVar[...]`, making the extractor marker contract
  clearer to both static analysis and IDEs.

- **`lauren/extractors.py` typing coverage** — substantially expanded static
  type information across the extractor pipeline without changing runtime
  behaviour. Added explicit type aliases and protocols for DI resolution,
  request caches, pipe targets, custom extractor call shapes, multipart upload
  caching, and parsed extractor hints; tightened the internal annotations for
  `FieldDescriptor`, `_ParamSpec`, `Extraction`, pipe execution, struct
  conversion, and custom extractor dispatch. The module now passes the full
  repository `mypy` check with the stronger annotations in place.

- **Typed field helper factories** — `PathField()`, `QueryField()`,
  `HeaderField()`, and `CookieField()` now expose their accepted keyword
  arguments via a shared typed kwargs shape instead of `**kwargs: Any`,
  improving IDE completion and static checking for descriptor construction.

### Documentation

- Refreshed the docs and related AI-ingestion files around the extractor typing
  work, including `README.md`, `AGENTS.md`, `CLAUDE.md`, `lauren/llms.txt`,
  `lauren/llms-full.txt`, the guides index, the development docs, and the
  skills index so they match the current post-`v1.2.0` framework surface.
- Expanded the hand-written docs and skills for the post-`v1.2.0` encoder and
  lifecycle changes: app-wide and route-level JSON encoder selection,
  `PydanticEncoder`, SSE / WebSocket encoder propagation, sync lifecycle hooks
  running in worker threads, and the maintainer workflow for deriving docs and
  `CHANGELOG.md` updates from `git --no-pager log -p $(git describe --tags
  --abbrev=0)..HEAD`.

## [1.2.0] - 2026-05-13

### Added

- **Custom `Response` subclasses** — handlers may now return any `Response`
  subclass and the dispatch pipeline preserves the concrete type unchanged.
  Builder methods such as `with_header()` and `with_cookie()` clone the same
  subclass, so domain-specific response types can add factory helpers, extra
  attributes, and streaming bodies safely.

- **Response guides** — added dedicated documentation for custom response
  subclasses, `Response.file()`, and `Response.xml()` to make response shaping,
  downloads, and XML output first-class documented patterns.

### Changed

- **Release version helpers** — `nox -s ver_inc` and `nox -s ver_dec` now
  derive the next semantic version from existing `vX.Y.Z` tags and print
  copy/paste-ready annotated tag commands for release engineers.

## [1.1.0] - 2026-05-12

### Fixed

- **`Query[T]` and `Json[T]` with non-Pydantic struct types** — `msgspec.Struct`
  subclasses and Python `dataclass` types now work correctly as parameter
  annotations, including with `OrjsonEncoder`. Previously, `Query[PageParams]`
  returned a raw string instead of a `PageParams` instance; `Json[PageParams]`
  returned a raw dict without instantiation. A bare `params: PageParams`
  annotation now auto-promotes to a JSON body parameter, mirroring the existing
  Pydantic behaviour. New helpers: `_is_msgspec_struct_type`,
  `_is_dataclass_type`, `_is_struct_type`, `_convert_struct`.

## [1.0.2] - 2026-05-12

### Added

- **Descriptor-based route handlers** — route dispatch now resolves handlers
  through `__get__`, which makes `@staticmethod`, `@classmethod`, decorators
  that preserve `__wrapped__`, environment-conditional handlers, and advanced
  custom descriptors all behave consistently on the request path.

- **Companion-package authoring skill** — added
  `skills/building-companion-packages/` with guidance for building, testing,
  versioning, and publishing first-party or third-party Lauren ecosystem
  packages.

### Fixed

- **`StreamingResponse[T]` with non-Pydantic item types** — Using
  `MsgspecEncoder` or `OrjsonEncoder` with a `StreamingResponse[Greeting]`
  where `Greeting` is a `msgspec.Struct` (or any non-Pydantic type) no longer
  raises `PydanticSchemaError`. Three changes were required:
  1. `lauren/streaming.py` `_build_adapter` now catches any exception from
     `pydantic.TypeAdapter(target)` and caches/returns `None` for non-Pydantic
     types, using `key in _ADAPTER_CACHE` to correctly distinguish "not yet
     cached" from "cached as None".
  2. `lauren/_asgi/__init__.py` `_dump` (inside `_coerce_streaming_response`)
     now passes items directly to `encoder.encode_compact(item)` when no
     Pydantic adapter is available, letting native backends serialise their own
     types without a Pydantic intermediary.
  3. `lauren/types.py` `_json_default` now handles `msgspec.Struct` instances
     (detected via `__struct_fields__`) by converting them to plain dicts,
     fixing the `OrjsonEncoder` fallback path for struct values.

### Changed

- **Documentation and examples** — expanded the custom route handlers and
  implicit-parameter documentation to cover descriptor dispatch, decorator
  ordering with `@functools.wraps`, and non-Pydantic struct extraction.

## [1.0.1] - 2026-05-09

### Fixed
- **Multi-binding with mixed custom provider types** — `use_value`, `use_class`,
  and `use_factory` can now all be registered with `multi=True` for the same
  `provide=` token and will all be collected correctly into `list[T]`.
  Previously the module graph (`lauren/_modules/__init__.py`) stored custom
  providers in a `dict[token → CustomProvider]`, silently discarding every
  provider after the first for a given token. The dict is now
  `dict[token → list[CustomProvider]]` and the ASGI bootstrap registers all
  entries. Additionally, the DI container (`lauren/_di/__init__.py`) now uses
  `id(provider)` as the singleton cache key for multi-binding providers instead
  of the shared `provide=` token, preventing the first registered provider's
  cached value from being returned for all sibling providers.

## [1.0.0] — 2026-05-08

### Added
- **Radix-tree router** — O(depth) dispatch, zero regex overhead.
- **Dependency Injection** — Singleton, Request, and Transient scopes with
  topological lifecycle scheduling (`@post_construct`, `@pre_destruct`).
- **Extractor system** — typed `Path`, `Query`, `Header`, `Cookie`, `Json`,
  `Form`, `Depends`, custom extractors and pipes.
- **Module system** — explicit `imports`/`exports`, DI graph visibility rules.
- **WebSockets** — `@ws_controller`, `@on_connect`, `@on_message`,
  `@on_disconnect`, `BroadcastGroup` (in-process + Redis-extensible).
- **Server-Sent Events** — `EventStream`, `ServerSentEvent`, resumable streams
  via `last_event_id`.
- **Typed streaming** — `StreamingResponse[T]` with content-negotiation (SSE,
  NDJSON, JSON Lines).
- **Socket.IO** — Engine.IO/Socket.IO adapter for real-time pub/sub.
- **Background tasks** — `BackgroundTasks`, `TaskHandle` for fire-and-forget
  work after the response is sent.
- **Signals** — POSIX signal integration, `on_shutdown` hooks.
- **ASGI adapter** — full ASGI 3 compliance; compatible with uvicorn, hypercorn,
  daphne.
- **Sync handler support** — sync handlers are offloaded to a thread pool via
  `anyio.to_thread.run_sync`.
- **OpenAPI 3.1** — auto-generated schema from route decorators and extractors.
- **28-class typed error catalog** — `StartupError`, `HTTPError`,
  `LifecycleError` hierarchies with stable `code` strings.
- **Strict inheritance** — `MetadataInheritanceError` prevents silent
  decorator-inheritance bugs.
- **Guards, Middlewares, Exception Handlers, Interceptors** — pluggable
  cross-cutting concerns.
- **`py.typed`** — PEP 561 inline types.
- **LLM docs** — `llms.txt` (2 KB overview) and `llms-full.txt` (~25 KB
  complete reference) shipped inside the wheel.
- **`TestClient` / `WsTestClient`** — in-process ASGI test clients.

[Unreleased]: https://github.com/lauren-framework/lauren-framework/compare/v1.16.4...HEAD
[1.16.4]: https://github.com/lauren-framework/lauren-framework/compare/v1.16.3...v1.16.4
[1.16.3]: https://github.com/lauren-framework/lauren-framework/compare/v1.16.2...v1.16.3
[1.16.2]: https://github.com/lauren-framework/lauren-framework/compare/v1.16.1...v1.16.2
[1.16.1]: https://github.com/lauren-framework/lauren-framework/compare/v1.16.0...v1.16.1
[1.16.0]: https://github.com/lauren-framework/lauren-framework/compare/v1.15.2...v1.16.0
[1.15.2]: https://github.com/lauren-framework/lauren-framework/compare/v1.15.1...v1.15.2
[1.15.1]: https://github.com/lauren-framework/lauren-framework/compare/v1.15.0...v1.15.1
[1.15.0]: https://github.com/lauren-framework/lauren-framework/compare/v1.14.1...v1.15.0
[1.14.1]: https://github.com/lauren-framework/lauren-framework/releases/tag/v1.14.1
[1.14.0]: https://github.com/lauren-framework/lauren-framework/releases/tag/v1.14.0
[1.13.0]: https://github.com/lauren-framework/lauren-framework/releases/tag/v1.13.0
[1.12.0]: https://github.com/lauren-framework/lauren-framework/releases/tag/v1.12.0
[1.11.0]: https://github.com/lauren-framework/lauren-framework/releases/tag/v1.11.0
[1.10.0]: https://github.com/lauren-framework/lauren-framework/releases/tag/v1.10.0
[1.9.0]: https://github.com/lauren-framework/lauren-framework/releases/tag/v1.9.0
[1.8.1]: https://github.com/lauren-framework/lauren-framework/releases/tag/v1.8.1
[1.8.0]: https://github.com/lauren-framework/lauren-framework/releases/tag/v1.8.0
[1.7.0]: https://github.com/lauren-framework/lauren-framework/releases/tag/v1.7.0
[1.6.0]: https://github.com/lauren-framework/lauren-framework/releases/tag/v1.6.0
[1.5.0]: https://github.com/lauren-framework/lauren-framework/releases/tag/v1.5.0
[1.4.2]: https://github.com/lauren-framework/lauren-framework/releases/tag/v1.4.2
[1.4.1]: https://github.com/lauren-framework/lauren-framework/releases/tag/v1.4.1
[1.4.0]: https://github.com/lauren-framework/lauren-framework/releases/tag/v1.4.0
[1.3.0]: https://github.com/lauren-framework/lauren-framework/releases/tag/v1.3.0
[1.2.0]: https://github.com/lauren-framework/lauren-framework/releases/tag/v1.2.0
[1.1.0]: https://github.com/lauren-framework/lauren-framework/releases/tag/v1.1.0
[1.0.2]: https://github.com/lauren-framework/lauren-framework/releases/tag/v1.0.2
[1.0.1]: https://github.com/lauren-framework/lauren-framework/releases/tag/v1.0.1
[1.0.0]: https://github.com/lauren-framework/lauren-framework/releases/tag/v1.0.0
