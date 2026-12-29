"""Extractors — convert ASGI request data into typed Python values.

Extractors are declared using ``Annotated[Type, MARKER]`` or via the
specialized generic aliases ``Path[T]``, ``Query[T]``, ``Json[T]`` etc. At
startup the handler signature is introspected and extractors are resolved into
an immutable plan executed per-request.

Placement rules
---------------

* **Extractor markers** (``Path``, ``Query``, ``Header``, ``Cookie``, ``Json``,
  ``Form``, ``Bytes``, ``Depends``, ``State``, and user-defined subclasses of
  :class:`ExtractionMarker`) declare the *source* of a parameter's value and
  must appear in the type annotation. They never appear as defaults.

* **Field descriptors** (``PathField``, ``QueryField``, ``HeaderField``,
  ``CookieField``) and **pipes** (:func:`pipe`) are *behavioural*: they
  validate, re-alias, and transform the extracted value. They may appear
  in three equivalent positions:

  1. **Subscript** — extra type arguments after the base type (most compact)::

         def a(self, id: Path[int, PathField(ge=1), pipe(lookup)]): ...

  2. **Annotated metadata** — inside ``Annotated[...]`` alongside the marker::

         def b(self, id: Annotated[Path[int], PathField(ge=1), pipe(lookup)]): ...

  3. **Parameter default** — composed with ``|``::

         def c(self, id: Path[int] = PathField(ge=1) | pipe(lookup)): ...

  All three forms produce the same extraction plan. Subscript and default
  forms can be combined; subscript pipes run first.
"""

from __future__ import annotations

import inspect as _inspect
import json as jsonlib
import types as _types
import warnings
from dataclasses import dataclass
from collections.abc import Awaitable, Callable, Mapping, Sequence
from typing import (
    Annotated,
    Any,
    ClassVar,
    Generic,
    NotRequired,
    Protocol,
    TypeAlias,
    TypeGuard,
    TypedDict,
    TypeVar,
    Union,
    Unpack,
    cast,
    get_args,
    get_origin,
    overload,
)

from ._json_rules import from_json
from ._metadata import StateKey
from ._typing import is_one_of
from .exceptions import ExtractorError, ExtractorFieldError, MissingProviderError
from .types import ByteStream as RequestByteStream
from .types import ExecutionContext, Request
from .types import UploadFile as UploadedFile

from ._validation import (
    is_pydantic_model as _is_pydantic_model,
    is_json_body_type,
    pydantic_installed,
    validate_as as _validate_as,
)

# Backwards-compat shim — external plugins may read _PYDANTIC_AVAILABLE.
_PYDANTIC_AVAILABLE = pydantic_installed()

T = TypeVar("T")
V = TypeVar("V")

RequestCache: TypeAlias = dict[type[Any], object]
FrameworkValues: TypeAlias = dict[type[Any], object]
PipeResult: TypeAlias = object | Awaitable[object]
PipeCallable: TypeAlias = Callable[[object], PipeResult] | Callable[[object, "PipeContext"], PipeResult]
PipeDecoratorTarget: TypeAlias = type[Any] | PipeCallable


class ResolverProtocol(Protocol):
    def has_provider(self, token: object, *, owning_module: type[Any] | None = None) -> bool: ...

    async def resolve(
        self,
        token: object,
        *,
        request_cache: RequestCache | None = None,
        framework_values: FrameworkValues | None = None,
        owning_module: type[Any] | None = None,
    ) -> object: ...


class PipeInstanceProtocol(Protocol):
    def transform(self, value: object, ctx: "PipeContext") -> PipeResult: ...


class InstanceExtractorProtocol(Protocol):
    async def extract(
        self,
        execution_context: ExecutionContext | None,
        extraction: "Extraction",
    ) -> object: ...


class LegacyExtractorProtocol(Protocol):
    @classmethod
    async def extract(
        cls,
        request: Request,
        extraction: "Extraction",
        *,
        container: ResolverProtocol | None,
        request_cache: RequestCache | None,
        owning_module: type[Any] | None = None,
    ) -> object: ...


ParsedExtractorHint: TypeAlias = tuple[
    str | None,
    object,
    bool,
    type["ExtractionMarker"] | None,
    "FieldDescriptor | None",
    tuple[PipeDecoratorTarget, ...],
]


# ---------------------------------------------------------------------------
# Extractor markers — subscriptable generic sentinels.
# ---------------------------------------------------------------------------


class ExtractionMarker:
    """Base class for extractor markers.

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
    """

    source: ClassVar[str] = "unknown"
    reads_body: ClassVar[bool] = False

    def __class_getitem__(cls, item: T) -> Any:
        # Returns ``Annotated[item, marker_instance]`` so user code can write
        # ``user_id: Path[int]`` and we can detect it in type hints.
        #
        # Subscript pipe syntax: ``Path[int, pipe1, pipe2]`` expands to
        # ``Annotated[int, Path, pipe1, pipe2]``.  Extra items may be:
        #   * objects already marked with ``__lauren_pipe__`` (used as-is)
        #   * plain callables / classes (auto-wrapped with ``pipe()``)
        #   * :class:`FieldDescriptor` instances (passed through unchanged)
        # A trailing-comma single-element tuple (``Path[int,]``) is treated
        # like the simple ``Path[int]`` form.
        if isinstance(item, tuple):
            if len(item) == 1:
                return Annotated[item[0], cls]  # type: ignore[valid-type, return-value]
            base_type = item[0]
            extras: list[object] = []
            for extra in item[1:]:
                if isinstance(extra, FieldDescriptor):
                    extras.append(extra)
                elif is_pipe(extra):
                    extras.append(extra)
                elif callable(extra) or isinstance(extra, type):
                    # Auto-wrap plain callables so users can write
                    # ``Path[int, my_fn]`` without the ``pipe(my_fn)`` boilerplate.
                    extras.append(pipe(extra))
                else:
                    extras.append(extra)
            return Annotated[(base_type, cls, *extras)]  # type: ignore[valid-type, return-value]
        return Annotated[item, cls]  # type: ignore[valid-type, return-value]

    # ------------------------------------------------------------------
    # Custom extractor hook. Subclasses may override this as an instance
    # method (canonical) or a @classmethod (legacy / backward compat).
    #
    # Instance method form: extract(self, execution_context, extraction)
    # Legacy classmethod form: extract(cls, request, extraction, *, container, request_cache)
    #
    # NOTE: intentionally not defined on the base class so that
    # ``hasattr(marker, 'extract')`` reliably distinguishes custom markers.
    # ------------------------------------------------------------------


class Path(ExtractionMarker):
    source = "path"


class HostParam(ExtractionMarker):
    """A ``{name}`` label of the route's ``host=`` pattern: ``tenant: HostParam[str]``.

    The value comes from the matched host (lower-cased, port dropped) and is
    validated like a path parameter. The parameter name must be a label of
    the controller's / module's ``host=`` pattern, else startup fails.
    """

    source = "host_param"


class Query(ExtractionMarker):
    source = "query"


class Header(ExtractionMarker):
    source = "header"


class Cookie(ExtractionMarker):
    source = "cookie"


class Json(ExtractionMarker):
    source = "json"
    reads_body = True


class MergePatch(ExtractionMarker, Generic[T]):
    """A JSON Merge Patch (RFC 7396) request body for a model.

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
    """

    source = "merge_patch"
    reads_body = True

    __slots__ = ("_document", "_target", "_field", "fields_set", "fields_removed", "_received")

    #: Python names of the top-level fields the patch mentions, ``null`` ones included.
    fields_set: frozenset[str]
    #: Python names of the top-level fields the client sent as ``null``.
    fields_removed: frozenset[str]

    def __init__(self, document: Mapping[str, Any], target: Any, *, field: str = "body") -> None:
        # Built by the framework; ``target`` is the model compiled at startup.
        self._document = document
        self._target = target
        self._field = field
        #: Told what ``apply`` returns; set by the dispatcher when the model can have a tuple in it.
        self._received: Any = None
        self.fields_set = target.names(iter(document))
        self.fields_removed = target.names(key for key, value in document.items() if value is None)

    def apply(self, current: T) -> T:
        """Return a new, validated instance: ``current`` with this patch merged in.

        ``current`` is never changed. A result the model rejects raises
        :class:`~lauren.exceptions.ExtractorError`, the 422 an invalid
        ``Json[...]`` body gets, with locations such as ``["body", "email"]``.
        """
        result = cast(T, self._target.apply(current, self._document, field=self._field))
        if self._received is not None:
            self._received(result)
        return result

    def __repr__(self) -> str:
        return f"MergePatch[{self._target.cls.__name__}](fields_set={sorted(self.fields_set)})"


class Form(ExtractionMarker):
    source = "form"
    reads_body = True


class State(ExtractionMarker):
    """Legacy name-based state extractor (``lauren.StateExtractor``).

    Reads ``request.state`` (then ``app_state``) under the *parameter name*.
    Prefer a :class:`~lauren.StateKey` — ``user: Annotated[AuthUser,
    CurrentUser]`` — whose missing value is a server error. A missing value
    here answers 422 with a ``DeprecationWarning`` unless
    ``ValidationPolicy(missing_state="error")`` is set (the 2.0 default),
    which raises :class:`~lauren.MissingStateError` (500) instead.
    """

    source = "state"


class Depends(ExtractionMarker):
    source = "depends"


class Bytes(ExtractionMarker):
    """Raw bytes body extractor.

    Use as ``body: Bytes`` — no type parameter required.

    Buffers the entire body into a single ``bytes`` object before
    handing it to the handler. For small requests this is exactly
    what you want; for multi-megabyte uploads consider
    :class:`ByteStream` instead, which yields the ASGI chunks directly
    without an intermediate copy.
    """

    source = "bytes"
    reads_body = True


class UploadFile(UploadedFile, ExtractionMarker):
    """Multipart file upload extractor — FastAPI-compatible ergonomics.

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
    """

    source = "upload_file"
    reads_body = True


class ByteStream(ExtractionMarker):
    """Zero-copy streaming body extractor.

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
    """

    source = "byte_stream"
    reads_body = True


# ---------------------------------------------------------------------------
# Field descriptor — for validation metadata.
# ---------------------------------------------------------------------------


@dataclass(slots=True)
class FieldDescriptor:
    default: object = ...
    alias: str | None = None
    ge: float | None = None
    le: float | None = None
    gt: float | None = None
    lt: float | None = None
    min_length: int | None = None
    max_length: int | None = None
    pattern: str | None = None
    description: str | None = None
    example: object | None = None
    deprecated: bool = False
    examples: Mapping[str, Any] | Sequence[Any] | None = None

    # ------------------------------------------------------------------
    # Composition — ``PathField(...) | pipe(fn) | MyPipeClass`` builds a
    # chain of a single ``FieldDescriptor`` plus an ordered list of
    # ``__lauren_pipe__``-marked callables.
    # ------------------------------------------------------------------

    def __or__(self, other: object) -> "_ParamSpec":
        return _ParamSpec(field_descriptor=self) | other

    __ror__ = __or__

    def validate(self, name: str, value: V) -> V:
        if value is None and self.default is not ...:
            return cast(V, self.default)
        if isinstance(value, (int, float)):
            if self.ge is not None and value < self.ge:
                raise ExtractorFieldError(
                    f"{name} must be >= {self.ge}",
                    detail={"field": name, "constraint": "ge"},
                )
            if self.le is not None and value > self.le:
                raise ExtractorFieldError(
                    f"{name} must be <= {self.le}",
                    detail={"field": name, "constraint": "le"},
                )
            if self.gt is not None and value <= self.gt:
                raise ExtractorFieldError(
                    f"{name} must be > {self.gt}",
                    detail={"field": name, "constraint": "gt"},
                )
            if self.lt is not None and value >= self.lt:
                raise ExtractorFieldError(
                    f"{name} must be < {self.lt}",
                    detail={"field": name, "constraint": "lt"},
                )
        if isinstance(value, str):
            if self.min_length is not None and len(value) < self.min_length:
                raise ExtractorFieldError(f"{name} too short", detail={"field": name})
            if self.max_length is not None and len(value) > self.max_length:
                raise ExtractorFieldError(f"{name} too long", detail={"field": name})
            if self.pattern is not None:
                import re

                if not re.fullmatch(self.pattern, value):
                    raise ExtractorFieldError(
                        f"{name} does not match pattern",
                        detail={"field": name, "pattern": self.pattern},
                    )
        return value


class _OptionalFieldDescriptor(FieldDescriptor):
    """An implicit None default, not a second user-supplied descriptor."""

    __slots__ = ()


class FieldDescriptorKwargs(TypedDict, total=False):
    default: object
    alias: str | None
    ge: float | None
    le: float | None
    gt: float | None
    lt: float | None
    min_length: int | None
    max_length: int | None
    pattern: str | None
    description: str | None
    example: NotRequired[object | None]
    deprecated: bool
    examples: Mapping[str, Any] | Sequence[Any] | None


def PathField(**kwargs: Unpack[FieldDescriptorKwargs]) -> FieldDescriptor:
    return FieldDescriptor(**kwargs)


def QueryField(**kwargs: Unpack[FieldDescriptorKwargs]) -> FieldDescriptor:
    return FieldDescriptor(**kwargs)


def FormField(**kwargs: Unpack[FieldDescriptorKwargs]) -> FieldDescriptor:
    """Describe a text form field's alias, default and validation constraints."""
    return FieldDescriptor(**kwargs)


@dataclass(slots=True)
class UploadField(FieldDescriptor):
    """Describe one uploaded file or a repeated upload field.

    Use as a parameter default or ``Annotated`` metadata. Argument errors fail
    immediately; the form compiler checks placement and snapshots constraints.
    """

    max_size: int | None = None
    content_types: Sequence[str] = ()
    sniff: bool | Callable[[bytes], str | None] = False
    max_files: int | None = None
    min_files: int = 0

    def __post_init__(self) -> None:
        from .exceptions import DecoratorUsageError

        def invalid(option: str, reason: str) -> None:
            raise DecoratorUsageError(
                f"UploadField.{option} {reason}",
                detail={"option": option, "reason": "invalid_upload_constraint"},
            )

        for name in ("max_size", "max_files"):
            value = getattr(self, name)
            if value is not None and (type(value) is not int or value <= 0):
                invalid(name, "must be a positive integer or None")
        if type(self.min_files) is not int or self.min_files < 0:
            invalid("min_files", "must be a non-negative integer")
        if self.max_files is not None and self.min_files > self.max_files:
            invalid("min_files", "must not exceed max_files")
        if isinstance(self.content_types, (str, bytes)):
            invalid("content_types", "must be a sequence of media types")
        try:
            allowed = tuple(self.content_types)
        except TypeError:
            invalid("content_types", "must be a sequence of media types")
            return  # pragma: no cover
        import re

        if any(
            not isinstance(value, str) or re.fullmatch(r"[\w!#$&^.+-]+/(?:[\w!#$&^.+-]+|\*)", value) is None
            for value in allowed
        ):
            invalid("content_types", "must contain media types such as 'image/png' or 'image/*'")
        self.content_types = tuple(value.lower() for value in allowed)
        if not isinstance(self.sniff, bool) and not callable(self.sniff):
            invalid("sniff", "must be a bool or synchronous callable")
        if callable(self.sniff) and (
            _inspect.iscoroutinefunction(self.sniff)
            or _inspect.iscoroutinefunction(getattr(self.sniff, "__call__", None))
        ):
            invalid("sniff", "must be synchronous")
        if self.alias is not None and (not isinstance(self.alias, str) or not self.alias):
            invalid("alias", "must be a non-empty string or None")
        if self.description is not None and not isinstance(self.description, str):
            invalid("description", "must be a string or None")


def HeaderField(**kwargs: Unpack[FieldDescriptorKwargs]) -> FieldDescriptor:
    return FieldDescriptor(**kwargs)


def CookieField(**kwargs: Unpack[FieldDescriptorKwargs]) -> FieldDescriptor:
    return FieldDescriptor(**kwargs)


# ---------------------------------------------------------------------------
# Pipes — Axum/NestJS-style layered validation & transformation.
# ---------------------------------------------------------------------------


PIPE_META = "__lauren_pipe__"


@dataclass(slots=True)
class PipeMeta:
    """Marker metadata attached to any callable acting as a pipe.

    The attribute lives under ``target.__lauren_pipe__`` and follows the
    same marker-attribute convention as every other lauren decorator
    (``@controller`` → ``__lauren_controller__``, ``@injectable`` →
    ``__lauren_injectable__``, etc.).

    Carrying metadata as an attribute (rather than wrapping the original
    callable in an opaque object) keeps the function callable as a
    function, the class callable as a class, and allows static tools and
    ``inspect`` to see the untouched signature. The framework locates
    pipes by looking for ``PIPE_META`` at plan-compilation time.
    """

    #: The callable or class the marker was attached to. ``target`` is
    #: kept even though ``target.__lauren_pipe__ is self`` so that future
    #: versions can carry additional fields (description, scope, etc.)
    #: without changing the public shape.
    target: PipeDecoratorTarget


@dataclass(slots=True)
class PipeContext:
    """Context object passed to a pipe's transform function."""

    #: The live :class:`Request` being processed.
    request: Request
    #: Name of the handler parameter being transformed.
    name: str
    #: Source of the original value (``"path"``, ``"query"``, ``"json"``,
    #: ``"depends"``, etc.) — useful for shared pipes that behave differently
    #: depending on where the value came from.
    source: str
    #: Python type declared inside the extractor marker (e.g. ``int`` for
    #: ``Path[int]``).
    inner_type: object
    #: The DI container — lets a pipe resolve services on demand.
    container: ResolverProtocol | None
    #: The per-request DI cache, forwarded unchanged.
    request_cache: RequestCache | None
    #: The module class declaring the controller (for DI visibility).
    owning_module: type | None
    #: The field descriptor attached to the parameter, if any.
    field_descriptor: "FieldDescriptor | None"


class Pipe:
    """Optional base class for NestJS-style class-based pipes.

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
    """

    async def transform(self, value: object, ctx: PipeContext) -> object:
        raise NotImplementedError


def _mark_as_pipe(target: PipeDecoratorTarget) -> PipeDecoratorTarget:
    """Attach :class:`PipeMeta` to ``target`` and return it unchanged.

    Idempotent — re-marking is a no-op. Raises :class:`TypeError` if the
    target isn't a class or callable, so mistakes like ``pipe(42)`` are
    caught immediately at the decoration site.
    """
    if not (isinstance(target, type) or callable(target)):
        raise TypeError(
            f"@pipe() can only decorate a function or class, got {type(target).__name__}.",
        )
    try:
        existing = target.__dict__.get(PIPE_META) if hasattr(target, "__dict__") else None
    except Exception:  # pragma: no cover - extremely exotic targets
        existing = None
    if existing is None:
        try:
            setattr(target, PIPE_META, PipeMeta(target=target))
        except (AttributeError, TypeError) as exc:
            raise TypeError(
                f"Cannot mark {target!r} as a pipe: "
                "the target does not allow custom attributes. "
                "Wrap it in a small function or class and decorate that instead."
            ) from exc
    return target


@overload
def pipe() -> Callable[[PipeDecoratorTarget], PipeDecoratorTarget]: ...


@overload
def pipe(target: PipeDecoratorTarget) -> PipeDecoratorTarget: ...


def pipe(
    target: PipeDecoratorTarget | None = None,
) -> Callable[[PipeDecoratorTarget], PipeDecoratorTarget] | PipeDecoratorTarget:
    """Mark a function or class as a pipe.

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
    """
    if target is None:
        # ``@pipe()`` — return a decorator.
        def decorator(obj: PipeDecoratorTarget) -> PipeDecoratorTarget:
            return _mark_as_pipe(obj)

        return decorator
    # ``pipe(target)`` / ``@pipe`` (bare) — mark and return.
    return _mark_as_pipe(target)


def is_pipe(obj: object) -> TypeGuard[PipeDecoratorTarget]:
    """Return True if ``obj`` carries the ``__lauren_pipe__`` marker."""
    return getattr(obj, PIPE_META, None) is not None


@dataclass(slots=True)
class _ParamSpec:
    """Composite parameter-level default produced by ``|`` composition.

    Holds an optional :class:`FieldDescriptor` plus an ordered tuple of
    pipe callables (each of which carries ``__lauren_pipe__``). Accepted
    anywhere a ``FieldDescriptor`` default would be; the compiler
    (:func:`_compile_handler_signature`) pulls the pieces out and attaches
    them to the :class:`Extraction`.
    """

    field_descriptor: FieldDescriptor | None = None
    pipes: tuple[PipeDecoratorTarget, ...] = ()

    @property
    def default(self) -> object:
        """Expose the underlying :class:`FieldDescriptor` default (if any)
        so ``_ParamSpec`` remains a drop-in replacement for a bare
        ``FieldDescriptor`` default. Returns ``...`` when no descriptor
        was included in the chain."""
        return self.field_descriptor.default if self.field_descriptor else ...

    def __or__(self, other: object) -> "_ParamSpec":
        if isinstance(other, _ParamSpec):
            # Reject ambiguous conflicts — two descriptors in one chain.
            if self.field_descriptor is not None and other.field_descriptor is not None:
                raise TypeError(
                    "A parameter chain may include at most one FieldDescriptor; "
                    "combine the constraints into a single PathField / QueryField call."
                )
            fd = other.field_descriptor or self.field_descriptor
            return _ParamSpec(
                field_descriptor=fd,
                pipes=self.pipes + other.pipes,
            )
        if isinstance(other, FieldDescriptor):
            if self.field_descriptor is not None:
                raise TypeError("A parameter chain may include at most one FieldDescriptor.")
            return _ParamSpec(field_descriptor=other, pipes=self.pipes)
        if is_pipe(other):
            return _ParamSpec(
                field_descriptor=self.field_descriptor,
                pipes=self.pipes + (other,),
            )
        # Callable but un-marked — point the user at the right incantation.
        if callable(other) or isinstance(other, type):
            name = getattr(other, "__name__", repr(other))
            raise TypeError(
                f"{name} is not marked as a pipe. "
                f"Decorate it with @pipe() or wrap it inline with pipe({name}) "
                "before composing it into a | chain."
            )
        return NotImplemented

    __ror__ = __or__


# ---------------------------------------------------------------------------
# Extractor plan compilation + execution.
# ---------------------------------------------------------------------------


@dataclass(slots=True)
class Extraction:
    """A single parameter extraction step."""

    name: str
    source: str
    inner_type: object
    field_descriptor: FieldDescriptor | None
    default: object
    has_default: bool
    reads_body: bool = False
    #: The marker class, preserved when a custom extractor is in play.
    marker_cls: type[ExtractionMarker] | None = None
    #: Ordered tuple of pipe callables applied to the extracted value in
    #: the order they appear (annotation metadata first, then default-side).
    #: Each entry carries the ``__lauren_pipe__`` marker attached by
    #: :func:`pipe`. An empty tuple means "no pipes" — the common case.
    pipes: tuple[PipeDecoratorTarget, ...] = ()
    #: Validation plan compiled by ``LaurenFactory.create`` (the app's type
    #: compiler) for path / query / header / cookie / JSON / form-model and
    #: stream parameters. ``None`` for hand-built extractions, which keep the
    #: pre-engine behaviour.
    compiled: Any = None
    #: The :class:`~lauren.StateKey` of a ``"state_key"`` parameter
    #: (``Annotated[T, Key]``). On a legacy ``"state"`` parameter it is set
    #: only under ``ValidationPolicy(missing_state="error")``, and a missing
    #: value then raises the key's error instead of the deprecated 422.
    state_key: Any = None

    #: For an unannotated path parameter using a custom converter, call
    #: ``to_python`` after routing rather than relying on scalar coercion.
    #: ``None`` preserves the normal annotation-driven extraction path.
    converter: Any = None


def _peel_optional(annotation: object) -> tuple[object, bool]:
    """Strip a ``None`` branch off a ``Union`` / PEP 604 union.

    Returns ``(unwrapped, is_optional)`` where ``unwrapped`` is the
    annotation with the ``NoneType`` branch removed, and ``is_optional``
    reports whether a ``None`` branch was present. If the annotation is
    not an optional-shaped union, ``unwrapped`` is the input unchanged
    and ``is_optional`` is ``False``.

    Handles three source shapes:

    * ``typing.Optional[T]`` / ``Union[T, None]`` — ``get_origin`` is
      ``typing.Union``.
    * PEP 604 ``T | None`` — ``isinstance(ann, types.UnionType)``.
    * Any other shape — returned as-is.

    Two-way unions like ``Union[A, B, None]`` collapse to
    ``Union[A, B]`` when rebuilt; single-branch cases collapse to the
    lone non-None branch. The helper never raises — callers downstream
    decide whether the resulting shape is a valid extractor target.
    """
    origin = get_origin(annotation)
    is_pep604 = isinstance(annotation, _types.UnionType)
    if origin is not Union and not is_pep604:
        return annotation, False
    args = [a for a in get_args(annotation) if a is not type(None)]
    if len(args) == len(get_args(annotation)):
        return annotation, False  # no None branch
    if not args:
        # ``Union[None]`` — degenerate but harmless; treat as optional
        # with unknown inner.
        return type(None), True
    if len(args) == 1:
        return args[0], True
    # Multi-branch union minus None. Rebuild preserving the original
    # spelling so ``Union[A, B, None]`` becomes ``Union[A, B]``.
    if is_pep604:
        rebuilt = args[0]
        for a in args[1:]:
            rebuilt = rebuilt | a
        return rebuilt, True
    return Union[tuple(args)], True  # type: ignore[valid-type]


def _merge_field_descriptor(existing: FieldDescriptor | None, incoming: FieldDescriptor) -> FieldDescriptor:
    if existing is None:
        return incoming
    if not isinstance(existing, _OptionalFieldDescriptor):
        raise ExtractorError(
            "multiple FieldDescriptor entries in Annotated[...]; keep at most one per parameter",
        )
    return _dc_replace_default(incoming, existing.default) if incoming.default is ... else incoming


def parse_extractor_hint(annotation: object) -> ParsedExtractorHint:
    """Inspect an annotation and return its extractor metadata.

    Returns a 6-tuple ``(source, inner_type, reads_body, marker_cls,
    field_descriptor, pipes)``. Any of the last two entries may be ``None``
    / empty when the annotation doesn't carry the extra metadata.

    Recognised ``Annotated`` metadata items:

    * An :class:`ExtractionMarker` (class or instance) — picks the source.
    * A :class:`FieldDescriptor` — contributes validation/aliasing.
    * Anything carrying ``__lauren_pipe__`` — appended to the pipe chain
      in declaration order (produced by :func:`pipe` or ``@pipe()``).
    * A :class:`_ParamSpec` (produced by a ``|`` chain) — expanded inline.
    * A :class:`~lauren.StateKey` — the ``"state_key"`` source (typed
      request state); it cannot be combined with an extractor marker.

    **Optional wrapping.** Two shapes are recognised:

    * ``Optional[Path[int]]`` / ``Path[int] | None`` — the outer union
      is stripped and the parser recurses into ``Path[int]``. A
      :class:`FieldDescriptor` with ``default=None`` is synthesised for
      legacy scalar sources so missing values produce ``None``. Form/upload
      sources retain their nullable inner type but require an explicit default
      to make absence optional.
    * ``Path[Optional[int]]`` — the inner type becomes ``Optional[int]``
      and scalar coercion threads the ``None`` value through
      automatically. The parameter is also treated as nullable (a
      missing path/query/header value resolves to ``None``).

    Unrecognised items are ignored so external type-checker helpers coexist
    peacefully.
    """
    # ``Optional[Extractor[T]]`` / ``Extractor[T] | None`` — unwrap the
    # outer union and recurse. Legacy scalar sources synthesize a None
    # default; nullable form/upload values require an explicit default.
    peeled, outer_optional = _peel_optional(annotation)
    if outer_optional and peeled is not annotation:
        (
            inner_src,
            inner_inner,
            inner_reads,
            inner_marker,
            inner_fd,
            inner_pipes,
        ) = parse_extractor_hint(peeled)
        if inner_src is not None:
            if inner_src in ("form", "upload_file"):
                # Nullable form values are still required without an explicit
                # function / descriptor default. Keep None in their validator
                # type and schema instead of synthesizing optionality.
                inner_inner = Union[inner_inner, None]  # type: ignore[valid-type]
            elif inner_fd is None:
                inner_fd = _OptionalFieldDescriptor(default=None)
            elif inner_fd.default is ...:
                inner_fd = _dc_replace_default(inner_fd, None)
            return (
                inner_src,
                inner_inner,
                inner_reads,
                inner_marker,
                inner_fd,
                inner_pipes,
            )
    origin = get_origin(annotation)
    pipes: list[PipeDecoratorTarget] = []
    fd: FieldDescriptor | None = None
    if origin is Annotated or (hasattr(annotation, "__metadata__") and hasattr(annotation, "__origin__")):
        args = get_args(annotation)
        inner = args[0]
        source: str | None = None
        reads_body = False
        marker_cls: type[ExtractionMarker] | None = None
        # Pydantic ``FieldInfo`` with a ``discriminator=...`` must ride
        # along with the inner type so the JSON validator / streaming
        # reader can still detect the tagged union after this parser
        # has unwrapped the outer Annotated[...] (feature 6).
        preserved_metadata: list[object] = []
        # If the inner is itself an ``Annotated`` (e.g. ``Path[int]`` is
        # ``Annotated[int, Path]``) we recurse so users can write
        # ``Annotated[Path[int], pipe(...), PathField(...)]`` without losing
        # the marker.
        (
            inner_src,
            inner_inner,
            inner_reads,
            inner_marker,
            inner_fd,
            inner_pipes,
        ) = parse_extractor_hint(inner)
        if inner_src is not None:
            source, inner, reads_body, marker_cls = (
                inner_src,
                inner_inner,
                inner_reads,
                inner_marker,
            )
            if inner_fd is not None:
                fd = inner_fd
            pipes.extend(inner_pipes)
        for extra in args[1:]:
            # Typed request state: ``Annotated[T, CurrentUser]``.
            if isinstance(extra, StateKey):
                if source == "state_key":
                    raise ExtractorError(
                        "multiple StateKey entries in Annotated[...]; keep one key per parameter",
                    )
                if source is not None:
                    raise ExtractorError(
                        f"Annotated[...] combines {extra!r} with the {source!r} extractor; "
                        "a parameter reads either a state key or one extractor source",
                    )
                source, reads_body, marker_cls = "state_key", False, None
                continue
            # Extractor marker (class or instance).
            candidate = extra if isinstance(extra, type) else type(extra)
            if isinstance(candidate, type) and issubclass(candidate, ExtractionMarker) and source is None:
                source = candidate.source
                reads_body = candidate.reads_body
                marker_cls = candidate
                continue
            if (
                isinstance(candidate, type)
                and issubclass(candidate, ExtractionMarker)
                and source == "state_key"
            ):
                raise ExtractorError(
                    f"Annotated[...] combines a StateKey with the {candidate.__name__} extractor; "
                    "a parameter reads either a state key or one extractor source",
                )
            if isinstance(extra, FieldDescriptor):
                fd = _merge_field_descriptor(fd, extra)
                continue
            if is_pipe(extra):
                pipes.append(extra)
                continue
            if isinstance(extra, _ParamSpec):
                # Someone passed a ``PathField(...) & pipe(...)`` chain
                # directly into Annotated. Expand it.
                if extra.field_descriptor is not None:
                    fd = _merge_field_descriptor(fd, extra.field_descriptor)
                pipes.extend(extra.pipes)
                continue
            # Pydantic ``FieldInfo`` with a ``discriminator`` — keep so
            # tagged-union detection still works downstream (feature 6).
            if _is_discriminator_fieldinfo(extra):
                preserved_metadata.append(extra)
                continue
            # Native _DiscriminatorMarker — keep so is_native_discriminated_union
            # still fires after Json[Discriminated[...]] unwrapping.
            from ._discriminated import _DiscriminatorMarker as _DM  # noqa: PLC0415

            if isinstance(extra, _DM):
                preserved_metadata.append(extra)
                continue
        if source is not None:
            # Re-wrap the inner type so the preserved FieldInfo stays
            # attached to it. Without this step, ``Json[Annotated[Union[A,B],
            # Field(discriminator='kind')]]`` would lose its discriminator
            # metadata and the JSON validator would see a bare ``Union``.
            if preserved_metadata:
                inner = Annotated[(inner, *preserved_metadata)]  # type: ignore[valid-type]
            return source, inner, reads_body, marker_cls, fd, tuple(pipes)
    # Bare marker class used as type (e.g. ``body: Bytes`` or ``user: CurrentUser``).
    if isinstance(annotation, type) and issubclass(annotation, ExtractionMarker):
        return (
            annotation.source,
            dict if annotation is Form else annotation,
            annotation.reads_body,
            annotation,
            None,
            (),
        )
    # ``list[UploadFile]`` / ``tuple[UploadFile, ...]`` shape: recognise
    # the container-of-marker pattern so handlers can accept multiple
    # parts sharing a field name. The inner type is preserved as-is so
    # the extraction layer can detect the list shape and collect every
    # matching part rather than returning just the first one.
    if get_origin(annotation) in (list, tuple):
        args = get_args(annotation)
        if args:
            src, _, reads, marker, _, _ = parse_extractor_hint(args[0])
            if src is not None and marker is not None:
                return src, annotation, reads, marker, None, ()
    return None, annotation, False, None, None, ()


def state_key_of(annotation: object) -> StateKey[Any] | None:
    """Return the :class:`~lauren.StateKey` inside ``Annotated[T, Key]`` (or ``... | None``)."""
    peeled, _ = _peel_optional(annotation)
    if get_origin(peeled) is not Annotated:
        return None
    for extra in get_args(peeled)[1:]:
        if isinstance(extra, StateKey):
            return extra
    return None


def prepare_state_extraction(ext: Extraction, annotation: object, *, policy: Any = None) -> None:
    """Finish a state parameter at startup (``"state_key"`` or the legacy ``"state"`` source).

    A ``"state_key"`` parameter records its key; ``T | None`` (inside or
    outside the ``Annotated``) or a parameter default makes a missing value
    resolve to ``None`` / the default. A legacy ``"state"`` parameter gets an
    anonymous key named after the parameter under
    ``ValidationPolicy(missing_state="error")``, so its missing value raises
    :class:`~lauren.MissingStateError` (500) instead of the deprecated 422.
    """
    if ext.source == "state_key":
        ext.state_key = state_key_of(annotation)
        fd = ext.field_descriptor
        if not ext.has_default:
            if fd is not None and fd.default is not ...:  # ``Annotated[T, Key] | None``
                ext.default, ext.has_default = fd.default, True
            elif _peel_optional(ext.inner_type)[1]:  # ``Annotated[T | None, Key]``
                ext.default, ext.has_default = None, True
        ext.field_descriptor = None
    elif ext.source == "state" and getattr(policy, "missing_state", "warn") == "error":
        ext.state_key = StateKey(ext.name)


_STATE_MISSING: Any = object()


def read_state_key(request: Any, extraction: Extraction) -> object:
    """Dispatch a ``"state_key"`` parameter: ``request.state``, then ``app_state``, else the key's error."""
    key = extraction.state_key
    value = request.state.get(key, _STATE_MISSING)
    if value is _STATE_MISSING:
        app_state = request.app_state
        if app_state is not None:
            value = app_state.get(key, _STATE_MISSING)
        if value is _STATE_MISSING:
            if extraction.has_default:
                return extraction.default
            raise key.missing_error(param=extraction.name)
    return value


def _is_pydantic_model_type(annotation: object) -> bool:
    """Return ``True`` when *annotation* (possibly ``Optional[T]``) is a Pydantic model.

    Used by :func:`lauren._asgi._compile_handler_signature` to auto-promote
    bare model parameters to JSON body extraction.  Always returns ``False``
    when pydantic is not installed.
    """
    inner, _ = _peel_optional(annotation)
    return isinstance(inner, type) and _is_pydantic_model(inner)


def _is_msgspec_struct_type(annotation: object) -> bool:
    """Return ``True`` when *annotation* (possibly ``Optional[T]``) is a
    ``msgspec.Struct`` subclass.

    Detection is attribute-based (``__struct_fields__`` + ``__struct_config__``)
    so the check never imports msgspec at module load time.
    """
    inner, _ = _peel_optional(annotation)
    if not isinstance(inner, type):
        return False
    return hasattr(inner, "__struct_fields__") and hasattr(inner, "__struct_config__")


def _is_dataclass_type(annotation: object) -> bool:
    """Return ``True`` when *annotation* (possibly ``Optional[T]``) is a
    Python :mod:`dataclasses` dataclass.
    """
    import dataclasses

    inner, _ = _peel_optional(annotation)
    return isinstance(inner, type) and dataclasses.is_dataclass(inner)


def _is_struct_type(annotation: object) -> bool:
    """Return ``True`` when *annotation* is a supported struct-like type
    (``msgspec.Struct`` **or** Python dataclass).

    Used by :func:`lauren._asgi._compile_handler_signature` to auto-promote
    bare struct parameters to JSON body extraction, mirroring Pydantic
    behaviour, and by the extraction layer to dispatch to the correct
    converter.
    """
    return _is_msgspec_struct_type(annotation) or _is_dataclass_type(annotation)


def _convert_struct(
    data: object,
    struct_cls: type[Any],
    field_name: str,
    *,
    hints: Mapping[str, Any] | None = None,
) -> object:
    """Convert *data* (a plain dict or list of string values) to an instance
    of *struct_cls*, applying type coercion.

    Dispatches to:

    * ``msgspec.convert(data, struct_cls, strict=False)`` — handles
      ``msgspec.Struct`` subclasses.  ``strict=False`` coerces string
      values from query-string extraction to the declared field types
      (e.g. ``"5"`` → ``5`` for ``int`` fields).
    * Manual field-by-field coercion + direct construction — for Python
      :mod:`dataclasses` instances.

    Raises :class:`ExtractorError` on validation failure.
    """
    import dataclasses

    try:
        if hasattr(struct_cls, "__struct_fields__"):
            # msgspec.Struct — use msgspec.convert for full type coercion.
            import msgspec as _msgspec

            return _msgspec.convert(data, struct_cls, strict=False)
        if dataclasses.is_dataclass(struct_cls):
            # Dataclass — coerce each field individually then construct. The
            # field types are resolved once at startup (``hints``); only
            # hand-built extractions resolve them here.
            if hints is None:
                from ._di import _safe_class_hints

                hints = _safe_class_hints(struct_cls)
            mapping_data = cast(dict[str, object], data)
            coerced: dict[str, object] = {}
            for f in dataclasses.fields(struct_cls):
                if f.name not in mapping_data:
                    continue
                v = mapping_data[f.name]
                target_t = hints.get(f.name, Any)
                coerced[f.name] = _coerce_scalar(str(v), target_t) if isinstance(v, str) else v
            return struct_cls(**coerced)
    except ExtractorError:
        raise
    except Exception as exc:
        raise ExtractorError(
            "validation error",
            detail={"field": field_name, "errors": str(exc)},
        ) from exc
    return data


#: Sources whose ``Extraction.compiled`` plan performs the whole extraction.
_PLAN_SOURCES: frozenset[str] = frozenset(
    {
        "path",
        "query",
        "header",
        "cookie",
        "json",
        "merge_patch",
        "form",
        "upload_file",
        "pagination",
        "host_param",
    }
)

#: Primitive Python types that can be meaningfully coerced from a query-string
#: segment without any DI or body-parsing machinery.
_SCALAR_TYPES: frozenset[type[Any]] = frozenset({int, float, str, bool, bytes, complex})


def _is_implicit_query_type(annotation: object) -> bool:
    """Return ``True`` when *annotation* should be auto-promoted to a query param.

    Recognised shapes (all can optionally be wrapped in ``Optional[...]``
    / ``T | None``):

    * Any member of :data:`_SCALAR_TYPES` (``int``, ``float``, ``str``,
      ``bool``, ``bytes``, ``complex``).
    * ``list[scalar]`` / ``tuple[scalar, ...]`` — multi-value query params.

    Note: bare ``inspect.Parameter.empty`` (no annotation at all) intentionally
    returns ``False`` so that completely unannotated parameters still raise
    :class:`~lauren.exceptions.UnresolvableParameterError` at startup.
    An annotation of ``str`` must be written explicitly.

    Deliberately narrow so that unregistered DI tokens (protocols, services)
    and multi-binding ``list[Service]`` patterns still fail loudly at startup
    rather than silently becoming empty query parameters.
    """
    import inspect as _inspect

    if annotation is _inspect.Parameter.empty:
        return False
    inner, _ = _peel_optional(annotation)
    if get_origin(inner) is Annotated:
        # ``size: Annotated[int, Le(100)] = 10`` — validation markers on a
        # bare scalar keep it a query parameter.
        inner = get_args(inner)[0]
    if is_one_of(inner, _SCALAR_TYPES):
        return True
    origin = get_origin(inner)
    if origin in (list, tuple):
        args = get_args(inner)
        if args and is_one_of(args[0], _SCALAR_TYPES):
            return True
    return False


def _is_discriminator_fieldinfo(obj: object) -> bool:
    """Detect a ``pydantic.Field(discriminator=...)`` metadata entry.

    Keeps the check attribute-based so the module stays importable when
    pydantic is absent — matches the pattern used by
    :mod:`lauren.streaming`.
    """
    disc = getattr(obj, "discriminator", None)
    return isinstance(disc, str) and bool(disc)


def _dc_replace_default(fd: FieldDescriptor, new_default: object) -> FieldDescriptor:
    """Return a copy of ``fd`` with the ``default`` slot replaced.

    Used when synthesising an optional descriptor on an ``Optional[Path[T]]``
    annotation: the user may have supplied constraints (``ge``, ``le``,
    ``pattern``) without a default, in which case we keep those
    constraints and simply plug a ``None`` default on top so missing
    values don't raise.
    """
    from dataclasses import replace as _replace

    return _replace(fd, default=new_default)


def _coerce_scalar(value: str | None, target: object) -> object:
    """Coerce a raw string value (from a path / query / header) to
    ``target``.

    Supports scalar primitives, ``list[T]``/``tuple[T, ...]``, and
    nullable shapes:

    * ``Optional[int]`` / ``int | None`` — coerce to the underlying
      type; the nullable wrapping only matters when the value is
      missing (handled at the extraction layer, not here).
    * ``Union[A, B]`` without ``None`` — attempted in declaration
      order; the first successful coercion wins.

    A ``None`` input short-circuits to ``None`` regardless of target.
    """
    if value is None:
        return None
    # Peel ``Optional`` so ``Path[int | None]`` coerces through ``int``.
    target, _ = _peel_optional(target)
    if target is str or target is Any:
        return value
    if target is int:
        try:
            return int(value)
        except ValueError as e:
            raise ExtractorFieldError(str(e)) from e
    if target is float:
        try:
            return float(value)
        except ValueError as e:
            raise ExtractorFieldError(str(e)) from e
    if target is bool:
        return value.lower() in ("1", "true", "yes", "on")
    if target is bytes:
        return value.encode()
    if target is complex:
        try:
            return complex(value)
        except ValueError as e:
            raise ExtractorFieldError(str(e)) from e
    # list[T]
    origin = get_origin(target)
    if origin in (list, tuple):
        args = get_args(target)
        elem_t = args[0] if args else str
        return [_coerce_scalar(v, elem_t) for v in value.split(",")]
    # Non-optional union — try each branch in order. First success
    # wins; if every branch fails, raise the last failure.
    if origin is Union or isinstance(target, _types.UnionType):
        last_error: Exception | None = None
        for branch in get_args(target):
            if branch is type(None):
                continue
            try:
                return _coerce_scalar(value, branch)
            except ExtractorFieldError as exc:
                last_error = exc
        if last_error is not None:
            raise last_error
    return value


async def _run_pipes(
    value: object,
    extraction: Extraction,
    *,
    request: Request,
    container: ResolverProtocol | None,
    request_cache: RequestCache | None,
    owning_module: type | None,
) -> object:
    """Apply every pipe on ``extraction`` to ``value`` in order."""
    if not extraction.pipes:
        return value
    ctx = PipeContext(
        request=request,
        name=extraction.name,
        source=extraction.source,
        inner_type=extraction.inner_type,
        container=container,
        request_cache=request_cache,
        owning_module=owning_module,
        field_descriptor=extraction.field_descriptor,
    )
    current = value
    for p in extraction.pipes:
        current = await _invoke_pipe(p, current, ctx)
    return current


#: Cache of no-arg instances for class-based pipes that aren't registered
#: with the DI container. Keyed by the class object itself; stays tiny
#: because it only grows with the number of distinct pipe classes declared
#: across the whole application.
_PIPE_INSTANCE_CACHE: dict[type[Any], PipeInstanceProtocol] = {}
# Process-wide cache for non-injectable instance-method extractors.
# Mirrors _PIPE_INSTANCE_CACHE: the extractor class is instantiated once
# (no-arg constructor) and the same instance is reused across all requests.
_EXTRACTOR_INSTANCE_CACHE: dict[type[ExtractionMarker], InstanceExtractorProtocol] = {}


async def _invoke_pipe(target: PipeDecoratorTarget, value: object, ctx: PipeContext) -> object:
    """Run a single pipe, resolving its transform callable lazily.

    Supported shapes for ``target``:

    * a plain function — called with ``(value, ctx)`` or ``(value,)``,
    * a class with an ``@injectable`` registration — resolved via DI so
      module-scoped visibility applies,
    * a class without DI registration — instantiated once (process-wide
      cache) and invoked via its ``transform`` method.

    The ``target`` is always a callable carrying ``__lauren_pipe__`` —
    chain composition refuses to accept anything else.
    """
    # Class-based pipe: resolve via DI when visible, else instantiate.
    if _inspect.isclass(target):
        if ctx.container is not None and ctx.container.has_provider(target, owning_module=ctx.owning_module):
            instance = await ctx.container.resolve(
                target,
                request_cache=ctx.request_cache,
                framework_values={Request: ctx.request, type(ctx.request): ctx.request},
                owning_module=ctx.owning_module,
            )
        else:
            instance = _PIPE_INSTANCE_CACHE.get(target)
            if instance is None:
                instance = target()
                _PIPE_INSTANCE_CACHE[target] = instance  # type: ignore[assignment]
        if not hasattr(instance, "transform"):
            raise ExtractorError(
                f"pipe target {target.__name__} must define 'transform(value, ctx)'",
                detail={"field": ctx.name, "pipe": target.__name__},
            )
        fn: PipeCallable = instance.transform
    else:
        fn = target

    # Dispatch based on arity — single-arg callables get just the value.
    try:
        sig = _inspect.signature(fn)
        params = [
            pp
            for pp in sig.parameters.values()
            if pp.kind
            not in (
                _inspect.Parameter.VAR_POSITIONAL,
                _inspect.Parameter.VAR_KEYWORD,
            )
        ]
        arity = len(params)
    except (TypeError, ValueError):
        arity = 2  # unknown — pass both and let it raise if wrong.

    try:
        if arity <= 1:
            result = cast(Callable[[object], PipeResult], fn)(value)
        else:
            result = cast(Callable[[object, PipeContext], PipeResult], fn)(value, ctx)
    except ExtractorError:
        raise
    except Exception as exc:
        pipe_name = getattr(target, "__name__", repr(target))
        raise ExtractorError(
            f"pipe {pipe_name} failed: {exc}",
            detail={"field": ctx.name, "pipe": pipe_name},
        ) from exc
    if _inspect.isawaitable(result):
        result = await result
    return result


async def extract_parameter(
    request: Request,
    extraction: Extraction,
    *,
    container: ResolverProtocol | None = None,
    request_cache: RequestCache | None = None,
    owning_module: type | None = None,
    execution_context: ExecutionContext | None = None,
) -> object:
    """Execute a single extraction. Raises :class:`ExtractorError` on failure.

    ``owning_module`` is the module class that declared the controller whose
    endpoint is being invoked. It is forwarded to the DI container so that
    ``Depends[X]`` resolution honours module visibility.

    ``execution_context`` is the :class:`~lauren.types.ExecutionContext`
    built for the current request.  It is passed to instance-method
    extractors as their first positional argument, giving them access to
    the request, matched handler, route template, and route metadata.

    After the source-specific extraction (and any ``FieldDescriptor``
    validation) the value flows through every pipe on the extraction, in
    declaration order. Pipes may freely replace, re-type, or side-effect
    the value.
    """
    plan = extraction.compiled
    if plan is not None and extraction.source in _PLAN_SOURCES:
        value = await plan.extract(request, extraction)
    else:
        value = await _extract_raw(
            request,
            extraction,
            container=container,
            request_cache=request_cache,
            owning_module=owning_module,
            execution_context=execution_context,
        )
    if not extraction.pipes:
        return value
    return await _run_pipes(
        value,
        extraction,
        request=request,
        container=container,
        request_cache=request_cache,
        owning_module=owning_module,
    )


async def _extract_raw(
    request: Request,
    extraction: Extraction,
    *,
    container: ResolverProtocol | None = None,
    request_cache: RequestCache | None = None,
    owning_module: type | None = None,
    execution_context: ExecutionContext | None = None,
) -> object:
    """Source-specific extraction without pipe application."""
    source = extraction.source
    if source == "state_key":
        return read_state_key(request, extraction)
    inner = extraction.inner_type
    fd = extraction.field_descriptor

    try:
        if source == "path":
            raw = request.path_params.get(extraction.name)
            if raw is None:
                if extraction.has_default:
                    return extraction.default
                if fd and fd.default is not ...:
                    # ``Optional[Path[T]]`` / ``Path[T] | None`` inject
                    # a ``FieldDescriptor(default=None)`` at parse
                    # time; honour it so missing nullable path params
                    # resolve to ``None`` instead of raising.
                    return fd.default
                raise ExtractorFieldError(
                    f"missing path parameter {extraction.name!r}",
                    detail={"field": extraction.name},
                )
            value = (
                extraction.converter.to_python(raw)
                if extraction.converter is not None
                else _coerce_scalar(raw, inner)
            )
            return fd.validate(extraction.name, value) if fd else value

        if source == "host_param":
            raw = request.host_params.get(extraction.name)
            if raw is None:
                if extraction.has_default:
                    return extraction.default
                raise ExtractorFieldError(
                    f"missing host parameter {extraction.name!r}",
                    detail={"field": extraction.name},
                )
            value = _coerce_scalar(raw, inner)
            return fd.validate(extraction.name, value) if fd else value

        if source == "query":
            # Pydantic model from query string: collect individual fields
            # by name so ``Query[Filters]`` works as an inline collection of
            # query params rather than looking for a single ``?filters=…``
            # key.  Pydantic handles type coercion when validating the dict.
            peeled_inner, _inner_opt = _peel_optional(inner)
            if isinstance(peeled_inner, type) and _is_pydantic_model(peeled_inner):
                fields_dict: dict[str, object] = {}
                for f_name, f_info in peeled_inner.model_fields.items():  # type: ignore[attr-defined]
                    f_alias = (
                        f_info.alias  # type: ignore[attr-defined]
                        if getattr(f_info, "alias", None)
                        else f_name
                    )
                    raw = request.query_params.get(  # type: ignore[assignment]
                        f_alias,  # type: ignore[arg-type]
                        request.query_params.get(f_name, []),  # type: ignore[arg-type]
                    )
                    if raw:
                        fields_dict[f_name] = raw[0] if len(raw) == 1 else raw
                if not fields_dict and _inner_opt:
                    if extraction.has_default:
                        return extraction.default
                    return None
                return _validate_as(peeled_inner, fields_dict, field=extraction.name)

            if _is_struct_type(peeled_inner):
                # msgspec.Struct / dataclass — collect individual query-string
                # fields by name and hand them to _convert_struct, which applies
                # type coercion so "5" → 5 for int fields, etc.
                struct_fields_dict: dict[str, object] = {}
                if _is_msgspec_struct_type(peeled_inner):
                    import msgspec as _msgspec

                    for sf in _msgspec.structs.fields(cast(type[_msgspec.Struct], peeled_inner)):
                        # Check both the Python attr name and the encoded name
                        # (may differ when the struct uses rename=).
                        for key_candidate in (sf.encode_name, sf.name):
                            raw = request.query_params.get(key_candidate, [])  # type: ignore[assignment]
                            if raw:
                                struct_fields_dict[sf.name] = raw[0] if len(raw) == 1 else raw
                                break
                else:
                    import dataclasses

                    for dc_field in dataclasses.fields(cast(type[Any], peeled_inner)):
                        raw = request.query_params.get(dc_field.name, [])  # type: ignore[assignment]
                        if raw:
                            struct_fields_dict[dc_field.name] = raw[0] if len(raw) == 1 else raw
                if not struct_fields_dict and _inner_opt:
                    if extraction.has_default:
                        return extraction.default
                    return None
                return _convert_struct(struct_fields_dict, cast(type[Any], peeled_inner), extraction.name)

            key = fd.alias if fd and fd.alias else extraction.name
            raw_list = request.query_params.get(key, [])
            origin = get_origin(inner)
            if origin in (list, tuple):
                elem_t = get_args(inner)[0] if get_args(inner) else str
                values = [_coerce_scalar(v, elem_t) for v in raw_list]
                if fd:
                    values = fd.validate(extraction.name, values)
                return values
            if not raw_list:
                if extraction.has_default:
                    return extraction.default
                if fd and fd.default is not ...:
                    return fd.default
                raise ExtractorFieldError(
                    f"missing query parameter {key!r}",
                    detail={"field": key},
                )
            value = _coerce_scalar(raw_list[0], inner)
            return fd.validate(extraction.name, value) if fd else value

        if source == "header":
            key = fd.alias if fd and fd.alias else extraction.name.replace("_", "-")
            raw = request.headers.get(key)
            if raw is None:
                if extraction.has_default:
                    return extraction.default
                if fd and fd.default is not ...:
                    return fd.default
                raise ExtractorFieldError(f"missing header {key!r}", detail={"field": key})
            value = _coerce_scalar(raw, inner)
            return fd.validate(extraction.name, value) if fd else value

        if source == "cookie":
            key = fd.alias if fd and fd.alias else extraction.name
            raw = request.cookies.get(key)
            if raw is None:
                if extraction.has_default:
                    return extraction.default
                if fd and fd.default is not ...:
                    return fd.default
                raise ExtractorFieldError(f"missing cookie {key!r}", detail={"field": key})
            value = _coerce_scalar(raw, inner)
            return fd.validate(extraction.name, value) if fd else value

        if source == "json":
            body = await request.body()
            if not body:
                if extraction.has_default:
                    return extraction.default
                raise ExtractorFieldError("missing JSON body", detail={"field": extraction.name})
            try:
                data = jsonlib.loads(body)
            except jsonlib.JSONDecodeError as e:
                raise ExtractorError(
                    f"invalid JSON: {e}", detail={"field": extraction.name, "reason": "malformed_body"}
                ) from e
            token = from_json.set(True)
            try:
                return _validate_json(data, inner, extraction.name)
            finally:
                from_json.reset(token)

        if source == "form":
            from ._forms._runtime import read_form_data

            # Hand-built legacy extractions historically accepted an absent
            # Content-Type. Compiled routes always use the shared plan above.
            form_data: dict[str, list[str]] = {}
            if not request.headers.get("content-type"):
                form_data = await request.form()
            else:
                for key, value in (await read_form_data(request)).multi_items():
                    if isinstance(value, str):
                        form_data.setdefault(key, []).append(value)
            if isinstance(inner, type) and _is_pydantic_model(inner):
                flat = {k: v[0] if len(v) == 1 else v for k, v in form_data.items()}
                return _validate_as(inner, flat, field=extraction.name)
            return form_data

        if source == "bytes":
            return await request.body()

        if source == "byte_stream":
            # Lazy import to avoid a circular import at module load.
            return RequestByteStream(request)

        if source == "upload_file":
            # ``UploadFile`` extraction: parse the multipart body on
            # first touch and cache the resulting file list on the
            # request so sibling parameters re-use the same parse.
            return await _extract_upload_file(
                request,
                extraction,
                fd,
                inner,
            )

        if source == "state":
            val = request.state.get(extraction.name)
            if val is None and request.app_state.has(extraction.name):
                val = request.app_state.get(extraction.name)
            if val is None:
                if extraction.has_default:
                    return extraction.default
                if extraction.state_key is not None:  # ValidationPolicy(missing_state="error")
                    raise extraction.state_key.missing_error(param=extraction.name)
                warnings.warn(
                    f"a missing name-based State parameter {extraction.name!r} answers 422; it becomes "
                    "MissingStateError (500) in 2.0 — declare a StateKey (Annotated[T, Key]) or opt in now "
                    'with ValidationPolicy(missing_state="error")',
                    DeprecationWarning,
                    stacklevel=2,
                )
                raise ExtractorFieldError(
                    f"missing state {extraction.name!r}",
                    detail={"field": extraction.name},
                )
            return val

        if source == "depends":
            if container is None:
                raise MissingProviderError("No DI container available for Depends extractor")
            return await container.resolve(
                inner,
                request_cache=request_cache,
                framework_values={Request: request, type(request): request},
                owning_module=owning_module,
            )
    except ExtractorError:
        raise
    except Exception as exc:
        from .exceptions import HTTPError

        if isinstance(exc, HTTPError):
            # ``RequestBodyTooLarge`` (413) and friends keep their status.
            raise
        raise ExtractorError(
            f"failed to extract {extraction.name!r}: {exc}",
            detail={"field": extraction.name, "source": source},
        ) from exc

    # Custom extractor: dispatch to the marker's extract() method.
    #
    # Three dispatch paths (in priority order):
    #
    # 1. Instance method (canonical new form):
    #      extract(self, execution_context: ExecutionContext, extraction: Extraction)
    #    • @injectable → resolve instance from DI container (constructor deps injected).
    #    • No @injectable → get/create a no-arg instance from _EXTRACTOR_INSTANCE_CACHE.
    #    Both call instance.extract(execution_context, extraction).
    #
    # 2. Legacy classmethod form (backward compat):
    #      extract(cls, request, extraction, *, container, request_cache)
    #    Still dispatched correctly; no changes to the call site.
    marker_cls = extraction.marker_cls
    if marker_cls is not None and hasattr(marker_cls, "extract"):
        try:
            # Walk the MRO to find where 'extract' is actually defined so we
            # correctly detect classmethod vs. instance method regardless of
            # inheritance depth.
            _extract_attr: object | None = None
            for _mro_cls in marker_cls.__mro__:
                if "extract" in _mro_cls.__dict__:
                    _extract_attr = _mro_cls.__dict__["extract"]
                    break
            _is_instance_method = not isinstance(_extract_attr, (classmethod, staticmethod))

            if _is_instance_method:
                # ── Instance method form ────────────────────────────────────
                # Check own __dict__ only — the DI container enforces the same
                # no-inheritance rule via MetadataInheritanceError.
                _is_injectable = "__lauren_injectable__" in marker_cls.__dict__

                if _is_injectable:
                    if container is None:
                        raise MissingProviderError(
                            f"Extractor {marker_cls.__name__!r} is @injectable but "
                            "no DI container is available; ensure it is registered "
                            "in a module's providers list.",
                        )
                    resolved = await container.resolve(
                        marker_cls,
                        request_cache=request_cache,
                        framework_values={Request: request, type(request): request},
                        owning_module=owning_module,
                    )
                    instance = cast(InstanceExtractorProtocol, resolved)
                else:
                    # Non-injectable: use a process-wide no-arg instance.
                    cached_instance = _EXTRACTOR_INSTANCE_CACHE.get(marker_cls)
                    if cached_instance is None:
                        instance = cast(InstanceExtractorProtocol, marker_cls())
                        _EXTRACTOR_INSTANCE_CACHE[marker_cls] = instance
                    else:
                        instance = cached_instance

                return await instance.extract(execution_context, extraction)

            # ── Legacy classmethod form (backward compat) ──────────────────
            legacy_marker = cast(LegacyExtractorProtocol, marker_cls)
            try:
                sig = _inspect.signature(legacy_marker.extract)
                legacy_params: Mapping[str, object] = sig.parameters
            except (TypeError, ValueError):
                legacy_params = {}
            if "owning_module" in legacy_params:
                return await legacy_marker.extract(
                    request,
                    extraction,
                    container=container,
                    request_cache=request_cache,
                    owning_module=owning_module,
                )
            return await legacy_marker.extract(
                request,
                extraction,
                container=container,
                request_cache=request_cache,
            )
        except ExtractorError:
            raise
        except Exception as exc:
            # Let framework-level errors propagate unchanged:
            # • HTTPError subclasses (UnauthorizedError, ForbiddenError, …)
            #   map to their own HTTP status codes.
            # • StartupError / MissingProviderError are configuration errors
            #   that must surface directly, not be buried inside ExtractorError.
            from .exceptions import HTTPError, StartupError

            if isinstance(exc, (HTTPError, StartupError)):
                raise
            raise ExtractorError(
                f"custom extractor {marker_cls.__name__} failed: {exc}",
                detail={
                    "field": extraction.name,
                    "source": source,
                    "marker": marker_cls.__name__,
                },
            ) from exc

    raise ExtractorError(
        f"unknown extractor source {source!r}",
        detail={"source": source},
    )


# ---------------------------------------------------------------------------
# UploadFile extraction helpers
# ---------------------------------------------------------------------------


#: Attribute used to cache a parsed multipart body on a ``Request``
#: so sibling :class:`UploadFile` parameters reuse the same parse.
#: The name deliberately matches the framework's dunder convention
#: so collisions with user attributes are impossible.
_UPLOAD_CACHE_ATTR = "__lauren_upload_cache__"


async def _parse_multipart_once(request: Request) -> dict[str, list[UploadedFile]]:
    """Parse the multipart body of ``request`` at most once.

    Caches the resulting ``{field_name: [UploadFile, ...]}`` dict on
    the request object under :data:`_UPLOAD_CACHE_ATTR` so a handler
    with several ``UploadFile`` parameters triggers exactly one
    parse. The cache lives on the request only, so pooled
    :class:`Request` instances automatically start fresh on the
    next lease (``Request.reset`` wipes per-request attrs).
    """
    from ._forms._runtime import read_form_data

    form = await read_form_data(request)
    grouped: dict[str, list[UploadedFile]] = {}
    for name, value in form.multi_items():
        if isinstance(value, UploadedFile):
            grouped.setdefault(name, []).append(value)
    return grouped


async def _extract_upload_file(
    request: Request,
    extraction: Extraction,
    fd: FieldDescriptor | None,
    inner: object,
) -> UploadedFile | list[UploadedFile] | object:
    """Produce the value for an ``UploadFile`` / ``list[UploadFile]`` parameter.

    Matches parts against the handler parameter name (or the
    descriptor's ``alias`` override). Raises a clean
    :class:`ExtractorFieldError` when a required upload is absent,
    so the framework returns a 422 with a machine-readable payload
    rather than a generic 500.
    """
    grouped = await _parse_multipart_once(request)
    field_name = fd.alias if fd and fd.alias else extraction.name
    files = grouped.get(field_name, [])

    # Detect the shape the handler declared. ``UploadFile`` alone
    # returns a single instance; ``list[UploadFile]`` returns the
    # full list. The parser's ``inner`` is ``UploadFile`` for the
    # scalar case and ``list[UploadFile]`` for the collection case.

    origin = get_origin(inner)
    if origin in (list, tuple):
        if not files and not extraction.has_default and not (fd and fd.default is not ...):
            raise ExtractorFieldError(
                f"missing upload {field_name!r}",
                detail={"field": field_name},
            )
        return list(files)

    # Scalar case: return the first matching part.
    if not files:
        if extraction.has_default:
            return extraction.default
        if fd and fd.default is not ...:
            return fd.default
        raise ExtractorFieldError(
            f"missing upload {field_name!r}",
            detail={"field": field_name},
        )
    return files[0]


def json_validator(target: Any) -> Any:
    """:func:`_validate_json` for one target as a ``(data, field_name)`` callable; ``None`` accepts any data.

    What to do with a target depends on the type alone, so a route plan asks once.
    """
    from ._discriminated import is_native_discriminated_union  # noqa: PLC0415
    from ._validation import validator_for  # noqa: PLC0415
    from .streaming import is_discriminated_union  # noqa: PLC0415

    if is_native_discriminated_union(target) or is_discriminated_union(target):
        return lambda data, field_name: _validate_json(data, target, field_name)
    validate = validator_for(target) if isinstance(target, type) else None
    if validate is None:
        return None
    return lambda data, field_name: validate(target, data, field_name)


def _validate_json(data: object, target: object, field_name: str) -> object:
    from ._discriminated import is_native_discriminated_union, validate_native_discriminated  # noqa: PLC0415
    from .streaming import is_discriminated_union, _build_adapter  # noqa: PLC0415

    # Native Discriminated[A | B, key] — pydantic-free path
    if is_native_discriminated_union(target):
        return validate_native_discriminated(data, target, field_name)

    # Pydantic Field(discriminator=...) — pydantic-only path
    if is_discriminated_union(target):
        adapter = _build_adapter(target)
        if adapter is not None:
            return _invoke_adapter(adapter, data, field_name)

    # Unified validation — handles pydantic, msgspec, dataclass, TypedDict.
    if isinstance(target, type) and is_json_body_type(target):
        return _validate_as(target, data, field=field_name)  # type: ignore[arg-type]

    # Fallthrough: primitives, list, dict, etc.
    return data


def _invoke_adapter(adapter: object, data: object, field_name: str) -> object:
    """Call adapter.validate_python(), mapping any validation failure to ExtractorError."""
    try:
        return adapter.validate_python(data)  # type: ignore[attr-defined]
    except Exception as exc:
        _errors = getattr(exc, "errors", None)
        raise ExtractorError(
            "validation error",
            detail={
                "field": field_name,
                "errors": _errors() if callable(_errors) else [str(exc)],
            },
        ) from exc


__all__ = [
    "ExtractionMarker",
    "Path",
    "HostParam",
    "Query",
    "Header",
    "Cookie",
    "Json",
    "MergePatch",
    "Form",
    "Bytes",
    "ByteStream",
    "UploadFile",
    "State",
    "Depends",
    "FieldDescriptor",
    "PathField",
    "QueryField",
    "FormField",
    "UploadField",
    "HeaderField",
    "CookieField",
    "pipe",
    "Pipe",
    "PipeContext",
    "PipeMeta",
    "PIPE_META",
    "is_pipe",
    "parse_extractor_hint",
    "prepare_state_extraction",
    "read_state_key",
    "state_key_of",
    "extract_parameter",
    "Extraction",
]
