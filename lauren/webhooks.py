"""Signed webhooks: check who sent a request before the handler runs, and sign your own.

A *scheme* says how a sender signs and never holds a secret: :class:`StandardWebhooks` is the
`Standard Webhooks <https://www.standardwebhooks.com>`_ format, :class:`HmacScheme` describes
other HMAC headers. A *guard* holds the secrets and refuses every request without a valid
signature::

    from lauren import controller, post, use_guards
    from lauren.webhooks import webhook_guard

    @controller("/hooks")
    class Hooks:
        @post("/billing")
        @use_guards(webhook_guard(secret=os.environ["BILLING_WEBHOOK_SECRET"]))
        async def billing(self, event: Json[BillingEvent]) -> None: ...

``scheme.sign(body, secret=...)`` returns the headers for an outgoing webhook, or for a test.
"""

from __future__ import annotations

import base64
import binascii
import hmac
import logging
import math
import re
import secrets as _random
import time
from collections.abc import Callable, Iterable, Mapping
from dataclasses import dataclass, field
from string import Formatter
from typing import Any, ClassVar, Literal

from ._config._secret import Secret, is_secret
from .decorators import OPENAPI_SECURITY_META, OpenAPISecurityMeta
from .exceptions import GuardConfigError, HTTPError, UnauthorizedError
from .types import ExecutionContext, Headers

_log = logging.getLogger("lauren.webhooks")

#: Ten digits: the years 2001 to 2286. The fixed length leaves one way to split ``{timestamp}{body}``.
_TIMESTAMP = re.compile(r"[1-9][0-9]{9}")
_HEADER_NAME = re.compile(r"[!#$%&'*+.^_`|~0-9A-Za-z-]+")
_STANDARD_SECRET_PREFIX = "whsec_"


def _invalid(message: str, field_name: str) -> GuardConfigError:
    return GuardConfigError(message, detail={"reason": "invalid_webhook_config", "field": field_name})


class _Rejected(Exception):
    """Why a request was refused: for the debug log only, never for the sender."""


def _single(headers: Headers, name: str) -> str:
    """The value of a header that must be there once: two could mean two things to two readers."""
    values = headers.getall(name)
    if len(values) != 1 or not values[0]:
        raise _Rejected(f"expected one {name} header, got {len(values)}")
    return values[0]


@dataclass(frozen=True, kw_only=True)
class HmacScheme:
    """How a sender signs its requests with an HMAC. It holds no secret.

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
    """

    header: str
    signed: str = "{body}"
    prefix: str = ""
    encoding: Literal["hex", "base64"] = "hex"
    algorithm: Literal["sha256", "sha512"] = "sha256"
    separator: str | None = None
    timestamp_header: str | None = None
    timestamp_prefix: str | None = None
    id_header: str | None = None
    tolerance: float = 300
    clock: Callable[[], float] = field(default=time.time, repr=False, compare=False)
    #: ``signed`` as (text before the field, field name) pairs and the text after the last one.
    _parts: tuple[tuple[str, str | None], ...] = field(init=False, repr=False, compare=False)
    #: The text next to ``{id}`` on the side of the body, and whether the id comes first.
    _id_border: tuple[bytes, bool] | None = field(init=False, repr=False, compare=False)

    def __post_init__(self) -> None:
        for name in ("header", "timestamp_header", "id_header"):
            value = getattr(self, name)
            if value is None and name != "header":
                continue
            if not isinstance(value, str) or not _HEADER_NAME.fullmatch(value):
                raise _invalid(f"{name} must be a header name; got {value!r}", name)
        if self.encoding not in ("hex", "base64"):
            raise _invalid(f"encoding must be 'hex' or 'base64'; got {self.encoding!r}", "encoding")
        if self.algorithm not in ("sha256", "sha512"):
            raise _invalid(f"algorithm must be 'sha256' or 'sha512'; got {self.algorithm!r}", "algorithm")
        if self.separator is not None and not self.separator:
            raise _invalid("separator must not be empty", "separator")
        if (
            isinstance(self.tolerance, bool)
            or not isinstance(self.tolerance, (int, float))
            or not (math.isfinite(self.tolerance) and self.tolerance > 0)
        ):
            raise _invalid(
                f"tolerance must be a positive number of seconds; got {self.tolerance!r}", "tolerance"
            )
        try:
            fields = list(Formatter().parse(self.signed))
            if any(spec or conversion for _, _, spec, conversion in fields):
                raise ValueError
        except (TypeError, ValueError):
            raise _invalid(f"signed is not a valid template: {self.signed!r}", "signed") from None
        parsed = tuple((text, name) for text, name, _, _ in fields)
        names = [name for _, name in parsed if name is not None]
        if (
            names.count("body") != 1
            or len(set(names)) != len(names)
            or set(names) - {"body", "timestamp", "id"}
        ):
            raise _invalid(
                "signed must contain {body} once and may contain {timestamp} and {id} once; "
                f"got {self.signed!r}",
                "signed",
            )
        sources = (self.timestamp_header is not None) + (self.timestamp_prefix is not None)
        if sources != ("timestamp" in names):
            raise _invalid(
                "a scheme that signs {timestamp} needs either timestamp_header or timestamp_prefix, "
                "and a timestamp that is not signed proves nothing",
                "timestamp_header",
            )
        if (self.id_header is not None) != ("id" in names):
            raise _invalid(
                "a scheme that signs {id} needs id_header, and an id that is not signed proves nothing",
                "id_header",
            )
        if self.timestamp_prefix is not None and not (self.timestamp_prefix and self.separator):
            raise _invalid("timestamp_prefix must not be empty and needs a separator", "timestamp_prefix")
        border = None
        if "id" in names:
            at = names.index("id")
            first = at < names.index("body")
            border = (parsed[at + first][0].encode("utf-8"), first)
            if not border[0]:
                raise _invalid(
                    "signed needs text between {id} and what is next to it on the side of {body}, such as "
                    "'{id}.{body}': without it, one signature is valid for several ids and bodies",
                    "signed",
                )
        object.__setattr__(self, "_parts", parsed)
        object.__setattr__(self, "_id_border", border)

    # -- both directions ----------------------------------------------------

    def _key(self, secret: str | bytes) -> bytes:
        """The HMAC key of one configured secret."""
        return secret.encode("utf-8") if isinstance(secret, str) else secret

    def _keys(self, secret: Any) -> tuple[bytes, ...]:
        """The keys of ``secret``: one or several str / bytes / ``Secret``. Errors never show them."""
        single = secret is None or isinstance(secret, (str, bytes)) or is_secret(secret)
        keys: list[bytes] = []
        for item in (secret,) if single else tuple(secret):
            value = item.get_secret_value() if is_secret(item) else item
            if value is not None and not isinstance(value, (str, bytes)):
                raise _invalid(
                    f"a webhook secret must be str, bytes or Secret; got {type(value).__name__}", "secret"
                )
            if value:
                keys.append(self._key(value))
        if not keys or not all(keys):
            raise _invalid("a webhook needs at least one non-empty secret", "secret")
        return tuple(keys)

    def _message(self, body: bytes, timestamp: str, message_id: str) -> bytes:
        # Latin-1 gives back the bytes of a received header value.
        values = {"body": body, "timestamp": timestamp.encode("latin-1"), "id": message_id.encode("latin-1")}
        return b"".join(
            text.encode("utf-8") + (values[name] if name is not None else b"") for text, name in self._parts
        )

    def _signature(self, key: bytes, message: bytes) -> str:
        digest = hmac.digest(key, message, self.algorithm)
        return digest.hex() if self.encoding == "hex" else base64.b64encode(digest).decode("ascii")

    def _check_id(self, message_id: str) -> None:
        """Refuse an id that holds the text between it and the body, or could be mistaken for a part of it.

        Everything else in the message has a fixed length, so this leaves one way to split it.
        """
        assert self._id_border is not None  # there is no ``id_header`` without a signed id
        text, first = self._id_border
        value = message_id.encode("latin-1")
        if (value + text).find(text) != len(value) if first else (text + value).rfind(text) != 0:
            raise _Rejected("the message id contains the text that separates it in the signed content")

    # -- signing --------------------------------------------------------------

    def sign(
        self,
        body: bytes | str,
        *,
        secret: Any,
        id: str | None = None,
        timestamp: int | None = None,
    ) -> dict[str, str]:
        """The headers for sending ``body``, which must go out exactly as given here.

        ``id`` (default: a random one) should stay the same when a message is sent again;
        ``timestamp`` (default: now) is the time of this attempt. With several secrets, the
        header has a signature of each if the scheme has a ``separator``, else of the first.
        """
        message_id = f"msg_{_random.token_hex(16)}" if id is None else id
        if self.id_header is not None:
            if not message_id or not message_id.isascii() or not message_id.isprintable():
                raise ValueError("a message id must be printable ASCII text")
            try:
                self._check_id(message_id)
            except _Rejected as exc:
                raise ValueError(str(exc)) from None
        sent_at = str(int(self.clock() if timestamp is None else timestamp))
        if any(name == "timestamp" for _, name in self._parts) and not _TIMESTAMP.fullmatch(sent_at):
            raise ValueError(f"the timestamp must be in unix seconds, with ten digits; got {sent_at}")
        content = body.encode("utf-8") if isinstance(body, str) else bytes(body)
        message = self._message(content, sent_at, message_id)
        keys = self._keys(secret)
        signatures = [
            self.prefix + self._signature(key, message) for key in (keys if self.separator else keys[:1])
        ]
        if self.timestamp_prefix is not None:
            signatures.insert(0, self.timestamp_prefix + sent_at)
        headers = {self.header: (self.separator or "").join(signatures)}
        if self.timestamp_header is not None:
            headers[self.timestamp_header] = sent_at
        if self.id_header is not None:
            headers[self.id_header] = message_id
        return headers

    # -- verifying ------------------------------------------------------------

    def _read(self, headers: Headers) -> tuple[list[bytes], str, str]:
        """Signatures, timestamp and id of a request; refuses what no body could make valid."""
        value = _single(headers, self.header)
        parts = [part.strip() for part in value.split(self.separator)] if self.separator else [value]
        timestamp = message_id = ""
        if self.timestamp_header is not None:
            timestamp = _single(headers, self.timestamp_header)
        elif self.timestamp_prefix is not None:
            prefix = self.timestamp_prefix
            found = [part[len(prefix) :] for part in parts if part.startswith(prefix)]
            if len(found) != 1:
                raise _Rejected("expected one timestamp in the signature header")
            timestamp = found[0]
        if self.timestamp_header is not None or self.timestamp_prefix is not None:
            if not _TIMESTAMP.fullmatch(timestamp):
                raise _Rejected("the timestamp is not in unix seconds with ten digits")
            if abs(self.clock() - int(timestamp)) > self.tolerance:
                raise _Rejected("the timestamp is outside the tolerance")
        if self.id_header is not None:
            message_id = _single(headers, self.id_header)
            self._check_id(message_id)
        signatures = [part[len(self.prefix) :] for part in parts if part.startswith(self.prefix)]
        if not signatures:
            raise _Rejected("no signature of this scheme")
        if self.encoding == "hex":
            signatures = [signature.lower() for signature in signatures]
        return [signature.encode("latin-1") for signature in signatures], timestamp, message_id

    def _matches(self, keys: Iterable[bytes], signatures: Iterable[bytes], message: bytes) -> bool:
        for key in keys:
            expected = self._signature(key, message).encode("ascii")
            for signature in signatures:
                if hmac.compare_digest(expected, signature):
                    return True
        return False


@dataclass(frozen=True, kw_only=True)
class StandardWebhooks(HmacScheme):
    """The symmetric (``v1``) signatures of the Standard Webhooks specification.

    Headers ``webhook-id``, ``webhook-timestamp`` and ``webhook-signature``. A text secret is
    base64, with or without ``whsec_`` in front; ``bytes`` are the key itself. Signatures of
    other versions, such as the asymmetric ``v2a``, are skipped.
    """

    header: str = field(default="webhook-signature", init=False)
    signed: str = field(default="{id}.{timestamp}.{body}", init=False)
    prefix: str = field(default="v1,", init=False)
    encoding: Literal["hex", "base64"] = field(default="base64", init=False)
    algorithm: Literal["sha256", "sha512"] = field(default="sha256", init=False)
    separator: str | None = field(default=" ", init=False)
    timestamp_header: str | None = field(default="webhook-timestamp", init=False)
    timestamp_prefix: str | None = field(default=None, init=False)
    id_header: str | None = field(default="webhook-id", init=False)

    def _key(self, secret: str | bytes) -> bytes:
        if isinstance(secret, bytes):
            return secret
        text = secret.removeprefix(_STANDARD_SECRET_PREFIX).rstrip("=")
        try:
            return base64.b64decode(text + "=" * (-len(text) % 4), validate=True)
        except (binascii.Error, ValueError):
            raise _invalid(
                "a Standard Webhooks secret must be base64 text, usually with 'whsec_' in front; "
                "pass bytes for a raw key",
                "secret",
            ) from None


class WebhookGuard:
    """Guard: let a request through only when its body carries a valid signature.

    :func:`webhook_guard` builds one from a secret that is at hand. Write a subclass when the
    secret comes from dependency injection::

        class BillingWebhook(WebhookGuard):
            scheme = StandardWebhooks()

            def __init__(self, settings: Settings) -> None:
                super().__init__(settings.billing_webhook_secret)

    ``secret`` is one or several of str / bytes / :class:`~lauren.config.Secret`; a signature of
    any of them is valid. Every refusal is the same ``401`` (``invalid_webhook_signature``); the
    reason is in the debug log of ``lauren.webhooks``. A subclass can set its own ``deny_error``.
    """

    scheme: ClassVar[HmacScheme] = StandardWebhooks()

    @staticmethod
    def deny_error() -> HTTPError:
        """What every refused request is answered with."""
        return UnauthorizedError(
            "the webhook signature is missing or invalid",
            code="invalid_webhook_signature",
            challenge="Webhook-Signature",
        )

    def __init_subclass__(cls, **kwargs: Any) -> None:
        super().__init_subclass__(**kwargs)
        _describe_security(cls)

    def __init__(self, secret: Any) -> None:
        self._keys = Secret(self.scheme._keys(secret))

    async def can_activate(self, context: ExecutionContext) -> bool:
        if getattr(context, "connection", None) is not None:
            return False  # a WebSocket has no body to sign
        request = context.request
        scheme = self.scheme
        try:
            signatures, timestamp, message_id = scheme._read(request.headers)
        except _Rejected as exc:
            _log.debug("webhook refused: %s", exc)
            return False
        message = scheme._message(await request.body(), timestamp, message_id)
        if scheme._matches(self._keys.get_secret_value(), signatures, message):
            return True
        _log.debug("webhook refused: no signature matches")
        return False


def _describe_security(guard: type[WebhookGuard]) -> None:
    """Put the signature header into the OpenAPI document of the routes the guard is on."""
    header = guard.scheme.header
    name = re.sub(r"[^a-zA-Z0-9._-]", "-", header)
    definition: Mapping[str, Any] = {
        "type": "apiKey",
        "in": "header",
        "name": header,
        "description": "HMAC signature of the request.",
    }
    setattr(guard, OPENAPI_SECURITY_META, OpenAPISecurityMeta([{name: []}], schemes={name: definition}))


_describe_security(WebhookGuard)


def webhook_guard(*, secret: Any, scheme: HmacScheme | None = None) -> type[WebhookGuard]:
    """A guard class for ``@use_guards``: only requests signed with ``secret`` reach the handler.

    ``secret`` is one or several of str / bytes / :class:`~lauren.config.Secret`: while a secret is
    being replaced, give the new and the old one. ``scheme`` defaults to :class:`StandardWebhooks`.
    A missing or malformed secret raises :class:`~lauren.exceptions.GuardConfigError` right here.
    """
    chosen = StandardWebhooks() if scheme is None else scheme
    if not isinstance(chosen, HmacScheme):
        raise _invalid(f"scheme must be an HmacScheme; got {type(chosen).__name__}", "scheme")
    keys = chosen._keys(secret)

    class ConfiguredWebhookGuard(WebhookGuard):
        scheme = chosen

        def __init__(self) -> None:
            super().__init__(keys)  # bytes: a scheme takes them as they are

    return ConfiguredWebhookGuard


__all__ = ["HmacScheme", "StandardWebhooks", "WebhookGuard", "webhook_guard"]
