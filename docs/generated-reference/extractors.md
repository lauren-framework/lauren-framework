# Extractors

Typed extractors for decomposing HTTP requests into strongly-typed Python values.

## Path, Query, Header, Cookie

### `Path`

```python
class Path
```

### `HostParam`

```python
class HostParam
```

A ``{name}`` label of the route's ``host=`` pattern: ``tenant: HostParam[str]``.

The value comes from the matched host (lower-cased, port dropped) and is
validated like a path parameter. The parameter name must be a label of
the controller's / module's ``host=`` pattern, else startup fails.

### `Query`

```python
class Query
```

### `Header`

```python
class Header
```

### `Cookie`

```python
class Cookie
```

## Body extractors

### `Json`

```python
class Json
```

### `MergePatch`

```python
class MergePatch(document: Mapping[str, Any], target: Any, field: str = 'body')
```

A JSON Merge Patch (RFC 7396) request body for a model.

``patch: MergePatch[User]`` gives the handler the patch, not a ``User``:
call :meth:`apply` with the current instance to get the new one::

    @patch("/users/{id}")
    async def update(self, id: int, changes: MergePatch[User]) -> User:
        user = changes.apply(await self.repo.get(id))
        return await self.repo.save(user)

A member the client leaves out keeps its value, ``null`` removes it (the
field gets its default, or a 422 when it has none), objects merge member by
member and arrays are replaced whole. Members use the names a
``Json[User]`` body uses, aliases included.

#### `MergePatch.apply`

```python
def apply(self, current: T) -> T
```

Return a new, validated instance: ``current`` with this patch merged in.

``current`` is never changed. A result the model rejects raises
:class:`~lauren.exceptions.ExtractorError`, the 422 an invalid
``Json[...]`` body gets, with locations such as ``["body", "email"]``.

### `Form`

```python
class Form
```

### `FormField`

```python
def FormField(kwargs: Unpack[FieldDescriptorKwargs] = {}) -> FieldDescriptor
```

Describe a text form field's alias, default and validation constraints.

### `UploadField`

```python
class UploadField(default: object = ..., alias: str | None = None, ge: float | None = None, le: float | None = None, gt: float | None = None, lt: float | None = None, min_length: int | None = None, max_length: int | None = None, pattern: str | None = None, description: str | None = None, example: object | None = None, deprecated: bool = False, examples: Mapping[str, Any] | Sequence[Any] | None = None, max_size: int | None = None, content_types: Sequence[str] = (), sniff: bool | Callable[[bytes], str | None] = False, max_files: int | None = None, min_files: int = 0)
```

Describe one uploaded file or a repeated upload field.

Use as a parameter default or ``Annotated`` metadata. Argument errors fail
immediately; the form compiler checks placement and snapshots constraints.

### `MultipartConfig`

Bound multipart parsing, in-memory fields and per-file spooling.

Supply this through ``ContentConfig(multipart=...)``. Files exceeding
``spool_threshold`` move to the system temporary directory or ``temp_dir``.
The request's total body limit remains in force.

### `FormData`

```python
class FormData(items: Iterable[tuple[str, str | UploadFile]] = ())
```

Immutable ordered form multi-mapping with text and file values.

``get`` / item lookup / ``items`` return the first value for each name.
``getall`` returns a fresh list, and ``multi_items`` preserves every pair
in wire order. The container is immutable; its uploaded files remain
seekable resources owned by the request.

#### `FormData.getall`

```python
def getall(self, key: str) -> list[str | UploadFile]
```

Return all values of ``key`` as an independent list.

#### `FormData.multi_items`

```python
def multi_items(self) -> Iterator[tuple[str, str | UploadFile]]
```

Iterate every pair, including duplicates, in its original order.

### `Bytes`

```python
class Bytes
```

Raw bytes body extractor.

Use as ``body: Bytes`` — no type parameter required.

Buffers the entire body into a single ``bytes`` object before
handing it to the handler. For small requests this is exactly
what you want; for multi-megabyte uploads consider
:class:`ByteStream` instead, which yields the ASGI chunks directly
without an intermediate copy.

### `ByteStream`

```python
class ByteStream
```

Zero-copy streaming body extractor.

Use as ``body: ByteStream`` — the handler receives a
:class:`lauren.types.ByteStream` async iterator that yields each
ASGI body chunk as it arrives, without concatenating them into a
single ``bytes`` object.

Motivation
----------

The :class:`Bytes` extractor calls ``request.body()`` which eagerly
drains every ASGI ``http.request`` message into a ``list[bytes]``
and then joins them. For a 100 MiB upload that is ~200 MiB of
transient memory (the joined result plus the outstanding list of
chunks) plus the Python-level GC overhead of every intermediate
allocation.

``ByteStream`` skips the join entirely: it hands the handler an
async iterator that pulls chunks directly from the ASGI
``receive`` callable. The handler can pipe chunks into a file, a
hash function, or a network socket without ever holding the full
body in memory. Backpressure is preserved — each ``async for``
iteration only advances when the consumer is ready.

Example
-------

::

    @post("/upload")
    async def upload(self, body: ByteStream) -> dict:
        sha = hashlib.sha256()
        total = 0
        async for chunk in body:
            sha.update(chunk)
            total += len(chunk)
        return {"bytes": total, "sha256": sha.hexdigest()}

Safety
------

The body may only be consumed once — attempting to iterate the
same :class:`ByteStream` twice raises
:class:`ExtractorError`. This mirrors the single-shot nature of
ASGI ``receive``. Middleware that needs to inspect the body
should use :class:`Bytes` instead.

The framework still enforces the app's ``max_body_size`` across
the stream: if the cumulative chunk size exceeds the limit the
iterator raises :class:`RequestBodyTooLarge` — same behaviour as
the buffered ``request.body()`` path.

### `UploadFile`

```python
class UploadFile
```

Multipart file upload extractor — FastAPI-compatible ergonomics.

Declare a handler parameter as ``file: UploadFile`` and the
framework will parse the request's ``multipart/form-data`` body,
pick out the first part whose field name matches the parameter
name (or its ``alias`` if provided), and hand the handler a
:class:`lauren.types.UploadFile` instance with the file's bytes,
declared filename, content type, and headers.

Multiple uploads
----------------

For endpoints accepting several files in the same form, use the
list shape ``files: list[UploadFile]`` — the framework collects
every part with the matching field name into the list.

Example
-------

::

    @post("/avatar")
    async def upload(self, file: UploadFile) -> dict:
        return {
            "filename": file.filename,
            "content_type": file.content_type,
            "bytes": len(await file.read()),
        }

Uploads are streamed into bounded temporary spools and closed after the
response and its background tasks finish. Save a file explicitly when it
must outlive the request. Nested ``multipart/mixed`` is not supported.

## Dependency injection extractor

### `Depends`

```python
class Depends
```

## Pipes

### `pipe`

```python
def pipe(target: PipeDecoratorTarget | None = None) -> Callable[[PipeDecoratorTarget], PipeDecoratorTarget] | PipeDecoratorTarget
```

Mark a function or class as a pipe.

Works in three interchangeable forms:

1. **Decorator factory** — ``@pipe()`` above a function or class::

       @pipe()
       def path_is_string(value, ctx):
           ...

       @pipe()
       class UserLookup:
           def transform(self, value, ctx):
               ...

2. **Inline helper** — ``pipe(existing_fn_or_cls)``::

       chain = PathField(ge=1) | pipe(validate_path) | path_is_string

3. **Bare decorator** — ``@pipe`` without parentheses is accepted too;
   since ``pipe`` performs the same thing whether called with or
   without parentheses there is no ambiguity.

Every form attaches :class:`PipeMeta` as ``target.__lauren_pipe__`` and
returns ``target`` unchanged. The attribute is idempotent: applying
:func:`pipe` twice is harmless.

``|`` composition on :class:`FieldDescriptor` / :class:`_ParamSpec`
then accepts any callable carrying this marker.

### `Pipe`

```python
class Pipe
```

Optional base class for NestJS-style class-based pipes.

Subclassing is purely cosmetic — the framework dispatches pipes by
looking for a ``transform(value, ctx)`` method and the
``__lauren_pipe__`` marker attribute. Use :func:`pipe` to attach that
marker::

    @pipe()
    class LookupUser(Pipe):
        def __init__(self, repo: UserRepo):
            self.repo = repo

        async def transform(self, value, ctx):
            return self.repo.get(value)

#### `Pipe.transform`

```python
def transform(self, value: object, ctx: PipeContext) -> object
```

### `PipeContext`

```python
class PipeContext(request: Request, name: str, source: str, inner_type: object, container: ResolverProtocol | None, request_cache: RequestCache | None, owning_module: type | None, field_descriptor: 'FieldDescriptor | None')
```

Context object passed to a pipe's transform function.

## Lower-level API

### `ExtractionMarker`

```python
class ExtractionMarker
```

Base class for extractor markers.

Built-in markers (``Path``, ``Query``, ``Json``, ...) use the ``source``
attribute for dispatch inside :func:`extract_parameter`. User-defined
extractors override the :meth:`extract` instance method to plug custom
extraction logic.

**Canonical form — instance method, DI optional:**

::

    from lauren.extractors import Extraction, ExtractionMarker
    from lauren.types import ExecutionContext

    class CurrentUser(ExtractionMarker):
        source = "current_user"  # any unique string

        async def extract(
            self,
            execution_context: ExecutionContext,
            extraction: Extraction,
        ) -> object:
            uid = execution_context.request.state.get("user_id")
            if uid is None:
                raise UnauthorizedError("not authenticated")
            return uid

The framework instantiates the extractor once with no arguments and
reuses the same instance across requests.  When the extractor needs
constructor dependencies, decorate it with ``@injectable`` and the DI
container will resolve and inject them::

    from lauren import injectable, Scope
    from lauren.extractors import Extraction, ExtractionMarker
    from lauren.types import ExecutionContext

    @injectable(scope=Scope.REQUEST)
    class CurrentUser(ExtractionMarker):
        source = "current_user"

        def __init__(self, repo: UserRepository) -> None:
            self._repo = repo

        async def extract(
            self,
            execution_context: ExecutionContext,
            extraction: Extraction,
        ) -> object:
            uid = execution_context.request.state.get("user_id")
            return await self._repo.get(uid)

The injectable form requires the extractor class to be listed in the
``providers=`` of at least one module in the DI graph.

**Legacy classmethod form (backward compat only):**

::

    class MyExtractor(ExtractionMarker):
        source = "legacy"

        @classmethod
        async def extract(cls, request, extraction, *, container, request_cache):
            ...

The classmethod form is still dispatched correctly but is superseded by
the instance method form above.

### `State`

```python
class State
```

Legacy name-based state extractor (``lauren.StateExtractor``).

Reads ``request.state`` (then ``app_state``) under the *parameter name*.
Prefer a :class:`~lauren.StateKey` — ``user: Annotated[AuthUser,
CurrentUser]`` — whose missing value is a server error. A missing value
here answers 422 with a ``DeprecationWarning`` unless
``ValidationPolicy(missing_state="error")`` is set (the 2.0 default),
which raises :class:`~lauren.MissingStateError` (500) instead.

### `FieldDescriptor`

```python
class FieldDescriptor(default: object = ..., alias: str | None = None, ge: float | None = None, le: float | None = None, gt: float | None = None, lt: float | None = None, min_length: int | None = None, max_length: int | None = None, pattern: str | None = None, description: str | None = None, example: object | None = None, deprecated: bool = False, examples: Mapping[str, Any] | Sequence[Any] | None = None)
```

#### `FieldDescriptor.validate`

```python
def validate(self, name: str, value: V) -> V
```
