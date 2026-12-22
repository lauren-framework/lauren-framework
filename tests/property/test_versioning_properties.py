"""Property tests: version selection agrees with a per-version model, whatever the client sends."""

from __future__ import annotations

from types import SimpleNamespace
from typing import Any

import pytest

pytest.importorskip("hypothesis")

from hypothesis import given, settings, strategies as st  # noqa: E402

from lauren import Versioning  # noqa: E402
from lauren._routing import Router  # noqa: E402
from lauren._versioning._model import is_version, natural_key  # noqa: E402
from lauren._versioning._runtime import VersionRuntime  # noqa: E402
from lauren.exceptions import HTTPError, MethodNotAllowedError, RouteNotFoundError  # noqa: E402
from lauren.types import Headers  # noqa: E402

VERSIONS = ("1", "2", "3")
TEMPLATES = ("/a", "/a/{x}", "/a/{y:int}", "/a/b", "/{*rest}")
METHODS = ("GET", "POST", "HEAD")
PATHS = ("/a", "/a/7", "/a/b", "/a/z", "/q/w")

routes = st.lists(
    st.tuples(st.sampled_from((*VERSIONS, None)), st.sampled_from(METHODS), st.sampled_from(TEMPLATES)),
    max_size=12,
    unique=True,
)


def _runtime(table: list[tuple[str | None, str, str]], default: str | None) -> VersionRuntime:
    router = Router()
    for v, method, template in table:
        router.add_route(method, template, lambda: None, version=v, version_tree=v is not None)
    runtime = VersionRuntime(Versioning.header("v", default=default, supported=VERSIONS), logger=None)
    runtime._router = router
    runtime.versions = runtime.known_versions()
    for v in runtime.versions:
        router.add_version(v)
    router.freeze()
    return runtime


def _expected(table: list[Any], v: str | None, method: str, path: str) -> Any:
    """The route a router holding only ``v``'s routes, then the neutral ones it lacks, would find."""
    router = Router()
    own = {(m, t) for w, m, t in table if w == v and v is not None}
    shapes = {(m, t.replace("{y:int}", "I").replace("{x}", "P")) for m, t in own}
    for m, t in own:
        router.add_route(m, t, lambda: None, version=v)
    for w, m, t in table:
        slot = (m, t.replace("{y:int}", "I").replace("{x}", "P"))
        if w is None and slot not in shapes and not (m == "HEAD" and ("GET", slot[1]) in shapes):
            router.add_route(m, t, lambda: None)
    router.freeze()
    try:
        entry, params = router.find(method, path)
    except (RouteNotFoundError, MethodNotAllowedError):
        return None
    return entry.version, entry.method, entry.path_template, params


@settings(max_examples=200, deadline=None)
@given(
    routes,
    st.sampled_from((*VERSIONS, "9", None)),
    st.sampled_from((None, "1")),
    st.sampled_from(METHODS),
    st.sampled_from(PATHS),
)
def test_selection_matches_a_router_per_version(
    table: list[Any], asked: str | None, default: str | None, method: str, path: str
) -> None:
    runtime = _runtime(table, default)
    request: Any = SimpleNamespace(
        method=method, headers=Headers([("v", asked)] if asked else []), _api_version=None
    )
    effective = asked if asked is not None else default
    wanted = _expected(table, effective if effective in VERSIONS else None, method, path)
    try:
        entry, params, _ = runtime.find(request, path)
    except HTTPError as exc:
        assert wanted is None
        assert exc.status_code in (400, 404, 405)
        if exc.detail.get("reason") == "unsupported_version":
            assert exc.detail["supported"]
    else:
        assert (entry.version, entry.method, entry.path_template, params) == wanted
        assert request._api_version == (effective if effective in VERSIONS else None)


@settings(max_examples=300, deadline=None)
@given(st.text(max_size=80) | st.text(alphabet='application/json;version="=1,q.\\ ', max_size=80))
def test_accept_parsing_never_raises(header: str) -> None:
    request: Any = SimpleNamespace(headers=Headers([("accept", header)]))
    for strategy in (
        Versioning.media_type(),
        Versioning.vendor_media_type("application/vnd.a.v{version}+json"),
    ):
        found = strategy.strategies[0].candidates(request)
        assert all(isinstance(v, str) and v for v in found) and len(found) <= 8


@given(st.permutations(["application/json", "version=2", "q=0.5", "charset=utf-8"][1:]))
def test_parameter_order_does_not_matter(parameters: list[str]) -> None:
    request: Any = SimpleNamespace(headers=Headers([("accept", ";".join(["application/json", *parameters]))]))
    assert Versioning.media_type().strategies[0].candidates(request) == ("2",)


@given(
    st.lists(
        st.from_regex(r"[A-Za-z0-9]([A-Za-z0-9.]{0,6}[A-Za-z0-9])?", fullmatch=True).filter(is_version),
        max_size=8,
    )
)
def test_the_natural_order_is_total(versions: list[str]) -> None:
    ordered = sorted(versions, key=natural_key)
    assert sorted(reversed(ordered), key=natural_key) == sorted(ordered, key=natural_key)
    assert sorted(map(str, range(12)), key=natural_key) == [str(i) for i in range(12)]


def test_versions_of_equal_number_still_have_one_order() -> None:
    assert sorted(["00", "0"], key=natural_key) == sorted(["0", "00"], key=natural_key) == ["0", "00"]
