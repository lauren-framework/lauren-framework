"""``lauren.channels`` with two server processes on one real Redis.

Runs when ``REDIS_URL`` is set, as it is in CI. Keys use a random prefix and are deleted.
"""

from __future__ import annotations

import asyncio
import itertools
import json
import os
import socket
import subprocess
import sys
import uuid
from collections.abc import AsyncIterator
from pathlib import Path
from typing import Any

import httpx
import pytest

from lauren.testing.channels_contract import (
    HISTORY_CONTRACT_CHECKS,
    ORDER_CONTRACT_CHECKS,
    PRESENCE_CONTRACT_CHECKS,
    PUBSUB_CONTRACT_CHECKS,
    run_presence_store_contract,
    run_pubsub_contract,
)

REDIS_URL = os.environ.get("REDIS_URL", "")
ROOT = Path(__file__).parents[2]

pytestmark = pytest.mark.skipif(not REDIS_URL, reason="REDIS_URL is not set")


@pytest.fixture
async def prefix() -> AsyncIterator[str]:
    import redis.asyncio as redis

    name = f"test-{uuid.uuid4().hex}"
    yield name
    async with redis.from_url(REDIS_URL) as client:
        keys = [key async for key in client.scan_iter(f"{name}*")]
        if keys:
            await client.delete(*keys)


@pytest.mark.parametrize("check", PUBSUB_CONTRACT_CHECKS + ORDER_CONTRACT_CHECKS + HISTORY_CONTRACT_CHECKS)
async def test_the_pubsub_fixture_fulfils_the_contract(check: str, prefix: str) -> None:
    from tests.fixtures.redis_channels import RedisPubSub

    await run_pubsub_contract(lambda n: [RedisPubSub(REDIS_URL, prefix) for _ in range(n)], checks=[check])


@pytest.mark.parametrize("check", PRESENCE_CONTRACT_CHECKS)
async def test_the_presence_fixture_fulfils_the_contract(check: str, prefix: str) -> None:
    from tests.fixtures.redis_channels import RedisPresence

    store = RedisPresence(REDIS_URL, prefix)
    try:
        await run_presence_store_contract(lambda: store, advance=asyncio.sleep, checks=[check])
    finally:
        await store.close()


class Worker:
    """A server process of its own."""

    def __init__(self, prefix: str) -> None:
        with socket.socket() as free:
            free.bind(("127.0.0.1", 0))
            port = free.getsockname()[1]
        env = {**os.environ, "TEST_PREFIX": prefix, "PYTHONPATH": str(ROOT)}
        script = ROOT / "tests" / "fixtures" / "redis_channels.py"
        self.process = subprocess.Popen([sys.executable, str(script), str(port)], env=env)
        self.address = f"127.0.0.1:{port}"
        self.http = httpx.AsyncClient(base_url=f"http://{self.address}", timeout=60)

    async def ready(self) -> None:
        async with asyncio.timeout(30):
            while True:
                try:
                    assert (await self.http.get("/ready")).json() == {"pid": self.process.pid}
                    return
                except httpx.TransportError:
                    assert self.process.poll() is None, "the worker did not start"
                    await asyncio.sleep(0.1)

    async def stop(self) -> None:
        self.process.kill()
        self.process.wait()
        await self.http.aclose()


@pytest.fixture
async def workers(prefix: str) -> AsyncIterator[list[Worker]]:
    started = [Worker(prefix), Worker(prefix)]
    try:
        for worker in started:
            await worker.ready()
        yield started
    finally:
        for worker in started:
            await worker.stop()


async def read(worker: Worker, last_id: str | None, limit: int, until: int) -> list[tuple[str, Any]]:
    """The next ``limit`` events as ``(id, data)``, or fewer when ``until`` of them are all there are."""
    events: list[tuple[str, Any]] = []
    headers = {"last-event-id": last_id} if last_id else {}
    async with worker.http.stream("GET", "/events", headers=headers) as response:
        event_id, name = "", ""
        async for line in response.aiter_lines():
            field, _, value = line.partition(": ")
            if field == "event":
                name = value
            elif field == "id":
                event_id = value
            elif field == "data":
                assert not name, f"unexpected event {name}: {value}"
                events.append((event_id, json.loads(value)))
                if len(events) >= min(limit, until):
                    return events
    return events


async def test_clients_of_two_workers_get_one_order_and_lose_nothing_by_reconnecting(
    workers: list[Worker],
) -> None:
    total = 400

    async def stay(worker: Worker) -> list[tuple[str, Any]]:
        return await read(worker, None, total, total)

    async def wander() -> list[tuple[str, Any]]:
        """Leaves after every 7 messages and goes on at the other worker."""
        events = dict(await read(workers[0], None, 7, total))
        for turn in itertools.count(1):
            if len(events) == total:
                break
            # A worker that is behind the other one may repeat what the client knows, hence the dict.
            events |= await read(workers[turn % 2], list(events)[-1], 7, total - len(events))
        return list(events.items())

    async with asyncio.timeout(60):
        clients = [asyncio.create_task(c) for c in (stay(workers[0]), stay(workers[1]), wander())]
        for worker, count in zip(workers, (2, 1)):
            while (await worker.http.get("/count")).json()["count"] < count:
                await asyncio.sleep(0.01)
        await asyncio.gather(*(w.http.post(f"/burst/{name}") for w, name in zip(workers, "ab")))
        first, second, wanderer = await asyncio.gather(*clients)

    assert len({event_id for event_id, _ in first}) == total
    assert first == second
    assert [event_id for event_id, _ in first] == sorted(
        (event_id for event_id, _ in first), key=lambda i: tuple(map(int, i.split("-")))
    )
    assert wanderer == first


async def test_users_of_a_killed_worker_disappear_and_the_others_stay(workers: list[Worker]) -> None:
    websockets = pytest.importorskip("websockets")

    alive, dying = workers
    async with (
        asyncio.timeout(30),
        websockets.connect(f"ws://{alive.address}/ws?ann") as ann,
        websockets.connect(f"ws://{dying.address}/ws?bob"),
    ):
        while (await alive.http.get("/who")).json() != {"names": ["ann", "bob"]}:
            await asyncio.sleep(0.01)
        dying.process.kill()
        while not (event := json.loads(await ann.recv()))["data"].get("leaves"):
            pass

        assert set(event["data"]["leaves"]) == {"bob"}
        assert (await alive.http.get("/who")).json() == {"names": ["ann"]}
