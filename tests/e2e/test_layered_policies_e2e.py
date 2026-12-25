"""Layered module policies end to end (F08 §10.4).

Three feature areas under one app, one DI container and one OpenAPI document:

* ``PublicModule`` — the home page and the login route, no module policy.
* ``AdminModule`` — routed at ``/admin`` with ``AdminGuard`` (a typed ``is_public`` key opts a
  route out), an audit interceptor and ``AdminErrors``; ``ReportsModule`` (``/reports``, its own
  guard and error handler) and ``BillingModule`` (``/billing``, prefix ``/v1``) are children of it.
* ``ApiV1Module`` — ``prefix="/api/v1"`` behind an API-key guard.

Every request records one trace through the real guards, interceptor and handlers; the tests
assert the exact trace, so a layer that runs twice, out of order or not at all fails.
"""

from __future__ import annotations

from typing import Any

import pytest

from lauren import (
    AppState,
    ExecutionContext,
    LaurenFactory,
    MetadataKey,
    NotFoundError,
    Response,
    Route,
    RouterModule,
    controller,
    exception_handler,
    get,
    module,
    post,
)
from lauren.testing import TestClient

is_public = MetadataKey[bool]("e2e.layered.is_public", default=False)


class DomainError(Exception):
    """Raised by billing handlers; the admin area maps it to 409."""


def record(request: Any, *events: str) -> None:
    request.app_state["trace"].extend(events)


# -- global ----------------------------------------------------------------


class SessionGuard:
    async def can_activate(self, ctx: ExecutionContext) -> bool:
        record(ctx.request, "global-guard")
        return True


# -- public area -----------------------------------------------------------


@controller("/")
class HomeController:
    @get("/")
    async def home(self) -> dict:
        return {"home": True}


@controller("/auth")
class AuthController:
    @post("/login")
    async def login(self, ctx: ExecutionContext) -> dict:
        return {"token": "t", "area": ctx.get_metadata("area")}


@module(controllers=[HomeController, AuthController])
class PublicModule: ...


# -- admin area ------------------------------------------------------------


class AdminGuard:
    async def can_activate(self, ctx: ExecutionContext) -> bool:
        record(ctx.request, "admin-guard")
        if ctx.get_metadata(is_public):
            return True
        return ctx.request.headers.get("x-role") == "admin"


class AuditInterceptor:
    async def intercept(self, ctx: ExecutionContext, call_handler: Any) -> Any:
        record(ctx.request, "audit>")
        try:
            return await call_handler.handle()
        finally:
            record(ctx.request, "<audit")


@exception_handler(DomainError)
class AdminErrors:
    async def catch(self, exc: DomainError, request: Any) -> Response:
        record(request, "admin-errors")
        return Response.json({"error": "domain", "by": "admin"}, status=409)


class ReportsGuard:
    async def can_activate(self, ctx: ExecutionContext) -> bool:
        record(ctx.request, "reports-guard")
        return "reports" in ctx.request.headers.get("x-scope", "")


@exception_handler(ValueError)
class ReportErrors:
    async def catch(self, exc: ValueError, request: Any) -> Response:
        record(request, "report-errors")
        return Response.json({"error": "report", "by": "reports"}, status=422)


@controller("/")
class AdminHomeController:
    @get("/status")
    async def status(self) -> dict:
        return {"ok": True}

    @get("/public-status")
    @is_public(True)
    async def public_status(self) -> dict:
        return {"ok": "public"}


@controller("")
class ReportsController:
    @get("/daily")
    async def daily(self, ctx: ExecutionContext) -> dict:
        record(ctx.request, "handler")
        return {"report": "daily", "area": ctx.get_metadata("area")}

    @get("/boom")
    async def boom(self, ctx: ExecutionContext) -> dict:
        record(ctx.request, "handler")
        raise ValueError("bad report")

    @get("/lost")
    async def lost(self) -> dict:
        raise NotFoundError("no such report")


@controller("/invoices")
class BillingController:
    @get("/")
    async def invoices(self, ctx: ExecutionContext) -> dict:
        record(ctx.request, "handler")
        return {"invoices": []}

    @get("/boom")
    async def boom(self, ctx: ExecutionContext) -> dict:
        record(ctx.request, "handler")
        raise DomainError("ledger closed")


@module(
    controllers=[AdminHomeController],
    guards=[AdminGuard],
    interceptors=[AuditInterceptor],
    exception_handlers=[AdminErrors],
    tags=["admin"],
    metadata={"area": "admin"},
)
class AdminModule: ...


@module(
    controllers=[ReportsController],
    guards=[ReportsGuard],
    exception_handlers=[ReportErrors],
    tags=["reports"],
)
class ReportsModule: ...


@module(controllers=[BillingController], prefix="/v1")
class BillingModule: ...


# -- api v1 ----------------------------------------------------------------


class ApiKeyGuard:
    async def can_activate(self, ctx: ExecutionContext) -> bool:
        record(ctx.request, "api-key-guard")
        return ctx.request.headers.get("x-api-key") == "secret"


@controller("/items")
class ItemsController:
    @get("/{item_id}")
    async def item(self, item_id: str, ctx: ExecutionContext) -> dict:
        record(ctx.request, "handler")
        return {"item": item_id, "area": ctx.get_metadata("area")}


@module(controllers=[ItemsController], prefix="/api/v1", guards=[ApiKeyGuard], metadata={"area": "api"})
class ApiV1Module: ...


@module(
    imports=[
        PublicModule,
        ApiV1Module,
        RouterModule.register(
            [
                Route(
                    "/admin",
                    AdminModule,
                    children=[Route("/reports", ReportsModule), Route("/billing", BillingModule)],
                )
            ]
        ),
    ]
)
class AppModule: ...


@pytest.fixture
def served() -> Any:
    trace: list[str] = []
    app = LaurenFactory.create(
        AppModule,
        global_guards=[SessionGuard],
        app_state=AppState({"trace": trace}),
        openapi_url="/openapi.json",
    )
    with TestClient(app) as client:

        def call(method: str, path: str, **kwargs: Any) -> tuple[Any, list[str]]:
            trace.clear()
            response = client.request(method, path, **kwargs)
            return response, list(trace)

        yield call


ADMIN = {"x-role": "admin"}
REPORTER = {"x-role": "admin", "x-scope": "reports"}


def test_a_public_route_meets_only_the_global_guard(served: Any) -> None:
    response, trace = served("GET", "/")
    assert (response.status_code, trace) == (200, ["global-guard"])
    response, trace = served("POST", "/auth/login")
    assert (response.json(), trace) == ({"token": "t", "area": None}, ["global-guard"])


def test_an_admin_route_runs_global_then_module_guard_then_the_audit_onion(served: Any) -> None:
    response, trace = served("GET", "/admin/status", headers=ADMIN)
    assert (response.status_code, response.json()) == (200, {"ok": True})
    assert trace == ["global-guard", "admin-guard", "audit>", "<audit"]


def test_a_denied_admin_route_stops_at_the_module_guard(served: Any) -> None:
    response, trace = served("GET", "/admin/status")
    assert (response.status_code, trace) == (403, ["global-guard", "admin-guard"])


def test_the_public_flag_opts_a_route_out_of_the_module_guard_but_not_its_other_layers(served: Any) -> None:
    response, trace = served("GET", "/admin/public-status")
    assert (response.status_code, response.json()) == (200, {"ok": "public"})
    assert trace == ["global-guard", "admin-guard", "audit>", "<audit"]


def test_a_nested_module_stacks_its_guard_behind_the_ancestors(served: Any) -> None:
    response, trace = served("GET", "/admin/reports/daily", headers=REPORTER)
    assert (response.status_code, response.json()) == (200, {"report": "daily", "area": "admin"})
    assert trace == ["global-guard", "admin-guard", "reports-guard", "audit>", "handler", "<audit"]

    response, trace = served("GET", "/admin/reports/daily", headers=ADMIN)
    assert (response.status_code, trace) == (403, ["global-guard", "admin-guard", "reports-guard"])

    response, trace = served("GET", "/admin/reports/daily", headers={"x-scope": "reports"})
    assert (response.status_code, trace) == (403, ["global-guard", "admin-guard"])


def test_a_module_prefix_follows_the_tree_path(served: Any) -> None:
    response, trace = served("GET", "/admin/billing/v1/invoices", headers=ADMIN)
    assert (response.status_code, response.json()) == (200, {"invoices": []})
    assert trace == ["global-guard", "admin-guard", "audit>", "handler", "<audit"]
    assert served("GET", "/admin/billing/invoices", headers=ADMIN)[0].status_code == 404


def test_the_nearest_module_exception_handler_wins(served: Any) -> None:
    response, trace = served("GET", "/admin/reports/boom", headers=REPORTER)
    assert (response.status_code, response.json()) == (422, {"error": "report", "by": "reports"})
    assert trace == [
        "global-guard",
        "admin-guard",
        "reports-guard",
        "audit>",
        "handler",
        "<audit",
        "report-errors",
    ]


def test_an_ancestors_exception_handler_covers_its_children(served: Any) -> None:
    response, trace = served("GET", "/admin/billing/v1/invoices/boom", headers=ADMIN)
    assert (response.status_code, response.json()) == (409, {"error": "domain", "by": "admin"})
    assert trace == ["global-guard", "admin-guard", "audit>", "handler", "<audit", "admin-errors"]


def test_an_unclaimed_error_keeps_the_framework_envelope(served: Any) -> None:
    response, _ = served("GET", "/admin/reports/lost", headers=REPORTER)
    assert response.status_code == 404
    assert response.json()["error"]["code"] == "not_found"


def test_a_prefixed_module_is_guarded_by_its_own_policy_only(served: Any) -> None:
    response, trace = served("GET", "/api/v1/items/7", headers={"x-api-key": "secret"})
    assert (response.status_code, response.json()) == (200, {"item": "7", "area": "api"})
    assert trace == ["global-guard", "api-key-guard", "handler"]

    response, trace = served("GET", "/api/v1/items/7")
    assert (response.status_code, trace) == (403, ["global-guard", "api-key-guard"])


def test_the_openapi_document_shows_every_effective_path_and_tag(served: Any) -> None:
    document, _ = served("GET", "/openapi.json")
    paths = document.json()["paths"]

    assert set(paths) == {
        "/",
        "/auth/login",
        "/admin/status",
        "/admin/public-status",
        "/admin/reports/daily",
        "/admin/reports/boom",
        "/admin/reports/lost",
        "/admin/billing/v1/invoices",
        "/admin/billing/v1/invoices/boom",
        "/api/v1/items/{item_id}",
    }
    assert paths["/admin/status"]["get"]["tags"] == ["admin"]
    assert paths["/admin/reports/daily"]["get"]["tags"] == ["reports"]
    assert paths["/admin/billing/v1/invoices"]["get"]["tags"] == ["admin"]
    assert "tags" not in paths["/api/v1/items/{item_id}"]["get"]
