"""CPU time ``LaurenFactory.create`` takes for apps of 10, 100 and 1000 routes.

Every five routes are a controller with a service, two Pydantic models and a guard, in a module of its own; the
OpenAPI document is built too. Run it on an idle machine:

    python benches/startup.py                 # 10, 100 and 1000 routes
    python benches/startup.py 100 --repeat 20

To compare two checkouts, alternate runs with ``PYTHONPATH`` pointing at each. The calls it takes, which do not depend
on the machine, are limited by ``tests/unit/test_cost_guard.py``.
"""

from __future__ import annotations

import argparse
import gc
import statistics
import sys
import time
import types

from lauren import LaurenFactory

ROUTES_PER_CONTROLLER = 5

HEAD = """
from pydantic import BaseModel
from lauren import Json, Path, Query, controller, delete, get, injectable, module, post, put, use_guards

@injectable()
class Guard:
    async def can_activate(self, ctx) -> bool:
        return True

@injectable()
class Database: ...

@module(providers=[Database, Guard], exports=[Database, Guard])
class Shared: ...
"""

FEATURE = """
class In{i}(BaseModel):
    name: str
    age: int
    tags: list[str] = []

class Out{i}(BaseModel):
    id: int
    name: str
    child: In{i}

@injectable()
class Service{i}:
    def __init__(self, database: Database) -> None: ...

@use_guards(Guard)
@controller("/r{i}", tags=["t{i}"])
class Controller{i}:
    def __init__(self, service: Service{i}) -> None: ...
    @get("/")
    async def index(self, limit: Query[int] = 10, q: Query[str] = "") -> list[Out{i}]: ...
    @get("/{{id}}")
    async def one(self, id: Path[int]) -> Out{i}: ...
    @post("/")
    async def add(self, body: Json[In{i}]) -> Out{i}: ...
    @put("/{{id}}")
    async def change(self, id: Path[int], body: Json[In{i}]) -> Out{i}: ...
    @delete("/{{id}}")
    async def remove(self, id: Path[int]) -> None: ...

@module(controllers=[Controller{i}], providers=[Service{i}], imports=[Shared])
class Module{i}: ...
"""


def root_module(routes: int) -> type:
    """New classes each time: a second app from the same classes would find some work done."""
    numbers = range(routes // ROUTES_PER_CONTROLLER)
    imports = ", ".join(f"Module{i}" for i in numbers)
    source = HEAD + "".join(FEATURE.format(i=i) for i in numbers)
    source += f"\n@module(imports=[{imports}])\nclass Root: ...\n"
    namespace = types.ModuleType("startup_app")
    sys.modules["startup_app"] = namespace
    exec(compile(source, "startup_app.py", "exec"), namespace.__dict__)  # noqa: S102
    root: type = namespace.__dict__["Root"]
    return root


def create_seconds(routes: int) -> float:
    root = root_module(routes)
    gc.collect()
    start = time.process_time()
    LaurenFactory.create(root, openapi_url="/openapi.json", docs_url="/docs")
    return time.process_time() - start


def main() -> None:
    parser = argparse.ArgumentParser(description="CPU time of LaurenFactory.create")
    parser.add_argument("routes", nargs="*", type=int, default=[10, 100, 1000])
    parser.add_argument("--repeat", type=int, default=5)
    args = parser.parse_args()
    create_seconds(ROUTES_PER_CONTROLLER)  # imports what the first app needs
    for routes in args.routes:
        times = [create_seconds(routes) * 1000 for _ in range(args.repeat)]
        print(
            f"{routes:5} routes: median {statistics.median(times):8.1f} ms, fastest {min(times):8.1f} ms, "
            f"{min(times) / routes:6.3f} ms per route"
        )


if __name__ == "__main__":
    main()
