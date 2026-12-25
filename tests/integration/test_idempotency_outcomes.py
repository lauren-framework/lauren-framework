"""``@idempotent`` when the first request streams, runs long, is cancelled or meets a failing store."""

from __future__ import annotations

import asyncio
from collections.abc import Awaitable, Callable
from pathlib import Path
from typing import Any

import pytest

from lauren import EventStream, LaurenFactory, Response, controller, module, post
from lauren.cache import CacheModule, idempotent
from lauren.stores import MemoryStore
from lauren.testing import AsyncTestClient

KEY = {"Idempotency-Key": "k"}


class FaultyStore(MemoryStore):
    """Fails or delays the operations a test names."""

    def __init__(self) -> None:
        super().__init__(max_entries=1000)
        self.failing: set[str] = set()
        self.max_value: int | None = None
        self.set_delay = 0.0
        self.renewals = 0

    async def set(self, key: str, value: bytes, *, ttl: float | None = None) -> None:
        if self.set_delay:
            await asyncio.sleep(self.set_delay)
        if "set" in self.failing or (self.max_value is not None and len(value) > self.max_value):
            raise ConnectionError("store is down")
        await super().set(key, value, ttl=ttl)

    async def expire_if_equal(self, key: str, expected: bytes, ttl: float) -> bool:
        self.renewals += 1
        if "expire" in self.failing:
            raise ConnectionError("store is down")
        return await super().expire_if_equal(key, expected, ttl)

    async def delete_if_equal(self, key: str, expected: bytes) -> bool:
        if "delete" in self.failing:
            raise ConnectionError("store is down")
        return await super().delete_if_equal(key, expected)


def app_for(
    handler: Callable[[], Awaitable[Any]], store: MemoryStore, *, timeout: float | None = None, **policy: Any
) -> AsyncTestClient:
    @controller("/x", timeout=timeout)
    class Routes:
        @post("/")
        @idempotent(**policy)
        async def handle(self) -> Response:
            return await handler()

    @module(imports=[CacheModule.for_root(store=store)], controllers=[Routes])
    class AppModule: ...

    return AsyncTestClient(LaurenFactory.create(AppModule))


class Counter:
    """A handler that counts its runs."""

    def __init__(self, answer: Callable[[int], Response] | None = None, *, seconds: float = 0) -> None:
        self.runs = 0
        self._answer = answer or (lambda run: Response.json({"run": run}))
        self._seconds = seconds

    async def __call__(self) -> Response:
        self.runs += 1
        run = self.runs
        await asyncio.sleep(self._seconds)
        return self._answer(run)


async def _chunks(run: int) -> Any:
    yield f"part {run}".encode()


@pytest.mark.parametrize(
    "answer", [lambda run: Response.stream(_chunks(run)), lambda run: EventStream(_chunks(run))]
)
async def test_a_retried_stream_is_refused_instead_of_run_again(answer: Any) -> None:
    handler = Counter(answer)
    async with app_for(handler, MemoryStore(max_entries=1000)) as client:
        first = await client.post("/x/", headers=KEY)
        retry = await client.post("/x/", headers=KEY)
        other_body = await client.post("/x/", headers=KEY, json={"other": True})
    assert "part 1" in first.text
    assert retry.status_code == 409
    assert retry.json()["error"]["code"] == "idempotency_response_not_stored"
    assert "retry-after" not in retry.headers  # waiting does not help
    assert other_body.json()["error"]["code"] == "idempotency_key_mismatch"
    assert handler.runs == 1


async def test_a_retried_file_is_refused_instead_of_sent_empty(tmp_path: Path) -> None:
    (tmp_path / "report.txt").write_text("report")
    runs: list[int] = []

    async def handler() -> Response:
        runs.append(1)
        return await Response.file(tmp_path / "report.txt")

    async with app_for(handler, MemoryStore(max_entries=1000)) as client:
        first = await client.post("/x/", headers=KEY)
        retry = await client.post("/x/", headers=KEY)
    assert first.text == "report"
    assert retry.json()["error"]["code"] == "idempotency_response_not_stored"
    assert len(runs) == 1


async def test_a_response_the_store_rejects_is_refused_on_retry(caplog: pytest.LogCaptureFixture) -> None:
    store = FaultyStore()
    store.max_value = 1000
    handler = Counter(lambda run: Response(b"x" * 5000))
    async with app_for(handler, store) as client:
        first = await client.post("/x/", headers=KEY)
        retry = await client.post("/x/", headers=KEY)
    assert (first.status_code, len(first.content)) == (200, 5000)
    assert retry.json()["error"]["code"] == "idempotency_response_not_stored"
    assert handler.runs == 1
    assert "could not store" in caplog.text


async def test_a_large_response_is_replayed_in_full() -> None:
    handler = Counter(lambda run: Response(b"x" * 3_000_000))
    async with app_for(handler, MemoryStore(max_entries=1000)) as client:
        first = await client.post("/x/", headers=KEY)
        retry = await client.post("/x/", headers=KEY)
    assert first.content == retry.content
    assert handler.runs == 1


async def test_a_handler_longer_than_the_lease_keeps_its_key() -> None:
    store = FaultyStore()
    handler = Counter(seconds=2.4)
    async with app_for(handler, store, lock_ttl=1.5) as client:
        first = asyncio.ensure_future(client.post("/x/", headers=KEY))
        await asyncio.sleep(1.8)
        during = await client.post("/x/", headers=KEY)
        assert (await first).json() == {"run": 1}
        renewals = store.renewals
        await asyncio.sleep(0.7)
        assert (await client.post("/x/", headers=KEY)).json() == {"run": 1}
    assert during.status_code == 409
    assert handler.runs == 1
    assert store.renewals == renewals > 0  # renewing ends with the request


async def test_a_failed_renewal_is_logged_and_tried_again(caplog: pytest.LogCaptureFixture) -> None:
    store = FaultyStore()
    store.failing = {"expire"}
    async with app_for(Counter(seconds=0.5), store, lock_ttl=0.6) as client:
        assert (await client.post("/x/", headers=KEY)).status_code == 200
    assert store.renewals >= 2
    assert "could not renew" in caplog.text


async def test_the_key_of_a_process_that_died_is_free_after_lock_ttl() -> None:
    store = MemoryStore(max_entries=1000)
    handler = Counter()
    async with app_for(handler, store, lock_ttl=0.4) as client:
        await client.post("/x/", headers=KEY)
        # What a killed process leaves behind: its lease, and no response.
        (record,) = [key for key in store._map._data if ":rec:" in key]
        await store.delete(record)
        await store.set_if_absent(record.replace(":rec:", ":lock:"), b"dead", ttl=0.4)
        blocked = await client.post("/x/", headers=KEY)
        await asyncio.sleep(0.5)
        again = await client.post("/x/", headers=KEY)
    assert blocked.status_code == 409
    assert again.json() == {"run": 2}


async def test_a_store_that_fails_after_the_handler_does_not_fail_the_request(
    caplog: pytest.LogCaptureFixture,
) -> None:
    store = FaultyStore()
    store.failing = {"set"}
    handler = Counter()
    async with app_for(handler, store, lock_ttl=0.5) as client:
        first = await client.post("/x/", headers=KEY)
        retry = await client.post("/x/", headers=KEY)
        await asyncio.sleep(0.6)
        store.failing = set()
        late = await client.post("/x/", headers=KEY)
    assert (first.status_code, first.json()) == (200, {"run": 1})
    assert retry.status_code == 409  # the lease stays, so an immediate retry does not run twice
    assert late.json() == {"run": 2}
    assert "store is down" in caplog.text


async def test_a_lease_that_cannot_be_released_does_not_fail_the_request(
    caplog: pytest.LogCaptureFixture,
) -> None:
    store = FaultyStore()
    store.failing = {"delete"}
    async with app_for(Counter(), store) as client:
        first = await client.post("/x/", headers=KEY)
        retry = await client.post("/x/", headers=KEY)
    assert first.json() == retry.json() == {"run": 1}
    assert "could not release" in caplog.text


async def test_a_response_is_stored_although_the_request_timed_out_while_storing() -> None:
    store = FaultyStore()
    store.set_delay = 0.6
    handler = Counter()
    async with app_for(handler, store, timeout=0.3) as client:
        first = await client.post("/x/", headers=KEY)
        await asyncio.sleep(0.6)
        retry = await client.post("/x/", headers=KEY)
    assert first.status_code == 504
    assert retry.json() == {"run": 1}
    assert handler.runs == 1


async def test_a_handler_that_timed_out_runs_again() -> None:
    handler = Counter(seconds=0.6)
    async with app_for(handler, MemoryStore(max_entries=1000), timeout=0.3) as client:
        assert (await client.post("/x/", headers=KEY)).status_code == 504
        handler._seconds = 0
        assert (await client.post("/x/", headers=KEY)).json() == {"run": 2}


async def test_an_expired_response_is_forgotten() -> None:
    handler = Counter()
    async with app_for(handler, MemoryStore(max_entries=1000), ttl=0.3) as client:
        await client.post("/x/", headers=KEY)
        await asyncio.sleep(0.4)
        assert (await client.post("/x/", headers=KEY)).json() == {"run": 2}


async def test_openapi_describes_the_key_and_the_refusals() -> None:
    from lauren import Json

    @controller("/doc")
    class Documented:
        @post("/required")
        @idempotent(header="X-Request-Key")
        async def required(self) -> dict: ...

        @post("/optional")
        @idempotent(required=False)
        async def optional(self, body: Json[list[int]]) -> dict: ...

        @post("/plain")
        async def plain(self) -> dict: ...

    @module(imports=[CacheModule.for_root()], controllers=[Documented])
    class DocModule: ...

    spec = LaurenFactory.create(DocModule).openapi()
    required, optional, plain = (
        spec["paths"][f"/doc/{name}"]["post"] for name in ("required", "optional", "plain")
    )
    (header,) = required["parameters"]
    assert (header["name"], header["in"], header["required"]) == ("X-Request-Key", "header", True)
    assert header["schema"] == {"type": "string", "minLength": 1, "maxLength": 255}
    assert optional["parameters"][0]["name"] == "Idempotency-Key"
    assert optional["parameters"][0]["required"] is False
    assert {"400", "409", "422"} <= set(required["responses"]) & set(optional["responses"])
    schemas = [
        next(iter(operation["responses"]["422"]["content"].values()))["schema"]
        for operation in (required, optional)
    ]
    envelope = {"$ref": "#/components/schemas/LaurenErrorEnvelope"}
    assert schemas[0] == envelope
    assert schemas[1] == {"anyOf": [{"$ref": "#/components/schemas/LaurenValidationErrorEnvelope"}, envelope]}
    assert not plain.get("parameters") and not {"400", "409"} & set(plain["responses"])
