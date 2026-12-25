"""``ProxyConfig`` through a running app: request URL model with trusted and untrusted peers."""

from __future__ import annotations

import logging

import pytest

from lauren import LaurenFactory, controller, get, middleware, module
from lauren._asgi._debug import is_loopback
from lauren._urls._forwarded import compile_proxy, resolve_forwarded
from lauren.exceptions import StartupError
from lauren.middlewares import rate_limit
from lauren.testing import TestClient
from lauren.types import Headers, Request, Response
from lauren.urls import ProxyConfig

SPOOF = {
    "x-forwarded-for": "198.51.100.66",
    "x-forwarded-proto": "https",
    "x-forwarded-host": "evil.example",
    "x-forwarded-prefix": "/evil",
}
PROXIED = {
    "x-forwarded-for": "198.51.100.66, 203.0.113.9",
    "x-forwarded-proto": "https",
    "x-forwarded-host": "api.example.com",
    "x-forwarded-prefix": "/backend",
}


def _view(request: Request) -> dict:
    return {
        "client": request.client.host,
        "scheme": request.scheme,
        "host": request.host,
        "port": request.port,
        "root_path": request.root_path,
        "base_url": request.base_url,
        "full_url": request.full_url,
    }


@controller("/whoami")
class WhoAmI:
    @get("/")
    async def whoami(self, request: Request) -> dict:
        return _view(request)


@middleware()
class SeenByMiddleware:
    async def dispatch(self, request: Request, call_next) -> Response:
        response = await call_next(request)
        return response.with_header("x-seen-client", str(request.client.host))


@module(controllers=[WhoAmI])
class AppModule:
    pass


def _app(**kwargs: object):
    return LaurenFactory.create(AppModule, global_middlewares=[SeenByMiddleware], **kwargs)


TRUSTING = ProxyConfig(trusted=["10.0.0.0/8"], trust_host=True, trust_port=True, trust_prefix=True)


def test_without_proxy_config_forwarding_headers_are_ignored() -> None:
    with TestClient(_app(), client=("10.0.0.5", 4000)) as client:
        body = client.get("/whoami/", headers=PROXIED).json()

    assert body == {
        "client": "10.0.0.5",
        "scheme": "http",
        "host": "testserver",
        "port": 80,
        "root_path": "",
        "base_url": "http://testserver/",
        "full_url": "http://testserver/whoami/",
    }


def test_trusted_proxy_sets_client_scheme_host_and_prefix() -> None:
    with TestClient(_app(proxy=TRUSTING), client=("10.0.0.5", 4000)) as client:
        response = client.get("/whoami/", headers=PROXIED)

    assert response.json() == {
        "client": "203.0.113.9",
        "scheme": "https",
        "host": "api.example.com",
        "port": 443,
        "root_path": "/backend",
        "base_url": "https://api.example.com/backend/",
        "full_url": "https://api.example.com/backend/whoami/",
    }
    assert response.header("x-seen-client") == "203.0.113.9"


def test_untrusted_peer_cannot_spoof_anything() -> None:
    with TestClient(_app(proxy=TRUSTING), client=("198.51.100.1", 4000)) as client:
        body = client.get("/whoami/", headers=SPOOF).json()

    assert (body["client"], body["scheme"], body["host"], body["root_path"]) == (
        "198.51.100.1",
        "http",
        "testserver",
        "",
    )


def test_forwarded_port_applies_to_the_host_header() -> None:
    with TestClient(_app(proxy=TRUSTING), client=("10.0.0.5", 4000)) as client:
        body = client.get(
            "/whoami/",
            headers={"host": "api.example.com", "x-forwarded-proto": "https", "x-forwarded-port": "8443"},
        ).json()

    assert body["base_url"] == "https://api.example.com:8443/"


NGINX = {"x-forwarded-for": "203.0.113.9", "x-forwarded-proto": "https"}


@pytest.mark.parametrize(
    ("headers", "sent"),
    [
        ("x-forwarded", {"x-forwarded-host": "evil.example", "x-forwarded-port": "6666"}),
        ("forwarded", {"forwarded": "for=203.0.113.9;proto=https;host=evil.example"}),
        ("both", {"forwarded": 'for=203.0.113.9;proto=https;host="evil.example:6666"'}),
    ],
)
def test_a_client_cannot_choose_host_and_port_through_a_proxy_that_passes_them_on(
    headers: str, sent: dict
) -> None:
    proxy = ProxyConfig(trusted=["10.0.0.0/8"], headers=headers)  # type: ignore[arg-type]
    with TestClient(_app(proxy=proxy), client=("10.0.0.5", 4000)) as client:
        body = client.get("/whoami/", headers={"host": "shop.example", **NGINX, **sent}).json()

    assert body["base_url"] == "https://shop.example/"
    assert body["client"] == "203.0.113.9"


def _ignored(caplog: pytest.LogCaptureFixture) -> list[str]:
    return [
        r.getMessage() for r in caplog.records if r.name == "lauren.proxy" and "ignored" in r.getMessage()
    ]


def test_an_ignored_host_is_logged_once(caplog: pytest.LogCaptureFixture) -> None:
    proxy = ProxyConfig(trusted=["10.0.0.0/8"])
    with TestClient(_app(proxy=proxy), client=("10.0.0.5", 4000)) as client:
        for same in ("shop.example", "SHOP.example", "shop.example:443", "not a host"):
            client.get("/whoami/", headers={"host": "shop.example", "x-forwarded-host": same})
        assert _ignored(caplog) == []
        for other in ("evil.example", "other.example"):
            client.get("/whoami/", headers={"host": "shop.example", "x-forwarded-host": other})

    (message,) = _ignored(caplog)
    assert "X-Forwarded-Host 'evil.example'" in message and "'shop.example'" in message
    assert "trust_host=True" in message


def test_the_logged_host_is_short_and_on_one_line(caplog: pytest.LogCaptureFixture) -> None:
    long = ".".join(["a" * 60] * 4)
    sent = [("host", "x\r\nINFO forged \x1b[31m\u2028" + "b" * 5000), ("x-forwarded-host", long)]
    resolve_forwarded(compile_proxy(ProxyConfig(trusted=["10.0.0.0/8"])), "10.0.0.5", Headers(sent))

    (message,) = _ignored(caplog)
    assert len(message) < 600 and message.isprintable()


def test_trust_host_logs_nothing(caplog: pytest.LogCaptureFixture) -> None:
    with TestClient(_app(proxy=TRUSTING), client=("10.0.0.5", 4000)) as client:
        client.get("/whoami/", headers=PROXIED)
    assert _ignored(caplog) == []


@pytest.mark.parametrize(
    ("options", "warns"),
    [
        ({}, None),
        ({"headers": "forwarded"}, None),
        ({"headers": "both"}, 'headers="both"'),
        ({"server_applied": True}, "server_applied=True"),
        ({"server_applied": True, "trust_host": True}, None),
        ({"server_applied": True, "trust_prefix": True}, None),
    ],
)
def test_startup_warns_about_options_that_cannot_be_safe_or_do_nothing(
    options: dict, warns: str | None, caplog: pytest.LogCaptureFixture
) -> None:
    _app(proxy=ProxyConfig(trusted=["10.0.0.0/8"], **options))
    logged = {r.getMessage() for r in caplog.records if "ProxyConfig" in r.getMessage()}
    assert len(logged) == (0 if warns is None else 1)
    assert all(warns is not None and warns in message for message in logged)


def test_rfc7239_forwarded_header() -> None:
    proxy = ProxyConfig(trusted=["10.0.0.0/8"], headers="forwarded", trust_host=True)

    with TestClient(_app(proxy=proxy), client=("10.0.0.5", 4000)) as client:
        body = client.get(
            "/whoami/", headers={"forwarded": 'for="[2001:db8::7]";proto=https;host=v6.example'}
        ).json()

    assert (body["client"], body["scheme"], body["host"]) == ("2001:db8::7", "https", "v6.example")


def test_an_unknown_client_is_nobody() -> None:
    """Junk in ``Forwarded`` must not look like the proxy to guards, limits and debug pages."""
    proxy = ProxyConfig(trusted=["10.0.0.0/8", "127.0.0.1"], headers="forwarded")
    for peer in ("10.0.0.5", "127.0.0.1"):
        with TestClient(_app(proxy=proxy), client=(peer, 4000)) as client:
            response = client.get("/whoami/", headers={"forwarded": 'for="junk'})
            assert response.json()["client"] == "unknown"
            assert not is_loopback(response.json()["client"])


def test_all_unknown_clients_share_one_rate_limit() -> None:
    proxy = ProxyConfig(trusted=["10.0.0.0/8"], headers="forwarded")
    app = LaurenFactory.create(AppModule, proxy=proxy, global_middlewares=[rate_limit(per_minute=2)])
    with TestClient(app, client=("10.0.0.5", 4000)) as client:

        def status(forwarded: str) -> int:
            return client.get("/whoami/", headers={"forwarded": forwarded}).status_code

        assert [status(junk) for junk in ('for="a', "for=unknown", "x")] == [200, 200, 429]
        assert status("for=203.0.113.9") == 200


def test_unix_socket_peer_can_be_trusted() -> None:
    with TestClient(_app(proxy=ProxyConfig(trusted=["unix"])), client=None) as client:
        body = client.get("/whoami/", headers={"x-forwarded-for": "203.0.113.9"}).json()

    assert body["client"] == "203.0.113.9"


def test_server_applied_proxy_headers_are_not_applied_twice() -> None:
    proxy = ProxyConfig(trusted=["10.0.0.0/8"], server_applied=True, trust_host=True)

    with TestClient(_app(proxy=proxy), client=("10.0.0.5", 4000)) as client:
        body = client.get("/whoami/", headers=PROXIED).json()

    assert (body["client"], body["scheme"], body["host"]) == ("10.0.0.5", "http", "api.example.com")


def test_mounted_sub_app_receives_the_resolved_scope() -> None:
    seen: dict = {}

    async def sub_app(scope, receive, send) -> None:
        seen.update(
            client=scope["client"],
            scheme=scope["scheme"],
            root_path=scope["root_path"],
            host=dict(scope["headers"])[b"host"],
        )
        await send({"type": "http.response.start", "status": 204, "headers": []})
        await send({"type": "http.response.body", "body": b""})

    app = _app(proxy=TRUSTING, mounts={"/legacy": sub_app})
    with TestClient(app, client=("10.0.0.5", 4000)) as client:
        client.get("/legacy/x", headers=PROXIED)

    assert seen == {
        "client": ("203.0.113.9", 0),
        "scheme": "https",
        "root_path": "/backend/legacy",
        "host": b"api.example.com",
    }


def test_mounted_lauren_app_builds_urls_from_the_resolved_scope() -> None:
    child = LaurenFactory.create(AppModule)
    app = _app(proxy=TRUSTING, mounts={"/v1": child})

    with TestClient(app, client=("10.0.0.5", 4000)) as client:
        body = client.get("/v1/whoami/", headers=PROXIED).json()

    assert body["full_url"] == "https://api.example.com/backend/v1/whoami/"
    assert body["client"] == "203.0.113.9"


def test_mount_from_an_untrusted_peer_keeps_the_original_scope() -> None:
    child = LaurenFactory.create(AppModule)
    app = _app(proxy=TRUSTING, mounts={"/v1": child})

    with TestClient(app, client=("198.51.100.1", 4000)) as client:
        body = client.get("/v1/whoami/", headers=SPOOF).json()

    assert body["full_url"] == "http://testserver/v1/whoami/"


@pytest.mark.parametrize("trusted", [["10.0.0.0/33"], ["nope"], []])
def test_bad_trusted_entries_fail_at_startup(trusted: list[str]) -> None:
    with pytest.raises(StartupError) as info:
        LaurenFactory.create(AppModule, proxy=ProxyConfig(trusted=trusted))

    assert info.value.detail["reason"] == "invalid_proxy_config"


def test_trusting_every_peer_logs_a_warning(caplog: pytest.LogCaptureFixture) -> None:
    with caplog.at_level(logging.WARNING, logger="lauren"):
        LaurenFactory.create(AppModule, proxy=ProxyConfig(trusted=["*"]))

    assert any("client-controlled" in record.getMessage() for record in caplog.records)


@pytest.mark.parametrize("value", ["api.example.com", "ftp://h", "https://h/?q", 42])
def test_invalid_public_base_url_fails_at_startup(value: object) -> None:
    with pytest.raises(StartupError) as info:
        LaurenFactory.create(AppModule, public_base_url=value)  # type: ignore[arg-type]

    assert info.value.detail["reason"] == "invalid_public_base_url"


def test_interior_hop_does_not_trust_unattributed_proto_or_host() -> None:
    proxy = ProxyConfig(trusted=["10.0.0.0/8"], max_hops=2)
    headers = {
        "x-forwarded-for": "203.0.113.9, 10.0.0.7",
        "x-forwarded-proto": "https",  # too few values for hop 2
        "x-forwarded-host": "evil.example",
    }

    with TestClient(_app(proxy=proxy), client=("10.0.0.5", 4000)) as client:
        body = client.get("/whoami/", headers=headers).json()

    assert body["client"] == "203.0.113.9"
    assert body["scheme"] == "http"
    assert body["host"] == "testserver"
