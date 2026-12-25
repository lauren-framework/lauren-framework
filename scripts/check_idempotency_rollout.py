"""What ``@idempotent`` does while two lauren versions share one Redis, as in a rolling deploy.

Not part of CI. Give it a Redis and the Python of an environment with the older version::

    python -m venv /tmp/old && /tmp/old/bin/pip install lauren==1.16.0 uvicorn redis
    REDIS_URL=redis://localhost:6379/0 python scripts/check_idempotency_rollout.py /tmp/old/bin/python

For each kind of caller, one worker answers a request and the other gets a retry of the same
caller, then the request of somebody else with the same key and payload. The exit status is 1 if
somebody got the response of another caller.
"""

from __future__ import annotations

import asyncio
import os
import socket
import subprocess
import sys
import time
import uuid
from collections.abc import Callable
from pathlib import Path

import httpx

ROOT = Path(__file__).resolve().parents[1]
WORKER = ROOT / "tests" / "fixtures" / "idempotency_worker.py"


def start(python: str, prefix: str, path: str) -> tuple[subprocess.Popen[bytes], str]:
    with socket.socket() as free:
        free.bind(("127.0.0.1", 0))
        port = free.getsockname()[1]
    env = {**os.environ, "TEST_PREFIX": prefix, "PYTHONPATH": path}
    process = subprocess.Popen([python, str(WORKER), str(port)], env=env, cwd="/")
    url = f"http://127.0.0.1:{port}"
    for _ in range(300):
        try:
            httpx.get(url + "/ready")
            return process, url
        except httpx.TransportError:
            time.sleep(0.1)
    process.kill()
    raise SystemExit(f"{python} did not start the worker")


def describe(answer: httpx.Response, first: httpx.Response, caller: str) -> str:
    if answer.is_error:
        try:
            return f"{answer.status_code} {answer.json()['error']['code']}"
        except ValueError:
            return f"{answer.status_code} with an empty body"
    if "idempotent-replayed" not in answer.headers:
        return "handler ran" if caller != "first" else "HANDLER RAN AGAIN"
    if caller == "somebody else" and first.json()["secret"] in answer.text:
        return "GOT THE RESPONSE OF ANOTHER CALLER"
    return "replayed"


async def compare(names: tuple[str, str], urls: tuple[str, str], stop_new: Callable[[], None]) -> bool:
    leaked = False
    async with httpx.AsyncClient(timeout=30) as client:

        async def send(url: str, path: str, key: str, who: str, headers: dict[str, str]) -> httpx.Response:
            sent = {"idempotency-key": key, "x-me": who, **headers}
            return await client.post(url + path, headers=sent)

        async def login(url: str) -> dict[str, str]:
            cookie = (await client.post(url + "/login")).headers["set-cookie"].split(";")[0]
            client.cookies.clear()
            return {"cookie": cookie}

        callers = {
            "bearer token": ({"authorization": "Bearer a"}, {"authorization": "Bearer b"}),
            "API key": ({"x-api-key": "a"}, {"x-api-key": "b"}),
            "session": (await login(urls[0]), await login(urls[1])),
            "other cookie": ({"cookie": "login=a"}, {"cookie": "login=b"}),
            "cookie, then none": ({"cookie": "login=a"}, {}),
            "no credentials": ({}, {}),
            "none, then bearer": ({}, {"authorization": "Bearer b"}),
            "scope=": ({}, {}),
        }
        for here, there, rollback in ((0, 1, False), (1, 0, False), (1, 0, True)):
            print(f"\nfirst request: lauren {names[here]}, next requests: lauren {names[there]}")
            print(f"  {'caller':<18} | {'same caller retries':<34} | somebody else, same key and payload")
            finished = []
            for name, (mine, theirs) in callers.items():
                path = "/scoped" if name == "scope=" else "/orders"
                keys = [uuid.uuid4().hex for _ in range(2)]
                first = [await send(urls[here], path, key, "alice", mine) for key in keys]
                finished.append((name, mine, theirs, path, keys, first))
            if rollback:
                stop_new()
                print("  (rollback: the new worker is gone)")
            for name, mine, theirs, path, keys, first in finished:
                retry = await send(urls[there], path, keys[0], "alice", mine)
                other = await send(urls[there], path, keys[1], "bob", theirs)
                result = describe(other, first[1], "somebody else")
                leaked |= name != "no credentials" and "ANOTHER" in result
                print(f"  {name:<18} | {describe(retry, first[0], 'first'):<34} | {result}")
            if rollback:
                break
            for path, headers in (("/orders", {"authorization": "Bearer a"}), ("/scoped", {})):
                key = uuid.uuid4().hex
                slow = asyncio.ensure_future(
                    send(urls[here], path, key, "alice", {**headers, "x-sleep": "1"})
                )
                await asyncio.sleep(0.4)
                during = await send(urls[there], path, key, "alice", headers)
                await slow
                kind = "scope=" if headers == {} else "bearer token"
                print(f"  retry while the first request runs ({kind}): {describe(during, during, 'first')}")
            key = uuid.uuid4().hex
            await send(urls[here], "/stream", key, "alice", {})
            streamed = await send(urls[there], "/stream", key, "alice", {})
            print(f"  retry of a stream (no credentials): {describe(streamed, streamed, 'first')}")
    return leaked


def main() -> int:
    prefix = f"rollout-{uuid.uuid4().hex}"
    version = "import lauren; print(lauren.__version__)"
    old = subprocess.run([sys.argv[1], "-c", version], capture_output=True, text=True, cwd="/", check=True)
    processes = []
    try:
        first, old_url = start(sys.argv[1], prefix, "")
        processes.append(first)
        second, new_url = start(sys.executable, prefix, str(ROOT))
        processes.append(second)
        leaked = asyncio.run(compare((old.stdout.strip(), "of this tree"), (old_url, new_url), second.kill))
    finally:
        for process in processes:
            process.kill()
            process.wait()
    print(
        "\nSomebody got the response of another caller." if leaked else "\nNo caller got another's response."
    )
    return int(leaked)


if __name__ == "__main__":
    raise SystemExit(main())
