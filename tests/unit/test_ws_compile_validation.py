"""Startup validation of the WebSocket ergonomics surface: nothing is accepted and then ignored."""

from __future__ import annotations

from dataclasses import dataclass
from typing import Any

import pytest

from lauren import (
    Json,
    LaurenFactory,
    WebSocket,
    WsLimits,
    emits,
    module,
    on_message,
    use_guards,
    ws_controller,
)
from lauren.exceptions import (
    DecoratorUsageError,
    MiddlewareConfigError,
    OpenAPISchemaError,
    StartupError,
)
from lauren.websockets import WsEmitMeta


@dataclass
class Usage:
    tokens: int


@dataclass
class Started:
    tool: str


def _create(gateway: type, **kwargs: Any) -> Any:
    @module(controllers=[gateway])
    class AppModule: ...

    return LaurenFactory.create(AppModule, **kwargs)


# ---------------------------------------------------------------------------
# Reserved event names
# ---------------------------------------------------------------------------


@pytest.mark.parametrize("event", ["$cancel", "$anything", "$"])
def test_on_message_in_the_reserved_namespace_fails_startup(event: str) -> None:
    @ws_controller("/x")
    class Gateway:
        @on_message(event)
        async def handler(self) -> None: ...

    with pytest.raises(StartupError) as excinfo:
        _create(Gateway)

    assert excinfo.value.detail == {"reason": "ws_reserved_event", "gateway": "Gateway", "event": event}


def test_emits_in_the_reserved_namespace_fails_startup() -> None:
    @emits(Usage, event="$usage")
    @ws_controller("/x")
    class Gateway: ...

    with pytest.raises(StartupError) as excinfo:
        _create(Gateway)

    assert excinfo.value.detail["reason"] == "ws_reserved_event"


def test_wildcard_and_binary_events_are_not_reserved() -> None:
    @ws_controller("/x")
    class Gateway:
        @on_message("*")
        async def anything(self) -> None: ...

        @on_message("__binary__")
        async def binary(self, data: bytes) -> None: ...

    _create(Gateway)


# ---------------------------------------------------------------------------
# @emits conflicts
# ---------------------------------------------------------------------------


def test_duplicate_emit_events_fail_startup() -> None:
    @emits(Started, event="usage")
    @emits(Usage, event="usage")
    @ws_controller("/x")
    class Gateway: ...

    with pytest.raises(StartupError) as excinfo:
        _create(Gateway)

    assert excinfo.value.detail == {"reason": "ws_duplicate_emit", "gateway": "Gateway", "event": "usage"}


def test_a_type_mapped_to_two_events_fails_startup() -> None:
    @emits(Usage, event="b")
    @emits(Usage, event="a")
    @ws_controller("/x")
    class Gateway: ...

    with pytest.raises(StartupError) as excinfo:
        _create(Gateway)

    assert excinfo.value.detail["reason"] == "ws_duplicate_emit"
    assert excinfo.value.detail["type"] == "Usage"
    assert excinfo.value.detail["events"] == ["a", "b"]


def test_a_subclass_does_not_inherit_emits() -> None:
    @emits(Usage, event="usage")
    @ws_controller("/base")
    class Base: ...

    @ws_controller("/child")
    class Child(Base): ...

    app = _create(Child)

    gateway = next(iter(app._ws_gateways.values()))
    assert dict(gateway.emits.declared) == {}
    assert WsEmitMeta(Usage, "usage") not in gateway.emits.declared.values()


# ---------------------------------------------------------------------------
# Protocol validity
# ---------------------------------------------------------------------------


class _NotAProtocol:
    name = "nope"


@pytest.mark.parametrize("protocol", [_NotAProtocol(), _NotAProtocol, "json"])
def test_an_invalid_protocol_fails_startup(protocol: Any) -> None:
    @ws_controller("/x", protocol=protocol)
    class Gateway: ...

    with pytest.raises(StartupError) as excinfo:
        _create(Gateway)

    assert excinfo.value.detail["reason"] == "ws_protocol_invalid"
    assert excinfo.value.detail["gateway"] == "Gateway"
    assert excinfo.value.detail["problem"]


# ---------------------------------------------------------------------------
# Method-level decorators WebSocket frames cannot honour (D03 §5.1 still holds)
# ---------------------------------------------------------------------------


def test_middlewares_on_a_message_handler_still_fail_startup() -> None:
    from lauren import use_middlewares

    class Mw:
        async def dispatch(self, request: Any, call_next: Any) -> Any: ...

    @ws_controller("/x")
    class Gateway:
        @on_message("x")
        @use_middlewares(Mw)
        async def handler(self) -> None: ...

    with pytest.raises(MiddlewareConfigError):
        _create(Gateway)


class _DenyAll:
    async def can_activate(self, ctx: Any) -> bool:
        return False


def test_method_level_guards_on_a_message_handler_are_registered_not_ignored() -> None:
    @ws_controller("/x")
    class Gateway:
        @on_message("x")
        @use_guards(_DenyAll)
        async def handler(self, ws: WebSocket) -> None: ...

    app = _create(Gateway)

    compiled = next(iter(app._ws_gateways.values())).messages["x"]
    assert compiled.guards == (_DenyAll,)


# ---------------------------------------------------------------------------
# Compiled reply metadata and app-wide limits
# ---------------------------------------------------------------------------


def test_compiled_messages_record_reply_mode_and_type() -> None:
    @ws_controller("/x")
    class Gateway:
        @on_message("list")
        async def items(self, body: Json[Usage]) -> list[Usage]: ...

        @on_message("ack", reply="never")
        async def ack(self) -> None: ...

        @on_message("loose")
        async def loose(self):  # type: ignore[no-untyped-def]
            ...

    messages = next(iter(_create(Gateway)._ws_gateways.values())).messages

    assert (messages["list"].reply_mode, messages["list"].reply_type) == ("auto", list[Usage])
    assert (messages["ack"].reply_mode, messages["ack"].reply_type, messages["ack"].reply_annotated) == (
        "never",
        None,
        True,
    )
    assert (messages["loose"].reply_type, messages["loose"].reply_annotated) == (None, False)


def test_the_app_default_limits_apply_unless_the_gateway_sets_its_own() -> None:
    @ws_controller("/plain")
    class Plain: ...

    own = WsLimits(idle_timeout=5)

    @ws_controller("/own", limits=own)
    class Own: ...

    @module(controllers=[Plain, Own])
    class AppModule: ...

    default = WsLimits(max_message_bytes=100)
    app = LaurenFactory.create(AppModule, ws_limits=default)

    limits = {gw.controller_cls.__name__: gw.limits for gw in app._ws_gateways.values()}
    assert limits == {"Plain": default, "Own": own}


# ---------------------------------------------------------------------------
# AsyncAPI factory options
# ---------------------------------------------------------------------------


def test_asyncapi_config_and_shortcuts_cannot_be_mixed() -> None:
    from lauren.asyncapi import AsyncAPIConfig

    @ws_controller("/x")
    class Gateway: ...

    with pytest.raises(OpenAPISchemaError) as excinfo:
        _create(Gateway, asyncapi=AsyncAPIConfig(), asyncapi_url="/a.json")

    assert excinfo.value.detail["reason"] == "conflicting_config"


def test_asyncapi_must_be_an_asyncapi_config() -> None:
    @ws_controller("/x")
    class Gateway: ...

    with pytest.raises(OpenAPISchemaError) as excinfo:
        _create(Gateway, asyncapi={"url": "/a.json"})

    assert excinfo.value.detail["reason"] == "invalid_config"


def test_decorator_errors_are_decoration_time_errors() -> None:
    with pytest.raises(DecoratorUsageError):
        ws_controller("/x", limits=object())  # type: ignore[arg-type]


def test_emits_compile_without_a_validation_runtime() -> None:
    from lauren._ws_runtime import _compile_emits

    @emits(Usage, event="usage")
    @ws_controller("/x", validate_outbound=True)
    class Gateway: ...

    registry, checked = _compile_emits(
        Gateway, Gateway.__dict__["__lauren_ws_controller__"], validation=None, debug=False
    )

    assert registry.validate and registry is checked
    assert dict(registry.validators) == {}
    assert registry.types == {Usage: "usage"}
