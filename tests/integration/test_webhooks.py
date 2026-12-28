"""Signed webhooks: who may reach the handler, what a refusal says, and what replays do."""

from __future__ import annotations

import base64
import gzip
import hashlib
import hmac
import json
import logging
import subprocess
import sys
import time
from itertools import permutations, product
from typing import Any

import pytest

from lauren import (
    ForbiddenError,
    HTTPError,
    Json,
    LaurenFactory,
    Request,
    Secret,
    WebSocket,
    controller,
    get,
    module,
    on_connect,
    post,
    use_guards,
    use_value,
    ws_controller,
)
from lauren.cache import CacheModule, idempotent
from lauren.exceptions import GuardConfigError
from lauren.middlewares import body_size_limit, decompression
from lauren.stores import MemoryStore
from lauren.testing import TestClient, WsTestClient
from lauren.types import Headers
from lauren.webhooks import _Rejected, HmacScheme, StandardWebhooks, WebhookGuard, webhook_guard

# The example of the Standard Webhooks reference tests, computed here without lauren's code.
SECRET = "whsec_MfKQ9r8GKYqrTwjUPD8ILPZIo2LaLaSw"
BODY = b'{"test": 2432232314}'
STANDARD = StandardWebhooks()


def reference_headers(
    body: bytes = BODY, *, at: int | None = None, id: str = "msg_p5jXN8AQM9LWM0D4loKWxJek"
) -> dict[str, str]:
    timestamp = str(int(time.time()) if at is None else at)
    key = base64.b64decode(SECRET.removeprefix("whsec_"))
    mac = hmac.new(key, f"{id}.{timestamp}.".encode() + body, hashlib.sha256).digest()
    return {
        "webhook-id": id,
        "webhook-timestamp": timestamp,
        "webhook-signature": "v1," + base64.b64encode(mac).decode(),
    }


def client_for(*guards: Any, middlewares: Any = (), decorate: Any = None, **options: Any) -> Any:
    calls: list[bytes] = []

    class Hooks:
        @post("/")
        async def receive(self, request: Request, body: Json[dict]) -> dict:
            calls.append(await request.body())
            return {"received": body}

        if decorate is not None:
            receive = decorate(receive)

    app_controller = use_guards(*guards)(controller("/hooks")(Hooks))
    root = module(controllers=[app_controller], imports=options.pop("imports", []))(type("Root", (), {}))
    app = LaurenFactory.create(root, global_middlewares=list(middlewares), **options)
    return TestClient(app), calls


def send(client: Any, headers: Any, body: bytes = BODY) -> Any:
    pairs = list(headers.items() if isinstance(headers, dict) else headers)
    return client.post("/hooks/", content=body, headers=[("content-type", "application/json"), *pairs])


# -- the Standard Webhooks format ----------------------------------------------


def test_vector_of_the_reference_library() -> None:
    """``test_sign_function`` of the Standard Webhooks Python library."""
    headers = STANDARD.sign(BODY, secret=SECRET, id="msg_p5jXN8AQM9LWM0D4loKWxJek", timestamp=1614265330)
    assert headers == {
        "webhook-id": "msg_p5jXN8AQM9LWM0D4loKWxJek",
        "webhook-timestamp": "1614265330",
        "webhook-signature": "v1,g0hM9SsE+OTPJTGt/tmIKtSyZlE3uFJELVlNIOLJ1OE=",
    }
    guard = webhook_guard(secret=SECRET, scheme=StandardWebhooks(clock=lambda: 1614265330 + 300))
    client, _ = client_for(guard)
    assert send(client, headers).status_code == 200


def test_a_signed_request_reaches_the_handler_with_its_raw_body() -> None:
    client, calls = client_for(webhook_guard(secret=SECRET))
    response = send(client, reference_headers())
    assert response.status_code == 200, response.text
    assert calls == [BODY]
    assert STANDARD.sign(BODY, secret=SECRET, id="a", timestamp=1700000005) == reference_headers(
        at=1700000005, id="a"
    )


def _without(name: str) -> dict[str, str]:
    return {k: v for k, v in reference_headers().items() if k != name}


def _with(**changes: str) -> dict[str, str]:
    return reference_headers() | {k.replace("_", "-"): v for k, v in changes.items()}


BAD: dict[str, Any] = {
    "no headers": {},
    "no id": _without("webhook-id"),
    "no timestamp": _without("webhook-timestamp"),
    "no signature": _without("webhook-signature"),
    "empty signature": _with(webhook_signature=""),
    "wrong signature": _with(webhook_signature="v1,g0hM9SsE+OTPJTGt/tmIKtSyZlE3uFJELVlNIOLJ1OA="),
    "not ascii": _with(webhook_signature="v1,\u00e9\u00ff"),
    "other version": _with(webhook_signature=reference_headers()["webhook-signature"].replace("v1,", "v2,")),
    "no version": _with(webhook_signature=reference_headers()["webhook-signature"].removeprefix("v1,")),
    "other id": _with(webhook_id="msg_other"),
    "too old": reference_headers(at=int(time.time()) - 400),
    "too new": reference_headers(at=int(time.time()) + 4000),
    "timestamp is text": _with(webhook_timestamp="yesterday"),
    "timestamp is in milliseconds": _with(webhook_timestamp=str(int(time.time() * 1000))),
    "timestamp is huge": _with(webhook_timestamp="9" * 400),
    "timestamp is nan": _with(webhook_timestamp="nan"),
    "two ids": [*reference_headers().items(), ("webhook-id", "msg_other")],
}


@pytest.mark.parametrize("case", BAD)
def test_every_bad_signature_gets_the_same_answer(case: str) -> None:
    client, calls = client_for(webhook_guard(secret=SECRET))
    response = send(client, BAD[case])
    assert response.status_code == 401
    assert response.header("www-authenticate") == "Webhook-Signature"
    assert response.json()["error"]["code"] == "invalid_webhook_signature"
    baseline = send(client, {})
    assert response.content == baseline.content
    assert calls == []


def test_a_changed_or_malformed_body_is_refused_before_it_is_parsed() -> None:
    client, calls = client_for(webhook_guard(secret=SECRET))
    assert send(client, reference_headers(), BODY + b" ").status_code == 401
    assert send(client, reference_headers(), b"{not json").status_code == 401
    assert send(client, reference_headers(b"{not json"), b"{not json").status_code in (400, 422)
    assert calls == []


def test_id_and_body_cannot_be_split_differently() -> None:
    """``a.T.U.x`` is id ``a``, time T, body ``U.x``, but also id ``a.T``, time U, body ``x``."""
    guard = webhook_guard(secret=SECRET, scheme=StandardWebhooks(clock=lambda: 1700000005))
    client, _ = client_for(guard)
    genuine = reference_headers(b"1700000006.{}", at=1700000005, id="a")
    shifted = genuine | {"webhook-id": "a.1700000005", "webhook-timestamp": "1700000006"}
    assert send(client, shifted, b"{}").status_code == 401
    with pytest.raises(ValueError, match="message id"):
        STANDARD.sign(b"", secret=SECRET, id="a.b")
    with pytest.raises(ValueError, match="ten digits"):
        STANDARD.sign(b"", secret=SECRET, timestamp=5)


def build(signed: str) -> HmacScheme:
    return HmacScheme(
        header="x-signature",
        signed=signed,
        id_header="x-id" if "{id}" in signed else None,
        timestamp_header="x-time" if "{timestamp}" in signed else None,
        tolerance=1e12,  # the split must hold without its help
    )


def templates() -> list[str]:
    """Every order of the fields, with every combination of these texts between them."""
    fields = ("{id}", "{timestamp}", "{body}")
    orders = [order for size in (1, 2, 3) for order in permutations(fields, size) if "{body}" in order]
    texts = ("", ".", "--", "1", "v0:")
    found = []
    for order in orders:
        for between in product(texts, repeat=len(order) - 1):
            found.append(order[0] + "".join(t + f for t, f in zip(between, order[1:])))
    return found


def test_a_signature_is_valid_for_one_id_time_and_body_only() -> None:
    """Whatever is captured, moving bytes from one field to the next must not stay valid."""
    tokens = ("-", ".", "0", "1", "1700000000", "v0:")
    values = ["".join(pair) for pair in product(("", *tokens), tokens)]
    times = ("1700000000", "01700000000", "11700000000", "700000000", "1700000001")
    accepted = 0
    for template in templates():
        try:
            scheme = build(template)
        except GuardConfigError:
            continue
        accepted += 1
        seen: dict[bytes, tuple[str, str, bytes]] = {}
        for message_id in values if "{id}" in template else [""]:
            for sent_at in times if "{timestamp}" in template else [""]:
                headers = Headers([("x-signature", "00"), ("x-id", message_id), ("x-time", sent_at)])
                try:
                    scheme._read(headers)
                except _Rejected:
                    continue
                for text in ["", *values]:
                    fields = (message_id, sent_at, text.encode())
                    message = scheme._message(fields[2], sent_at, message_id)
                    assert seen.setdefault(message, fields) == fields, template
    assert accepted > 50


@pytest.mark.parametrize(
    "signed",
    ["{id}{body}", "{body}{id}", "{id}{timestamp}{body}", "{body}.{timestamp}{id}", "{id}{timestamp}.{body}"],
)
def test_an_id_needs_text_between_it_and_the_body(signed: str) -> None:
    with pytest.raises(GuardConfigError) as failure:
        build(signed)
    assert failure.value.detail == {"reason": "invalid_webhook_config", "field": "signed"}


@pytest.mark.parametrize(
    "signed", ["{timestamp}{body}", "{body}{timestamp}", "{body}.{id}", "{timestamp}{id}.{body}"]
)
def test_a_request_with_shifted_bytes_is_refused(signed: str) -> None:
    scheme = build(signed)
    body = b'0{"a":1}.0'
    client, _ = client_for(webhook_guard(secret="key", scheme=scheme))
    genuine = scheme.sign(body, secret="key", id="m1", timestamp=1700000000)
    message = scheme._message(body, "1700000000", "m1")
    shifted = {
        "{timestamp}{body}": ("17000000000", "", body[1:]),
        "{body}{timestamp}": ("01700000000", "", body[:-1]),
        "{body}.{id}": ("", "0.m1", b'0{"a":1}'),
        "{timestamp}{id}.{body}": ("170000000", "0m1", body),
    }[signed]
    assert scheme._message(shifted[2], shifted[0], shifted[1]) == message
    headers = genuine | {"x-time": shifted[0], "x-id": shifted[1]}
    assert send(client, headers, shifted[2]).status_code == 401


def test_several_signatures_and_several_secrets() -> None:
    old, new = SECRET, b"n" * 32
    client, _ = client_for(webhook_guard(secret=[new, Secret(old)]))
    for used in (old, new, [b"x" * 32, old], Secret(new)):
        assert send(client, STANDARD.sign(BODY, secret=used)).status_code == 200
    assert send(client, STANDARD.sign(BODY, secret=b"x" * 32)).status_code == 401
    only_new, _ = client_for(webhook_guard(secret=new))
    assert send(only_new, STANDARD.sign(BODY, secret=old)).status_code == 401
    noise = "v1 v1,not-base64! v1,a,b v2a,AAAA garbage " + reference_headers()["webhook-signature"]
    assert send(client, _with(webhook_signature=noise)).status_code == 200


# -- other senders ----------------------------------------------------------------

GITHUB = HmacScheme(header="X-Hub-Signature-256", prefix="sha256=")
SHOPIFY = HmacScheme(header="X-Shopify-Hmac-Sha256", encoding="base64")
SLACK = HmacScheme(
    header="X-Slack-Signature",
    prefix="v0=",
    signed="v0:{timestamp}:{body}",
    timestamp_header="X-Slack-Request-Timestamp",
)
STRIPE = HmacScheme(
    header="Stripe-Signature",
    prefix="v1=",
    separator=",",
    timestamp_prefix="t=",
    signed="{timestamp}.{body}",
)


def test_headers_of_other_senders() -> None:
    # The example of docs.github.com/webhooks/using-webhooks/validating-webhook-deliveries.
    assert GITHUB.sign("Hello, World!", secret="It's a Secret to Everybody") == {
        "X-Hub-Signature-256": "sha256=757107ea0eb2509fc211221cce984b8a37570b6d7586c22c46f4379c8b043e17"
    }

    def mac(content: bytes) -> Any:
        return hmac.new(b"key", content, hashlib.sha256)

    assert SHOPIFY.sign(BODY, secret="key") == {
        "X-Shopify-Hmac-Sha256": base64.b64encode(mac(BODY).digest()).decode()
    }
    assert SLACK.sign(BODY, secret="key", timestamp=1700000007) == {
        "X-Slack-Signature": "v0=" + mac(b"v0:1700000007:" + BODY).hexdigest(),
        "X-Slack-Request-Timestamp": "1700000007",
    }
    assert STRIPE.sign(BODY, secret="key", timestamp=1700000007) == {
        "Stripe-Signature": "t=1700000007,v1=" + mac(b"1700000007." + BODY).hexdigest()
    }


@pytest.mark.parametrize("scheme", [GITHUB, SHOPIFY, SLACK, STRIPE], ids=lambda s: s.header)
def test_other_senders_are_verified(scheme: HmacScheme) -> None:
    client, _ = client_for(webhook_guard(secret="key", scheme=scheme))
    assert send(client, scheme.sign(BODY, secret="key")).status_code == 200
    assert send(client, scheme.sign(BODY, secret="other")).status_code == 401
    assert send(client, scheme.sign(BODY + b" ", secret="key")).status_code == 401
    assert send(client, {}).status_code == 401
    if scheme in (SLACK, STRIPE):
        assert send(client, scheme.sign(BODY, secret="key", timestamp=1000000000)).status_code == 401


def test_details_of_signature_headers() -> None:
    client, _ = client_for(webhook_guard(secret="key", scheme=STRIPE))
    good = STRIPE.sign(BODY, secret=["other", "key"])["Stripe-Signature"]
    assert good.count("v1=") == 2
    assert send(client, {"stripe-signature": good.replace(",", ", ")}).status_code == 200
    assert send(client, {"stripe-signature": good + ",t=1"}).status_code == 401
    assert send(client, {"stripe-signature": good.split(",", 1)[1]}).status_code == 401
    github, _ = client_for(webhook_guard(secret="key", scheme=GITHUB))
    digest = hmac.new(b"key", BODY, hashlib.sha256).hexdigest()
    assert send(github, {"x-hub-signature-256": "sha256=" + digest.upper()}).status_code == 200


@pytest.mark.parametrize(
    ("options", "name"),
    [
        ({"header": "bad name"}, "header"),
        ({"header": "x", "encoding": "hexx"}, "encoding"),
        ({"header": "x", "algorithm": "md5"}, "algorithm"),
        ({"header": "x", "signed": "{timestamp}"}, "signed"),
        ({"header": "x", "signed": "{body}{body}"}, "signed"),
        ({"header": "x", "signed": "{body!r}"}, "signed"),
        ({"header": "x", "signed": "{body"}, "signed"),
        ({"header": "x", "signed": "{url}{body}"}, "signed"),
        ({"header": "x", "signed": "{timestamp}.{body}"}, "timestamp_header"),
        ({"header": "x", "timestamp_header": "t"}, "timestamp_header"),
        ({"header": "x", "id_header": "i"}, "id_header"),
        ({"header": "x", "signed": "{timestamp}{body}", "timestamp_prefix": "t="}, "timestamp_prefix"),
        ({"header": "x", "separator": ""}, "separator"),
        ({"header": "x", "tolerance": 0}, "tolerance"),
        ({"header": "x", "tolerance": float("inf")}, "tolerance"),
    ],
)
def test_wrong_schemes_fail_when_they_are_built(options: dict[str, Any], name: str) -> None:
    with pytest.raises(GuardConfigError) as failure:
        HmacScheme(**options)
    assert failure.value.detail == {"reason": "invalid_webhook_config", "field": name}


# -- secrets --------------------------------------------------------------------------


@pytest.mark.parametrize("secret", [None, "", b"", [], [""], "whsec_", "whsec_not!base64", 5, [3]])
def test_missing_or_malformed_secrets_fail_early_and_are_not_shown(secret: Any) -> None:
    with pytest.raises((GuardConfigError, TypeError)) as failure:
        webhook_guard(secret=secret)
    assert "not!base64" not in repr(failure.value) + str(failure.value)
    assert failure.value.__cause__ is None


def test_secrets_are_not_in_reprs_logs_answers_or_openapi(caplog: pytest.LogCaptureFixture) -> None:
    guard = webhook_guard(secret=SECRET)
    raw = SECRET.removeprefix("whsec_")
    client, _ = client_for(guard, openapi_url="/openapi.json")
    with caplog.at_level(logging.DEBUG):
        text = send(client, _with(webhook_id="other")).text
    assert "webhook refused: no signature matches" in caplog.text
    instance = guard()
    for shown in (text, caplog.text, client.get("/openapi.json").text, repr(instance), str(vars(instance))):
        assert raw not in shown and repr(base64.b64decode(raw)) not in shown


class Settings:
    webhook_secret = Secret(SECRET)


class InjectedWebhook(WebhookGuard):
    def __init__(self, settings: Settings) -> None:
        super().__init__(settings.webhook_secret)


class HiddenWebhook(WebhookGuard):
    deny_error = ForbiddenError

    def __init__(self) -> None:
        super().__init__(SECRET)


def test_the_secret_can_come_from_injection_and_the_error_can_be_changed() -> None:
    client, _ = client_for(InjectedWebhook, global_providers=[use_value(provide=Settings, value=Settings())])
    assert send(client, reference_headers()).status_code == 200
    assert send(client, {}).status_code == 401
    client, _ = client_for(HiddenWebhook)
    assert send(client, {}).status_code == 403


# -- order of the pieces -------------------------------------------------------------------


def test_body_limits_come_first_but_bad_headers_do_not_read_the_body() -> None:
    guard = webhook_guard(secret=SECRET)
    for options in ({"max_body_size": 10}, {"middlewares": [body_size_limit(max_bytes=10)]}):
        client, calls = client_for(guard, **options)
        assert send(client, reference_headers()).status_code == 413
        assert calls == []
    client, _ = client_for(guard, max_body_size=10)
    assert send(client, {}).status_code == 401


def test_with_decompression_the_decoded_body_is_what_is_signed() -> None:
    guard = webhook_guard(secret=SECRET)
    packed = gzip.compress(BODY)
    coding = {"content-encoding": "gzip"}
    client, calls = client_for(guard, middlewares=[decompression()])
    assert send(client, reference_headers() | coding, packed).status_code == 200
    assert send(client, reference_headers(packed) | coding, packed).status_code == 401
    assert calls == [BODY]


# -- replays -------------------------------------------------------------------------------------


class DownStore(MemoryStore):
    down = False

    async def get(self, key: str) -> bytes | None:
        if self.down:
            raise ConnectionError("the store is down")
        return await super().get(key)


def test_replays_run_the_handler_once_and_a_store_that_is_down_lets_nothing_through() -> None:
    store = DownStore(max_entries=100)
    fail = [True]

    def flaky(handler: Any) -> Any:
        async def receive(self: Any, request: Request, body: Json[dict]) -> dict:
            if fail:
                fail.pop()
                raise HTTPError("try again", status_code=503)
            return await handler(self, request, body)

        return post("/")(idempotent(header="webhook-id", scope=lambda _: "billing")(receive))

    client, calls = client_for(
        webhook_guard(secret=SECRET), decorate=flaky, imports=[CacheModule.for_root(store=store)]
    )
    headers = reference_headers()
    assert send(client, headers).status_code == 503  # not remembered: the sender tries again
    assert send(client, headers).status_code == 200
    again = send(client, STANDARD.sign(BODY, secret=SECRET, id=headers["webhook-id"]))
    assert again.status_code == 200 and again.header("idempotent-replayed") == "true"
    assert send(client, headers | {"webhook-signature": "v1,AAAA"}).status_code == 401
    assert len(calls) == 1
    store.down = True
    assert send(client, reference_headers(id="msg_2")).status_code == 500
    assert len(calls) == 1
    store.down = False
    assert send(client, reference_headers(id="msg_2")).status_code == 200


def test_applications_without_webhooks_do_not_load_them() -> None:
    script = (
        "import sys; from lauren import *\n"
        "@module()\nclass Root: ...\n"
        "LaurenFactory.create(Root).openapi(); sys.exit('lauren.webhooks' in sys.modules)"
    )
    assert subprocess.run([sys.executable, "-c", script], timeout=60).returncode == 0


# -- OpenAPI ------------------------------------------------------------------------------------------


def test_openapi_names_the_signature_header_of_guarded_routes_only() -> None:
    @controller("/hooks")
    class Hooks:
        @post("/billing")
        @use_guards(webhook_guard(secret=SECRET))
        async def billing(self) -> None: ...

        @post("/stripe")
        @use_guards(webhook_guard(secret="key", scheme=STRIPE))
        async def stripe(self) -> None: ...

        @get("/open")
        async def open(self) -> None: ...

    @module(controllers=[Hooks])
    class Root: ...

    def document(**options: Any) -> Any:
        return LaurenFactory.create(Root, **options).openapi()

    doc = json.loads(json.dumps(document()))
    assert doc["paths"]["/hooks/billing"]["post"]["security"] == [{"webhook-signature": []}]
    assert doc["paths"]["/hooks/stripe"]["post"]["security"] == [{"Stripe-Signature": []}]
    assert "401" in doc["paths"]["/hooks/billing"]["post"]["responses"]
    assert "security" not in doc["paths"]["/hooks/open"]["get"]
    schemes = doc["components"]["securitySchemes"]
    assert schemes["webhook-signature"] == {
        "type": "apiKey",
        "in": "header",
        "name": "webhook-signature",
        "description": "HMAC signature of the request.",
    }
    own = {"type": "apiKey", "in": "header", "name": "webhook-signature", "description": "Ours"}
    changed = document(openapi_security_schemes={"webhook-signature": own})
    assert changed["components"]["securitySchemes"]["webhook-signature"] == own


@pytest.mark.parametrize("message_id", ["", "msg\n1", "msg_\xe9", "a\x7f"])
def test_an_id_that_is_no_header_value_is_not_signed(message_id: str) -> None:
    with pytest.raises(ValueError, match="printable ASCII"):
        STANDARD.sign(BODY, secret=SECRET, id=message_id)


def test_a_signature_of_another_version_is_refused() -> None:
    client, calls = client_for(webhook_guard(secret=SECRET))
    headers = reference_headers()
    headers["webhook-signature"] = headers["webhook-signature"].replace("v1,", "v2,")
    assert send(client, headers).status_code == 401
    assert calls == []


async def test_a_websocket_does_not_pass_the_guard() -> None:
    """It has no body to sign, so valid headers prove nothing about its messages."""
    connected = []

    @use_guards(webhook_guard(secret=SECRET))
    @ws_controller("/ws")
    class Gateway:
        @on_connect
        async def hello(self, ws: WebSocket) -> None:
            connected.append(ws)

    app = LaurenFactory.create(module(controllers=[Gateway])(type("Root", (), {})))
    async with WsTestClient(app).connect("/ws", headers=reference_headers(b"")) as ws:
        assert ws._closed is True
        assert ws.close_code == 1008  # refused, not failed
    assert connected == []


def test_the_scheme_must_be_a_scheme() -> None:
    with pytest.raises(GuardConfigError, match="HmacScheme"):
        webhook_guard(secret=SECRET, scheme=StandardWebhooks)  # type: ignore[arg-type]
