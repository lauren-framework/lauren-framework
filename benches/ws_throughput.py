"""In-process WebSocket message throughput (no network, no server).

Drives ``app(scope, receive, send)`` directly, so the numbers are the framework's own cost of
receive -> decode -> dispatch -> handler -> encode -> send. Times are CPU time of the process, which does
nothing but serve the messages: other work on the machine that takes the CPU away is not counted.

One run of every scenario, as JSON (CPU seconds per message, best of ``--rounds``)::

    python benches/ws_throughput.py

Compare two source trees in interleaved processes (A, B, A, B, ...)::

    python benches/ws_throughput.py --compare /path/to/base /path/to/changed --runs 9
"""

from __future__ import annotations

import argparse
import asyncio
import json
import os
import statistics
import subprocess
import sys
import time
from typing import Any

MESSAGES = 3000
BROADCASTS = 60
MEMBERS = 100


def build_app() -> Any:
    import msgspec
    from pydantic import BaseModel

    from lauren import (
        Json,
        LaurenFactory,
        WebSocket,
        WsConcurrency,
        WsLimits,
        module,
        on_connect,
        on_message,
        use_guards,
        use_interceptors,
        ws_controller,
    )
    from lauren.channels import Channels, ChannelsModule

    class Chat(BaseModel):
        room: str
        text: str
        n: int

    class ChatStruct(msgspec.Struct):
        room: str
        text: str
        n: int

    class Allow:
        async def can_activate(self, ctx: Any) -> bool:
            return ctx.event == "guarded"

    class Pass:
        async def intercept(self, ctx: Any, call_handler: Any) -> Any:
            return await call_handler.handle()

    @ws_controller("/bench")
    class Bench:
        @on_message("dict")
        async def plain(self, body: Json[dict]) -> dict:
            return body

        @on_message("pydantic")
        async def typed(self, body: Json[Chat]) -> dict:
            return {"n": body.n}

        @on_message("msgspec")
        async def struct(self, body: Json[ChatStruct]) -> dict:
            return {"n": body.n}

        @on_message("guarded")
        @use_guards(Allow)
        async def guarded(self, body: Json[dict]) -> dict:
            return body

        @on_message("intercepted")
        @use_interceptors(Pass)
        async def intercepted(self, body: Json[dict]) -> dict:
            return body

        @on_message("emit")
        async def emit(self, ws: WebSocket, body: Json[dict]) -> None:
            await ws.emit("pushed", body)

    @ws_controller("/lanes", concurrency=WsConcurrency(max_in_flight=8, ordered=("dict",)))
    class Lanes:
        @on_message("dict")
        async def plain(self, body: Json[dict]) -> dict:
            return body

        @on_message("free")
        async def free(self, body: Json[dict]) -> dict:
            return body

    @ws_controller("/watched", limits=WsLimits(idle_timeout=60.0))
    class Watched:
        @on_message("dict")
        async def plain(self, body: Json[dict]) -> dict:
            return body

    @ws_controller("/room")
    class Room:
        def __init__(self, channels: Channels) -> None:
            self._channels = channels

        @on_connect
        async def joined(self, ws: WebSocket) -> None:
            await self._channels.join(ws, "room")

        @on_message("say")
        async def say(self, body: Json[dict]) -> None:
            await self._channels.broadcast("room", body, event="said")

    @module(imports=[ChannelsModule.for_root()], controllers=[Bench, Lanes, Watched, Room])
    class App: ...

    return LaurenFactory.create(App)


def _scope(path: str) -> dict[str, Any]:
    return {
        "type": "websocket",
        "path": path,
        "raw_path": path.encode(),
        "query_string": b"",
        "headers": [(b"host", b"localhost")],
        "subprotocols": [],
        "client": ("127.0.0.1", 1),
        "server": ("127.0.0.1", 80),
        "scheme": "ws",
    }


async def _pipeline(
    app: Any, path: str, event: str, *, ref: bool = True, count: int = MESSAGES, paced: bool = False
) -> float:
    """Seconds per message for one connection whose frames are all waiting to be read.

    With ``paced`` a frame arrives only while the server is waiting for one.
    """
    data = {"room": "general", "text": "hello there, world", "n": 7}
    frames = [
        json.dumps({"event": event, "data": data, **({"ref": str(i)} if ref else {})}) for i in range(count)
    ]
    opening = [{"type": "websocket.connect"}]
    messages = iter([{"type": "websocket.receive", "text": frame} for frame in frames])
    sent = 0
    finished = asyncio.Event()
    started = 0.0

    async def receive() -> dict[str, Any]:
        nonlocal started
        if opening:
            return opening.pop()
        if not started:
            started = time.process_time()
        message = next(messages, None)
        if message is None:
            await finished.wait()
            return {"type": "websocket.disconnect", "code": 1000}
        if paced:
            loop = asyncio.get_running_loop()
            arrival: asyncio.Future[dict[str, Any]] = loop.create_future()
            loop.call_soon(arrival.set_result, message)
            return await arrival
        return message

    elapsed = 0.0

    async def send(message: dict[str, Any]) -> None:
        nonlocal sent, elapsed
        if message["type"] == "websocket.send":
            assert '"error"' not in message["text"], message["text"]
            sent += 1
            if sent == count:
                elapsed = time.process_time() - started
                finished.set()

    await app(_scope(path), receive, send)
    assert sent == count
    return elapsed / count


async def _fan_out(app: Any) -> float:
    """Seconds per delivered frame: one member's message broadcast to ``MEMBERS`` connections."""
    joined = 0
    delivered = 0
    ready = asyncio.Event()
    batch = asyncio.Event()
    leave = asyncio.Event()
    speak: asyncio.Queue[dict[str, Any]] = asyncio.Queue()

    async def member(speaker: bool) -> None:
        opened = False

        async def receive() -> dict[str, Any]:
            nonlocal opened
            if not opened:
                opened = True
                return {"type": "websocket.connect"}
            if speaker:
                return await speak.get()
            await leave.wait()
            return {"type": "websocket.disconnect", "code": 1000}

        async def send(message: dict[str, Any]) -> None:
            nonlocal joined, delivered
            if message["type"] == "websocket.accept":
                joined += 1
                if joined == MEMBERS:
                    ready.set()
            elif message["type"] == "websocket.send":
                delivered += 1
                if delivered % MEMBERS == 0:
                    batch.set()

        await app(_scope("/room"), receive, send)

    members = [asyncio.create_task(member(n == 0)) for n in range(MEMBERS)]
    await ready.wait()
    text = json.dumps({"event": "say", "data": {"text": "hello there, world", "n": 7}})
    started = time.process_time()
    for _ in range(BROADCASTS):
        batch.clear()
        speak.put_nowait({"type": "websocket.receive", "text": text})
        await batch.wait()
    elapsed = time.process_time() - started
    speak.put_nowait({"type": "websocket.disconnect", "code": 1000})
    leave.set()
    await asyncio.gather(*members)
    assert delivered == BROADCASTS * MEMBERS
    return elapsed / delivered


async def run_all(rounds: int) -> dict[str, float]:
    app = build_app()
    await app.startup()
    scenarios = {
        "dict": lambda: _pipeline(app, "/bench", "dict"),
        "pydantic": lambda: _pipeline(app, "/bench", "pydantic"),
        "msgspec": lambda: _pipeline(app, "/bench", "msgspec"),
        "guarded": lambda: _pipeline(app, "/bench", "guarded"),
        "intercepted": lambda: _pipeline(app, "/bench", "intercepted"),
        "emit": lambda: _pipeline(app, "/bench", "emit", ref=False),
        "lanes": lambda: _pipeline(app, "/lanes", "dict"),
        "no-lane": lambda: _pipeline(app, "/lanes", "free"),
        "idle": lambda: _pipeline(app, "/watched", "dict"),
        "idle-paced": lambda: _pipeline(app, "/watched", "dict", paced=True),
        "dict-paced": lambda: _pipeline(app, "/bench", "dict", paced=True),
        "fan-out": lambda: _fan_out(app),
    }
    best: dict[str, float] = {}
    try:
        for _ in range(rounds):
            for name, scenario in scenarios.items():
                best[name] = min(best.get(name, 1e9), await scenario())
    finally:
        await app.shutdown()
    return best


def compare(base: str, changed: str, runs: int, rounds: int) -> None:
    results: dict[str, list[dict[str, float]]] = {base: [], changed: []}
    for _ in range(runs):
        for tree in (base, changed):
            out = subprocess.run(
                [sys.executable, __file__, "--rounds", str(rounds)],
                env={**os.environ, "PYTHONPATH": tree},
                check=True,
                capture_output=True,
                text=True,
            )
            report = json.loads(out.stdout)
            assert report["tree"] == os.path.realpath(tree), report["tree"]
            results[tree].append(report["seconds"])
    print(f"{'scenario':<12} {'base us (min-max)':>24} {'changed us (min-max)':>24} {'throughput':>11}")
    for name in results[base][0]:
        a = [run[name] * 1e6 for run in results[base]]
        b = [run[name] * 1e6 for run in results[changed]]
        ma, mb = statistics.median(a), statistics.median(b)
        print(
            f"{name:<12} {f'{ma:.2f} ({min(a):.2f}-{max(a):.2f})':>24} "
            f"{f'{mb:.2f} ({min(b):.2f}-{max(b):.2f})':>24} {(ma / mb - 1) * 100:>+10.0f}%"
        )


def main() -> None:
    parser = argparse.ArgumentParser(description=__doc__.splitlines()[0] if __doc__ else None)
    parser.add_argument("--rounds", type=int, default=3)
    parser.add_argument("--runs", type=int, default=9)
    parser.add_argument("--compare", nargs=2, metavar=("BASE", "CHANGED"))
    args = parser.parse_args()
    if args.compare:
        compare(*args.compare, runs=args.runs, rounds=args.rounds)
        return
    import lauren

    tree = os.path.dirname(os.path.dirname(os.path.realpath(lauren.__file__)))
    print(json.dumps({"tree": tree, "seconds": asyncio.run(run_all(args.rounds))}))


if __name__ == "__main__":
    main()
