"""``@idempotent`` with two server processes on one real Redis.

Runs when ``REDIS_URL`` is set, as it is in CI. Keys use a random prefix; those with a TTL expire,
the others are deleted. ``scripts/check_idempotency_rollout.py`` mixes two lauren versions.
"""

from __future__ import annotations

import asyncio
import os
import signal
import socket
import subprocess
import sys
import time
import uuid
from collections.abc import AsyncIterator, Iterator
from pathlib import Path
from typing import Any

import httpx
import pytest

from tests.fixtures.redis_store import redis_store_class

REDIS_URL = os.environ.get("REDIS_URL", "")
ROOT = Path(__file__).parents[2]
#: As in ``tests/fixtures/idempotency_worker.py``.
LOCK_TTL = 1.5

pytestmark = pytest.mark.skipif(not REDIS_URL, reason="REDIS_URL is not set")


@pytest.fixture
async def backend() -> AsyncIterator[tuple[Any, str]]:
    """The store of the skill and a prefix of this test, whose keys are deleted afterwards."""
    store = redis_store_class()(REDIS_URL)
    await store.startup()
    prefix = f"test-{uuid.uuid4().hex}"
    yield store, prefix
    keys = [key async for key in store._r.scan_iter(f"{prefix}*")]
    await store.delete(*keys)
    await store.aclose()


class Worker:
    """A server process of its own."""

    def __init__(self, prefix: str) -> None:
        with socket.socket() as free:
            free.bind(("127.0.0.1", 0))
            port = free.getsockname()[1]
        env = {**os.environ, "TEST_PREFIX": prefix, "PYTHONPATH": str(ROOT)}
        script = ROOT / "tests" / "fixtures" / "idempotency_worker.py"
        self.process = subprocess.Popen([sys.executable, str(script), str(port)], env=env)
        self.url = f"http://127.0.0.1:{port}"

    def wait_ready(self) -> None:
        for _ in range(300):
            try:
                assert httpx.get(self.url + "/ready").json() == {"pid": self.process.pid}
                return
            except httpx.TransportError:
                assert self.process.poll() is None, "the worker did not start"
                time.sleep(0.1)
        pytest.fail("the worker is not ready after 30 seconds")

    def stop(self) -> None:
        self.process.kill()
        self.process.wait()


@pytest.fixture
def prefix(backend: Any) -> str:
    return backend[1]


@pytest.fixture
def workers(prefix: str) -> Iterator[list[Worker]]:
    started = [Worker(prefix), Worker(prefix)]
    try:
        for worker in started:
            worker.wait_ready()
        yield started
    finally:
        for worker in started:
            worker.stop()


@pytest.fixture
async def client() -> AsyncIterator[httpx.AsyncClient]:
    async with httpx.AsyncClient(timeout=30) as http:
        yield http


async def _post(
    client: httpx.AsyncClient, worker: Worker, path: str = "/orders", key: str = "k", **headers: Any
) -> httpx.Response:
    sent = {name.replace("_", "-"): str(value) for name, value in headers.items()}
    return await client.post(worker.url + path, headers={"idempotency-key": key, **sent})


def _code(response: httpx.Response) -> tuple[int, str]:
    return response.status_code, response.json()["error"]["code"]


BUSY = (409, "idempotency_key_in_use")
GONE = (409, "idempotency_response_not_stored")
OTHER_CALLER = (422, "idempotency_caller_mismatch")


async def test_the_same_key_at_the_same_time_runs_once_and_is_replayed_everywhere(
    workers: list[Worker], client: httpx.AsyncClient
) -> None:
    for round_number in range(5):
        key = f"k{round_number}"
        answers = await asyncio.gather(
            *(_post(client, workers[i % 2], key=key, x_sleep=0.5) for i in range(20))
        )
        done = [a for a in answers if a.status_code == 200]
        ran = [a for a in done if "idempotent-replayed" not in a.headers]
        assert len(ran) == 1
        # On a busy machine, some requests only arrive when the first one has finished.
        assert all(a.json() == ran[0].json() for a in done)
        refused = [_code(a) for a in answers if a.status_code != 200]
        assert refused == [BUSY] * (20 - len(done)) and refused
        for worker in workers:
            retry = await _post(client, worker, key=key)
            assert retry.json() == ran[0].json() and retry.json()["run"] == 1
            assert retry.headers["idempotent-replayed"] == "true"


async def test_no_caller_gets_the_response_of_another(
    workers: list[Worker], client: httpx.AsyncClient
) -> None:
    sessions = [
        (await client.post(worker.url + "/login")).headers["set-cookie"].split(";")[0] for worker in workers
    ]
    client.cookies.clear()
    pairs: dict[str, list[dict[str, str]]] = {
        "bearer": [{"authorization": "Bearer alice"}, {"authorization": "Bearer bob"}],
        "basic": [{"authorization": "Basic YWxpY2U="}, {"authorization": "Basic Ym9i"}],
        "api key": [{"x-api-key": "alice"}, {"x-api-key": "bob"}],
        "session": [{"cookie": sessions[0]}, {"cookie": sessions[1]}],
        "cookie": [{"cookie": "login=alice"}, {"cookie": "login=bob"}],
        "cookie and nobody": [{"cookie": "login=alice"}, {}],
    }
    for name, (alice, bob) in pairs.items():
        mine = await _post(client, workers[0], key=name, x_me="alice", **alice)
        assert mine.json()["secret"] == "alice"
        others = [await _post(client, worker, key=name, x_me="bob", **bob) for worker in workers]
        assert not any("alice" in other.text for other in others), name
        if "cookie" in name:
            assert [_code(other) for other in others] == [OTHER_CALLER] * 2
        else:
            assert [other.json()["secret"] for other in others] == ["bob"] * 2, name
        again = await _post(client, workers[1], key=name, x_me="alice", **alice)
        assert again.json() == mine.json(), name


async def test_scopes_are_kept_apart(workers: list[Worker], client: httpx.AsyncClient) -> None:
    answers = [
        await _post(client, worker, "/scoped", x_me=user) for user in ("alice", "bob") for worker in workers
    ]
    assert [a.json()["secret"] for a in answers] == ["alice", "alice", "bob", "bob"]


async def test_the_key_of_a_killed_worker_is_free_within_lock_ttl(
    workers: list[Worker], client: httpx.AsyncClient
) -> None:
    lost = asyncio.ensure_future(_post(client, workers[0], x_sleep=30))
    await asyncio.sleep(LOCK_TTL * 2)  # the claim has been renewed by now
    assert _code(await _post(client, workers[1])) == BUSY
    workers[0].process.send_signal(signal.SIGKILL)
    killed = time.monotonic()
    with pytest.raises(httpx.TransportError):
        await lost
    while (retry := await _post(client, workers[1])).status_code == 409:
        assert _code(retry) == BUSY
        assert time.monotonic() - killed < LOCK_TTL + 5, "the key is still claimed"
        await asyncio.sleep(0.05)
    assert retry.json()["run"] == 2
    assert retry.json()["pid"] == workers[1].process.pid


async def test_a_handler_longer_than_lock_ttl_keeps_its_key(
    workers: list[Worker], client: httpx.AsyncClient
) -> None:
    first = asyncio.ensure_future(_post(client, workers[0], x_sleep=LOCK_TTL * 3))
    await asyncio.sleep(0.3)
    refused = 0
    while not first.done():
        answer = await _post(client, workers[1])
        if answer.status_code == 200:  # it finished in the meantime
            break
        assert _code(answer) == BUSY
        refused += 1
        await asyncio.sleep(0.1)
    assert refused > 5
    assert (await first).json()["run"] == 1
    assert (await _post(client, workers[1])).json() == (await first).json()


async def test_a_big_response_is_replayed_and_a_stream_refused(
    workers: list[Worker], client: httpx.AsyncClient
) -> None:
    size = 5_000_000
    first, retry = [await _post(client, worker, "/big", key="big", x_size=size) for worker in workers]
    assert first.status_code == retry.status_code == 201
    assert first.content == retry.content == b"\x01" * size
    assert retry.headers["idempotent-replayed"] == "true"
    first, retry = [await _post(client, worker, "/stream", key="stream") for worker in workers]
    assert first.text == "run 1"
    assert _code(retry) == GONE
