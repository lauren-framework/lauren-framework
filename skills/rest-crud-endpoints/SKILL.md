---
name: rest-crud-endpoints
description: Scaffolds a complete REST CRUD endpoint set for a resource in a Lauren framework application. Use when building list, create, read, update, and delete routes with Pydantic validation, proper HTTP status codes (201 for create, 204 for delete), and an in-memory or database-backed repository.
---

> Use `codemap find "controller"` to locate existing controllers before adding new ones.

# REST CRUD Endpoint Scaffolding

This skill scaffolds a complete CRUD API for a resource. The pattern uses:

- A **repository** injectable singleton that owns the data store (swap with a DB session for production).
- **Pydantic models** for create/update/response shapes — separated so clients cannot inject `id` or `done` fields.
- Standard HTTP status codes: `200` list/get/update, `201` create, `204` delete, `404` not found.

## Pydantic models

```python
from __future__ import annotations
from pydantic import BaseModel

class CreateTask(BaseModel):
    title: str
    description: str = ""

class UpdateTask(BaseModel):
    title: str | None = None
    description: str | None = None
    done: bool | None = None

class TaskResponse(BaseModel):
    id: int
    title: str
    description: str
    done: bool
```

## Repository

```python
from lauren import injectable, Scope
from lauren import NotFoundError

@injectable(scope=Scope.SINGLETON)
class TaskRepository:
    def __init__(self) -> None:
        self._store: dict[int, dict] = {}
        self._next_id = 1

    def create(self, title: str, description: str = "") -> dict:
        task = {"id": self._next_id, "title": title, "description": description, "done": False}
        self._store[self._next_id] = task
        self._next_id += 1
        return task

    def get(self, task_id: int) -> dict:
        if task_id not in self._store:
            raise NotFoundError(f"Task {task_id} not found")
        return self._store[task_id]

    def list_page(self, *, limit: int, offset: int) -> tuple[list[dict], int]:
        rows = list(self._store.values())
        return rows[offset : offset + limit], len(rows)

    def update(self, task_id: int, **fields) -> dict:
        task = self.get(task_id)
        task.update({k: v for k, v in fields.items() if v is not None})
        return task

    def delete(self, task_id: int) -> None:
        self.get(task_id)  # raises NotFoundError if missing
        del self._store[task_id]
```

## Controller

```python
from lauren import NoContent, NotFoundError, controller, get, post, put, delete, raises, Path, Json, OffsetPagination, Page
from lauren.types import Request
from lauren.responses import Created

@controller("/tasks", name="tasks")
class TaskController:
    def __init__(self, repo: TaskRepository) -> None:
        self._repo = repo

    @get("/")
    async def list_tasks(self, paging: OffsetPagination) -> Page[TaskResponse]:
        rows, total = self._repo.list_page(limit=paging.limit, offset=paging.offset)
        return Page.of([TaskResponse(**t) for t in rows], paging, total=total)

    @post("/")
    async def create_task(self, body: Json[CreateTask], request: Request) -> Created[TaskResponse]:
        task = self._repo.create(body.title, body.description)
        return Created(
            TaskResponse(**task),
            location=request.url_path_for(TaskController.get_task, task_id=task["id"]),
        )

    @get("/{task_id}", name="show")
    @raises(NotFoundError)
    async def get_task(self, task_id: Path[int]) -> TaskResponse:
        return TaskResponse(**self._repo.get(task_id))

    @put("/{task_id}")
    async def update_task(self, task_id: Path[int], body: Json[UpdateTask]) -> TaskResponse:
        task = self._repo.update(task_id, **body.model_dump(exclude_none=True))
        return TaskResponse(**task)

    @delete("/{task_id}")
    @raises(NotFoundError)
    async def delete_task(self, task_id: Path[int]) -> NoContent:
        self._repo.delete(task_id)
        return NoContent()
```

## Pagination

List endpoints never return an unbounded array. `paging: OffsetPagination`
reads and validates `?limit=&offset=` (default 20, maximum 100 — a bigger
`limit` is a 422 on `["query", "limit"]`), and returning `Page.of(rows, paging,
total=...)` renders `{"items": [...], "meta": {"limit", "offset", "total",
"has_next"}}` plus RFC 8288 `Link` headers. Tune it app-wide with
`LaurenFactory.create(..., pagination=PaginationConfig(max_limit=200))` or per
route with `Annotated[OffsetPagination, PaginationConfig(...)]`.

* Counting is optional: fetch `paging.limit + 1` rows and return
  `Page.from_rows(rows, paging)` — never guess `has_next` from the row count.
* `PageNumberPagination` (`?page=&per_page=`) suits UI pagers; it exposes the
  same `.limit` / `.offset`.
* Large or fast-changing tables: `CursorPagination[TaskKey]` +
  `CursorPage.from_rows(rows, paging, key=...)` with
  `PaginationConfig(cursor_secret=...)` — opaque signed cursors, never raw ids.

See `docs/guides/pagination.md`.

## Module wiring

```python
from lauren import module

@module(controllers=[TaskController], providers=[TaskRepository])
class TaskModule:
    pass
```

## Key points

- `NotFoundError` (HTTP 404, built in) is the error for missing resources; declare it with `@raises(NotFoundError)`.
- `-> NoContent` (or `-> None`) produces HTTP 204 with no body, documented as 204.
- Return `Created(task, location=request.url_path_for(TaskController.get_task,
  task_id=task.id))` for created resources: the `Location` follows controller,
  mount and proxy prefixes. Don't hand-build it with an f-string. The status
  is sent and documented in OpenAPI; `@raises(NotFoundError)` documents 404.
- Set `response_validation="filter"` on the app so a repository record with
  extra fields never leaks past the annotated `TaskResponse`.
- `UpdateTask` uses `exclude_none=True` so only supplied fields are patched.
- To use a real database, swap `TaskRepository` for a service that injects a DB session provider.

## Optimistic concurrency: ETag + If-Match

Stop two clients overwriting each other: return the version as an `ETag`, and
make updates conditional on it. A `GET` carrying the tag is answered `304`
automatically when the client's copy is current.

```python fragment
from lauren import IfMatch, Json, Request, Response, put, get, require_if_match

@get("/{task_id}")
async def get_task(self, task_id: int, request: Request) -> Response:
    tag = self.repo.version_tag(task_id)                    # cheap
    if not_modified := request.preconditions.check(etag=tag):
        return not_modified                                 # 304, body never built
    return Response.json(self.repo.get(task_id).model_dump()).with_etag(tag)

@put("/{task_id}")
@require_if_match()                                         # no If-Match -> 428
async def replace_task(self, task_id: int, body: Json[CreateTask], if_match: IfMatch) -> Response:
    if_match.ensure(self.repo.version_tag(task_id))         # stale tag -> 412
    task = self.repo.replace(task_id, body)
    return Response.json(task.model_dump()).with_etag(self.repo.version_tag(task_id))
```

See [Conditional Requests & Cache-Control](../../docs/guides/conditional-requests.md).
