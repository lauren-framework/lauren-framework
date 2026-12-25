# Signed Webhooks

> A webhook endpoint is public: anyone can send it a request. The sender therefore signs each
> request with a secret that only the two of you know. `lauren.webhooks` checks the signature
> before the body is parsed and before your handler runs. It also signs webhooks you send.

## Receive webhooks

`webhook_guard(...)` returns a [guard](custom-guards.md) for a route or a whole controller. By
default it expects the [Standard Webhooks](https://www.standardwebhooks.com) format.

<!-- docs-contract: run -->
```python
from lauren import Json, LaurenFactory, controller, module, post, use_guards
from lauren.testing import TestClient
from lauren.webhooks import StandardWebhooks, webhook_guard

SECRET = "whsec_MfKQ9r8GKYqrTwjUPD8ILPZIo2LaLaSw"  # the sender shows it to you; read it from your settings


@controller("/hooks")
class Hooks:
    @post("/billing")
    @use_guards(webhook_guard(secret=SECRET))
    async def billing(self, event: Json[dict]) -> dict:
        return {"received": event["type"]}


@module(controllers=[Hooks])
class AppModule:
    pass


client = TestClient(LaurenFactory.create(AppModule))

body = b'{"type":"invoice.paid"}'
headers = StandardWebhooks().sign(body, secret=SECRET)
assert client.post("/hooks/billing", content=body, headers=headers).status_code == 200
assert client.post("/hooks/billing", content=body + b" ", headers=headers).status_code == 401
```

The guard checks the signature, the message id and the time. A request that was signed more than
five minutes ago, or that far in the future, is refused; change this with
`StandardWebhooks(tolerance=60)`.

**Every refusal looks the same:** `401` with the code `invalid_webhook_signature`. The sender does
not learn whether the header was missing, the time was wrong or the signature did not match. You
find the reason in the `DEBUG` log of `lauren.webhooks`. To send another answer, write a subclass
of `WebhookGuard` with its own [`deny_error`](custom-guards.md#choosing-the-denial-error).

Only the symmetric signatures of Standard Webhooks (`v1`, secrets with `whsec_`) are supported.
Asymmetric ones (`v2a`, keys with `whpk_`) are skipped.

## Secrets

`secret` takes text, `bytes` or a [`Secret`](configuration.md), or a list of them. While you
replace a secret, list both. A signature made with either is valid:

<!-- docs-contract: run -->
```python
import os

from lauren.webhooks import webhook_guard

os.environ["BILLING_SECRET"] = "whsec_MfKQ9r8GKYqrTwjUPD8ILPZIo2LaLaSw"

BillingWebhook = webhook_guard(
    secret=[os.environ["BILLING_SECRET"], os.environ.get("BILLING_SECRET_OLD")],
)
```

Empty entries are skipped. If none is left, or a Standard Webhooks secret is not base64,
`webhook_guard` raises `GuardConfigError` at once. Secrets do not appear in errors, logs, `repr`
or the OpenAPI document.

When the secret comes from dependency injection, write a subclass:

<!-- docs-contract: run -->
```python
from lauren import Secret
from lauren.webhooks import WebhookGuard


class Settings:
    billing_webhook_secret = Secret("whsec_MfKQ9r8GKYqrTwjUPD8ILPZIo2LaLaSw")


class BillingWebhook(WebhookGuard):
    def __init__(self, settings: Settings) -> None:
        super().__init__(settings.billing_webhook_secret)
```

Such a guard is built when the application starts, so a missing or malformed secret stops the start.

## Other senders

`HmacScheme` describes how a sender signs. Its documentation tells you the header and what is
signed. Four common ones:

<!-- docs-contract: run -->
```python
from lauren.webhooks import HmacScheme, webhook_guard

GITHUB = HmacScheme(header="X-Hub-Signature-256", prefix="sha256=")
SHOPIFY = HmacScheme(header="X-Shopify-Hmac-Sha256", encoding="base64")
SLACK = HmacScheme(
    header="X-Slack-Signature",
    prefix="v0=",
    signed="v0:{timestamp}:{body}",
    timestamp_header="X-Slack-Request-Timestamp",
)
STRIPE = HmacScheme(
    header="Stripe-Signature",  # t=1700000000,v1=5257a8...
    separator=",",
    prefix="v1=",
    timestamp_prefix="t=",
    signed="{timestamp}.{body}",
)

GitHubWebhook = webhook_guard(secret="your GitHub secret", scheme=GITHUB)
```

A sender's `{id}` needs text between it and the body, as in `"{id}.{timestamp}.{body}"`. Without it,
someone could move bytes from the body into the id and keep a valid signature, so `HmacScheme`
raises `GuardConfigError`. Timestamps are unix seconds with ten digits.

GitHub and Shopify sign neither a time nor an id. Someone who gets hold of one request can send
it again at any time, so make sure that handling it twice does no harm.

## Handle each message once

Senders repeat a message when they get no answer, and an attacker could repeat a captured one
within the tolerance. Add [`@idempotent`](caching.md#idempotency-keys-idempotent) with the
message id as its key:

```python
from lauren.cache import CacheModule, idempotent

@post("/billing")
@use_guards(webhook_guard(secret=SECRET))
@idempotent(header="webhook-id", scope=lambda ctx: "billing")
async def billing(self, event: Json[dict]) -> None: ...

@module(controllers=[Hooks], imports=[CacheModule.for_root(store=redis_store)])
class AppModule: ...
```

- **A repeated message** gets the first answer again, and the handler does not run.
- **A handler that raised**, or answered with `500` or more, is not remembered. The sender's next
  attempt runs it again.
- **Two attempts at the same time:** the second gets `409` and should be sent again later.
- **When the store is down** before the handler, the request fails with `500` and the handler does
  not run. When it fails after the handler, the sender also gets a `500` and a later attempt runs
  the handler a second time. For work that must never happen twice, also save the message id in the
  same database transaction.
- **`scope`** keeps the ids of different senders apart: use another text for each.
- **`ttl`** is a day by default. Keep it at least as long as the sender keeps trying.

This protects against replays only when the id is part of what is signed, as in Standard Webhooks.
GitHub's `X-GitHub-Delivery` is not signed: it finds honest repeats, but an attacker can change it.

## Send webhooks

`sign` returns the headers for a body. Send exactly the bytes you signed:

```python
import httpx
from lauren.webhooks import StandardWebhooks

body = json.dumps({"type": "invoice.paid", "data": {"id": "inv_1"}}).encode()
headers = StandardWebhooks().sign(body, secret=endpoint.secret, id=message.id)
async with httpx.AsyncClient() as client:
    await client.post(endpoint.url, content=body, headers={"content-type": "application/json", **headers})
```

- Use the same `id` when you repeat a message, and call `sign` again so that the time is new.
- With several secrets, a Standard Webhooks header has a signature for each, so receivers can
  change theirs without losing messages.
- Create a secret for each receiver: `"whsec_" + base64.b64encode(secrets.token_bytes(32)).decode()`.

The same call signs requests in your tests. Give `TestClient` the body with `content=`, not `json=`.

## What runs in which order

| Step | What it means for a webhook |
|---|---|
| Middlewares | `body_size_limit` answers `413` before the signature is checked |
| The guard: headers | A missing or old signature is refused without reading the body |
| The guard: body | It is read up to `max_body_size` (`413` above it) and kept in memory. The handler gets the same bytes |
| Content type, parsing, validation | Only for requests with a valid signature |

**Compressed requests.** The guard checks the bytes that `request.body()` returns. With the
[`decompression`](middlewares.md#decompression) middleware these are the decompressed bytes. This
is right for senders that sign their payload and compress it afterwards. For a sender that signs
the compressed bytes, do not use `decompression` on that route.

**WebSockets.** The guard refuses every WebSocket connection, because there is no body to check.

## OpenAPI

A guarded route lists `401` and a security requirement for the signature header. The definition is
added to `components.securitySchemes` for you, under the name of the header. Define a scheme with
that name in `openapi_security_schemes` to replace it. To describe webhooks you *send*, see
[`WebhookSpec`](openapi.md).

All options: [Webhooks reference](../reference/webhooks.md).
