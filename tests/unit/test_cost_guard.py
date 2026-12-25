"""Deterministic cost limits: modules loaded by ``import lauren``, Python calls per request.

Neither number depends on how fast or busy the machine is, so unlike a time limit they can fail a build.

How the limits were set: Python 3.11 to 3.15 on Linux, each with the oldest and the newest anyio and with pydantic,
msgspec and orjson installed, 15 environments. ``import lauren`` loaded 115 of its own modules in all of them. Calls
inside ``lauren`` differed by at most 9 per route, and each limit is the largest count plus 10 to 15 %.
What the standard library and anyio do varies more and is not ours, so it gets a wider limit or none.

A change that exceeds a limit either does something on every request that could be done at startup, or is worth its
cost: then raise the limit in the same pull request.
"""

from __future__ import annotations

import json
import subprocess
import sys

import pytest

#: 115 in every environment measured.
MAX_LAUREN_MODULES = 127
#: 140 to 153 measured, not counting what the interpreter itself loads. Windows and macOS have other asyncio modules.
MAX_STDLIB_MODULES = 190
#: anyio and what it needs, depending on its version.
THIRD_PARTY = {"anyio", "exceptiongroup", "idna", "sniffio", "typing_extensions"}

#: Route -> most Python calls per request (in ``lauren``, elsewhere). The largest counts measured are in the comments.
#: The other calls of a stream are the event loop's and anyio's.
MAX_CALLS = {
    "plain": (66, 20),  # 59, 9
    "item": (96, 30),  # 86, 19
    "create": (92, 27),  # 79, 16 on 3.11 and 3.13; 3 more in lauren are allowed for the other versions
    "guarded": (73, 22),  # 65, 11
    "stream": (130, None),  # 113
}

IMPORTS = """
import json, sys
before = set(sys.modules)
import lauren
print(json.dumps(sorted(set(sys.modules) - before)))
"""

REQUESTS = '''
import asyncio, gc, json, os, sys
from dataclasses import dataclass

import lauren
from lauren import (
    Json, LaurenFactory, StreamingResponse, controller, get, injectable, middleware, module, post, use_guards,
    use_middlewares,
)

PACKAGE = os.path.dirname(lauren.__file__) + os.sep

@dataclass
class Item:
    name: str
    price: float

@injectable()
class Service:
    def find(self, number: int) -> dict:
        return {"id": number}

@injectable()
class Guard:
    async def can_activate(self, ctx) -> bool:
        return True

@middleware()
class Passthrough:
    async def dispatch(self, request, call_next):
        return await call_next(request)

@controller("/r")
class Routes:
    def __init__(self, service: Service) -> None:
        self.service = service

    @get("/plain")
    async def plain(self) -> dict:
        return {"ok": True}

    @get("/items/{number}")
    async def item(self, number: int, full: bool = False) -> dict:
        return self.service.find(number)

    @post("/items")
    async def create(self, item: Json[Item]) -> dict:
        return {"name": item.name}

    @get("/guarded")
    @use_guards(Guard)
    @use_middlewares(Passthrough)
    async def guarded(self) -> dict:
        return {"ok": True}

    @get("/stream")
    async def stream(self) -> StreamingResponse[str]:
        for part in "abc":
            yield part

@module(controllers=[Routes], providers=[Service, Guard, Passthrough])
class App: ...

async def request(app, method, path, body=b""):
    """One ASGI request; returns the Python calls ``(in lauren, elsewhere)`` it made."""
    path, _, query = path.partition("?")
    messages = [{"type": "http.request", "body": body, "more_body": False}]
    status = []

    async def receive():
        if messages:
            return messages.pop()
        await asyncio.Event().wait()

    async def send(message):
        status.append(message.get("status"))

    headers = [(b"host", b"test")]
    if body:
        headers += [(b"content-type", b"application/json"), (b"content-length", str(len(body)).encode())]
    scope = {
        "type": "http", "asgi": {"version": "3.0", "spec_version": "2.3"}, "http_version": "1.1",
        "method": method, "scheme": "http", "path": path, "raw_path": path.encode(),
        "query_string": query.encode(), "root_path": "", "headers": headers,
        "client": ("127.0.0.1", 1), "server": ("127.0.0.1", 80),
    }
    calls = [0, 0]

    def count(frame, event, arg):
        if event == "call":
            calls[not frame.f_code.co_filename.startswith(PACKAGE)] += 1

    sys.setprofile(count)
    try:
        await app(scope, receive, send)
    finally:
        sys.setprofile(None)
    assert status[0] in (200, 201), status
    return calls

async def main():
    app = LaurenFactory.create(App)
    await app.startup()
    gc.disable()  # a finalizer would be counted too
    counts = {}
    for name, *args in (
        ("plain", "GET", "/r/plain"),
        ("item", "GET", "/r/items/7?full=1"),
        ("create", "POST", "/r/items", b'{"name": "x", "price": 1.5}'),
        ("guarded", "GET", "/r/guarded"),
        ("stream", "GET", "/r/stream"),
    ):
        # The first requests fill caches; afterwards every repetition makes the same calls.
        counts[name] = [await request(app, *args) for _ in range(6)]
    await app.shutdown()
    print(json.dumps(counts))

asyncio.run(main())
'''


def _run(code: str) -> str:
    result = subprocess.run([sys.executable, "-c", code], capture_output=True, text=True, timeout=600)
    assert result.returncode == 0, result.stderr
    return result.stdout.splitlines()[-1]


def test_import_lauren_loads_a_bounded_number_of_modules():
    loaded = json.loads(_run(IMPORTS))
    by_package: dict[str, list[str]] = {}
    for name in loaded:
        by_package.setdefault(name.split(".")[0], []).append(name)
    own = by_package.pop("lauren")
    assert len(own) <= MAX_LAUREN_MODULES, own
    stdlib = [m for package, names in by_package.items() if package in sys.stdlib_module_names for m in names]
    assert len(stdlib) <= MAX_STDLIB_MODULES, stdlib
    # Private top-level modules are the interpreter's: 3.15 has some that ``stdlib_module_names`` leaves out.
    others = {
        package for package in by_package if package not in sys.stdlib_module_names and package[0] != "_"
    }
    assert others <= THIRD_PARTY


@pytest.fixture(scope="module")
def calls_per_request() -> dict[str, list[list[int]]]:
    counts: dict[str, list[list[int]]] = json.loads(_run(REQUESTS))
    return counts


@pytest.mark.parametrize("route", MAX_CALLS)
def test_a_request_makes_a_bounded_number_of_python_calls(route, calls_per_request):
    samples = calls_per_request[route]
    in_lauren, elsewhere = (min(column) for column in zip(*samples))
    most_in_lauren, most_elsewhere = MAX_CALLS[route]
    assert in_lauren <= most_in_lauren, samples
    assert most_elsewhere is None or elsewhere <= most_elsewhere, samples
