"""Deterministic cost limits: modules loaded by ``import lauren``, Python calls per request and per route at startup.

None of these numbers depends on how fast or busy the machine is, so unlike a time limit they can fail a build.

How the limits were set: Python 3.11 to 3.15 on Linux, each with the oldest and the newest anyio and with pydantic,
msgspec and orjson installed, 15 environments. The limits per request were lowered later, to 3 to 5 calls above the
largest count on 3.11 to 3.14: the counts differ by at most 3 between versions (9 for a stream).
What the standard library and anyio do varies more and is not ours, so it gets a wider limit or none.

A change that exceeds a limit either does something on every request that could be done at startup, or is worth its
cost: then raise the limit in the same pull request.

``LaurenFactory.create`` is measured by building the same app with 20, 60 and 100 routes. What one more route costs
has a limit, and it has to stay the same: a check that walks all providers or routes for every route makes it grow.
"""

from __future__ import annotations

import json
import subprocess
import sys

import pytest

#: 129 in every environment measured.
MAX_LAUREN_MODULES = 131
#: 140 to 153 measured, not counting what the interpreter itself loads. Windows and macOS have other asyncio modules.
MAX_STDLIB_MODULES = 190
#: anyio and what it needs, depending on its version.
THIRD_PARTY = {"anyio", "exceptiongroup", "idna", "sniffio", "typing_extensions"}

#: Route -> most Python calls per request (in ``lauren``, elsewhere). The largest counts measured are in the comments.
#: The other calls of a stream are the event loop's and anyio's.
MAX_CALLS = {
    "plain": (50, 10),  # 47, 7
    "item": (75, 13),  # 72, 10
    "create": (66, 16),  # 63, 13
    "guarded": (58, 12),  # 55, 9; ``request.state`` is made for the middleware
    "stream": (126, None),  # 117; 123 on 3.11
}

#: Python calls in ``lauren`` that one more route costs ``LaurenFactory.create``, its share of a controller, a guard,
#: a module and two models and its part of the OpenAPI document included: 411 to 437 measured on 3.11 to 3.14,
#: about 8 of them to find where a parameter can have a tuple in it (``lauren._schema._received``).
#: 8 of them compile the check that ``stdlib_models="warn"``, the default, uses for JSON bodies.
MAX_CALLS_PER_ROUTE = 441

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


#: Every five routes are a controller with its own guard, service, module and two models.
CREATE = """
import gc, json, os, sys
from dataclasses import dataclass

import lauren
from lauren import LaurenFactory, controller, delete, get, injectable, module, post, put, use_guards

PACKAGE = os.path.dirname(lauren.__file__) + os.sep

@injectable()
class Database: ...

@module(providers=[Database], exports=[Database])
class Shared: ...

def feature(number):
    @dataclass
    class Item:
        name: str
        tags: list[str]

    @dataclass
    class Stored:
        id: int
        item: Item

    @injectable()
    class Service:
        def __init__(self, database: Database) -> None: ...

    @injectable()
    class Guard:
        async def can_activate(self, ctx) -> bool:
            return True

    @use_guards(Guard)
    @controller(f"/items{number}", tags=[f"items{number}"])
    class Items:
        def __init__(self, service: Service) -> None: ...
        @get("/")
        async def index(self, limit: int = 10, search: str = "") -> list[Stored]: ...
        @get("/{id}")
        async def one(self, id: int) -> Stored: ...
        @post("/")
        async def create(self, item: Item) -> Stored: ...
        @put("/{id}")
        async def change(self, id: int, item: Item) -> Stored: ...
        @delete("/{id}")
        async def remove(self, id: int) -> None: ...

    Item.__qualname__ = Item.__name__ = f"Item{number}"
    Stored.__qualname__ = Stored.__name__ = f"Stored{number}"
    Items.__qualname__ = Items.__name__ = f"Items{number}"

    @module(controllers=[Items], providers=[Service, Guard], imports=[Shared])
    class Feature: ...

    return Feature

def cost(routes):
    'Calls and executed lines in lauren while an app with that many routes is created.'
    @module(imports=[feature(number) for number in range(routes // 5)])
    class App: ...

    counts = {"call": 0, "line": 0}

    def count(frame, event, arg):
        if not frame.f_code.co_filename.startswith(PACKAGE):
            return None
        if event in counts:
            counts[event] += 1
        return count

    sys.settrace(count)
    try:
        LaurenFactory.create(App, openapi_url="/openapi.json")
    finally:
        sys.settrace(None)
    return counts

gc.disable()
cost(5)  # fills the caches of the process
print(json.dumps([cost(routes) for routes in (20, 60, 100)]))
"""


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


@pytest.fixture(scope="module")
def cost_of_40_routes() -> list[dict[str, int]]:
    """What routes 21 to 60 and routes 61 to 100 cost ``LaurenFactory.create``: calls and lines."""
    counts: list[dict[str, int]] = json.loads(_run(CREATE))
    return [{event: more[event] - less[event] for event in less} for less, more in zip(counts, counts[1:])]


def test_a_route_costs_a_bounded_number_of_python_calls_at_startup(cost_of_40_routes):
    assert cost_of_40_routes[0]["call"] / 40 <= MAX_CALLS_PER_ROUTE


@pytest.mark.parametrize("event", ["call", "line"])
def test_a_route_costs_the_same_in_a_large_app(event, cost_of_40_routes):
    first, second = (cost[event] for cost in cost_of_40_routes)
    # Equal in every environment measured. Walking all providers once per controller already adds 0.4 % of the lines.
    assert second <= first * 1.002, cost_of_40_routes
