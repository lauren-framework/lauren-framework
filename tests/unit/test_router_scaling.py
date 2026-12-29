"""Finding a route takes the same work in an app with ten routes and in one with a thousand."""

from __future__ import annotations

import contextlib
import functools
import gc
import sys
from collections.abc import Callable
from types import SimpleNamespace
from typing import Any

import pytest

from lauren import Versioning
from lauren._routing import Router
from lauren._versioning import _runtime
from lauren._versioning._runtime import VersionRuntime
from lauren.exceptions import HTTPError
from lauren.types import Headers


def _bytecodes(call: Callable[[], object]) -> int:
    """How many bytecode instructions ``call()`` executes: a number no other load on the machine changes.

    Counts the second call: the first one of a process also fills caches, and Python 3.12
    reports instructions only after a frame has asked for them once. The garbage collector must not
    run meanwhile: the weak references to what other tests left behind call back into Python code.
    """
    count = 0

    def trace(frame: Any, event: str, arg: object) -> Any:
        nonlocal count
        frame.f_trace_opcodes = True
        count += event == "opcode"
        return trace

    previous, collecting = sys.gettrace(), gc.isenabled()
    gc.disable()
    try:
        for _ in range(2):
            count = 0
            sys.settrace(trace)
            with contextlib.suppress(HTTPError):
                call()
            sys.settrace(None)
    finally:
        sys.settrace(previous)
        if collecting:
            gc.enable()
    return count


def _handler() -> None: ...


@functools.cache
def _paths(resources: int) -> Router:
    router = Router()
    for i in range(resources):
        for method, path in (
            ("GET", ""),
            ("POST", ""),
            ("GET", "/{id}"),
            ("DELETE", "/{id:int}"),
            ("GET", "/{a}/b/{b}/c/{c}"),
        ):
            router.add_route(method, f"/api/r{i}{path}", _handler)
    router.freeze()
    return router


@functools.cache
def _hosts(hosts: int, pattern: str) -> Router:
    router = Router()
    for i in range(hosts):
        router.add_route("GET", "/x/{id}", _handler, host=pattern.format(i))
    router.freeze()
    return router


@pytest.mark.parametrize(
    ("method", "path"),
    [
        ("GET", "/api/r1"),
        ("GET", "/api/r1/7"),
        ("GET", "/api/r1/1/b/2/c/3"),
        ("GET", "/api/r1/7/nothing"),
        ("GET", "/nothing"),
        ("PUT", "/api/r1"),
        ("PUT", "/api/r1/7"),
    ],
    ids=["static", "one parameter", "three parameters", "miss", "miss at the root", "405", "405 parameter"],
)
def test_a_lookup_takes_the_same_work_for_10_and_1000_routes(method: str, path: str) -> None:
    small, large = (_bytecodes(lambda: router.find(method, path)) for router in (_paths(2), _paths(200)))

    assert 0 < small == large


@pytest.mark.parametrize(
    "pattern", ["h{}.example.com", "{{tenant}}.h{}.example.com"], ids=["exact", "parameter"]
)
@pytest.mark.parametrize("host", ["h1.example.com", "acme.h1.example.com", "a.b.example.com", "other.org"])
def test_a_lookup_takes_the_same_work_for_10_and_1000_hosts(pattern: str, host: str) -> None:
    small, large = (
        _bytecodes(lambda: router.find_host("GET", "/x/7", host))
        for router in (_hosts(10, pattern), _hosts(1000, pattern))
    )

    assert 0 < small == large


@functools.cache
def _versions(count: int) -> VersionRuntime:
    names = tuple(str(i) for i in range(1, count + 1))
    router = Router()
    for name in names:
        for method, path in (("GET", "/users"), ("GET", "/users/{id:int}"), ("GET", f"/only{name}")):
            router.add_route(method, path, _handler, version=name, version_tree=True)
    router.add_route("GET", "/ping", _handler)
    runtime = VersionRuntime(Versioning.header("v", supported=names), logger=None)
    runtime._router, runtime.versions = router, names
    router.freeze()
    return runtime


def _refusal(runtime: VersionRuntime, method: str, path: str, asked: str | None) -> HTTPError:
    request: Any = SimpleNamespace(
        method=method, headers=Headers([("v", asked)] if asked else []), _api_version=None
    )
    with pytest.raises(HTTPError) as caught:
        runtime.find(request, path)
    return caught.value


@pytest.mark.parametrize(
    ("method", "path", "asked", "status"),
    [
        ("GET", "/nothing", "1", 404),
        ("GET", "/users/x", "1", 404),
        ("GET", "/nothing", None, 404),
        ("GET", "/users/7", "unknown", 400),
        ("GET", "/users", None, 400),
        ("DELETE", "/users/7", "1", 405),
        ("DELETE", "/ping", None, 405),
        ("OPTIONS", "/users/7", None, 405),
    ],
)
def test_a_refusal_takes_the_same_work_for_2_and_50_versions(
    method: str, path: str, asked: str | None, status: int
) -> None:
    few, many = _versions(2), _versions(50)
    # The first refusal at a route works out which versions have it, and remembers.
    assert _refusal(few, method, path, asked).status_code == status
    assert _refusal(many, method, path, asked).status_code == status

    def work(runtime: VersionRuntime) -> int:
        request: Any = SimpleNamespace(
            method=method, headers=Headers([("v", asked)] if asked else []), _api_version=None
        )
        return _bytecodes(lambda: runtime.find(request, path))

    assert 0 < work(few) == work(many)


def test_remembered_refusals_are_bounded(monkeypatch: pytest.MonkeyPatch) -> None:
    monkeypatch.setattr(_runtime, "_MAX_SERVED", 1)
    runtime = _versions.__wrapped__(3)
    for _ in range(2):
        assert _refusal(runtime, "GET", "/users", None).detail["supported"] == ["1", "2", "3"]
        assert _refusal(runtime, "GET", "/only2", "1").detail["supported"] == ["2"]
        assert _refusal(runtime, "GET", "/nothing", "1").status_code == 404
    assert len(runtime._served_at) == 1


def test_a_changed_error_detail_does_not_reach_the_next_refusal() -> None:
    runtime = _versions.__wrapped__(3)
    _refusal(runtime, "GET", "/users", None).detail["supported"].clear()
    assert _refusal(runtime, "GET", "/users", None).detail["supported"] == ["1", "2", "3"]
