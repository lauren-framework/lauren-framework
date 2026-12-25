"""Unit tests for :meth:`lauren.types.Request.reset` pool-reuse hygiene.

:class:`~lauren._arena.RequestArena` pools and reuses
:class:`~lauren.types.Request` instances. ``reset`` must therefore guarantee
that *no* attribute from the previous request — canonical or user-attached —
survives onto the next one, otherwise an unrelated request served by the same
pooled object could observe stale data (a silent cross-request data leak).
"""

from __future__ import annotations

import threading
from concurrent.futures import ThreadPoolExecutor
from types import MappingProxyType
from typing import Any

import pytest

from lauren.types import AppState, ClientInfo, Headers, Request, ServerInfo

#: Every attribute ``Request.__init__`` / ``reset`` sets; the others have a class-level default. Written
#: as an explicit literal so that adding a field to ``__init__`` without also setting it in ``reset``
#: fails ``test_reset_attribute_set_is_exact`` below.
_EXPECTED_RESET_ATTRS = frozenset(
    {
        "_method",
        "_path",
        "_raw_query_string",
        "_headers",
        "_path_params",
        "_client",
        "_server",
        "_receive",
        "_app_state",
        "_max_body_size",
        "_scheme",
        "_root_path",
        "_urls",
    }
)


async def _noop_receive() -> dict[str, Any]:
    return {"type": "http.request", "body": b"", "more_body": False}


def _reset_kwargs(path: str = "/second") -> dict[str, Any]:
    return {
        "method": "POST",
        "path": path,
        "raw_query_string": b"x=1",
        "headers": Headers([("x", "y")]),
        "client": ClientInfo("10.0.0.1", 80),
        "server": ServerInfo("example.com", 443),
        "receive": _noop_receive,
        "app_state": AppState(),
        "max_body_size": 1024,
    }


def _make_request(path: str = "/first") -> Request:
    return Request(
        method="GET",
        path=path,
        raw_query_string=b"a=1",
        headers=Headers([("cookie", "session=abc")]),
        client=ClientInfo(None, None),
        server=ServerInfo(None, None),
        receive=_noop_receive,
        app_state=AppState(),
        max_body_size=1_048_576,
    )


class TestResetClearsArbitraryAttributes:
    """The core invariant: user/extension attributes never survive a reset."""

    def test_reset_clears_arbitrary_attributes(self) -> None:
        req = _make_request()
        setattr(req, "custom", 1)
        setattr(req, "_private_cache", {"x": 1})
        req.reset(**_reset_kwargs())
        assert not hasattr(req, "custom")
        assert not hasattr(req, "_private_cache")

    def test_reset_clears_upload_cache(self) -> None:
        # The multipart parse cache the UploadFile extractor stashes.
        req = _make_request()
        setattr(req, "__lauren_upload_cache__", {"file": []})
        req.reset(**_reset_kwargs())
        assert not hasattr(req, "__lauren_upload_cache__")

    def test_reset_clears_any_dunder_ish_extension_attribute(self) -> None:
        req = _make_request()
        setattr(req, "__lauren_future_cache__", object())
        req.reset(**_reset_kwargs())
        assert not hasattr(req, "__lauren_future_cache__")


class TestResetRepopulatesCanonicalFields:
    def test_reset_repopulates_canonical_fields(self) -> None:
        req = _make_request()
        req.reset(**_reset_kwargs("/second"))
        assert req.method == "POST"
        assert req.path == "/second"
        assert req.headers.raw() == [("x", "y")]
        assert req.path_params == {}
        # The query-params cache must reflect *this* request's raw string
        # (``x=1``), never the previous request's (``a=1``).
        assert req.query_params == {"x": ["1"]}
        assert req.cookies == {}
        assert req.state.asdict() == {}
        assert req.get_matched_route() is None
        assert req.get_handler_class() is None
        assert req.get_route_handler_func() is None
        assert req.get_route_template() is None
        assert req._body is None
        assert req._body_consumed is False

    def test_reset_replaces_the_url_model(self) -> None:
        req = Request(
            method="GET",
            path="/first",
            scheme="https",
            root_path="/api",
            authority="proxy.example.com:8443",
            urls=object(),
        )
        req.reset(**_reset_kwargs())
        assert (req.scheme, req.root_path, req.host, req.port) == ("http", "", "example.com", 443)
        assert req._urls is None

    def test_reset_installs_fresh_state_instance(self) -> None:
        req = _make_request()
        old_state = req.state
        req.reset(**_reset_kwargs())
        assert req.state is not old_state
        assert req.state.asdict() == {}

    def test_reset_attribute_set_is_exact(self) -> None:
        """A field added to ``__init__`` but not ``reset`` fails this test."""
        req = _make_request()
        req.reset(**_reset_kwargs())
        assert set(req.__dict__) == _EXPECTED_RESET_ATTRS
        assert set(_make_request().__dict__) == _EXPECTED_RESET_ATTRS

    def test_only_immutable_defaults_are_shared_between_requests(self) -> None:
        """``reset`` relies on class-level defaults, which no request may be able to change."""
        for name, value in vars(Request).items():
            if name in Request.__annotations__:
                assert value is None or isinstance(value, (bool, MappingProxyType)), name

    def test_threads_that_ask_for_the_state_at_once_get_the_same_one(self) -> None:
        for _ in range(50):
            req, start = _make_request(), threading.Barrier(4)

            def ask(req: Request = req, start: threading.Barrier = start) -> int:
                start.wait()
                return id(req.state)

            with ThreadPoolExecutor(4) as pool:
                asked = [pool.submit(ask) for _ in range(4)]
                assert {future.result() for future in asked} == {id(req.state)}

    def test_reset_allocates_fresh_path_params(self) -> None:
        """A retained reference to ``path_params`` is not mutated by reset."""
        req = _make_request()
        held = req.path_params
        held["user_id"] = "42"
        req.reset(**_reset_kwargs())
        assert req.path_params is not held
        assert held == {"user_id": "42"}  # the retained dict is untouched
        assert req.path_params == {}


def test_reset_drops_host_params_without_mutating_a_retained_mapping() -> None:
    request = _make_request()
    request._host_params = MappingProxyType({"tenant": "first"})
    held = request.host_params

    request.reset(**_reset_kwargs())

    assert request.host_params == {}
    assert request.host_params is not held
    assert held == {"tenant": "first"}


def test_default_host_params_cannot_be_mutated_across_requests() -> None:
    first, second = _make_request(), _make_request()

    with pytest.raises(TypeError):
        first.host_params["tenant"] = "first"  # type: ignore[index]

    assert second.host_params == {}
