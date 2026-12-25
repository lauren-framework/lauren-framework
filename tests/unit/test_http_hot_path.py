"""Each request-path shortcut gives the same result as the general path it skips."""

from __future__ import annotations

import asyncio
import collections
import json
from typing import Any, AsyncIterator, Protocol, runtime_checkable

import pytest

from lauren._arena import RequestArena
from lauren._asgi import _coerce_to_response, _send_response
from lauren._di import DIContainer
from lauren.decorators import injectable
from lauren.exceptions import MissingProviderError, ProtocolAmbiguityError
from lauren.serialization import StdlibJSONEncoder
from lauren.types import Headers, MutableHeaders, Response, Scope

# -- The provider choice the container remembers ---------------------------------


@injectable()
class _Service:
    pass


@injectable()
class _OtherService:
    pass


class _ModuleA:
    pass


class _ModuleB:
    pass


async def test_a_remembered_provider_does_not_leak_to_a_module_that_cannot_see_it() -> None:
    container = DIContainer()
    container.register(_Service, owning_module=_ModuleA)
    container.set_visible(_ModuleA, frozenset({_Service}))
    container.set_visible(_ModuleB, frozenset())
    container.compile()
    first = await container.resolve(_Service, owning_module=_ModuleA)
    assert await container.resolve(_Service, owning_module=_ModuleA) is first
    for _ in range(2):  # a failed lookup is never remembered
        with pytest.raises(MissingProviderError):
            await container.resolve(_Service, owning_module=_ModuleB)


async def test_changing_visibility_forgets_the_remembered_provider() -> None:
    container = DIContainer()
    container.register(_Service, owning_module=_ModuleA)
    container.set_visible(_ModuleB, frozenset({_Service}))
    await container.resolve(_Service, owning_module=_ModuleB)
    container.set_visible(_ModuleB, frozenset())
    with pytest.raises(MissingProviderError):
        await container.resolve(_Service, owning_module=_ModuleB)


async def test_a_late_binding_forgets_the_remembered_provider() -> None:
    @runtime_checkable
    class Port(Protocol):
        def run(self) -> None: ...

    @injectable(provides=[Port])
    class First:
        def run(self) -> None: ...

    @injectable(provides=[Port])
    class Second:
        def run(self) -> None: ...

    container = DIContainer()
    container.register(First)
    assert isinstance(await container.resolve(Port), First)
    container.register(Second)
    with pytest.raises(ProtocolAmbiguityError):
        await container.resolve(Port)


async def test_a_remembered_request_scoped_provider_still_builds_one_instance_per_request() -> None:
    @injectable(scope=Scope.REQUEST)
    class PerRequest:
        pass

    container = DIContainer()
    container.register(PerRequest)
    container.compile()
    one: dict[Any, Any] = {}
    two: dict[Any, Any] = {}
    a = await container.resolve(PerRequest, request_cache=one)
    assert await container.resolve(PerRequest, request_cache=one) is a
    assert await container.resolve(PerRequest, request_cache=two) is not a


async def test_a_framework_value_wins_over_a_remembered_provider() -> None:
    container = DIContainer()
    container.register(_Service)
    await container.resolve(_Service)
    supplied = _Service()
    assert await container.resolve(_Service, framework_values={_Service: supplied}) is supplied


# -- The prebuilt JSON encoders --------------------------------------------------


@pytest.mark.parametrize(
    "value",
    [
        {"a": 1, "b": [1.5, None, True], "c": {"d": "é ☃"}},
        {2: "int key", None: "none key", True: "bool key"},
        [],
        "text",
        float("inf"),
        {"nested": {1, 2}},  # goes through the default callback
        collections.OrderedDict(z=1, a=2),
    ],
)
def test_the_prebuilt_encoders_write_what_json_dumps_writes(value: Any) -> None:
    encoder = StdlibJSONEncoder(default=sorted)
    assert encoder.encode(value) == json.dumps(value, default=sorted, ensure_ascii=False).encode()
    assert (
        encoder.encode_compact(value)
        == json.dumps(value, default=sorted, ensure_ascii=False, separators=(",", ":")).encode()
    )


def test_a_prebuilt_encoder_keeps_no_state_after_an_error() -> None:
    def refuse(value: Any) -> Any:
        raise TypeError("no")

    encoder = StdlibJSONEncoder(default=refuse)
    shared: dict[str, Any] = {"x": 1}
    circular: dict[str, Any] = {"shared": shared}
    circular["self"] = circular
    for _ in range(2):
        with pytest.raises(ValueError, match="Circular reference"):
            encoder.encode_compact(circular)
        with pytest.raises(TypeError, match="no"):
            encoder.encode_compact({"shared": shared, "bad": object()})
        assert encoder.encode_compact(shared) == b'{"x":1}'


def test_a_default_callback_may_use_the_same_encoder() -> None:
    class Money:
        pass

    def default(value: Any) -> Any:
        return encoder.encode_compact({"amount": 1}).decode()

    encoder = StdlibJSONEncoder(default=default)
    assert json.loads(encoder.encode_compact([Money(), Money()])) == ['{"amount":1}'] * 2


# -- Responses and headers -------------------------------------------------------


@pytest.mark.parametrize("headers", [None, Headers(), MutableHeaders()])
def test_a_response_without_headers_gets_only_its_media_type(headers: Any) -> None:
    assert Response(b"x", headers=headers, media_type="text/plain").headers.raw() == [
        ("content-type", "text/plain")
    ]
    assert Response(b"x", headers=headers).headers.raw() == []


def test_given_headers_are_copied_and_their_content_type_wins() -> None:
    given = MutableHeaders([("X-A", "1"), ("Content-Type", "text/csv")])
    response = Response(b"x", headers=given, media_type="text/plain")
    assert response.headers.raw() == [("x-a", "1"), ("content-type", "text/csv")]
    response.headers.set("x-a", "2")
    assert given["x-a"] == "1"


def test_responses_never_share_a_header_container() -> None:
    one, two = Response.json({}), Response.json({})
    one.headers.set("x-only-one", "1")
    assert "x-only-one" not in two.headers


def test_scope_headers_decode_like_the_public_constructor() -> None:
    raw = [(b"X-Upper", b"V"), (b"cookie", b"a=1"), (b"cookie", b"b=2"), (b"x-latin", b"\xe9")]
    decoded = Headers._from_asgi(raw)
    assert type(decoded) is Headers
    assert decoded.raw() == Headers([(k.decode("latin-1"), v.decode("latin-1")) for k, v in raw]).raw()
    assert decoded["x-upper"] == "V" and decoded.getall("Cookie") == ["a=1", "b=2"]


def test_a_plain_dict_and_a_dict_subclass_render_the_same_response() -> None:
    fast = _coerce_to_response({"a": 1, "status": 201})
    general = _coerce_to_response(collections.OrderedDict(a=1, status=201))
    assert (fast.status, fast.body, fast.headers.raw()) == (
        general.status,
        general.body,
        general.headers.raw(),
    )
    assert _coerce_to_response(({"a": 1}, 201)).status == 201


async def _sent(response: Response) -> list[dict[str, Any]]:
    messages: list[dict[str, Any]] = []

    async def send(message: dict[str, Any]) -> None:
        messages.append(message)

    await _send_response(response, send)
    return messages


async def test_a_buffered_response_replaces_every_declared_content_length() -> None:
    headers = Headers([("content-length", "99"), ("x-a", "1"), ("Content-Length", "7"), ("x-a", "2")])
    start, body = await _sent(Response(b"abc", headers=headers))
    assert start["headers"] == [(b"x-a", b"1"), (b"x-a", b"2"), (b"content-length", b"3")]
    assert body["body"] == b"abc"


async def test_a_streamed_response_keeps_its_declared_content_length() -> None:
    async def chunks() -> AsyncIterator[bytes]:
        yield b"abc"

    start, *_ = await _sent(Response(headers=Headers([("content-length", "3")]), stream=chunks()))
    assert start["headers"] == [(b"content-length", b"3")]


# -- The arena lease -------------------------------------------------------------


async def test_cancelling_a_request_returns_its_lease_cleared() -> None:
    arena = RequestArena()
    entered = asyncio.Event()

    async def hold() -> None:
        async with arena.lease() as alloc:
            alloc.kwargs["secret"] = 1
            entered.set()
            await asyncio.sleep(60)

    task = asyncio.create_task(hold())
    await entered.wait()
    task.cancel()
    with pytest.raises(asyncio.CancelledError):
        await task
    assert (arena.pooled(), arena.stats.in_flight) == (1, 0)
    async with arena.lease() as alloc:
        assert alloc.kwargs == {}
