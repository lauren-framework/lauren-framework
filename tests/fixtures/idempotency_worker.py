"""One worker of an application with ``@idempotent`` routes on Redis: ``python idempotency_worker.py PORT``.

``REDIS_URL`` and ``TEST_PREFIX`` say where it keeps its data. The store is the ``RedisStore`` of
``skills/redis-caching/SKILL.md``. The file runs on lauren 1.16.0 as well, for
``scripts/check_idempotency_rollout.py``.
"""

from __future__ import annotations

import asyncio
import os
import sys
from typing import Any

from lauren import LaurenFactory, Request, Response, Session, SessionConfig, controller, get, module, post
from lauren.cache import CacheModule, idempotent
from lauren.stores import StoresModule

from redis_store import redis_store_class  # next to this file, which only runs as a script

#: ``lock_ttl`` of every route here.
LOCK_TTL = 1.5


def build(url: str, prefix: str) -> Any:
    backend = redis_store_class()(url)
    store = backend.namespace(prefix)

    @controller("/")
    class Api:
        async def _run(self, request: Request) -> dict[str, Any]:
            """Count the run where every worker sees it, and take as long as the caller asks for."""
            run = await store.incr(f"runs:{request.headers['idempotency-key']}")
            await asyncio.sleep(float(request.headers.get("x-sleep", "0")))
            return {"run": run, "pid": os.getpid(), "secret": request.headers.get("x-me")}

        @get("/ready")
        async def ready(self) -> dict[str, Any]:
            return {"pid": os.getpid()}

        @post("/login")
        async def login(self, session: Session) -> dict[str, Any]:
            session["user"] = "somebody"
            return {}

        @post("/orders")
        @idempotent(lock_ttl=LOCK_TTL)
        async def orders(self, request: Request) -> dict[str, Any]:
            return await self._run(request)

        @post("/scoped")
        @idempotent(lock_ttl=LOCK_TTL, scope=lambda ctx: ctx.request.headers.get("x-me"))
        async def scoped(self, request: Request) -> dict[str, Any]:
            return await self._run(request)

        @post("/big")
        @idempotent(lock_ttl=LOCK_TTL)
        async def big(self, request: Request) -> Response:
            result = await self._run(request)
            return Response(bytes([result["run"]]) * int(request.headers["x-size"]), status=201)

        @post("/stream")
        @idempotent(lock_ttl=LOCK_TTL)
        async def stream(self, request: Request) -> Response:
            result = await self._run(request)

            async def chunks() -> Any:
                yield b"run "
                yield str(result["run"]).encode()

            return Response.stream(chunks())

    @module(
        controllers=[Api],
        imports=[StoresModule.for_root(default=backend), CacheModule.for_root(namespace=prefix)],
    )
    class App: ...

    return LaurenFactory.create(App, sessions=SessionConfig(secret="s" * 32, store=store, max_age=600))


if __name__ == "__main__":
    import uvicorn

    uvicorn.run(
        build(os.environ["REDIS_URL"], os.environ["TEST_PREFIX"]),
        host="127.0.0.1",
        port=int(sys.argv[1]),
        log_level="warning",
    )
