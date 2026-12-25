"""Middleware, guard and interceptor chains behave like the simpler code they replaced.

``_as_before`` puts that code back: every layer is resolved through ``DIContainer.resolve``, a
global middleware is wrapped twice and an interceptor is a closure in a ``CallHandler``. Random
apps then have to give the same events, messages, log entries and signals with both.
"""

from __future__ import annotations

import asyncio
import logging
import random
import re
from typing import Any

import pytest

import lauren._asgi as dispatch_module
from lauren import (
    BackgroundTasks,
    LaurenFactory,
    Response,
    Scope,
    controller,
    exception_handler,
    get,
    injectable,
    interceptor,
    middleware,
    module,
    set_metadata,
    use_guards,
    use_interceptors,
    use_middlewares,
)
from lauren._di import MISS, DIContainer
from lauren.exceptions import ConflictError
from lauren.logging import InMemoryLogger
from lauren.signals import RequestComplete, RequestReceived, RequestRouted
from lauren.testing import Test
from lauren.types import CallHandler


def _as_before(patch: pytest.MonkeyPatch) -> None:
    def interceptor_call(instance: Any, ctx: Any, next_handler: CallHandler) -> CallHandler:
        async def fn() -> Any:
            return await instance.intercept(ctx, next_handler)

        return CallHandler(fn)

    def global_middleware(cls: Any, instance: Any, next_call: Any, attribute: Any) -> Any:
        return dispatch_module._wrap_attributed(
            dispatch_module._wrap_middleware(instance, next_call),
            f"global middleware {cls.__qualname__}",
            attribute,
        )

    patch.setattr(DIContainer, "_built", lambda *_: MISS)
    patch.setattr(dispatch_module, "_InterceptorCall", interceptor_call)
    patch.setattr(dispatch_module, "_wrap_global_middleware", global_middleware)


SCOPES = (Scope.SINGLETON, Scope.SINGLETON, Scope.SINGLETON, Scope.REQUEST, Scope.TRANSIENT)
ACTS = ("pass",) * 14 + (
    "answer",
    "raise http",
    "raise",
    "raise after",
    "nonsense",
    "twice",
    "swallow",
    "header",
)


class Journal:
    """What happened, in order, without anything that differs between two runs."""

    def __init__(self) -> None:
        self.entries: list[str] = []
        self.numbers: dict[int, int] = {}
        self.keep: list[Any] = []

    def __call__(self, *what: Any) -> None:
        self.entries.append(" ".join(map(str, what)))

    def number(self, instance: Any) -> int:
        self.keep.append(instance)
        return self.numbers.setdefault(id(instance), len(self.numbers))


def _layer(kind: str, name: str, act: str, scope: Scope, log: Journal) -> type:
    async def around(self: Any, forward: Any) -> Any:
        log(name, act, log.number(self))
        await asyncio.sleep(0)
        if act == "answer":
            return Response.json({"by": name}, status=202)
        if act == "raise http":
            raise ConflictError(name)
        if act == "raise":
            raise ValueError(name)
        if act == "nonsense":
            return {"by": name}
        try:
            response = await forward()
            if act == "twice":
                response = await forward()
        except Exception as exc:
            log(name, "sees", type(exc).__name__)
            if act != "swallow":
                raise
            response = Response.json({"swallowed": type(exc).__name__})
        log(name, "after", response.status)
        if act == "raise after":
            raise KeyError(name)
        return response.with_header("x-by", name) if act == "header" else response

    async def dispatch(self: Any, request: Any, call_next: Any) -> Any:
        return await around(self, lambda: call_next(request))

    async def intercept(self: Any, ctx: Any, call_handler: Any) -> Any:
        assert isinstance(call_handler, CallHandler)
        log(name, ctx.get_metadata("role"), ctx.handler_class.__name__, ctx.route_template)
        return await around(self, call_handler.handle)

    async def can_activate(self: Any, ctx: Any) -> bool:
        log(name, act, log.number(self), ctx.get_metadata("role"), ctx.request.path_params)
        await asyncio.sleep(0)
        if act == "raise http":
            raise ConflictError(name)
        if act == "raise":
            raise ValueError(name)
        return act != "answer"

    async def aclose(self: Any) -> None:
        log(name, "closed", log.number(self))

    method = {"middleware": dispatch, "guard": can_activate, "interceptor": intercept}[kind]
    cls = type(name, (), {method.__name__: method, "aclose": aclose, "__qualname__": name})
    cls = injectable(scope=scope)(cls)
    return {"middleware": middleware(), "guard": lambda c: c, "interceptor": interceptor()}[kind](cls)


def _app(choose: random.Random, log: Journal, logger: InMemoryLogger) -> Any:
    layers: dict[str, list[type]] = {}
    for kind in ("middleware", "guard", "interceptor"):
        layers[kind] = [
            _layer(kind, f"{kind}{i}", choose.choice(ACTS), choose.choice(SCOPES), log) for i in range(5)
        ]

    def some(kind: str) -> list[type]:
        # The same class may be global and on the route.
        return choose.sample(layers[kind], choose.choice((0, 1, 2, 3)))

    class Things:
        @get("/dict/{id}")
        async def a_dict(self, id: int, tasks: BackgroundTasks) -> dict[str, int]:
            log("handler", id)
            tasks.add_task(later, id)
            return {"id": id}

        @get("/stream/{id}")
        async def a_stream(self, id: int) -> Response:
            async def parts() -> Any:
                for part in (b"a", b"b"):
                    log("part", part)
                    yield part

            return Response.stream(parts())

        @get("/fail/{id}")
        async def a_failure(self, id: int) -> dict[str, int]:
            raise choose_error(f"handler {id}")

    async def later(id: int) -> None:  # not in a thread, whose order would vary
        log("background", id)

    choose_error = choose.choice((ValueError, RuntimeError, ConflictError))
    for name in ("a_dict", "a_stream", "a_failure"):
        handler = Things.__dict__[name]
        handler = use_middlewares(*some("middleware"))(use_guards(*some("guard"))(handler))
        setattr(Things, name, set_metadata("role", name)(use_interceptors(*some("interceptor"))(handler)))
    decorated = controller("")(use_guards(*some("guard"))(use_middlewares(*some("middleware"))(Things)))

    @exception_handler(ValueError)
    async def claims(exc: ValueError, request: Any) -> Response:
        log("claimed", exc)
        return Response.json({"claimed": str(exc)}, status=418)

    @module(controllers=[decorated])
    class App: ...

    app = LaurenFactory.create(
        App,
        global_middlewares=some("middleware"),
        global_guards=some("guard"),
        global_interceptors=some("interceptor"),
        global_exception_handlers=[claims] if choose.random() < 0.5 else [],
        logger=logger,
    )

    @app.signals.on(RequestReceived)
    async def received(event: Any) -> None:
        log("received")

    @app.signals.on(RequestRouted)
    async def routed(event: Any) -> None:
        log("routed", event.route)

    @app.signals.on(RequestComplete)
    async def complete(event: Any) -> None:
        log("complete", event.status, type(event.error).__name__, event.route)

    return app


async def _call(app: Any, path: str, log: Journal) -> None:
    scope = {
        "type": "http", "asgi": {"version": "3.0"}, "http_version": "1.1", "method": "GET", "path": path,
        "raw_path": path.encode(), "root_path": "", "scheme": "http", "query_string": b"",
        "headers": [(b"host", b"x"), (b"x-request-id", b"fixed-request-id")], "client": ("1.1.1.1", 1), "server": ("x", 80),
    }  # fmt: skip

    async def receive() -> Any:
        return {"type": "http.request", "body": b"", "more_body": False}

    async def send(message: Any) -> None:
        log("sent", sorted(message.items()))

    await app(scope, receive, send)


def _run(seed: int) -> list[str]:
    choose, log, logger = random.Random(seed), Journal(), InMemoryLogger()
    app = _app(choose, log, logger)

    async def main() -> None:
        await app.startup()
        for path in ("/dict/1", "/stream/2", "/fail/3", "/nowhere", "/dict/x", "/dict/4"):
            await _call(app, path, log)
        # Two at once, on the same singletons.
        both = Journal(), Journal()
        await asyncio.gather(*(_call(app, f"/dict/{i}", own) for i, own in enumerate(both)))
        for own in both:
            log(own.entries)
        await app.shutdown()

    asyncio.run(main())
    for record in logger.records:
        log("log", record.level, record.context, re.sub(r"[\d.]+ ?(ms|s)\b", "<time>", record.message))
    return log.entries


@pytest.mark.filterwarnings("ignore")
def test_random_apps_do_the_same_as_before(caplog):
    caplog.set_level(logging.CRITICAL, logger="lauren")  # thousands of expected errors
    seen = ""
    for seed in range(150):
        now = _run(seed)
        with pytest.MonkeyPatch.context() as patch:
            _as_before(patch)
            assert now == _run(seed), f"seed {seed}"
        seen += "\n".join(now)
    for event in (
        "it must return a Response", "Unhandled exception in global middleware", "Unhandled exception in handler",
        "claimed", "swallow", "twice", "background", "part", "closed", "complete 404", "after 202",
    ):  # fmt: skip
        assert event in seen, event


def _simple(**options: Any) -> Any:
    @controller("")
    class Things:
        @get("/")
        async def read(self) -> dict[str, bool]:
            return {"ok": True}

    @module(controllers=[Things])
    class App: ...

    return App, options


def test_a_singleton_that_is_replaced_counts_for_the_next_request():
    log = Journal()
    Guard = _layer("guard", "Guard", "pass", Scope.SINGLETON, log)
    root, options = _simple(global_guards=[Guard])
    app = LaurenFactory.create(root, **options)

    class Deny:
        async def can_activate(self, ctx: Any) -> bool:
            log("denied")
            return False

    async def main() -> None:
        await app.startup()
        await _call(app, "/", log)
        await _call(app, "/", log)
        app.container.set_singleton(Guard, Deny())
        await _call(app, "/", log)

    asyncio.run(main())
    assert [entry for entry in log.entries if entry.startswith("Guard") or entry == "denied"] == [
        "Guard pass 0 None {}",
        "Guard pass 0 None {}",
        "denied",
    ]


def test_an_override_replaces_a_layer():
    log = Journal()
    real = _layer("interceptor", "Real", "pass", Scope.SINGLETON, log)
    fake = _layer("interceptor", "Fake", "header", Scope.SINGLETON, log)
    root, options = _simple(global_interceptors=[real])
    app = Test.create_testing_module(root, **options).override_interceptor(real).use_class(fake).compile()

    async def main() -> None:
        await app.startup()
        await _call(app, "/", log)

    asyncio.run(main())
    assert any(entry.startswith("Fake") for entry in log.entries)
    assert not any(entry.startswith("Real") for entry in log.entries)


@pytest.mark.parametrize("scope", [Scope.REQUEST, Scope.TRANSIENT])
def test_other_scopes_get_an_instance_per_request(scope):
    log = Journal()
    layers = {
        f"global_{kind}s": [_layer(kind, kind, "pass", scope, log)]
        for kind in ("middleware", "guard", "interceptor")
    }
    root, options = _simple(**layers)
    app = LaurenFactory.create(root, **options)

    async def main() -> None:
        await app.startup()
        for _ in range(2):
            await _call(app, "/", log)

    asyncio.run(main())
    assert len({id(instance) for instance in log.keep if hasattr(instance, "can_activate")}) == 2
    assert len({id(instance) for instance in log.keep if hasattr(instance, "dispatch")}) == 2
    assert len({id(instance) for instance in log.keep if hasattr(instance, "intercept")}) == 2


def test_an_error_names_the_innermost_layer_it_came_from():
    log, logger = Journal(), InMemoryLogger()
    outer = _layer("middleware", "Outer", "pass", Scope.SINGLETON, log)
    inner = _layer("middleware", "Inner", "raise after", Scope.SINGLETON, log)
    root, options = _simple(global_middlewares=[outer, inner], logger=logger)
    app = LaurenFactory.create(root, **options)
    asyncio.run(_call(app, "/", log))
    assert "Outer sees KeyError" in log.entries
    assert [r.message for r in logger.records if "Unhandled" in r.message] == [
        "Unhandled exception in global middleware Inner: KeyError: 'Inner'"
    ]
