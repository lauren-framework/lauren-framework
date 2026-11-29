"""The WebSocket wire-protocol seam: envelope codec, limits, reply values, ``@emits``."""

from __future__ import annotations

import json
from dataclasses import dataclass
from typing import Any

import pytest

from lauren import JsonEnvelopeProtocol, RawTextProtocol, SocketIOProtocol, WsLimits, WsReply, emits
from lauren._wsproto import (
    MAX_REF_LENGTH,
    ControlFrame,
    InboundFrame,
    RateLimiter,
    WsEmitMeta,
    check_protocol,
    negotiate_subprotocol,
)
from lauren.exceptions import DecoratorUsageError
from lauren.websockets import (
    WS_EMITS,
    WebSocketValidationError,
    on_message,
    ws_controller,
)

ENCODE = json.dumps


# ---------------------------------------------------------------------------
# JsonEnvelopeProtocol
# ---------------------------------------------------------------------------


class TestJsonEnvelopeDecode:
    def test_frame_with_data_and_ref(self) -> None:
        frame = JsonEnvelopeProtocol().decode('{"event": "chat.send", "data": {"a": 1}, "ref": "42"}')

        assert isinstance(frame, InboundFrame)
        assert (frame.event, frame.data, frame.ref, frame.has_data) == ("chat.send", {"a": 1}, "42", True)

    def test_frame_without_data_uses_the_whole_frame_as_payload(self) -> None:
        frame = JsonEnvelopeProtocol().decode('{"event": "x", "kind": "a"}')

        assert isinstance(frame, InboundFrame)
        assert frame.has_data is False
        assert frame.data == {"event": "x", "kind": "a"}
        assert frame.ref is None

    @pytest.mark.parametrize("ref", ["1", "r" * MAX_REF_LENGTH, 7, 0])
    def test_valid_refs_are_kept(self, ref: str | int) -> None:
        frame = JsonEnvelopeProtocol().decode(json.dumps({"event": "x", "ref": ref}))

        assert isinstance(frame, InboundFrame)
        assert frame.ref == ref

    @pytest.mark.parametrize("ref", ["", "r" * (MAX_REF_LENGTH + 1), True, 1.5, [1], {"a": 1}])
    def test_invalid_refs_are_rejected(self, ref: Any) -> None:
        with pytest.raises(WebSocketValidationError) as excinfo:
            JsonEnvelopeProtocol().decode(json.dumps({"event": "x", "ref": ref}))

        assert excinfo.value.detail == {"event": "x", "field": "ref"}

    def test_null_ref_means_no_ref(self) -> None:
        frame = JsonEnvelopeProtocol().decode('{"event": "x", "ref": null}')

        assert isinstance(frame, InboundFrame)
        assert frame.ref is None

    def test_ref_field_is_configurable(self) -> None:
        protocol = JsonEnvelopeProtocol(ref_field="id")

        frame = protocol.decode('{"event": "x", "id": "9", "ref": "ignored"}')

        assert isinstance(frame, InboundFrame)
        assert frame.ref == "9"
        assert json.loads(protocol.encode_reply(frame, ok=True, data=1, encode=ENCODE)) == {
            "event": "x",
            "id": "9",
            "ok": True,
            "data": 1,
        }

    @pytest.mark.parametrize("field", ["", "event", "data", "ok", "error", 3])
    def test_ref_field_must_not_shadow_the_envelope(self, field: Any) -> None:
        with pytest.raises(DecoratorUsageError):
            JsonEnvelopeProtocol(ref_field=field)

    @pytest.mark.parametrize(
        ("text", "message"),
        [
            ("{nope", "invalid JSON frame"),
            ("[1, 2]", "frame must be a JSON object"),
            ('{"data": 1}', "frame missing required 'event' field"),
            ('{"event": 3}', "frame missing required 'event' field"),
        ],
    )
    def test_malformed_frames_raise_validation_errors(self, text: str, message: str) -> None:
        with pytest.raises(WebSocketValidationError, match=message):
            JsonEnvelopeProtocol().decode(text)

    def test_binary_input_is_ignored(self) -> None:
        assert JsonEnvelopeProtocol().decode(b"\x00") is None

    def test_control_frames(self) -> None:
        protocol = JsonEnvelopeProtocol()

        cancel = protocol.decode('{"event": "$cancel", "ref": "17"}')
        ping = protocol.decode('{"event": "$heartbeat"}')
        ack = protocol.decode('{"event": "$heartbeat_ack"}')

        assert cancel == ControlFrame("cancel", "17")
        assert isinstance(ping, ControlFrame)
        assert ping.kind == "heartbeat"
        assert json.loads(ping.reply or "") == {"event": "$heartbeat_ack"}
        assert ack == ControlFrame("heartbeat_ack")

    def test_unknown_dollar_events_are_rejected(self) -> None:
        with pytest.raises(WebSocketValidationError, match="reserved"):
            JsonEnvelopeProtocol().decode('{"event": "$mine"}')


class TestJsonEnvelopeEncode:
    def test_ok_reply_echoes_event_and_ref(self) -> None:
        frame = InboundFrame("chat.send", {}, "42")

        out = JsonEnvelopeProtocol().encode_reply(frame, ok=True, data=[1], encode=ENCODE)

        assert json.loads(out) == {"event": "chat.send", "ref": "42", "ok": True, "data": [1]}

    def test_none_result_is_an_ack(self) -> None:
        out = JsonEnvelopeProtocol().encode_reply(InboundFrame("x", None, 5), ok=True, encode=ENCODE)

        assert json.loads(out) == {"event": "x", "ref": 5, "ok": True, "data": None}

    def test_error_reply_carries_the_error_object(self) -> None:
        error = {"code": "forbidden", "message": "no", "detail": {}}

        out = JsonEnvelopeProtocol().encode_reply(
            InboundFrame("x", None, "1"), ok=False, error=error, encode=ENCODE
        )

        assert json.loads(out) == {"event": "x", "ref": "1", "ok": False, "error": error}

    def test_reply_without_ref_has_no_ref_key(self) -> None:
        out = JsonEnvelopeProtocol().encode_reply(InboundFrame("ping", None), ok=True, data=1, encode=ENCODE)

        assert json.loads(out) == {"event": "ping", "ok": True, "data": 1}

    def test_reply_event_override(self) -> None:
        out = JsonEnvelopeProtocol().encode_reply(
            InboundFrame("a", None, "1"), ok=True, data=2, event="b", encode=ENCODE
        )

        assert json.loads(out)["event"] == "b"

    def test_event_error_and_heartbeat_frames(self) -> None:
        protocol = JsonEnvelopeProtocol()

        assert json.loads(protocol.encode_event("tok", {"a": 1}, encode=ENCODE)) == {
            "event": "tok",
            "data": {"a": 1},
        }
        assert json.loads(protocol.encode_error({"code": "c"}, encode=ENCODE)) == {"error": {"code": "c"}}
        assert json.loads(protocol.heartbeat()) == {"event": "$heartbeat"}


# ---------------------------------------------------------------------------
# RawTextProtocol, protocol validation, subprotocols
# ---------------------------------------------------------------------------


def test_raw_text_protocol_hands_text_over_undecoded() -> None:
    protocol = RawTextProtocol()

    frame = protocol.decode("anything {not json")

    assert frame == InboundFrame("*", "anything {not json", None, False, "anything {not json")
    assert protocol.decode(b"x") is None
    assert protocol.heartbeat() is None
    assert protocol.encode_event("e", "text", encode=ENCODE) == "text"
    assert protocol.encode_event("e", {"a": 1}, encode=ENCODE) == '{"a": 1}'
    assert protocol.encode_reply(InboundFrame("*", "x"), ok=True, data="r", encode=ENCODE) == "r"
    assert json.loads(
        protocol.encode_reply(InboundFrame("*", "x"), ok=False, error={"code": "c"}, encode=ENCODE)
    ) == {"error": {"code": "c"}}
    assert json.loads(protocol.encode_error({"code": "c"}, encode=ENCODE)) == {"error": {"code": "c"}}


class _Minimal:
    name = "mine"
    subprotocols = ("mine.v1",)

    async def on_open(self, ws: Any) -> None: ...
    def decode(self, message: Any) -> None: ...
    def encode_event(self, event: str, data: Any, *, encode: Any) -> str:
        return ""

    def encode_reply(self, frame: Any, **kwargs: Any) -> str:
        return ""

    def encode_error(self, error: Any, *, encode: Any) -> str:
        return ""

    def heartbeat(self) -> None: ...


def test_check_protocol_accepts_the_builtins_and_a_minimal_implementation() -> None:
    for protocol in (JsonEnvelopeProtocol(), RawTextProtocol(), SocketIOProtocol(), _Minimal()):
        assert check_protocol(protocol) is None


@pytest.mark.parametrize(
    ("make", "problem"),
    [
        (lambda: JsonEnvelopeProtocol, "instance"),
        (lambda: object(), "missing method on_open"),
        (lambda: type("P", (_Minimal,), {"name": ""})(), "name"),
        (lambda: type("P", (_Minimal,), {"subprotocols": ["a"]})(), "subprotocols"),
        (lambda: type("P", (_Minimal,), {"heartbeat_interval": 0})(), "heartbeat_interval"),
        (lambda: type("P", (_Minimal,), {"heartbeat_timeout": "x"})(), "heartbeat_timeout"),
    ],
)
def test_check_protocol_names_what_is_wrong(make: Any, problem: str) -> None:
    assert problem in (check_protocol(make()) or "")


@pytest.mark.parametrize(
    ("supported", "offered", "expected"),
    [
        ((), ("x",), (True, None)),
        (("a", "b"), ("b", "a"), (True, "a")),
        (("a", ""), (), (True, None)),
        (("a", ""), ("zzz",), (True, None)),
        (("a",), ("zzz",), (False, None)),
        (("a",), (), (False, None)),
    ],
)
def test_negotiate_subprotocol(supported: tuple[str, ...], offered: tuple[str, ...], expected: Any) -> None:
    protocol = type("P", (_Minimal,), {"subprotocols": supported})()

    assert negotiate_subprotocol(protocol, offered) == expected


# ---------------------------------------------------------------------------
# Value objects: WsReply, WsLimits, RateLimiter
# ---------------------------------------------------------------------------


def test_ws_reply_validates_its_event() -> None:
    assert WsReply({"a": 1}, event="x.done").event == "x.done"
    with pytest.raises(DecoratorUsageError):
        WsReply(1, event="")


class TestWsLimits:
    def test_defaults_set_nothing(self) -> None:
        limits = WsLimits()

        assert (limits.max_message_bytes, limits.messages_per_second, limits.burst, limits.idle_timeout) == (
            None,
            None,
            None,
            None,
        )

    @pytest.mark.parametrize(
        "kwargs",
        [
            {"max_message_bytes": 0},
            {"max_message_bytes": -1},
            {"max_message_bytes": 1.5},
            {"messages_per_second": 0},
            {"messages_per_second": float("inf")},
            {"messages_per_second": True},
            {"messages_per_second": 5, "burst": 0},
            {"idle_timeout": -3},
            {"idle_timeout": "5"},
            {"burst": 5},
        ],
    )
    def test_invalid_values_are_rejected(self, kwargs: dict[str, Any]) -> None:
        with pytest.raises(DecoratorUsageError) as excinfo:
            WsLimits(**kwargs)

        assert excinfo.value.detail["decorator"] == "WsLimits"

    @pytest.mark.parametrize(
        ("rate", "burst", "capacity"), [(20, 40, 40), (20, None, 20), (0.25, None, 1), (2.5, None, 3)]
    )
    def test_bucket_capacity(self, rate: float, burst: int | None, capacity: int) -> None:
        assert WsLimits(messages_per_second=rate, burst=burst).bucket_capacity == capacity


class TestRateLimiter:
    def test_burst_then_rejects_then_abuse(self) -> None:
        now = [0.0]
        limiter = RateLimiter(rate=1.0, capacity=3, clock=lambda: now[0])

        verdicts = [limiter.consume() for _ in range(9)]

        assert verdicts == [RateLimiter.ACCEPT] * 3 + [RateLimiter.REJECT] * 2 + [RateLimiter.ABUSE] * 4

    def test_tokens_refill_with_time_up_to_capacity(self) -> None:
        now = [0.0]
        limiter = RateLimiter(rate=2.0, capacity=2, clock=lambda: now[0])
        assert [limiter.consume() for _ in range(3)] == [
            RateLimiter.ACCEPT,
            RateLimiter.ACCEPT,
            RateLimiter.REJECT,
        ]

        now[0] += 100.0  # far more than a full bucket

        assert [limiter.consume() for _ in range(3)] == [
            RateLimiter.ACCEPT,
            RateLimiter.ACCEPT,
            RateLimiter.REJECT,
        ]

    def test_a_client_within_its_rate_is_never_rejected(self) -> None:
        now = [0.0]
        limiter = RateLimiter(rate=8.0, capacity=1, clock=lambda: now[0])

        verdicts = []
        for _ in range(50):
            verdicts.append(limiter.consume())
            now[0] += 0.125  # exactly the sustainable rate (binary-exact steps)

        assert set(verdicts) == {RateLimiter.ACCEPT}


# ---------------------------------------------------------------------------
# @emits
# ---------------------------------------------------------------------------


@dataclass
class Usage:
    tokens: int


@dataclass
class Started:
    tool: str


def test_emits_stacking_accumulates_in_declaration_order() -> None:
    @emits(Usage, event="usage")
    @emits(Started, event="started", summary="a tool began")
    @ws_controller("/x")
    class Gateway: ...

    metas = Gateway.__dict__[WS_EMITS]

    assert [m.event for m in metas] == ["started", "usage"]
    assert metas[0] == WsEmitMeta(Started, "started", "a tool began", None)


def test_emits_metadata_is_not_inherited() -> None:
    @emits(Usage, event="usage")
    @ws_controller("/x")
    class Base: ...

    class Child(Base): ...

    assert WS_EMITS in Base.__dict__
    assert WS_EMITS not in Child.__dict__


@pytest.mark.parametrize("kwargs", [{}, {"event": ""}, {"event": 3}])
def test_emits_needs_an_event_name(kwargs: dict[str, Any]) -> None:
    with pytest.raises(DecoratorUsageError, match="event name"):
        emits(Usage, **kwargs)


def test_emits_rejects_a_missing_model_and_a_bare_decoration() -> None:
    with pytest.raises(DecoratorUsageError, match="payload type"):
        emits(None, event="x")  # type: ignore[arg-type]
    with pytest.raises(DecoratorUsageError, match="event name"):
        emits(type("Gateway", (), {}))  # type: ignore[call-arg]


def test_emits_must_decorate_a_class() -> None:
    with pytest.raises(DecoratorUsageError, match="class"):
        emits(Usage, event="usage")(lambda: None)


# ---------------------------------------------------------------------------
# Decorator options
# ---------------------------------------------------------------------------


def test_on_message_rejects_an_unknown_reply_mode() -> None:
    with pytest.raises(DecoratorUsageError) as excinfo:
        on_message("x", reply="bogus")

    assert excinfo.value.detail["option"] == "reply"


@pytest.mark.parametrize("mode", ["auto", "always", "never"])
def test_on_message_records_the_reply_mode(mode: str) -> None:
    @ws_controller("/x")
    class Gateway:
        @on_message("x", reply=mode)
        async def x(self) -> None: ...

    assert Gateway.x.__lauren_ws_on_message__[0].reply == mode


@pytest.mark.parametrize(
    ("kwargs", "option"),
    [
        ({"limits": {"max_message_bytes": 5}}, "limits"),
        ({"heartbeat": 0}, "heartbeat"),
        ({"heartbeat": True}, "heartbeat"),
        ({"heartbeat": "30"}, "heartbeat"),
        ({"on_message_denied": "explode"}, "on_message_denied"),
        ({"strict_events": 1}, "strict_events"),
        ({"validate_outbound": "yes"}, "validate_outbound"),
    ],
)
def test_ws_controller_rejects_bad_options(kwargs: dict[str, Any], option: str) -> None:
    with pytest.raises(DecoratorUsageError) as excinfo:
        ws_controller("/x", **kwargs)(type("G", (), {}))

    assert excinfo.value.detail == {"decorator": "ws_controller", "option": option}


def test_ws_controller_records_its_options() -> None:
    limits = WsLimits(idle_timeout=5)
    protocol = RawTextProtocol()

    @ws_controller(
        "/x",
        protocol=protocol,
        limits=limits,
        heartbeat=7,
        on_message_denied="close",
        strict_events=True,
        validate_outbound=False,
    )
    class Gateway: ...

    meta = Gateway.__dict__["__lauren_ws_controller__"]
    assert (meta.protocol, meta.limits, meta.heartbeat) == (protocol, limits, 7)
    assert (meta.on_message_denied, meta.strict_events, meta.validate_outbound) == ("close", True, False)


# ---------------------------------------------------------------------------
# WsConcurrency
# ---------------------------------------------------------------------------


class TestWsConcurrency:
    def test_defaults_are_sequential(self) -> None:
        from lauren import WsConcurrency

        policy = WsConcurrency()

        assert (policy.max_in_flight, policy.ordered, policy.ordering_key, policy.drain_timeout) == (
            1,
            (),
            None,
            5.0,
        )
        assert policy.lane("any", {}) is None

    @pytest.mark.parametrize(
        ("kwargs", "field"),
        [
            ({"max_in_flight": 0}, "max_in_flight"),
            ({"max_in_flight": True}, "max_in_flight"),
            ({"max_in_flight": 2.5}, "max_in_flight"),
            ({"ordered": "chat.send"}, "ordered"),
            ({"ordered": (1,)}, "ordered"),
            ({"ordering_key": "room"}, "ordering_key"),
            ({"drain_timeout": 0}, "drain_timeout"),
            ({"drain_timeout": float("nan")}, "drain_timeout"),
            ({"drain_timeout": True}, "drain_timeout"),
        ],
    )
    def test_invalid_values_are_rejected(self, kwargs: dict[str, Any], field: str) -> None:
        from lauren import WsConcurrency

        with pytest.raises(DecoratorUsageError) as excinfo:
            WsConcurrency(**kwargs)

        assert excinfo.value.detail == {"decorator": "WsConcurrency", "field": field}

    def test_ordered_events_share_one_lane(self) -> None:
        from lauren import WsConcurrency

        policy = WsConcurrency(max_in_flight=4, ordered=["a", "b"])  # type: ignore[arg-type]

        assert policy.ordered == ("a", "b")
        assert policy.lane("a", None) == policy.lane("b", None) is not None
        assert policy.lane("c", None) is None

    def test_an_ordering_key_defines_the_lane(self) -> None:
        from lauren import WsConcurrency

        policy = WsConcurrency(max_in_flight=4, ordering_key=lambda event, data: data.get("room"))

        assert policy.lane("x", {"room": 1}) == policy.lane("y", {"room": 1})
        assert policy.lane("x", {"room": 1}) != policy.lane("x", {"room": 2})

    def test_ws_controller_accepts_only_a_ws_concurrency(self) -> None:
        with pytest.raises(DecoratorUsageError) as excinfo:
            ws_controller("/x", concurrency=4)(type("G", (), {}))  # type: ignore[arg-type]

        assert excinfo.value.detail == {"decorator": "ws_controller", "option": "concurrency"}
