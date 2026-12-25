"""The built-in middlewares and logging together with the core features they overlap."""

from __future__ import annotations

from typing import Any

import pytest

from lauren import (
    LaurenFactory,
    ObservabilityConfig,
    ProxyConfig,
    Request,
    StartupError,
    controller,
    current_context,
    get,
    injectable,
    module,
    post,
)
from lauren.logging import (
    ContextvarsProcessor,
    InMemoryBackend,
    LoggingConfig,
    LoggingModule,
    LoggingService,
    request_logging,
)
from lauren.middlewares import body_size_limit, cors, https_redirect, rate_limit, request_id, trusted_hosts
from lauren.testing import TestClient


@controller("")
class Api:
    @get("/ids")
    async def ids(self, request: Request) -> dict[str, Any]:
        context = current_context()
        assert context is not None
        return {"state": request.state.get("request_id"), "context": context.request_id}

    @post("/echo")
    async def echo(self) -> dict[str, bool]:
        return {"ok": True}


def _client(
    *middlewares: type, client: tuple[str, int] | None = None, **create: Any
) -> tuple[TestClient, Any]:
    backend = InMemoryBackend()

    @module(
        imports=[
            LoggingModule.for_root(LoggingConfig(backend=backend, processors=[ContextvarsProcessor()])),
        ],
        controllers=[Api],
    )
    class App: ...

    app = LaurenFactory.create(App, global_middlewares=list(middlewares), **create)
    return (TestClient(app, client=client) if client else TestClient(app)), backend


# --- one request id, whoever chose it ---------------------------------------


@pytest.mark.parametrize(
    "stack",
    [
        [request_id()],
        [request_logging()],
        [request_id(), request_logging()],
        [request_logging(), request_id()],
        [request_id(generator=lambda: "made-here"), request_logging()],
        [request_id(trust_inbound=False), request_logging()],
        [request_id(trust_inbound=False), request_id()],
    ],
)
@pytest.mark.parametrize("echo", [False, True])
@pytest.mark.parametrize("inbound", [None, "client-1", "Root=1-67891233;Parent=ab", "not valid"])
def test_there_is_one_request_id(stack, echo, inbound):
    client, backend = _client(*stack, observability=ObservabilityConfig(echo_request_id=echo))
    headers = {} if inbound is None else {"x-request-id": inbound}
    response = client.get("/ids", headers=headers)
    body = response.json()
    assert body["state"] == body["context"]
    assert response.headers.getall("x-request-id") == [body["state"]]
    for record in backend.records:
        assert record.extra["request_id"] == body["state"]


def test_an_inner_middleware_may_still_refuse_the_id():
    client, _ = _client(request_logging(), request_id(trust_inbound=False))
    response = client.get("/ids", headers={"x-request-id": "client-1"})
    body = response.json()
    assert body["state"] == body["context"] == response.header("x-request-id") != "client-1"


@pytest.mark.parametrize("inner", [request_id(), request_logging()])
@pytest.mark.parametrize("outer", [request_id(trust_inbound=False), request_logging(trust_inbound=False)])
def test_an_inner_middleware_does_not_bring_back_an_id_the_edge_refused(outer, inner):
    client, _ = _client(outer, inner)
    response = client.get("/ids", headers={"x-request-id": "client-1"})
    assert response.json()["state"] != "client-1"
    assert response.header("x-request-id") != "client-1"


@pytest.mark.parametrize("factory", [request_id, request_logging])
def test_an_untrusted_id_does_not_come_in_through_the_frameworks_header(factory):
    client, _ = _client(factory(trust_inbound=False, header_name="x-correlation-id"))
    response = client.get("/ids", headers={"x-request-id": "client-1"})
    assert response.header("x-correlation-id") == response.json()["context"] != "client-1"


@pytest.mark.parametrize("factory", [request_id, request_logging])
def test_the_configured_id_factory_is_used(factory):
    client, _ = _client(
        factory(), observability=ObservabilityConfig(request_id_factory=lambda: "from-config")
    )
    assert client.get("/ids").json() == {"state": "from-config", "context": "from-config"}


def test_the_id_echoed_under_two_headers_is_the_same():
    client, _ = _client(
        request_id(header_name="x-correlation-id"), observability=ObservabilityConfig(echo_request_id=True)
    )
    response = client.get("/ids")
    assert response.header("x-correlation-id") == response.header("x-request-id")


# --- errors in the application's format --------------------------------------


@pytest.mark.parametrize(
    ("stack", "send", "status", "code"),
    [
        ([rate_limit(per_second=0.001, capacity=1)], {"path": "/ids", "twice": True}, 429, "rate_limited"),
        ([trusted_hosts(allowed_hosts=["example.com"])], {"path": "/ids"}, 400, "untrusted_host"),
        ([body_size_limit(max_bytes=3)], {"path": "/echo", "json": {"a": 1}}, 413, "request_body_too_large"),
    ],
)
def test_errors_follow_error_format(stack, send, status, code):
    def answer(**create: Any) -> Any:
        client, _ = _client(cors(), *stack, **create)
        call = client.post if "json" in send else client.get
        kwargs = {"json": send["json"]} if "json" in send else {}
        if send.get("twice"):
            call(send["path"], **kwargs)
        return call(send["path"], headers={"origin": "https://a.example"}, **kwargs)

    response = answer(error_format="rfc9457", problem_type_base="https://errors.example/")
    assert response.status_code == status
    assert response.header("content-type") == "application/problem+json"
    problem = response.json()
    assert (problem["status"], problem["code"]) == (status, code)
    assert problem["type"] == f"https://errors.example/{code}"
    assert problem["instance"] == send["path"]
    # Answered inside the outer middlewares, so a browser can read the error.
    assert response.header("access-control-allow-origin") == "*"

    default = answer()
    assert default.status_code == status
    assert default.json()["error"]["code"] == code


# --- trusted proxies ----------------------------------------------------------


def test_trusted_hosts_checks_the_forwarded_host_even_when_the_proxys_own_is_odd():
    client, _ = _client(
        trusted_hosts(allowed_hosts=["example.com"]),
        client=("10.0.0.1", 1),
        proxy=ProxyConfig(trusted=["10.0.0.0/8"], trust_host=True),
    )
    good = {"host": "back_end..local", "x-forwarded-host": "example.com"}
    assert client.get("/ids", headers=good).status_code == 200
    bad = {"host": "example.com", "x-forwarded-host": "evil.example"}
    assert client.get("/ids", headers=bad).status_code == 400


def test_a_forwarded_host_from_a_stranger_is_ignored():
    client, _ = _client(
        trusted_hosts(allowed_hosts=["example.com"]),
        client=("192.0.2.1", 1),
        proxy=ProxyConfig(trusted=["10.0.0.0/8"], trust_host=True),
    )
    headers = {"host": "evil.example", "x-forwarded-host": "example.com"}
    assert client.get("/ids", headers=headers).status_code == 400


@pytest.mark.parametrize("bad", ["proxy.local", "10.0.0.0/99"])
def test_https_redirect_reports_a_bad_proxy(bad):
    with pytest.raises(
        ValueError, match=r"https_redirect\.trusted_proxies.*" + bad.replace(".", r"\.")
    ) as info:
        https_redirect(trusted_proxies=[bad])
    assert isinstance(info.value, StartupError)


# --- LoggingModule as a configurable module ----------------------------------


@injectable()
class Worker:
    def __init__(self, log: LoggingService) -> None:
        self.log = log


async def test_a_global_logging_module_is_visible_everywhere():
    backend = InMemoryBackend()

    @module(providers=[Worker], exports=[Worker])
    class Feature: ...

    @module(imports=[LoggingModule.for_root(LoggingConfig(backend=backend), is_global=True), Feature])
    class App: ...

    app = LaurenFactory.create(App)
    (await app.container.resolve(Worker)).log.info("hello")
    assert backend.messages() == ["hello"]


def test_the_template_cannot_be_imported_unconfigured():
    @module(imports=[LoggingModule])
    class App: ...

    with pytest.raises(StartupError, match="for_root"):
        LaurenFactory.create(App)


def test_one_async_factory_is_one_module():
    def make() -> LoggingConfig:
        return LoggingConfig(backend=InMemoryBackend())

    first = LoggingModule.for_root_async(make)
    assert LoggingModule.for_root_async(use_factory=make) is first
    with pytest.raises(TypeError, match="one factory"):
        LoggingModule.for_root_async()
