"""``Deadline`` (F32): remaining budget, children, headers, shielding."""

from __future__ import annotations

import asyncio
import math
from types import SimpleNamespace
from typing import Any

import anyio
import pytest

from lauren import Deadline
from lauren._asgi._lifetime import (
    UNBOUNDED,
    AppLifetime,
    RoutePolicy,
    _adopt_inbound_budget,
    abandon,
    check_app_lifetime,
    compile_policy,
    deadline_of,
    is_client_gone,
)
from lauren._deadline import DEADLINE_HEADER, UNSET_TIMEOUT, is_valid_timeout
from lauren.exceptions import RequestTimeoutError, StartupError
from lauren.types import Headers, Request


class FakeClock:
    def __init__(self, now: float = 1000.0) -> None:
        self.now = now

    def __call__(self) -> float:
        return self.now


def test_remaining_follows_the_clock_and_never_goes_negative() -> None:
    clock = FakeClock()
    deadline = Deadline.after(2.0, clock=clock)
    assert deadline.expires_at == 1002.0
    assert deadline.remaining() == pytest.approx(2.0)
    assert deadline.expired is False
    clock.now += 1.5
    assert deadline.remaining() == pytest.approx(0.5)
    clock.now += 10
    assert deadline.remaining() == 0.0
    assert deadline.expired is True


def test_unbounded_deadline_never_expires() -> None:
    deadline = Deadline.unbounded()
    assert deadline.remaining() == math.inf
    assert deadline.expires_at == math.inf
    assert deadline.expired is False
    assert deadline.as_header() == {}
    assert deadline.cancel_scope is None
    assert repr(deadline) == "Deadline(remaining=inf)"


def test_as_header_rounds_the_remaining_budget_up_to_whole_milliseconds() -> None:
    clock = FakeClock()
    deadline = Deadline.after(1.2504, clock=clock)
    assert deadline.as_header() == {DEADLINE_HEADER: "1251"}
    clock.now += 100
    assert deadline.as_header() == {DEADLINE_HEADER: "0"}
    assert "remaining=0.000" in repr(deadline)


@pytest.mark.parametrize("seconds", [0, -1, math.inf, math.nan, True, "1", None])
def test_budgets_must_be_positive_and_finite(seconds: Any) -> None:
    with pytest.raises(ValueError, match="positive, finite number of seconds"):
        Deadline.after(seconds)
    with pytest.raises(ValueError):
        Deadline.unbounded().child(seconds)


def test_is_valid_timeout() -> None:
    assert all(is_valid_timeout(value) for value in (1, 0.5, 3600))
    assert not any(is_valid_timeout(value) for value in (0, -1, math.inf, math.nan, True, "1", None, [1]))


def test_the_unset_marker_is_falsy_and_readable() -> None:
    assert not UNSET_TIMEOUT
    assert repr(UNSET_TIMEOUT) == "<unset>"


async def test_child_clips_to_the_parents_remaining_budget() -> None:
    deadline = Deadline.after(60)
    async with deadline.child(5) as short:
        assert short.remaining() <= 5
        assert short.expires_at <= deadline.expires_at
        assert short.cancel_scope is not None
    deadline = Deadline.after(0.5)
    async with deadline.child(60) as long:
        assert long.expires_at == deadline.expires_at  # never wider than the parent


async def test_child_expiry_raises_request_timeout_error() -> None:
    with pytest.raises(RequestTimeoutError) as caught:
        async with Deadline.after(60).child(0.01):
            await asyncio.sleep(30)
    assert caught.value.detail == {"timeout": 0.01, "scope": "child"}


async def test_other_exceptions_pass_through_a_child() -> None:
    with pytest.raises(LookupError):
        async with Deadline.after(60).child(5):
            raise LookupError("boom")


async def test_the_outer_scope_wins_when_the_parent_expires_inside_a_child() -> None:
    with anyio.CancelScope(deadline=anyio.current_time() + 0.02) as outer:
        async with Deadline.unbounded().child(60):
            await asyncio.sleep(30)  # the outer scope's deadline cancels this, not the child's
    assert outer.cancelled_caught is True


async def test_shield_protects_a_block_from_cancellation() -> None:
    steps: list[str] = []
    with anyio.CancelScope() as scope:
        scope.cancel()
        with Deadline.after(1).shield():
            await asyncio.sleep(0)
            steps.append("shielded")
    assert steps == ["shielded"]


# ---------------------------------------------------------------------------
# Route policy resolution
# ---------------------------------------------------------------------------


def levels(
    route_disconnect: str | None = None,
    route_timeout: Any = UNSET_TIMEOUT,
    controller_disconnect: str | None = None,
    controller_timeout: Any = UNSET_TIMEOUT,
) -> tuple[Any, Any]:
    return (
        SimpleNamespace(on_disconnect=route_disconnect, timeout=route_timeout),
        SimpleNamespace(on_disconnect=controller_disconnect, timeout=controller_timeout),
    )


def test_compile_policy_without_options_is_the_unchanged_path() -> None:
    assert compile_policy(*levels(), AppLifetime()) == ("continue", None, None)


def test_compile_policy_builds_a_policy_only_when_something_needs_one() -> None:
    disconnect, timeout, policy = compile_policy(*levels("cancel"), AppLifetime())
    assert (disconnect, timeout, policy) == (
        "cancel",
        None,
        RoutePolicy(cancel=True, timeout=None, inbound=False),
    )
    disconnect, timeout, policy = compile_policy(*levels(route_timeout=2), AppLifetime())
    assert (disconnect, timeout, policy) == (
        "continue",
        2,
        RoutePolicy(cancel=False, timeout=2, inbound=False),
    )


def test_compile_policy_inbound_header_needs_a_policy_unless_opted_out() -> None:
    trusting = AppLifetime(trust_deadline_header=True)
    assert compile_policy(*levels(), trusting)[2] == RoutePolicy(cancel=False, timeout=None, inbound=True)
    assert compile_policy(*levels(route_timeout=None), trusting)[2] is None
    assert compile_policy(*levels(controller_timeout=None), trusting)[2] is None
    assert compile_policy(*levels(route_timeout=None, controller_timeout=3), trusting)[1] is None


def test_the_route_beats_the_controller_beats_the_app() -> None:
    app = AppLifetime(on_disconnect="cancel", default_timeout=9.0)
    assert compile_policy(*levels(), app)[:2] == ("cancel", 9.0)
    assert compile_policy(*levels(controller_disconnect="continue", controller_timeout=5), app)[:2] == (
        "continue",
        5,
    )
    assert compile_policy(*levels("cancel", 1, "continue", 5), app)[:2] == ("cancel", 1)
    assert compile_policy(*levels(route_timeout=None, controller_timeout=5), app)[:2] == ("cancel", None)


@pytest.mark.parametrize(
    ("on_disconnect", "default_timeout", "trust", "reason"),
    [
        ("abort", None, False, "invalid_on_disconnect"),
        ("continue", 0, False, "invalid_timeout"),
        ("continue", math.inf, False, "invalid_timeout"),
        ("continue", True, False, "invalid_timeout"),
        ("continue", None, 1, "invalid_trust_deadline_header"),
    ],
)
def test_check_app_lifetime_rejects_bad_values(
    on_disconnect: Any, default_timeout: Any, trust: Any, reason: str
) -> None:
    with pytest.raises(StartupError) as caught:
        check_app_lifetime(on_disconnect, default_timeout, trust)
    assert caught.value.detail["reason"] == reason


def test_check_app_lifetime_normalises_the_timeout_to_float() -> None:
    assert check_app_lifetime("cancel", 3, True) == AppLifetime("cancel", 3.0, True)


# ---------------------------------------------------------------------------
# Inbound budgets, the unbounded default, the 499 outcome
# ---------------------------------------------------------------------------


def request_with(headers: list[tuple[str, str]]) -> Request:
    return Request(method="GET", path="/", headers=Headers(headers))


@pytest.mark.parametrize(
    ("header", "own", "expected"),
    [
        (None, None, None),
        (None, 2.0, 2.0),
        ("500", None, 0.5),
        ("500", 2.0, 0.5),
        ("5000", 2.0, 2.0),
        ("0", 2.0, 0.0),
        ("12.5", None, 0.0125),
        ("-1", 2.0, 2.0),
        ("nan", 2.0, 2.0),
        ("inf", None, None),
        ("later", 2.0, 2.0),
    ],
)
def test_adopt_inbound_budget(header: str | None, own: float | None, expected: float | None) -> None:
    headers = [] if header is None else [(DEADLINE_HEADER, header)]
    assert _adopt_inbound_budget(request_with(headers), own) == expected


def test_deadline_of_prefers_the_routes_budget_and_defaults_to_unbounded() -> None:
    request = request_with([])
    assert deadline_of(request) is UNBOUNDED
    request._life = SimpleNamespace(deadline=None)
    assert deadline_of(request) is UNBOUNDED
    budget = Deadline.after(5)
    request._life = SimpleNamespace(deadline=budget)
    assert deadline_of(request) is budget


def test_abandon_produces_the_499_outcome() -> None:
    request = request_with([])
    response = abandon(request)
    assert response.status == 499 and response.body == b""
    assert request._life.abandoned is True


def test_is_client_gone_needs_both_a_connection_error_and_a_known_disconnect() -> None:
    request = request_with([])
    assert is_client_gone(request, ConnectionResetError()) is False
    request._disconnected = True
    assert is_client_gone(request, ConnectionResetError()) is True
    assert is_client_gone(request, BrokenPipeError()) is True
    assert is_client_gone(request, ValueError()) is False
