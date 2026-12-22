"""A versioned API end to end: two generations, one shared service, docs, clients and retirement."""

from __future__ import annotations

import importlib
import sys
from dataclasses import dataclass
from datetime import date, datetime, timezone
from typing import Any

import pytest

from lauren import (
    VERSION_NEUTRAL,
    Created,
    Deprecation,
    Json,
    LaurenFactory,
    NotFoundError,
    Scope,
    Versioning,
    controller,
    deprecated,
    get,
    injectable,
    module,
    post,
    raises,
    version,
)
from lauren.client import generate_python_client
from lauren.testing import TestClient


@dataclass
class UserV1:
    id: int
    name: str


@dataclass
class UserV2:
    id: int
    first: str
    last: str


@dataclass
class CreateUserV2:
    first: str
    last: str


@injectable(scope=Scope.SINGLETON)
class UserService:
    def __init__(self) -> None:
        self.rows = {1: ("Ada", "Lovelace")}

    def get(self, id: int) -> tuple[str, str]:
        if id not in self.rows:
            raise NotFoundError(f"no user {id}")
        return self.rows[id]

    def add(self, first: str, last: str) -> int:
        id = max(self.rows) + 1
        self.rows[id] = (first, last)
        return id


@version("1")
@deprecated(
    on=date(2026, 1, 1),
    sunset=date(2027, 1, 1),
    successor="users.show",
    link="https://docs.example.com/migrate-v2",
    after_sunset="gone",
)
@controller("/users", name="users")
class UsersV1:
    def __init__(self, users: UserService) -> None:
        self.users = users

    @raises(NotFoundError)
    @get("/{id:int}", name="show")
    async def show(self, id: int) -> UserV1:
        return UserV1(id, " ".join(self.users.get(id)))


@version("2")
@controller("/users", name="users")
class UsersV2:
    def __init__(self, users: UserService) -> None:
        self.users = users

    @raises(NotFoundError)
    @get("/{id:int}", name="show")
    async def show(self, id: int) -> UserV2:
        return UserV2(id, *self.users.get(id))

    @post("/", name="create")
    async def create(self, body: Json[CreateUserV2]) -> Created[UserV2]:
        return Created(UserV2(self.users.add(body.first, body.last), body.first, body.last))


@version(VERSION_NEUTRAL)
@controller("/status")
class Status:
    @get("/")
    async def status(self) -> dict[str, str]:
        return {"status": "ok"}


def build(versioning: Versioning, **options: Any) -> Any:
    @module(controllers=[UsersV1, UsersV2, Status], providers=[UserService])
    class Root: ...

    return LaurenFactory.create(Root, versioning=versioning, **options)


def test_two_generations_share_one_service_until_the_old_one_is_retired() -> None:
    now = [datetime(2026, 6, 1, tzinfo=timezone.utc)]
    app = build(Versioning.uri(default="2", report=True, clock=lambda: now[0]), global_prefix="/api")
    with TestClient(app) as client:
        created = client.post("/api/v2/users", json={"first": "Grace", "last": "Hopper"})
        assert created.status_code == 201
        old = client.get("/api/v1/users/2")
        assert old.json() == {"id": 2, "name": "Grace Hopper"}
        assert old.headers["deprecation"] == "@1767225600"
        assert '</api/v2/users/2>; rel="successor-version"' in old.headers["link"]
        assert old.headers["api-deprecated-versions"] == "1"
        assert client.get("/api/v1/users/99").headers["sunset"] == "Fri, 01 Jan 2027 00:00:00 GMT"
        now[0] = datetime(2027, 1, 2, tzinfo=timezone.utc)
        assert client.get("/api/v1/users/2").status_code == 410
        assert client.get("/api/v2/users/2").status_code == 200


@pytest.mark.parametrize(
    "versioning",
    [
        Versioning.uri(default="2"),
        Versioning.header(default="2"),
        Versioning.query(),
        Versioning.media_type(default="2"),
        Versioning.vendor_media_type("application/vnd.acme.v{version}+json"),
        Versioning.uri(deprecations={"2": Deprecation(sunset=date(2030, 1, 1))}),
    ],
    ids=["uri", "header", "query", "media_type", "vendor", "deprecations"],
)
def test_every_document_is_valid_openapi(versioning: Versioning) -> None:
    validator = pytest.importorskip("openapi_spec_validator")
    app = build(versioning, openapi_url="/openapi/{version}.json")
    with TestClient(app) as client:
        for v in ("1", "2"):
            document = client.get(f"/openapi/{v}.json").json()
            validator.validate(document)
            shows = [op for p, op in document["paths"].items() if p.endswith("/users/{id}")]
            assert [op["get"]["x-api-version"] for op in shows] == [v]
            assert any(p == "/status" for p in document["paths"])
    validator.validate(app.openapi())


@pytest.mark.parametrize("kind", ["header", "query", "media_type"])
def test_a_generated_client_sends_its_version(kind: str, tmp_path: Any, monkeypatch: Any) -> None:
    httpx = pytest.importorskip("httpx")
    app = build(getattr(Versioning, kind)(), openapi_url="/openapi/{version}.json")
    with TestClient(app) as client:
        for v, expected in (("1", {"name": "Ada Lovelace"}), ("2", {"first": "Ada", "last": "Lovelace"})):
            package = f"acme_{kind}_v{v}"
            generated_files = generate_python_client(
                app.openapi(f"/openapi/{v}.json"), package=package, client_name="Users"
            )
            generated_files.write(tmp_path / package)
            monkeypatch.syspath_prepend(str(tmp_path))
            importlib.invalidate_caches()
            generated = importlib.import_module(package)

            def send(request: Any) -> Any:
                response = client.request(
                    request.method,
                    request.url.raw_path.decode(),
                    headers=dict(request.headers),
                )
                return httpx.Response(
                    response.status_code,
                    content=response.content,
                    headers={"content-type": "application/json"},
                )

            with generated.UsersClient(
                "http://test", client=httpx.Client(transport=httpx.MockTransport(send))
            ) as api:
                user = api.show(id=1)
            assert {key: getattr(user, key) for key in expected} == expected
            for name in [m for m in sys.modules if m.split(".")[0] == package]:
                del sys.modules[name]
