"""What ``import lauren`` loads, and that everything it leaves out still behaves as if it were loaded.

Every check runs in a fresh interpreter: the test process has long since imported everything.
"""

from __future__ import annotations

import ast
import json
import subprocess
import sys
import textwrap
from pathlib import Path

import pytest

import lauren

PACKAGE = Path(lauren.__file__).parent

#: Subsystems an application opts into by importing one of their names.
OPTIONAL_SUBSYSTEMS = (
    "lauren._cache",
    "lauren._channels",
    "lauren._client",
    "lauren._commands._compile",
    "lauren._commands._meta",
    "lauren._config._module",
    "lauren._health",
    "lauren._pagination._page",
    "lauren._pagination._params",
    "lauren._plugins",
    "lauren._scheduling",
    "lauren._sessions._engine",
    "lauren._socketio",
    "lauren._staticfiles",
    "lauren._stores",
    "lauren._urls._signing",
    "lauren._versioning._strategies",
    "lauren._ws_runtime",
    "lauren.reflect",
    "lauren.testing",
    "lauren.websockets",
)
#: Standard-library packages only those subsystems (or ``lauren.__version__``) need.
HEAVY_STDLIB = (
    "argparse",
    "email.message",
    "gettext",
    "importlib.metadata",
    "importlib.resources",
    "tomllib",
    "zipfile",
    "zoneinfo",
)

MINIMAL_APP = """
import asyncio
import sys

from lauren import LaurenFactory, controller, get, module

@controller("/hello")
class Hello:
    @get("/{name}")
    async def greet(self, name: str) -> dict:
        return {"hello": name}

@module(controllers=[Hello])
class App:
    pass
"""

#: Starts ``app``, sends it ``requests`` and prints the modules imported while they were served.
SERVE = """
async def http(app, path, method="GET", headers=(), body=b""):
    sent = []
    done = asyncio.Event()
    messages = [{"type": "http.request", "body": body, "more_body": False}]

    async def receive():
        if messages:
            return messages.pop()
        await done.wait()
        return {"type": "http.disconnect"}

    async def send(message):
        sent.append(message)

    path, _, query = path.partition("?")
    await app(
        {
            "type": "http", "method": method, "path": path, "raw_path": path.encode(),
            "query_string": query.encode(), "headers": [(k.encode(), v.encode()) for k, v in headers],
            "client": ("127.0.0.1", 1), "server": ("test", 80), "scheme": "http",
            "http_version": "1.1", "root_path": "",
        },
        receive,
        send,
    )
    done.set()
    assert sent[0]["status"] < 300, sent
    return b"".join(m.get("body", b"") for m in sent[1:])

async def websocket(app, path, *frames):
    incoming = [
        {"type": "websocket.connect"},
        *({"type": "websocket.receive", "text": f} for f in frames),
        {"type": "websocket.disconnect", "code": 1000},
    ]
    sent = []

    async def receive():
        return incoming.pop(0)

    async def send(message):
        sent.append(message)

    await app(
        {
            "type": "websocket", "path": path, "raw_path": path.encode(), "query_string": b"",
            "headers": [], "client": ("127.0.0.1", 1), "server": ("test", 80), "scheme": "ws",
            "root_path": "", "subprotocols": [],
        },
        receive,
        send,
    )
    assert any(m["type"] == "websocket.send" for m in sent), sent

async def serve(app, requests):
    await app.startup()
    before = set(sys.modules)
    await requests(app)
    late = sorted(set(sys.modules) - before)
    await app.shutdown()
    return late
"""


def _run(code: str) -> str:
    result = subprocess.run(
        [sys.executable, "-c", textwrap.dedent(code)], capture_output=True, text=True, timeout=600
    )
    assert result.returncode == 0, result.stderr
    return result.stdout.strip()


def _loaded_of(code: str) -> list[str]:
    watched = (*OPTIONAL_SUBSYSTEMS, *HEAVY_STDLIB)
    # What the interpreter itself loaded (site, .pth files of editable installs) is not lauren's.
    # Blocking pydantic and msgspec gives a base install: pydantic imports ``zoneinfo`` itself.
    prologue = (
        "import sys\nsys.modules['pydantic'] = sys.modules['msgspec'] = None\npreloaded = set(sys.modules)\n"
    )
    epilogue = f"\nprint(*[m for m in {watched!r} if m in sys.modules and m not in preloaded])"
    return _run(prologue + textwrap.dedent(code) + epilogue).split()


# -- what stays unloaded ----------------------------------------------------------


def test_import_lauren_leaves_optional_subsystems_and_heavy_stdlib_alone():
    assert _loaded_of("import lauren") == []


def test_a_minimal_app_never_loads_them_either():
    """The cost is gone, not moved to ``create()``, startup or the first request."""
    code = MINIMAL_APP + SERVE
    code += "\nlate = asyncio.run(serve(LaurenFactory.create(App), lambda app: http(app, '/hello/x')))"
    assert _loaded_of(code + "\nassert late == [], late") == []


def test_what_an_app_uses_is_loaded_by_the_end_of_startup():
    late = _run(
        """
        import asyncio
        import sys
        from dataclasses import dataclass

        from lauren import (
            BackgroundTasks, CacheModule, ChannelsModule, Channels, EventBus, EventStream, Json,
            LaurenFactory, OffsetPagination, Page, ServerSentEvent, Session, SessionConfig,
            URL, UrlSigningConfig, Versioning, WebSocket, cache_response, controller, get, module,
            on_event, on_message, paginate_sequence, post, version, ws_controller,
        )

        @dataclass
        class Item:
            name: str

        @controller("/items")
        class Items:
            @get("/")
            async def index(self, paging: OffsetPagination) -> Page[Item]:
                return paginate_sequence([Item("a"), Item("b")], paging)

            @post("/")
            async def create(self, item: Json[Item], bus: EventBus, tasks: BackgroundTasks) -> Item:
                tasks.add_task(print, end="")
                await bus.emit(item)
                return item

            @get("/cached")
            @cache_response(ttl=60)
            async def cached(self) -> dict:
                return {}

            @get("/visits")
            async def visits(self, session: Session) -> dict:
                session["n"] = session.get("n", 0) + 1
                return {"n": session["n"]}

            @get("/stream")
            async def stream(self) -> EventStream:
                async def events():
                    yield ServerSentEvent(data="x")
                return EventStream(events())

        @controller("/v")
        @version("2")
        class Versioned:
            @get("/")
            async def index(self) -> dict:
                return {}

        @ws_controller("/ws")
        class Gateway:
            def __init__(self, channels: Channels) -> None:
                self.channels = channels

            @on_message("ping")
            async def ping(self, ws: WebSocket) -> None:
                await ws.send_json({"event": "pong"})

        @module(
            controllers=[Items, Versioned, Gateway],
            imports=[CacheModule.for_root(), ChannelsModule.for_root()],
        )
        class App:
            pass
        """
        + textwrap.indent(SERVE, " " * 8)
        + """
        async def requests(app):
            json_type = [("content-type", "application/json")]
            await http(app, "/items/?limit=1")
            await http(app, "/items/", "POST", json_type, b'{"name": "x"}')
            await http(app, "/items/cached")
            await http(app, "/items/visits")
            await http(app, "/items/stream")
            await http(app, "/v/", headers=[("x-api-version", "2")])
            await websocket(app, "/ws", '{"event": "ping"}')

        app = LaurenFactory.create(
            App,
            sessions=SessionConfig(secret="s" * 32, secure=False),
            versioning=Versioning.header("X-API-Version", default="2"),
            url_signing=UrlSigningConfig(secret="u" * 32),
        )
        print(*[m for m in asyncio.run(serve(app, requests)) if m.startswith("lauren")])
        """
    )
    assert late == ""


def test_a_form_route_loads_the_form_parser_during_startup():
    late = _run(
        """
import asyncio
import sys

from lauren import Form, LaurenFactory, controller, module, post

@controller("/form")
class Upload:
    @post("/")
    async def save(self, data: Form[dict]) -> dict:
        return data

@module(controllers=[Upload])
class FormApp:
    pass
"""
        + SERVE
        + """
async def requests(app):
    form = [("content-type", "application/x-www-form-urlencoded")]
    assert await http(app, "/form/", "POST", form, b"a=1") == b'{"a":["1"]}'

app = LaurenFactory.create(FormApp)
assert "lauren._forms._runtime" in sys.modules
print(*asyncio.run(serve(app, requests)))
"""
    )
    assert late == ""


# -- installed validation libraries -------------------------------------------------

#: Prints the modules of pydantic and msgspec that are loaded.
LIBRARIES = """
import sys
print(*[m for m in sys.modules if m.split(".")[0] in ("pydantic", "pydantic_core", "msgspec")])
"""


def test_installed_pydantic_and_msgspec_stay_unloaded_until_the_app_uses_them():
    pytest.importorskip("pydantic")
    assert _run("import lauren, lauren.streaming, lauren.extractors, lauren.validation" + LIBRARIES) == ""


def test_an_app_without_pydantic_models_never_loads_pydantic():
    pytest.importorskip("pydantic")
    app = MINIMAL_APP + SERVE
    app += "\nasyncio.run(serve(LaurenFactory.create(App), lambda app: http(app, '/hello/x')))"
    assert "pydantic" not in _run(app + LIBRARIES)


def test_looking_for_pydantic_models_does_not_load_pydantic():
    """Not even its submodules, when something else merely imported the package."""
    pytest.importorskip("pydantic")
    _run(
        """
        import sys
        import lauren.streaming
        from lauren._validation import is_pydantic_model

        assert lauren.streaming._PYDANTIC_AVAILABLE and lauren.extractors._PYDANTIC_AVAILABLE
        assert not is_pydantic_model(int) and "pydantic" not in sys.modules
        import pydantic
        before = set(sys.modules)
        assert not is_pydantic_model(int) and set(sys.modules) == before

        class Model(pydantic.BaseModel):
            x: int

        assert is_pydantic_model(Model) and is_pydantic_model(Model | None)
        assert not is_pydantic_model(Model(x=1)) and not is_pydantic_model(int)
        """
    )


@pytest.mark.parametrize("encoder", ["None", "PydanticEncoder()"])
def test_an_app_with_pydantic_models_has_pydantic_loaded_by_the_end_of_startup(encoder):
    pytest.importorskip("pydantic")
    late = _run(
        """
        import asyncio
        import sys

        from pydantic import BaseModel

        from lauren import (
            Form, Json, LaurenFactory, Query, StreamingResponse, WebSocket, controller, get, module,
            on_message, post, ws_controller,
        )
        from lauren.serialization import PydanticEncoder

        class Item(BaseModel):
            name: str

        @controller("/items")
        class Items:
            @get("/")
            async def index(self, item: Query[Item]) -> list[Item]:
                return [item]

            @post("/")
            async def create(self, item: Json[Item]) -> Item:
                return item

            @post("/form")
            async def form(self, item: Form[Item]) -> Item:
                return item

            @post("/implicit")
            async def implicit(self, item: Item) -> dict:
                return {"item": item, "items": [item]}

            @get("/stream")
            async def stream(self) -> StreamingResponse[Item]:
                yield Item(name="x")

        @ws_controller("/ws")
        class Gateway:
            @on_message("ping")
            async def ping(self, ws: WebSocket, item: Json[Item]) -> None:
                await ws.send_json({"event": item.name})

        @module(controllers=[Items, Gateway])
        class App:
            pass
        """
        + textwrap.indent(SERVE, " " * 8)
        + f"""
        async def requests(app):
            json_type = [("content-type", "application/json")]
            form_type = [("content-type", "application/x-www-form-urlencoded")]
            body = b'{{"name": "x"}}'
            await http(app, "/items/?name=x")
            await http(app, "/items/", "POST", json_type, body)
            await http(app, "/items/form", "POST", form_type, b"name=x")
            await http(app, "/items/implicit", "POST", json_type, body)
            await http(app, "/items/stream")
            await websocket(app, "/ws", '{{"event": "ping", "name": "x"}}')

        app = LaurenFactory.create(App, json_encoder={encoder})
        # anyio loads its own event-loop backend with the first streamed response.
        anyio_backend = ("anyio", "array", "queue", "_queue")
        print(*[m for m in asyncio.run(serve(app, requests)) if m.split(".")[0] not in anyio_backend])
        """
    )
    assert late == ""


def test_an_app_with_msgspec_structs_has_msgspec_loaded_by_the_end_of_startup():
    pytest.importorskip("msgspec")
    late = _run(
        """
        import asyncio
        import sys

        import msgspec
        from lauren import Json, LaurenFactory, controller, module, post

        class Item(msgspec.Struct):
            name: str

        @controller("/items")
        class Items:
            @post("/")
            async def create(self, item: Json[Item]) -> Item:
                return item

        @module(controllers=[Items])
        class App:
            pass
        """
        + textwrap.indent(SERVE, " " * 8)
        + """
        async def requests(app):
            json_type = [("content-type", "application/json")]
            await http(app, "/items/", "POST", json_type, b'{"name": "x"}')
            try:
                await http(app, "/items/", "POST", json_type, b'{"name": 1}')
            except AssertionError as refused:  # 422, with the translated msgspec error
                assert "string_type" in str(refused), refused

        print(*asyncio.run(serve(LaurenFactory.create(App), requests)))
        """
    )
    assert late == ""


# -- the package still looks fully imported -----------------------------------------


def test_every_public_name_and_submodule_is_reachable_from_a_bare_import():
    _run(
        """
        import types
        import lauren

        listed = set(dir(lauren))
        assert set(lauren.__all__) <= listed
        assert {"__version__", "reflect", "websockets", "scheduling"} <= listed
        for name in lauren._SUBMODULES:
            assert name in listed
            module = getattr(lauren, name)
            assert isinstance(module, types.ModuleType) and module.__name__ == f"lauren.{name}"
        for name in lauren.__all__:
            value = getattr(lauren, name)
            assert vars(lauren)[name] is value, name  # cached: ``__getattr__`` runs once per name
        assert isinstance(lauren.__version__, str)
        try:
            lauren.nope
        except AttributeError as exc:
            assert "module 'lauren' has no attribute 'nope'" in str(exc)
        else:
            raise SystemExit("no AttributeError")
        """
    )


def test_star_import_binds_every_public_name():
    _run(
        """
        namespace = {}
        exec("from lauren import *", namespace)
        import lauren
        assert set(lauren.__all__) <= set(namespace)
        """
    )


def test_lazy_names_are_the_objects_of_their_public_modules_and_pickle():
    _run(
        """
        import pickle
        import lauren
        from lauren import Secret, SessionConfig, WebSocketDisconnect
        import lauren.config, lauren.sessions, lauren.websockets

        assert Secret is lauren.Secret is lauren.config.Secret
        assert SessionConfig is lauren.sessions.SessionConfig
        assert WebSocketDisconnect is lauren.websockets.WebSocketDisconnect
        print(pickle.dumps([Secret, SessionConfig, WebSocketDisconnect, lauren.CronExpression]).hex())
        """
    )
    # ... and a process that never touched those names can load them.
    dumped = _run(
        "import pickle, lauren\n"
        "print(pickle.dumps([lauren.SessionConfig, lauren.HistoryConfig(size=3)]).hex())"
    )
    assert (
        _run(
            f"import pickle\nconfig, history = pickle.loads(bytes.fromhex({dumped!r}))\n"
            "print(config.__name__, history.size)"
        )
        == "SessionConfig 3"
    )


def test_type_checkers_see_exactly_the_lazy_names():
    """The ``TYPE_CHECKING`` imports and the runtime table must not drift apart."""
    tree = ast.parse((PACKAGE / "__init__.py").read_text(encoding="utf-8"))
    (block,) = [
        n for n in tree.body if isinstance(n, ast.If) and getattr(n.test, "id", "") == "TYPE_CHECKING"
    ]
    declared = {
        alias.name: node.module
        for node in block.body
        if isinstance(node, ast.ImportFrom) and node.module is not None
        for alias in node.names
    }
    assert declared == lauren._LAZY
    assert set(lauren._LAZY) <= set(lauren.__all__)


# -- import order and threads --------------------------------------------------------


def test_any_public_module_can_be_the_first_one_imported():
    names = sorted(p.stem for p in PACKAGE.glob("*.py") if not p.stem.startswith("__"))
    failures = _run(
        f"""
        import importlib, json, sys
        failures = {{}}
        for name in {names!r}:
            for loaded in [m for m in sys.modules if m.split(".")[0] == "lauren"]:
                del sys.modules[loaded]
            try:
                importlib.import_module(f"lauren.{{name}}")
            except Exception as exc:
                failures[name] = repr(exc)
        print(json.dumps(failures))
        """
    )
    assert json.loads(failures) == {}


def _import_edges() -> dict[str, set[str]]:
    """Module -> the ``lauren`` modules its body imports (function-level imports excluded)."""
    paths = {}
    for path in PACKAGE.rglob("*.py"):
        parts = ("lauren", *path.relative_to(PACKAGE).with_suffix("").parts)
        paths[".".join(parts[:-1] if parts[-1] == "__init__" else parts)] = path

    def body(statements):
        for node in statements:
            if isinstance(node, ast.If):
                if getattr(node.test, "id", "") != "TYPE_CHECKING":
                    yield from body(node.body)
                yield from body(node.orelse)
            elif isinstance(node, ast.Try):
                yield from body([*node.body, *node.orelse, *(s for h in node.handlers for s in h.body)])
            else:
                yield node

    edges: dict[str, set[str]] = {}
    for name, path in paths.items():
        found = edges[name] = set()
        for node in body(ast.parse(path.read_text(encoding="utf-8")).body):
            if isinstance(node, ast.ImportFrom) and node.level:
                drop = node.level - (path.name == "__init__.py")
                base = name.split(".")[: len(name.split(".")) - drop]
                target = ".".join([*base, *([node.module] if node.module else [])])
                for alias in node.names:
                    found.add(f"{target}.{alias.name}" if f"{target}.{alias.name}" in paths else target)
    return edges


def test_the_import_graph_has_no_cycle():
    edges = _import_edges()
    done: set[str] = set()

    def visit(name: str, trail: tuple[str, ...]) -> None:
        assert name not in trail, " -> ".join((*trail[trail.index(name) :], name))
        if name not in done:
            for target in edges.get(name, ()):
                if target != "lauren":
                    visit(target, (*trail, name))
            done.add(name)

    for module in edges:
        if module != "lauren":
            visit(module, ())


def test_subsystems_do_not_import_each_others_packages_from_both_ends():
    """A package whose ``__init__`` imports its submodules must be entered through the package.

    Otherwise one thread holds the package's import lock and waits for the submodule's while
    another does the opposite, and one of them gets a ``_DeadlockError`` or half a module.
    """
    edges = _import_edges()
    eager = {
        n for n, targets in edges.items() if n != "lauren" and any(t.startswith(f"{n}.") for t in targets)
    }
    core = set(_run("import sys, lauren\nprint(*[m for m in sys.modules if m.startswith('lauren')])").split())
    offenders = [
        f"{module} -> {target}"
        for module, targets in edges.items()
        for target in targets
        for package in eager - core
        if target.startswith(f"{package}.") and module != package and not module.startswith(f"{package}.")
    ]
    # ``_client`` modules import the ``reflect`` package before ``reflect._plan``.
    assert [o for o in offenders if not o.startswith("lauren._client.")] == []


@pytest.mark.parametrize("seed", range(3))
def test_first_access_from_many_threads(seed):
    _run(
        f"""
        import random, sys, threading
        import lauren

        sys.setswitchinterval(1e-6)
        barrier, results, errors = threading.Barrier(8), [], []

        def read(index):
            names = list(lauren._LAZY)
            random.Random({seed} * 100 + index).shuffle(names)
            barrier.wait()
            try:
                results.append({{name: getattr(lauren, name) for name in names}})
            except BaseException as exc:
                errors.append(repr(exc))

        threads = [threading.Thread(target=read, args=(i,), daemon=True) for i in range(8)]
        for thread in threads:
            thread.start()
        for thread in threads:
            thread.join(60)
        assert not errors and len(results) == 8, errors
        assert all(r[name] is results[0][name] for r in results for name in r)
        """
    )


def test_an_import_hook_without_find_spec_does_not_break_the_import():
    _run(
        """
        import sys

        class Hook:
            def find_module(self, name, path=None):  # all that Python 3.11 asks of a hook
                return None

        sys.meta_path.insert(0, Hook())
        import lauren
        """
    )
