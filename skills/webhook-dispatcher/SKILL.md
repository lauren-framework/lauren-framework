---
name: webhook-dispatcher
description: Implements an outbound webhook dispatcher with Standard Webhooks signatures (HMAC-SHA256), retry logic with exponential backoff, and delivery status tracking. Use when notifying external systems of events via HTTP POST callbacks.
---

> Use `codemap find "WebhookDispatcher"` to check if a dispatcher is already registered.

# Outbound Webhook Dispatcher with Retry & Signatures

The dispatcher sends signed HTTP POST requests to registered callback URLs and retries on failure with exponential backoff.

## Delivery record

```python
from __future__ import annotations
import time
from dataclasses import dataclass, field

@dataclass
class WebhookDelivery:
    webhook_id: str
    url: str
    event: str
    payload: dict
    attempts: int = 0
    status: str = "pending"   # pending | delivered | failed
    last_error: str = ""
    delivered_at: float | None = None
```

## Dispatcher

```python
import asyncio
import json
import uuid

import httpx

from lauren import injectable, Scope
from lauren.webhooks import StandardWebhooks

@injectable(scope=Scope.SINGLETON)
class WebhookDispatcher:
    def __init__(self, secret: str, timeout: float = 10.0) -> None:
        self._secret = secret
        self._timeout = timeout
        self._deliveries: list[WebhookDelivery] = []

    async def dispatch(
        self,
        url: str,
        event: str,
        payload: dict,
        max_retries: int = 3,
    ) -> WebhookDelivery:
        body = json.dumps({
            "event": event,
            "data": payload,
            "timestamp": int(time.time()),
        }).encode()
        delivery = WebhookDelivery(
            webhook_id=str(uuid.uuid4()),
            url=url,
            event=event,
            payload=payload,
        )
        self._deliveries.append(delivery)

        for attempt in range(max_retries):
            delivery.attempts += 1
            try:
                async with httpx.AsyncClient(timeout=self._timeout) as client:
                    r = await client.post(
                        url,
                        content=body,
                        headers={
                            "Content-Type": "application/json",
                            "X-Webhook-Event": event,
                            # The id stays the same for every attempt, the time is new.
                            **StandardWebhooks().sign(body, secret=self._secret, id=delivery.webhook_id),
                        },
                    )
                if r.status_code < 400:
                    delivery.status = "delivered"
                    delivery.delivered_at = time.time()
                    return delivery
                delivery.last_error = f"HTTP {r.status_code}"
            except Exception as exc:
                delivery.last_error = str(exc)

            if attempt < max_retries - 1:
                await asyncio.sleep(2 ** attempt)  # 1s, 2s backoff

        delivery.status = "failed"
        return delivery

    def get_deliveries(self, event: str | None = None) -> list[WebhookDelivery]:
        if event:
            return [d for d in self._deliveries if d.event == event]
        return list(self._deliveries)
```

## Subscriber registry

```python
from dataclasses import dataclass, field

@dataclass
class WebhookSubscription:
    id: str
    url: str
    events: list[str]

@injectable(scope=Scope.SINGLETON)
class WebhookRegistry:
    def __init__(self) -> None:
        self._subscriptions: list[WebhookSubscription] = []

    def register(self, url: str, events: list[str]) -> WebhookSubscription:
        sub = WebhookSubscription(id=str(uuid.uuid4()), url=url, events=events)
        self._subscriptions.append(sub)
        return sub

    def get_subscribers(self, event: str) -> list[WebhookSubscription]:
        return [s for s in self._subscriptions if event in s.events]
```

## Fan-out from domain events

Services never call the webhook layer: they publish typed domain events on
the application event bus, and one `@on_event` handler turns the ones you
expose into webhook deliveries (see `skills/building-lauren-events/`). The
handler runs in `"background"` mode, so deliveries (and their retries) start
after the HTTP response when the event was published through an
`EventPublisher` in a request.

```python
import asyncio
from dataclasses import asdict, dataclass

from lauren.events import EventBus, on_event


@dataclass(frozen=True)
class OrderPaid:
    order_id: str
    amount_cents: int


@dataclass(frozen=True)
class OrderShipped:
    order_id: str
    carrier: str


# Domain event class -> public webhook event name.
WEBHOOK_EVENTS: dict[type, str] = {OrderPaid: "order.paid", OrderShipped: "order.shipped"}


@injectable(scope=Scope.SINGLETON)
class WebhookService:
    def __init__(self, dispatcher: WebhookDispatcher, registry: WebhookRegistry) -> None:
        self._dispatcher = dispatcher
        self._registry = registry

    @on_event(OrderShipped, mode="background")
    @on_event(OrderPaid, mode="background")
    async def fan_out(self, event: OrderPaid | OrderShipped) -> list[WebhookDelivery]:
        name = WEBHOOK_EVENTS[type(event)]
        payload = asdict(event)
        subscribers = self._registry.get_subscribers(name)
        deliveries = await asyncio.gather(
            *[self._dispatcher.dispatch(sub.url, name, payload) for sub in subscribers],
        )
        return list(deliveries)
```

Publishing stays one line in the service that owns the change:

```python
@injectable(scope=Scope.SINGLETON)
class PaymentService:
    def __init__(self, events: EventBus) -> None:
        self._events = events

    async def capture(self, order_id: str, amount_cents: int) -> None:
        # ... charge the card ...
        await self._events.emit(OrderPaid(order_id, amount_cents))
```

## Signature verification (receiver side)

```python
from lauren import Json, controller, post, use_guards
from lauren.webhooks import webhook_guard

@controller("/hooks")
class Hooks:
    @post("/orders")
    @use_guards(webhook_guard(secret=ORDERS_WEBHOOK_SECRET))
    async def orders(self, event: Json[dict]) -> None: ...
```

## Module wiring

```python
import os

from lauren import module, use_factory

@module(
    providers=[
        use_factory(
            provide=WebhookDispatcher,
            factory=lambda: WebhookDispatcher(secret=os.environ["WEBHOOK_SECRET"]),
        ),
        WebhookRegistry,
        WebhookService,
    ]
)
class WebhookModule:
    pass
```

## Key points

- Never compare signatures yourself: `webhook_guard` does it in constant time, checks the timestamp and accepts several secrets. See the Signed Webhooks guide.
- The secret is `"whsec_"` plus the base64 of 24 to 64 random bytes. If your receivers do not trust each other, give each its own. Provide it from your settings; there is no default.
- Webhooks are triggered by `@on_event(mode="background")` handlers, so they never block the HTTP response and a failing delivery never fails the operation that published the event (it is logged and signalled as `EventHandlerFailed`).
- Map domain event classes to stable public event names; never send the domain object's internals unfiltered.
- For high-volume production use, move delivery to a task queue (e.g., Celery or ARQ) and store `WebhookDelivery` rows in a database.
- Exponential backoff: attempt 0 is immediate, attempt 1 waits 1s, attempt 2 waits 2s (2^0, 2^1).
