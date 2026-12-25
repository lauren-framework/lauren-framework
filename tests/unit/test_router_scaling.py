"""Finding a route takes the same work in an app with ten routes and in one with a thousand."""

from __future__ import annotations

import contextlib
import functools
import sys
from collections.abc import Callable
from typing import Any

import pytest

from lauren._routing import Router
from lauren.exceptions import HTTPError


def _bytecodes(call: Callable[[], object]) -> int:
    """How many bytecode instructions ``call()`` executes: a number no other load on the machine changes.

    Counts the second call: the first one of a process also fills caches, and Python 3.12
    reports instructions only after a frame has asked for them once.
    """
    count = 0

    def trace(frame: Any, event: str, arg: object) -> Any:
        nonlocal count
        frame.f_trace_opcodes = True
        count += event == "opcode"
        return trace

    previous = sys.gettrace()
    try:
        for _ in range(2):
            count = 0
            sys.settrace(trace)
            with contextlib.suppress(HTTPError):
                call()
            sys.settrace(None)
    finally:
        sys.settrace(previous)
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
