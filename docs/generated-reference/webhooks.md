# Webhooks

Check the signature of incoming webhooks and sign outgoing ones.

### `webhook_guard`

```python
def webhook_guard(secret: Any, scheme: HmacScheme | None = None) -> type[WebhookGuard]
```

A guard class for ``@use_guards``: only requests signed with ``secret`` reach the handler.

``secret`` is one or several of str / bytes / :class:`~lauren.config.Secret`: while a secret is
being replaced, give the new and the old one. ``scheme`` defaults to :class:`StandardWebhooks`.
A missing or malformed secret raises :class:`~lauren.exceptions.GuardConfigError` right here.

### `WebhookGuard`

```python
class WebhookGuard(secret: Any)
```

Guard: let a request through only when its body carries a valid signature.

:func:`webhook_guard` builds one from a secret that is at hand. Write a subclass when the
secret comes from dependency injection::

    class BillingWebhook(WebhookGuard):
        scheme = StandardWebhooks()

        def __init__(self, settings: Settings) -> None:
            super().__init__(settings.billing_webhook_secret)

``secret`` is one or several of str / bytes / :class:`~lauren.config.Secret`; a signature of
any of them is valid. Every refusal is the same ``401`` (``invalid_webhook_signature``); the
reason is in the debug log of ``lauren.webhooks``. A subclass can set its own ``deny_error``.

#### `WebhookGuard.deny_error`

```python
def deny_error() -> HTTPError
```

What every refused request is answered with.

#### `WebhookGuard.can_activate`

```python
def can_activate(self, context: ExecutionContext) -> bool
```

### `StandardWebhooks`

```python
class StandardWebhooks(tolerance: float = 300, clock: Callable[[], float] = time.time)
```

The symmetric (``v1``) signatures of the Standard Webhooks specification.

Headers ``webhook-id``, ``webhook-timestamp`` and ``webhook-signature``. A text secret is
base64, with or without ``whsec_`` in front; ``bytes`` are the key itself. Signatures of
other versions, such as the asymmetric ``v2a``, are skipped.

### `HmacScheme`

```python
class HmacScheme(header: str, signed: str = '{body}', prefix: str = '', encoding: Literal['hex', 'base64'] = 'hex', algorithm: Literal['sha256', 'sha512'] = 'sha256', separator: str | None = None, timestamp_header: str | None = None, timestamp_prefix: str | None = None, id_header: str | None = None, tolerance: float = 300, clock: Callable[[], float] = time.time)
```

How a sender signs its requests with an HMAC. It holds no secret.

* ``header``: the header with the signature.
* ``signed``: what is signed, a template of ``{body}`` and, if the sender signs them,
  ``{timestamp}`` and ``{id}``, such as ``"v0:{timestamp}:{body}"``. An ``{id}`` needs text
  between it and the body, and an id that contains this text is refused.
* ``prefix``: text before the signature, such as ``"sha256="``.
* ``encoding``: ``"hex"`` or ``"base64"``. ``algorithm``: ``"sha256"`` or ``"sha512"``.
* ``separator``: splits a header that holds several signatures; one valid one is enough.
  Parts without ``prefix`` are skipped.
* ``timestamp_header`` / ``id_header``: where ``{timestamp}`` (unix seconds) and ``{id}``
  come from; the timestamp has ten digits. ``timestamp_prefix`` instead takes the timestamp from a part of ``header``,
  such as ``"t="`` in ``t=1700000000,v1=...``.
* ``tolerance``: how many seconds a signed timestamp may be in the past or the future.
* ``clock``: returns the current unix time (tests pass a fake one).

Without ``{timestamp}`` in ``signed``, a captured request stays valid for as long as the secret.

#### `HmacScheme.sign`

```python
def sign(self, body: bytes | str, secret: Any, id: str | None = None, timestamp: int | None = None) -> dict[str, str]
```

The headers for sending ``body``, which must go out exactly as given here.

``id`` (default: a random one) should stay the same when a message is sent again;
``timestamp`` (default: now) is the time of this attempt. With several secrets, the
header has a signature of each if the scheme has a ``separator``, else of the first.
