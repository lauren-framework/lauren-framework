"""Finding a mount: the same one as when each was tried in turn, for the work of one."""

from __future__ import annotations

import asyncio
import contextlib
import random
import sys
from typing import Any

import pytest

from lauren import LaurenFactory, module


@module()
class _Root: ...


class _Sub:
    """An ASGI app that records the scopes it gets."""

    def __init__(self, seen: list[tuple[Any, dict[str, Any]]]) -> None:
        self._seen = seen

    async def __call__(self, scope: dict[str, Any], receive: Any, send: Any) -> None:
        self._seen.append((self, scope))


def _try_each(mounts: list[tuple[str, Any]], path: str) -> tuple[Any, str, str] | None:
    """How Lauren up to 1.16 chose: the longest prefix first, among equal ones the first mounted."""
    for prefix, app in sorted(mounts, key=lambda mount: len(mount[0]), reverse=True):
        if path == prefix or path.startswith(prefix + "/"):
            return app, path[len(prefix) :] or "/", prefix
    return None


async def _receive() -> dict[str, Any]:
    return {"type": "http.disconnect"}


async def _send(message: dict[str, Any]) -> None: ...


def _scope(path: str, kind: str = "http", root_path: str = "") -> dict[str, Any]:
    return {
        "type": kind,
        "method": "GET",
        "path": path,
        "raw_path": path.encode("utf-8"),
        "root_path": root_path,
        "query_string": b"",
        "headers": [],
        "subprotocols": [],
    }


def _call(app: Any, scope: dict[str, Any]) -> None:
    coroutine = app(scope, _receive, _send)
    with contextlib.suppress(Exception):
        asyncio.run(coroutine)


PIECES = ("a", "b", "ab", "a b", "é", "a%2Fb", "", ".", "A")


def _random_path(rng: random.Random) -> str:
    return "".join("/" + rng.choice(PIECES) for _ in range(rng.randint(0, 4)))


@pytest.mark.parametrize("seed", range(40))
def test_the_same_mount_is_chosen_as_when_each_is_tried(seed: int) -> None:
    rng = random.Random(seed)
    seen: list[tuple[Any, dict[str, Any]]] = []
    app = LaurenFactory.create(_Root, root_path=rng.choice(["", "", "/a", "/proxy"]))
    mounts: list[tuple[str, Any]] = []
    # Mounts come in between requests as well, and the same path may be mounted twice.
    for _ in range(rng.choice([1, 2, 5, 12])):
        sub = _Sub(seen)
        path = _random_path(rng) + rng.choice(["", "/"])
        path = rng.choice([path, path.lstrip("/")]) or "/"
        app.mount(path, sub, lifespan=False)
        mounts.append((("" if path.startswith("/") else "/") + path, sub))
        mounts[-1] = (mounts[-1][0].rstrip("/"), sub)
        assert app.mounts == sorted(mounts, key=lambda mount: len(mount[0]), reverse=True)
        for _ in range(25):
            path = rng.choice([_random_path(rng), rng.choice(mounts)[0] + _random_path(rng), "*", "a"])
            path += rng.choice(["", "", "/", "//", "x"])
            scope = _scope(path, rng.choice(["http", "websocket"]), rng.choice(["", "", "/outer", "/a"]))
            relative, public_root = app._split_root(scope)
            expected = _try_each(mounts, relative)
            seen.clear()
            _call(app, dict(scope))
            if expected is None:
                assert seen == [], path
                continue
            ((chosen, child),) = seen
            assert chosen is expected[0], path
            root = scope["root_path"]
            own_root = public_root[len(root) :] if public_root.startswith(root) else public_root
            assert child == scope | {"path": expected[1], "root_path": root + own_root + expected[2]}


def _bytecodes(app: Any, scope: dict[str, Any]) -> int:
    """Bytecode instructions of the entry point's own frame: no load on the machine changes it."""
    entry = type(app).__call__.__code__
    count = 0

    def trace(frame: Any, event: str, arg: object) -> Any:
        nonlocal count
        if frame.f_code is not entry:
            return None
        frame.f_trace_opcodes = True
        count += event == "opcode"
        return trace

    async def run() -> None:
        nonlocal count
        previous = sys.gettrace()
        for _ in range(2):  # Python 3.12 reports instructions only after a frame has asked once
            count = 0
            sys.settrace(trace)
            try:
                await app(dict(scope), _receive, _send)
            finally:
                sys.settrace(previous)

    asyncio.run(run())
    return count


@pytest.mark.parametrize("path", ["/api/users/7", "/m0", "/m0/x/y/z", "/m-none/x", "/"])
def test_the_work_does_not_depend_on_the_number_of_mounts(path: str) -> None:
    counts = []
    for number in (1, 10, 90):
        app = LaurenFactory.create(_Root)
        for index in range(number):
            app.mount(f"/m{index}", _Sub([]), lifespan=False)
        counts.append(_bytecodes(app, _scope(path)))
    # Longer prefixes (``/m10``) may cost one more step, whatever their number.
    assert max(counts) - counts[0] <= 40, counts


def test_a_path_of_slashes_costs_no_more_than_the_longest_mount() -> None:
    app = LaurenFactory.create(_Root)
    app.mount("/a/b", _Sub([]), lifespan=False)
    short, long = (_bytecodes(app, _scope("/" * size)) for size in (10, 50_000))
    assert long == short
