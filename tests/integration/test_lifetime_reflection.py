"""``on_disconnect`` / ``timeout`` in the reflection API, the manifest and ``lauren routes`` (F32)."""

from __future__ import annotations

import io
import json
from types import SimpleNamespace
from unittest.mock import AsyncMock

import pytest

from lauren import Deadline, LaurenFactory, controller, get, module, post
from lauren._commands import _inspect
from lauren._commands._runner import main
from lauren.reflect import get_all_routes, reflect_routes
from lauren.testing import TestClient


@controller("/ai", on_disconnect="cancel", timeout=30)
class Ai:
    @post("/complete")
    async def complete(self, deadline: Deadline) -> dict:
        return {}

    @get("/export", on_disconnect="continue", timeout=None)
    async def export(self) -> dict:
        return {}

    @get("/quick", timeout=1.5)
    async def quick(self) -> dict:
        return {}


@controller("/plain")
class Plain:
    @get("/x")
    async def x(self) -> dict:
        return {}


@module(controllers=[Ai, Plain])
class AppModule:
    pass


def test_reflect_routes_reports_the_declared_options() -> None:
    routes = {route.path: route for route in reflect_routes(Ai)}
    assert (routes["/complete"].on_disconnect, routes["/complete"].timeout) == ("cancel", 30)
    assert (routes["/export"].on_disconnect, routes["/export"].timeout) == ("continue", None)
    assert (routes["/quick"].on_disconnect, routes["/quick"].timeout) == ("cancel", 1.5)
    (plain,) = reflect_routes(Plain)
    assert (plain.on_disconnect, plain.timeout) == (None, None)  # nothing declared: the app default applies


def test_get_all_routes_reports_the_effective_options_including_app_defaults() -> None:
    app = LaurenFactory.create(AppModule, on_disconnect="cancel", default_timeout=9)
    with TestClient(app):
        effective = {route.full_path: (route.on_disconnect, route.timeout) for route in get_all_routes(app)}
    assert effective == {
        "/ai/complete": ("cancel", 30),
        "/ai/export": ("continue", None),
        "/ai/quick": ("cancel", 1.5),
        "/plain/x": ("cancel", 9.0),
    }


def test_the_manifest_lists_the_policy_of_every_route() -> None:
    app = LaurenFactory.create(AppModule)
    manifest = app.describe()
    policies = {route.path: (route.on_disconnect, route.timeout) for route in manifest.routes}
    assert policies["/ai/complete"] == ("cancel", 30)
    assert policies["/plain/x"] == ("continue", None)
    as_json = json.loads(manifest.to_json())
    row = next(route for route in as_json["routes"] if route["path"] == "/ai/quick")
    assert (row["on_disconnect"], row["timeout"]) == ("cancel", 1.5)


def test_the_deadline_parameter_is_listed_with_its_own_source() -> None:
    manifest = LaurenFactory.create(AppModule).describe()
    complete = next(route for route in manifest.routes if route.path == "/ai/complete")
    assert [(param.name, param.source) for param in complete.params] == [("deadline", "deadline")]


def _cli(monkeypatch: pytest.MonkeyPatch, *argv: str) -> str:
    app = LaurenFactory.create(AppModule)
    monkeypatch.setattr(_inspect, "load_context", AsyncMock(return_value=SimpleNamespace(app=app)))
    out = io.StringIO()
    assert main(["routes", *argv, "sample:app"], stdout=out, stderr=io.StringIO()) == 0
    return out.getvalue()


def test_lauren_routes_json_carries_the_policy(monkeypatch: pytest.MonkeyPatch) -> None:
    rows = {row["path"]: row for row in json.loads(_cli(monkeypatch, "--json"))}
    assert (rows["/ai/quick"]["on_disconnect"], rows["/ai/quick"]["timeout"]) == ("cancel", 1.5)
    assert (rows["/plain/x"]["on_disconnect"], rows["/plain/x"]["timeout"]) == ("continue", None)


def test_lauren_routes_with_chain_prints_a_policy_line_only_for_routes_that_deviate(
    monkeypatch: pytest.MonkeyPatch,
) -> None:
    lines = _cli(monkeypatch, "--with-chain").splitlines()
    policies = [line.strip() for line in lines if line.strip().startswith("policy:")]
    assert "policy: on_disconnect=cancel, timeout=30s" in policies
    assert "policy: timeout=1.5s" not in policies  # /quick inherits "cancel" from its controller
    assert "policy: on_disconnect=cancel, timeout=1.5s" in policies
    assert "policy: on_disconnect=continue" not in policies
    assert len(policies) == 2  # /plain/x and the opted-out /export (continue, no budget) print none
