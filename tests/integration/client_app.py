"""A full-featured fixture app for the typed client tests (stdlib models; pydantic optional)."""

from __future__ import annotations

import datetime
import enum
import uuid
from dataclasses import dataclass, field
from typing import Annotated, Any, TypedDict

from lauren import (
    Accepted,
    Bytes,
    Cookie,
    Created,
    EventStream,
    Form,
    Header,
    Json,
    LaurenFactory,
    NoContent,
    NotFoundError,
    Ok,
    Path,
    Query,
    ServerSentEvent,
    StreamingResponse,
    TooManyRequestsError,
    UploadFile,
    controller,
    delete,
    get,
    module,
    post,
    put,
    raises,
)
from lauren.exceptions import ConflictError, HTTPError, MethodNotAllowedError
from lauren.pagination import OffsetPagination, Page
from lauren.types import Response
from lauren.validation import Ge, ValidationPolicy

# --- models -------------------------------------------------------------------


class Color(enum.Enum):
    RED = "red"
    BLUE = "blue"


@dataclass
class UserOut:
    id: int
    name: str
    joined: datetime.date | None = None


@dataclass
class CreateUser:
    name: str
    tags: list[str] = field(default_factory=list)


class UserDict(TypedDict):
    id: int
    name: str


@dataclass
class Filters:
    q: str = ""
    tags: list[str] | None = None
    limit: int = 10


@dataclass
class Signup:
    email: str
    age: int = 0
    interests: list[str] = field(default_factory=list)


@dataclass
class Tick:
    n: int
    at: datetime.datetime | None = None


class UserNotFound(NotFoundError):
    code = "user_not_found"


class QuotaExceeded(TooManyRequestsError):
    code = "quota_exceeded"

    def __init__(self, plan: str) -> None:  # a custom constructor: from_payload must not call it
        super().__init__(f"quota exceeded on {plan}", retry_after=7, detail={"plan": plan})


# --- controllers -----------------------------------------------------------------


@controller("/users")
class UserController:
    @get("/{id}", name="users.show")
    @raises(UserNotFound)
    async def get_user(self, id: int) -> UserOut:
        if id == 999:
            raise UserNotFound("no such user", detail={"id": id})
        return UserOut(id, f"user-{id}", datetime.date(2020, 1, 2))

    @post("/", name="users.create")
    async def create(self, body: Json[CreateUser], x_trace: Header[str] = "none") -> Created[UserOut]:
        return Created(UserOut(7, body.name), location="/users/7", headers={"x-echo-trace": x_trace})

    @put("/{id}")
    async def upsert(self, id: int, body: Json[CreateUser]) -> Ok[UserOut] | Created[UserOut]:
        if id == 1:
            return Ok(UserOut(id, body.name))
        return Created(UserOut(id, body.name), location=f"/users/{id}")

    @get("/", name="users.list")
    async def list_users(self, dietary: Query[list[str]], limit: Annotated[int, Ge(1)] = 5) -> list[UserOut]:
        return [UserOut(i, d) for i, d in enumerate(dietary)][:limit]

    @delete("/{id}")
    async def remove(self, id: int) -> NoContent:
        return NoContent()

    @post("/{id}/jobs")
    async def enqueue(self, id: int) -> Accepted[UserOut]:
        return Accepted(UserOut(id, "queued"), location=f"/jobs/{id}")

    @get("/{id}/dict")
    async def as_dict(self, id: int) -> UserDict:
        return {"id": id, "name": "typed-dict"}

    @get("/search/models")
    async def search(self, filters: Query[Filters]) -> dict[str, Any]:
        return {"q": filters.q, "tags": filters.tags, "limit": filters.limit}

    @get("/{id}/conflict")
    @raises(ConflictError)
    async def conflict(self, id: int) -> UserOut:
        raise ConflictError("already exists", detail={"id": id})

    @get("/quota")
    async def quota(self) -> UserOut:
        raise QuotaExceeded("free")

    @get("/page")
    async def page(self, paging: OffsetPagination) -> Page[int]:
        return Page.of([1, 2, 3][paging.offset : paging.offset + paging.limit], paging, total=3)


@controller("/files")
class FileController:
    @post("/upload")
    async def upload(self, file: UploadFile, title: Form[str], tags: Form[list[str]]) -> dict[str, Any]:
        content = await file.read()
        return {"filename": file.filename, "size": len(content), "title": title, "tags": tags}

    @post("/signup")
    async def signup(self, form: Form[Signup]) -> dict[str, Any]:
        return {"email": form.email, "age": form.age, "interests": form.interests}

    @post("/raw")
    async def raw(self, data: Bytes) -> dict[str, Any]:
        return {"size": len(data), "head": data[:4].decode("latin-1")}

    @get("/tree/{*path}")
    async def tree(self, path: str) -> dict[str, Any]:
        return {"path": path}


@controller("/streams")
class StreamController:
    @get("/ticks")
    async def ticks(self, count: int = 3) -> StreamingResponse[Tick]:
        async def produce() -> Any:
            for n in range(count):
                yield Tick(n)

        return produce()  # type: ignore[return-value]

    @get("/events")
    async def events(self, count: int = 2) -> EventStream:
        async def produce() -> Any:
            for n in range(count):
                yield ServerSentEvent(data=f"hello-{n}", event="greeting", id=str(n))

        return EventStream(produce())


@controller("/misc")
class MiscController:
    @get("/echo/{name}/{count:int}")
    async def echo(
        self,
        name: str,
        count: int,
        tags: Query[list[int]],
        x_token: Header[str],
        session: Cookie[str] = "anon",
        flag: bool = False,
        when: Query[datetime.datetime | None] = None,
        color: Query[Color] = Color.RED,
        ident: Query[uuid.UUID | None] = None,
    ) -> dict[str, Any]:
        return {
            "name": name,
            "count": count,
            "tags": tags,
            "x_token": x_token,
            "session": session,
            "flag": flag,
            "when": when.isoformat() if when else None,
            "color": color.value,
            "ident": str(ident) if ident else None,
        }

    @get("/echo-list")
    async def echo_list(self, items: Query[list[str]], ok: Header[bool] = False) -> dict[str, Any]:
        return {"items": items, "ok": ok}

    @post("/echo-body")
    async def echo_body(self, body: Json[CreateUser]) -> CreateUser:
        return body

    @get("/a")
    @get("/b", name="misc.b")
    async def twice(self) -> dict[str, str]:
        return {"ok": "yes"}

    @get("/text")
    async def text(self) -> str:
        return "hello"

    @get("/blob")
    async def blob(self) -> bytes:
        return b"\x00\x01blob"

    @get("/response")
    async def response(self) -> Response:
        return Response(b"made by hand", status=202, media_type="text/plain")

    @get("/untyped")
    async def untyped(self):  # type: ignore[no-untyped-def]
        return {"loose": [1, 2]}

    @get("/void")
    async def void(self) -> None:
        return None

    @get("/needs/{id}")
    async def needs(self, id: Path[int]) -> dict[str, int]:
        return {"id": id}

    @get("/teapot")
    async def teapot(self) -> None:
        raise HTTPError(
            "short and stout", code="client_fixture_unmapped", status_code=418, detail={"spout": True}
        )

    @get("/method-not-allowed")
    async def mna(self) -> None:
        raise MethodNotAllowedError("use post", allow=["POST", "PUT"])


@module(controllers=[UserController, FileController, StreamController, MiscController])
class Root:
    pass


def build_app(**options: Any) -> Any:
    """A fresh app (multiple apps must coexist in one process)."""
    options.setdefault("validation", ValidationPolicy(stdlib_models="enforce"))
    return LaurenFactory.create(Root, **options)


# --- a scripted transport for client unit tests ---------------------------------


def reply(
    status: int = 200,
    body: Any = None,
    *,
    headers: Any = (),
    content: bytes | None = None,
    media: str | None = "application/json",
) -> Any:
    """A buffered ``RawResponse`` (JSON ``body`` unless raw ``content`` is given)."""
    import json

    from lauren.client import RawResponse

    payload = content if content is not None else (b"" if body is None else json.dumps(body).encode())
    pairs = [*headers]
    if media and payload:
        pairs.append(("content-type", media))
    return RawResponse(status, pairs, payload)


class Recorder:
    """A transport that records every request and answers from a script (the last answer repeats)."""

    def __init__(self, *answers: Any) -> None:
        self.answers = list(answers)
        self.requests: list[Any] = []

    async def send(self, request: Any) -> Any:
        self.requests.append(request)
        answer = self.answers[min(len(self.requests), len(self.answers)) - 1]
        return answer(request) if callable(answer) else answer

    @property
    def last(self) -> Any:
        return self.requests[-1]
