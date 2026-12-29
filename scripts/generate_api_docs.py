"""Generate plain-Markdown API reference for the lauren-website.

The lauren-website renders docs with react-markdown.  The canonical
``docs/reference/*.md`` files use mkdocstrings ``:::`` directives which are
Python-only syntax that react-markdown cannot interpret.

This script uses griffe (the same parser mkdocstrings uses internally) to
extract docstrings and write clean Markdown files to
``docs/generated-reference/``.  Those files are committed to the repo so the
website's production build works without requiring Python.

Usage::

    python scripts/generate_api_docs.py

Run this script whenever docstrings or signatures change, then commit the output.
The rendering of signatures depends on griffe's version, which ``docs-requirements.txt``
pins; ``nox -s reference`` installs that one and runs this script.

``--check`` writes nothing and fails when a committed file is out of date.  With
``--base REF`` it fails only for the files that the changes since ``REF`` make
different: CI passes the target branch of a pull request, so nobody has to repair
what someone else left behind.  A push to ``dev`` or ``main`` is checked in full.

The generated files are committed, so generating them must leave the working
tree clean: the sections assembled below each end in a blank line, which used
to leave every file with a trailing empty line that the ``end-of-file-fixer``
pre-commit hook (see ``.pre-commit-config.yaml``) then stripped.  Every file is
therefore written through :func:`_finalise`, which normalises the ending to a
single newline so the hook is a no-op and ``prek run --all-files`` stays green
straight after a ``nox -s docs`` build.

Requirements:
    griffe, in the version pinned in ``docs-requirements.txt``
"""

from __future__ import annotations

import argparse
import io
import subprocess
import sys
import tarfile
import tempfile
from pathlib import Path

# ---------------------------------------------------------------------------
# Paths
# ---------------------------------------------------------------------------

ROOT = Path(__file__).resolve().parent.parent
OUTPUT_DIR = ROOT / "docs" / "generated-reference"
#: A change of these can change any page.
GENERATOR_FILES = ("scripts/generate_api_docs.py", "docs-requirements.txt")
COMMAND = "nox -s reference"

# ---------------------------------------------------------------------------
# Page definitions: output filename → list of "module.SymbolName" identifiers
# in the order they should appear.  Section headings are preserved from the
# mkdocstrings reference pages.
# ---------------------------------------------------------------------------

PAGES: dict[str, list[str | tuple[str, str]]] = {
    "app.md": [
        (
            "# App & Factory\n\nThe top-level entry points for creating and running a Lauren application.",
            "",
        ),
        "lauren.LaurenFactory",
        "lauren.Lauren",
        "lauren.LaurenApp",
    ],
    "routing.md": [
        ("# HTTP Routing\n\nRouter policies, typed path converters and host parameters.", ""),
        "lauren.RoutingConfig",
        "lauren.PathConverter",
        "lauren.HostParam",
    ],
    "urls.md": [
        ("# URLs, Proxies & Signed Links\n\nNamed-route URLs and trusted public origins.", ""),
        "lauren.URL",
        "lauren.UrlBuilder",
        "lauren.ProxyConfig",
        "lauren.UrlSigningConfig",
        "lauren.ValidSignature",
    ],
    "webhooks.md": [
        ("# Webhooks\n\nCheck the signature of incoming webhooks and sign outgoing ones.", ""),
        "lauren.webhooks.webhook_guard",
        "lauren.webhooks.WebhookGuard",
        "lauren.webhooks.StandardWebhooks",
        "lauren.webhooks.HmacScheme",
    ],
    "codecs.md": [
        ("# Body Codecs\n\nRequest codecs, response negotiation and content policy.", ""),
        "lauren.Codec",
        "lauren.JsonCodec",
        "lauren.MsgpackCodec",
        "lauren.ContentConfig",
    ],
    "reflect.md": [
        ("# Reflection & App Manifests\n\nInspect declarations and compiled application graphs.", ""),
        ("## Compiled manifest (before startup)", ""),
        "lauren.describe_app",
        "lauren.AppManifest",
        ("## Running-app readers", ""),
        "lauren.get_all_routes",
        "lauren.get_route_metadata",
        "lauren.get_all_ws_gateways",
        ("## Static readers", ""),
        "lauren.reflect_routes",
        "lauren.reflect_controller",
        "lauren.reflect_module",
        "lauren.reflect_injectable",
        "lauren.reflect_ws_controller",
        "lauren.reflect_ws_messages",
        "lauren.reflect_guards",
        "lauren.reflect_interceptors",
        "lauren.reflect_middlewares",
        "lauren.reflect_all",
        "lauren.reflect_exception_handlers",
        "lauren.reflect_user_metadata",
        "lauren.reflect_encoder",
        "lauren.get_controller_metadata",
        "lauren.get_module_metadata",
        "lauren.reflect.reflect_composed",
        ("## Result types", ""),
        "lauren.ReflectedRoute",
        "lauren.ReflectedWsGateway",
        "lauren.ReflectedResponse",
        "lauren.ReflectedController",
        "lauren.ReflectedModule",
        "lauren.ReflectedWsMessage",
        "lauren.ReflectedError",
        "lauren.error_catalog",
    ],
    "decorators.md": [
        (
            "# Decorators\n\nAll user-facing class and method decorators exported by the framework.",
            "",
        ),
        ("## Module system", ""),
        "lauren.module",
        "lauren.controller",
        "lauren.injectable",
        ("## HTTP route decorators", ""),
        "lauren.get",
        "lauren.post",
        "lauren.put",
        "lauren.patch",
        "lauren.delete",
        "lauren.head",
        "lauren.options",
        "lauren.route",
        "lauren.any_method",
        ("## Metadata & composition", ""),
        "lauren.MetadataKey",
        "lauren.MetadataSetKey",
        "lauren.StateKey",
        "lauren.set_metadata",
        "lauren.compose",
        "lauren.propagate_metadata",
        "lauren.provides_state",
        "lauren.reject_bare_usage",
        ("## Middleware & Guards", ""),
        "lauren.middleware",
        "lauren.use_middlewares",
        "lauren.use_guards",
        "lauren.interceptor",
        "lauren.use_interceptors",
        "lauren.exception_handler",
        "lauren.use_exception_handlers",
        ("## Lifecycle", ""),
        "lauren.post_construct",
        "lauren.pre_destruct",
        ("## Scope", ""),
        "lauren.Scope",
    ],
    "extractors.md": [
        (
            "# Extractors\n\nTyped extractors for decomposing HTTP requests into strongly-typed Python values.",
            "",
        ),
        ("## Path, Query, Header, Cookie", ""),
        "lauren.Path",
        "lauren.HostParam",
        "lauren.Query",
        "lauren.Header",
        "lauren.Cookie",
        ("## Body extractors", ""),
        "lauren.Json",
        "lauren.MergePatch",
        "lauren.Form",
        "lauren.FormField",
        "lauren.UploadField",
        "lauren.MultipartConfig",
        "lauren.FormData",
        "lauren.Bytes",
        "lauren.ByteStream",
        "lauren.UploadFile",
        ("## Dependency injection extractor", ""),
        "lauren.Depends",
        ("## Pipes", ""),
        "lauren.pipe",
        "lauren.Pipe",
        "lauren.PipeContext",
        ("## Lower-level API", ""),
        "lauren.ExtractionMarker",
        "lauren.StateExtractor",
        "lauren.FieldDescriptor",
    ],
    "websockets.md": [
        (
            "# WebSockets\n\nFirst-class WebSocket support via `@ws_controller` gateways.",
            "",
        ),
        ("## Gateway decorators", ""),
        "lauren.ws_controller",
        "lauren.on_connect",
        "lauren.on_message",
        "lauren.on_disconnect",
        "lauren.on_error",
        ("## WebSocket object", ""),
        "lauren.WebSocket",
        ("## Broadcast", ""),
        "lauren.BroadcastGroup",
        ("## Socket.IO", ""),
        "lauren.socketio_controller",
        "lauren.on_socketio_event",
        "lauren.SocketIOConnection",
        ("## Exceptions", ""),
        "lauren.WebSocketError",
        "lauren.WebSocketDisconnect",
        "lauren.WebSocketValidationError",
        "lauren.WebSocketRouteNotFoundError",
    ],
    "sse.md": [
        (
            "# SSE & Streaming\n\nServer-Sent Events, typed streaming responses, and raw byte streams.",
            "",
        ),
        ("## Server-Sent Events", ""),
        "lauren.EventStream",
        "lauren.ServerSentEvent",
        "lauren.format_sse_event",
        "lauren.last_event_id",
        ("## Typed streaming", ""),
        "lauren.StreamingResponse",
        ("## Raw streams", ""),
        "lauren.Stream",
        "lauren.StreamReader",
    ],
    "di.md": [
        (
            "# Dependency Injection\n\nCustom provider recipes and DI container utilities.",
            "",
        ),
        ("## Custom providers", ""),
        "lauren.use_value",
        "lauren.use_class",
        "lauren.use_factory",
        "lauren.use_existing",
        ("## Injection helpers", ""),
        "lauren.Token",
        "lauren.Inject",
        "lauren.OptionalDep",
        ("## Advanced injection", ""),
        "lauren.ModuleRef",
        "lauren.Lazy",
        "lauren.Factory",
        "lauren.Keyed",
        ("## Container", ""),
        "lauren.DIContainer",
        ("## Operation scopes", ""),
        "lauren.OperationScope",
    ],
    "exceptions.md": [
        (
            "# Exception Catalog\n\nEvery typed exception class exported by the framework.",
            "",
        ),
        ("## Base classes", ""),
        "lauren.LaurenError",
        "lauren.StartupError",
        "lauren.HTTPError",
        "lauren.LifecycleError",
        ("## Startup errors", ""),
        "lauren.RouterConflictError",
        "lauren.CircularDependencyError",
        "lauren.CircularModuleError",
        "lauren.DecoratorUsageError",
        "lauren.MissingProviderError",
        "lauren.ProtocolAmbiguityError",
        "lauren.ModuleExportViolation",
        "lauren.LifecycleConfigError",
        "lauren.MetadataInheritanceError",
        "lauren.DuplicateBindingError",
        "lauren.UnresolvableParameterError",
        "lauren.DIScopeViolationError",
        "lauren.MiddlewareConfigError",
        "lauren.GuardConfigError",
        "lauren.InterceptorConfigError",
        "lauren.ExceptionHandlerConfigError",
        "lauren.SessionConfigError",
        "lauren.SessionUnavailableError",
        "lauren.OpenAPISchemaError",
        ("## HTTP errors", ""),
        "lauren.ExtractorError",
        "lauren.ExtractorFieldError",
        "lauren.BadRequestError",
        "lauren.UnauthorizedError",
        "lauren.ForbiddenError",
        "lauren.NotFoundError",
        "lauren.RouteNotFoundError",
        "lauren.MethodNotAllowedError",
        "lauren.NotAcceptableError",
        "lauren.ConflictError",
        "lauren.GoneError",
        "lauren.PreconditionFailedError",
        "lauren.RequestBodyTooLarge",
        "lauren.UnsupportedMediaTypeError",
        "lauren.PreconditionRequiredError",
        "lauren.TooManyRequestsError",
        "lauren.ServiceUnavailableError",
        "lauren.RequestTimeoutError",
        "lauren.MissingStateError",
        "lauren.StateTypeError",
        ("## Lifecycle errors", ""),
        "lauren.LifecycleViolationError",
        "lauren.DestructError",
        "lauren.DestructTimeoutError",
        "lauren.DrainTimeoutError",
    ],
    "types.md": [
        ("# Types\n\nCore request/response types and state containers.", ""),
        ("## Request & Response", ""),
        "lauren.Request",
        "lauren.Response",
        "lauren.Headers",
        "lauren.MutableHeaders",
        "lauren.ClientInfo",
        ("## Early hints", ""),
        "lauren.Link",
        "lauren.early_hints",
        ("## State", ""),
        "lauren.State",
        "lauren.AppState",
    ],
    "background.md": [
        (
            "# Background Tasks\n\nFire-and-forget work that runs after the HTTP response has been sent.",
            "",
        ),
        "lauren.BackgroundTasks",
        "lauren.TaskHandle",
    ],
    "signals.md": [
        ("# Signals\n\nPOSIX signal integration and application shutdown hooks.", ""),
        "lauren.SignalBus",
        ("## Lifecycle events", ""),
        "lauren.LifecycleEvent",
        "lauren.StartupBegin",
        "lauren.StartupComplete",
        "lauren.RequestReceived",
        "lauren.RequestComplete",
        "lauren.ShutdownBegin",
        ("## Event bus events", ""),
        "lauren.EventHandlerFailed",
        ("## Hosted service and job events", ""),
        "lauren.HostedServiceStarted",
        "lauren.HostedServiceStopped",
        "lauren.HostedServiceFailed",
        "lauren.JobStarted",
        "lauren.JobCompleted",
        "lauren.JobFailed",
        "lauren.JobSkipped",
        ("## Running under hypercorn", ""),
        "lauren.servers.serve_hypercorn",
    ],
    "events.md": [
        (
            "# Events\n\nTyped application events: `@on_event` handlers, the per-app `EventBus` "
            "and the request-scoped `EventPublisher`.",
            "",
        ),
        ("## Handlers", ""),
        "lauren.events.on_event",
        "lauren.events.EventContext",
        ("## Publishing", ""),
        "lauren.events.EventBus",
        "lauren.events.EventPublisher",
        "lauren.events.EmitResult",
        ("## After-commit delivery", ""),
        "lauren.events.TransactionPhase",
        "lauren.events.UnitOfWork",
        ("## Testing", ""),
        "lauren.events.EventRecording",
        ("## Configuration", ""),
        "lauren.events.EventsModule",
    ],
    "scheduling.md": [
        (
            "# Scheduling & Hosted Services\n\nHosted services, scheduled jobs, cron expressions, locks and clocks "
            "(`lauren.scheduling`).",
            "",
        ),
        ("## Hosted services", ""),
        "lauren.scheduling.hosted_service",
        "lauren.scheduling.ServiceContext",
        "lauren.scheduling.HostedServiceInfo",
        ("## Scheduled methods", ""),
        "lauren.scheduling.interval",
        "lauren.scheduling.cron",
        "lauren.scheduling.run_once",
        "lauren.scheduling.JobContext",
        ("## Activation and control", ""),
        "lauren.scheduling.ScheduleModule",
        "lauren.scheduling.SchedulerRegistry",
        "lauren.scheduling.JobInfo",
        "lauren.scheduling.JobRun",
        ("## Cron expressions, locks and clocks", ""),
        "lauren.scheduling.CronExpression",
        "lauren.scheduling.SchedulerLock",
        "lauren.scheduling.InMemorySchedulerLock",
        "lauren.scheduling.ManualClock",
    ],
    "channels.md": [
        (
            "# Channels\n\nTopics, presence and the pub/sub backplane for WebSocket and SSE clients.",
            "",
        ),
        ("## Module", ""),
        "lauren.channels.ChannelsModule",
        "lauren.channels.HistoryConfig",
        ("## Services", ""),
        "lauren.channels.Channels",
        "lauren.channels.Presence",
        "lauren.channels.PresenceConfig",
        ("## Authorization", ""),
        "lauren.channels.TopicPolicy",
        ("## Backends", ""),
        "lauren.channels.PubSub",
        "lauren.channels.HistoryPubSub",
        "lauren.channels.Subscription",
        "lauren.channels.ChannelMessage",
        "lauren.channels.HistoryReplay",
        "lauren.channels.InMemoryPubSub",
        "lauren.channels.PresenceStore",
        "lauren.channels.PresenceEntry",
        "lauren.channels.InMemoryPresenceStore",
    ],
    "metrics.md": [
        ("# Metrics\n\nPrometheus metrics (`lauren.metrics`).", ""),
        ("## Module", ""),
        "lauren.metrics.MetricsModule",
        ("## Registry", ""),
        "lauren.metrics.MetricsRegistry",
        "lauren.metrics.Counter",
        "lauren.metrics.Gauge",
        "lauren.metrics.Histogram",
    ],
    "logging.md": [
        ("# Logging\n\nThe framework loggers and the logging pipeline for application code.", ""),
        ("## Levels", ""),
        "lauren.logging.LogLevel",
        ("## Framework loggers", ""),
        "lauren.logging.Logger",
        "lauren.logging.LogRecord",
        "lauren.logging.ConsoleLogger",
        "lauren.logging.JsonLogger",
        "lauren.logging.NullLogger",
        "lauren.logging.InMemoryLogger",
        "lauren.logging.default_logger",
        ("## Logging pipeline", ""),
        "lauren.logging.LoggingModule",
        "lauren.logging.LoggingConfig",
        "lauren.logging.LoggingService",
        "lauren.logging.BoundLogger",
        "lauren.logging.request_logging",
        "lauren.logging.LogEvent",
        "lauren.logging.ExceptionInfo",
        ("## Context", ""),
        "lauren.logging.bind_context",
        "lauren.logging.reset_context",
        "lauren.logging.clear_context",
        "lauren.logging.get_context",
        "lauren.logging.scope",
        ("## Backends", ""),
        "lauren.logging.Backend",
        "lauren.logging.ConsoleBackend",
        "lauren.logging.StdlibBackend",
        "lauren.logging.StructlogBackend",
        "lauren.logging.FileBackend",
        "lauren.logging.RotatingFileBackend",
        "lauren.logging.FanOutBackend",
        "lauren.logging.QueueBackend",
        "lauren.logging.InMemoryBackend",
        "lauren.logging.NullBackend",
        ("## Processors", ""),
        "lauren.logging.Processor",
        "lauren.logging.ContextvarsProcessor",
        "lauren.logging.RedactSecrets",
        "lauren.logging.Sampler",
        "lauren.logging.RateLimit",
        "lauren.logging.TimestampProcessor",
        "lauren.logging.OpenTelemetryProcessor",
    ],
    "middlewares.md": [
        (
            "# Middlewares\n\nCORS, rate limits, compression, security headers and the other built-in middlewares.",
            "",
        ),
        ("## Factories", ""),
        "lauren.middlewares.cors",
        "lauren.middlewares.rate_limit",
        "lauren.middlewares.concurrency_limit",
        "lauren.middlewares.compression",
        "lauren.middlewares.gzip",
        "lauren.middlewares.decompression",
        "lauren.middlewares.security_headers",
        "lauren.middlewares.request_id",
        "lauren.middlewares.trusted_hosts",
        "lauren.middlewares.request_log",
        "lauren.middlewares.https_redirect",
        "lauren.middlewares.body_size_limit",
        "lauren.middlewares.timeout",
        ("## Rate-limit keys and stores", ""),
        "lauren.middlewares.client_ip_key",
        "lauren.middlewares.RateLimitStore",
        "lauren.middlewares.InMemoryRateLimitStore",
        "lauren.middlewares.RedisRateLimitStore",
        ("## Helpers", ""),
        "lauren.middlewares.json_emit",
        "lauren.middlewares.LOOPBACK_PROXIES",
        "lauren.MiddlewareOptionError",
    ],
    "stores.md": [
        (
            "# Stores\n\nThe async key-value `Store` behind sessions, revocation, the cache, "
            "idempotency keys and locks.",
            "",
        ),
        ("## The protocol", ""),
        "lauren.stores.Store",
        "lauren.stores.PrefixedStore",
        ("## In-process store", ""),
        "lauren.stores.MemoryStore",
        ("## Registration", ""),
        "lauren.stores.StoresModule",
        "lauren.stores.StoreToken",
        "lauren.stores.StoreRegistry",
        ("## Locks", ""),
        "lauren.stores.Lock",
        ("## Session adapters", ""),
        "lauren.stores.StoreSessionStore",
        "lauren.stores.StoreRevocationStore",
    ],
    "cache.md": [
        (
            "# Cache\n\nThe `Cache` service, `CacheModule`, codecs and the `@cache_response` / "
            "`@idempotent` route decorators.",
            "",
        ),
        ("## Module", ""),
        "lauren.cache.CacheModule",
        ("## Service", ""),
        "lauren.cache.Cache",
        "lauren.cache.TypedCache",
        ("## Codecs", ""),
        "lauren.cache.CacheCodec",
        "lauren.cache.JsonCacheCodec",
        ("## Response caching", ""),
        "lauren.cache.cache_response",
        "lauren.cache.CachePolicy",
        ("## Idempotency keys", ""),
        "lauren.cache.idempotent",
        "lauren.cache.IdempotencyPolicy",
    ],
    "testing.md": [
        (
            "# Testing\n\nIn-process ASGI test clients for unit and integration tests.",
            "",
        ),
        "lauren.testing.TestClient",
        "lauren.testing.WsTestClient",
    ],
}

# ---------------------------------------------------------------------------
# Griffe loading
# ---------------------------------------------------------------------------

try:
    import griffe
except ImportError:
    raise SystemExit(
        "griffe is required.  Install it with:\n"
        "    pip install griffe\n"
        "or use the docs extras:\n"
        "    pip install -r docs-requirements.txt"
    )


def _load_package(root: Path) -> griffe.Package:
    loader = griffe.GriffeLoader(docstring_parser=griffe.Parser.google)
    return loader.load(root / "lauren")


# ---------------------------------------------------------------------------
# Rendering helpers
# ---------------------------------------------------------------------------


def _resolve(pkg: griffe.Package, dotted: str) -> griffe.Object | None:
    """Return the griffe object for ``lauren.Foo`` or ``lauren.module``.

    Silently returns ``None`` if the symbol is not found.
    """
    # The dotted name starts with "lauren." — strip that prefix because
    # pkg IS the lauren module; we navigate relative to it.
    if dotted.startswith("lauren."):
        dotted = dotted[len("lauren.") :]

    parts = dotted.split(".")
    obj: griffe.Object | None = pkg  # type: ignore[assignment]
    for part in parts:
        if obj is None:
            return None
        try:
            obj = obj.get_member(part)
            # Resolve aliases to their targets.
            if isinstance(obj, griffe.Alias):
                try:
                    obj = obj.target  # type: ignore[assignment]
                except Exception:
                    pass
        except Exception:
            return None
    return obj


def _format_annotation(ann: object | None) -> str:
    if ann is None:
        return ""
    try:
        return str(ann)
    except Exception:
        return ""


def _format_default(default: object | None) -> str:
    if default is None:
        return ""
    s = str(default)
    # Strip griffe Expr noise if present
    if s.startswith("<") and ">" in s:
        return ""
    return s


def _render_signature(obj: griffe.Function | griffe.Class) -> str:
    """Return a markdown code block with the signature."""
    try:
        if isinstance(obj, griffe.Function):
            params = []
            for p in obj.parameters:
                ann = _format_annotation(p.annotation)
                default = _format_default(p.default)
                part = p.name
                if ann:
                    part += f": {ann}"
                if default:
                    part += f" = {default}"
                params.append(part)
            ret = _format_annotation(obj.returns)
            sig = f"def {obj.name}({', '.join(params)})"
            if ret:
                sig += f" -> {ret}"
            return f"```python\n{sig}\n```\n"
        elif isinstance(obj, griffe.Class):
            # Show __init__ params if available
            init = obj.members.get("__init__")
            if init and isinstance(init, griffe.Function):
                params = []
                for p in init.parameters:
                    if p.name == "self":
                        continue
                    ann = _format_annotation(p.annotation)
                    default = _format_default(p.default)
                    part = p.name
                    if ann:
                        part += f": {ann}"
                    if default:
                        part += f" = {default}"
                    params.append(part)
                sig = f"class {obj.name}({', '.join(params)})"
            else:
                sig = f"class {obj.name}"
            return f"```python\n{sig}\n```\n"
    except Exception:
        pass
    return ""


def _render_docstring(obj: griffe.Object, indent: int = 0) -> str:
    """Return the docstring value as plain text (pre-formatted for Markdown)."""
    if obj.docstring is None:
        return ""
    text = obj.docstring.value.strip()
    if not text:
        return ""
    return text + "\n\n"


def _render_object(pkg: griffe.Package, dotted: str, heading_level: int = 3) -> str:
    """Render a single public API object as Markdown."""
    obj = _resolve(pkg, dotted)
    if obj is None:
        print(f"  ⚠  {dotted}: not found — skipping")
        return f"> **`{dotted}`** — symbol not found in the installed package.\n\n"

    name = obj.name
    heading = "#" * heading_level

    parts: list[str] = []
    parts.append(f"{heading} `{name}`\n\n")

    # Signature block
    if isinstance(obj, (griffe.Function, griffe.Class)):
        sig = _render_signature(obj)
        if sig:
            parts.append(sig + "\n")

    # Docstring
    parts.append(_render_docstring(obj))

    # For classes: render public methods (excluding dunder)
    if isinstance(obj, griffe.Class):
        for member_name, member in obj.members.items():
            if member_name.startswith("_"):
                continue
            if not isinstance(member, griffe.Function):
                continue
            sub_heading = "#" * (heading_level + 1)
            parts.append(f"{sub_heading} `{name}.{member_name}`\n\n")
            if isinstance(member, griffe.Function):
                sig = _render_signature(member)
                if sig:
                    parts.append(sig + "\n")
            parts.append(_render_docstring(member))

    return "".join(parts)


# ---------------------------------------------------------------------------
# Main
# ---------------------------------------------------------------------------


def _finalise(content: str) -> str:
    """Return ``content`` ending in exactly one newline.

    Every rendered section already ends with a blank line, so joining them
    yields a file whose last bytes are ``"\\n\\n"``.  The ``end-of-file-fixer``
    hook rewrites that to a single ``"\\n"``, which dirtied the tree and failed
    ``prek run --all-files`` immediately after a docs build.  Normalising here
    makes the committed output byte-identical to what the hook expects.

    Empty output is returned untouched \u2014 the hook leaves empty files alone.
    """
    stripped = content.rstrip("\n")
    return stripped + "\n" if stripped else ""


def render(root: Path) -> dict[str, str]:
    """Return every page for the ``lauren`` package below ``root``, by file name."""
    pkg = _load_package(root)
    pages: dict[str, str] = {}
    for filename, entries in PAGES.items():
        # A tuple is a raw Markdown heading with its introduction, a string a dotted name.
        sections = [
            entry[0] + "\n\n" if isinstance(entry, tuple) else _render_object(pkg, entry, heading_level=3)
            for entry in entries
        ]
        pages[filename] = _finalise("".join(sections))
    return pages


def generate() -> None:
    OUTPUT_DIR.mkdir(parents=True, exist_ok=True)
    pages = render(ROOT)
    for filename, content in pages.items():
        (OUTPUT_DIR / filename).write_text(content, encoding="utf-8")
    print(f"Generated {len(pages)} files in {OUTPUT_DIR.relative_to(ROOT)}")


def _git(*args: str) -> bytes:
    result = subprocess.run(["git", *args], cwd=ROOT, capture_output=True, check=False)
    if result.returncode:
        raise SystemExit(f"git {' '.join(args)} failed: {result.stderr.decode(errors='replace').strip()}")
    return result.stdout


def _touched_since(base: str, pages: dict[str, str]) -> set[str]:
    """The pages that differ since ``base``: in what the source says, or as committed."""
    output = OUTPUT_DIR.relative_to(ROOT).as_posix()
    changed = _git("diff", "--name-only", base, "--", output, *GENERATOR_FILES).decode().splitlines()
    if any(name in changed for name in GENERATOR_FILES):
        return set(pages)
    with tempfile.TemporaryDirectory() as directory:
        with tarfile.open(fileobj=io.BytesIO(_git("archive", base, "lauren"))) as archive:
            archive.extractall(directory, filter="data")
        before = render(Path(directory))
    return {name for name in pages if before[name] != pages[name] or f"{output}/{name}" in changed}


def check(base: str | None = None) -> int:
    """Compare the committed pages with the source; the exit status."""
    pages = render(ROOT)
    outdated = []
    for name, content in pages.items():
        path = OUTPUT_DIR / name
        if not path.is_file() or path.read_text(encoding="utf-8") != content:
            outdated.append(name)
    tolerated: list[str] = []
    if base is not None and outdated:
        touched = _touched_since(base, pages)
        tolerated = [name for name in outdated if name not in touched]
        outdated = [name for name in outdated if name in touched]
    directory = OUTPUT_DIR.relative_to(ROOT).as_posix()
    if tolerated:
        print(f"note: already out of date in {base}: {', '.join(tolerated)}")
    if outdated:
        print(f"{directory} is out of date: {', '.join(outdated)}", file=sys.stderr)
        print(f"Run `{COMMAND}` and commit the result.", file=sys.stderr)
        return 1
    print(f"OK: {len(pages) - len(tolerated)} files in {directory} are up to date")
    return 0


def main(argv: list[str] | None = None) -> int:
    parser = argparse.ArgumentParser(description="Generate docs/generated-reference from the docstrings.")
    parser.add_argument("--check", action="store_true", help="write nothing; fail when a file is out of date")
    parser.add_argument("--base", metavar="REF", help="with --check: only files changed since this commit")
    options = parser.parse_args(argv)
    if options.base and not options.check:
        parser.error("--base needs --check")
    if options.check:
        return check(options.base)
    generate()
    return 0


if __name__ == "__main__":
    raise SystemExit(main())
