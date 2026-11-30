"""The typed client against the full-stack fixture app: every route, decoded types, no pydantic needed."""

from __future__ import annotations

import datetime
import sys
import uuid
from collections.abc import Callable
from typing import Any

import pytest

import lauren.streaming
from lauren import Accepted, Created, NoContent, Ok
from lauren.client import ApiClient, ApiError, SyncApiClient
from lauren.exceptions import ConflictError, ExtractorError, MethodNotAllowedError
from lauren.reflect import get_route_plan
from lauren.types import Response
from tests.integration.client_app import (
    Color,
    CreateUser,
    FileController,
    Filters,
    MiscController,
    QuotaExceeded,
    Signup,
    StreamController,
    Tick,
    UserController,
    UserNotFound,
    UserOut,
    build_app,
)

Check = Callable[[Any], None]


def _equals(expected: Any) -> Check:
    def check(value: Any) -> None:
        assert value == expected

    return check


def _raises(error: type[Exception], **expected: Any) -> Check:
    """The call must raise ``error``; ``expected`` are attributes it carries."""

    def check(value: Any) -> None:
        assert isinstance(value, error), f"expected {error.__name__}, got {value!r}"
        for name, wanted in expected.items():
            assert getattr(value, name) == wanted

    return check


def _cases() -> list[tuple[Any, dict[str, Any], Check]]:
    when = datetime.datetime(2022, 3, 4, 5, 6, 7)
    ident = uuid.UUID(int=21)
    user = UserOut(3, "user-3", datetime.date(2020, 1, 2))
    return [
        (UserController.get_user, {"id": 3}, _equals(user)),
        (UserController.get_user, {"id": 999}, _raises(UserNotFound, code="user_not_found")),
        (
            UserController.create,
            {"body": CreateUser(name="Ada"), "x_trace": "t"},
            _equals(Created(UserOut(7, "Ada"), location="/users/7")),
        ),
        (UserController.upsert, {"id": 1, "body": {"name": "A"}}, _equals(Ok(UserOut(1, "A")))),
        (
            UserController.upsert,
            {"id": 2, "body": {"name": "B"}},
            _equals(Created(UserOut(2, "B"), location="/users/2")),
        ),
        (
            UserController.list_users,
            {"dietary": ["vegan", "halal"], "limit": 5},
            _equals([UserOut(0, "vegan"), UserOut(1, "halal")]),
        ),
        (UserController.remove, {"id": 3}, _equals(NoContent())),
        (
            UserController.enqueue,
            {"id": 4},
            _equals(Accepted(UserOut(4, "queued"), location="/jobs/4")),
        ),
        (UserController.as_dict, {"id": 5}, _equals({"id": 5, "name": "typed-dict"})),
        (
            UserController.search,
            {"filters": Filters(q="a", tags=["b"], limit=1)},
            _equals({"q": "a", "tags": ["b"], "limit": 1}),
        ),
        (UserController.conflict, {"id": 6}, _raises(ConflictError, detail={"id": 6})),
        (UserController.quota, {}, _raises(QuotaExceeded, retry_after=7)),
        (
            UserController.page,
            {"limit": 1},
            lambda page: _assert(page["items"] == [1] and page["meta"]["total"] == 3),
        ),
        (
            FileController.upload,
            {"file": ("f.txt", b"abc", "text/plain"), "title": "T", "tags": ["x"]},
            _equals({"filename": "f.txt", "size": 3, "title": "T", "tags": ["x"]}),
        ),
        (
            FileController.signup,
            {"form": Signup("a@b.c", 2, ["i"])},
            _equals({"email": "a@b.c", "age": 2, "interests": ["i"]}),
        ),
        (FileController.raw, {"data": b"abcdef"}, _equals({"size": 6, "head": "abcd"})),
        (FileController.tree, {"path": "x y/z"}, _equals({"path": "x y/z"})),
        (
            MiscController.echo,
            {
                "name": "n",
                "count": 1,
                "tags": [2, 3],
                "x_token": "tok",
                "session": "s",
                "flag": True,
                "when": when,
                "color": Color.BLUE,
                "ident": ident,
            },
            lambda echoed: _assert(
                echoed["tags"] == [2, 3]
                and echoed["color"] == "blue"
                and echoed["ident"] == str(ident)
                and echoed["when"] == when.isoformat()
            ),
        ),
        (
            MiscController.echo_list,
            {"items": ["a,b", "c"], "ok": True},
            _equals({"items": ["a,b", "c"], "ok": True}),
        ),
        (MiscController.echo_body, {"body": CreateUser("n", ["t"])}, _equals(CreateUser("n", ["t"]))),
        (MiscController.twice, {"route": "misc.b"}, _equals({"ok": "yes"})),
        (MiscController.text, {}, _equals("hello")),
        (MiscController.blob, {}, _equals(b"\x00\x01blob")),
        (MiscController.untyped, {}, _equals({"loose": [1, 2]})),
        (MiscController.void, {}, _equals(None)),
        (MiscController.response, {}, lambda r: _assert(isinstance(r, Response) and r.status == 202)),
        (MiscController.needs, {"id": 8}, _equals({"id": 8})),
        (MiscController.mna, {}, _raises(MethodNotAllowedError, allow=["POST", "PUT"])),
        (MiscController.teapot, {}, _raises(ApiError, status=418, code="client_fixture_unmapped")),
    ]


def _assert(condition: bool) -> None:
    assert condition


def _stream_cases() -> list[tuple[Any, dict[str, Any], list[Any]]]:
    return [
        (StreamController.ticks, {"count": 3}, [Tick(0), Tick(1), Tick(2)]),
    ]


def _run(api: SyncApiClient) -> set[Any]:
    covered: set[Any] = set()
    for handler, params, check in _cases():
        covered.add(handler)
        call_params = dict(params)
        route = call_params.pop("route", None)
        try:
            outcome = api.call(handler, route=route, **call_params)
        except (
            ApiError,
            ExtractorError,
            ConflictError,
            MethodNotAllowedError,
            UserNotFound,
            QuotaExceeded,
        ) as exc:
            outcome = exc
        check(outcome)
    for handler, params, expected in _stream_cases():
        covered.add(handler)
        assert list(api.call(handler, **params)) == expected
    covered.add(StreamController.events)
    assert [e.data for e in api.call(StreamController.events, count=2)] == ["hello-0", "hello-1"]
    return covered


def _every_route_handler(app: Any) -> set[Any]:
    return {ch.handler_fn for ch in app._handlers.values()}


def test_every_route_of_the_app_is_called_and_decoded() -> None:
    app = build_app()
    with ApiClient.sync_in_process(app) as api:
        covered = _run(api)
    missing = [fn.__qualname__ for fn in _every_route_handler(app) - {_unwrap(h) for h in covered}]
    assert missing == [], f"routes without a client case: {missing}"


def _unwrap(handler: Any) -> Any:
    return getattr(handler, "__func__", handler)


def test_the_client_needs_neither_pydantic_nor_a_started_app(
    monkeypatch: pytest.MonkeyPatch, _preload_lauren: None
) -> None:
    monkeypatch.setitem(sys.modules, "pydantic", None)  # type: ignore[arg-type]
    monkeypatch.setattr(lauren.streaming, "_PYDANTIC_AVAILABLE", False)
    app = build_app()
    assert not app._started
    plan = get_route_plan(app, UserController.get_user)  # plans exist before startup
    assert plan.path_template == "/users/{id}"
    with ApiClient.sync_in_process(app) as api:
        assert _run(api)


async def test_two_clients_for_two_apps_in_one_process_agree() -> None:
    async with ApiClient.in_process(build_app()) as left, ApiClient.in_process(build_app()) as right:
        first, second = (
            await left.call(UserController.get_user, id=1),
            await right.call(UserController.get_user, id=1),
        )
    assert first == second == UserOut(1, "user-1", datetime.date(2020, 1, 2))
