"""FastAPI-style imperative application class.

The :class:`Lauren` class wraps the NestJS-style :class:`LaurenFactory` /
:class:`LaurenApp` pipeline behind a FastAPI-like developer surface::

    from lauren import Lauren, Path

    app = Lauren(title="My API", version="1.0.0")

    @app.get("/items/{item_id}")
    async def read_item(item_id: Path[int]) -> dict:
        return {"id": item_id}

    # Include NestJS-style modules for structured apps:
    app.include_module(UserModule)

Key design points
-----------------

1. All constructor parameters have sensible defaults \u2014 no keyword is
   required. ``app = Lauren()`` is enough to boot a fully functional app.
2. Routes registered via ``@app.get`` / ``@app.post`` / etc. live on a
   synthetic controller that is compiled through the normal pipeline, so
   they benefit from extractors, pipes, DI, OpenAPI and guards uniformly.
3. The app compiles lazily: the first time it is called as an ASGI app (or
   ``await app.startup()`` is invoked explicitly) the synthetic module is
   built, every included module is merged in, and ``LaurenFactory.create``
   runs the seven-phase pipeline. After compilation any further route /
   module / middleware additions raise :class:`LifecycleViolationError`.
4. ``/docs``, ``/redoc`` and ``/openapi.json`` are **enabled by default**
   (matching FastAPI). Pass ``None`` for any URL to disable that endpoint.
"""

from __future__ import annotations

import asyncio
import inspect
from collections.abc import Mapping, Sequence
from typing import TYPE_CHECKING, Any, Awaitable, Callable

from . import context as _context
from .decorators import ROUTE_META, controller, module
from .exceptions import LifecycleViolationError, OpenAPISchemaError
from ._openapi._runtime import UNSET as _OPENAPI_UNSET
from .openapi import OpenAPIConfig
from .signals import AppLifecycleState
from ._urls._module import APP_ROUTES_FLAG
from .types import AppState

if TYPE_CHECKING:
    from ._plugins import AppOptions, LaurenPlugin


class Lauren:
    """A FastAPI-inspired ASGI application over lauren's module pipeline.

    All constructor arguments have defaults; the canonical call is simply
    ``Lauren()``. Routes are added with the verb decorators
    (``get`` / ``post`` / ``put`` / ``delete`` / ``patch`` / ``head`` /
    ``options``), modules are merged with :meth:`include_module`, and
    middleware is appended with :meth:`add_middleware`.
    """

    # ------------------------------------------------------------------
    # Construction
    # ------------------------------------------------------------------

    def __init__(
        self,
        *,
        title: Any = _OPENAPI_UNSET,
        version: Any = _OPENAPI_UNSET,
        description: Any = _OPENAPI_UNSET,
        servers: Any = _OPENAPI_UNSET,
        security_schemes: Any = _OPENAPI_UNSET,
        options: AppOptions | None = None,
        plugins: Sequence[LaurenPlugin] = (),
        **option_kwargs: Any,
    ) -> None:
        """Create an application; every argument is optional.

        ``title``, ``version``, ``description``, ``servers`` and
        ``security_schemes`` are the FastAPI-style spelling of the OpenAPI
        ``info`` / ``servers`` / ``security_schemes`` options. **Every other
        keyword argument is an :class:`~lauren.AppOptions` field** — exactly the
        options :meth:`LaurenFactory.create` takes (``debug``, ``max_body_size``,
        ``sessions``, ``json_encoder``, ``global_guards``, ``mounts``,
        ``default_timeout``, ...). They are collected into one ``AppOptions`` (or
        pass it whole as ``options=``), so a new factory option is accepted here
        by construction and an unknown name raises :class:`TypeError`. ``plugins``
        installs :class:`~lauren.LaurenPlugin` instances (see :meth:`add_plugin`).

        Unlike the factory, the three documentation endpoints default **on**
        (``/openapi.json``, ``/docs``, ``/redoc``, as in FastAPI); pass ``None``
        for any of ``openapi_url`` / ``docs_url`` / ``redoc_url`` to disable it.
        """
        from ._plugins import fold_options

        opts = fold_options(options, option_kwargs)
        legacy = {
            "title": title,
            "version": version,
            "description": description,
            "servers": servers,
            "security_schemes": security_schemes,
            "openapi_info": opts.openapi_info,
            "openapi_servers": opts.openapi_servers,
            "openapi_security_schemes": opts.openapi_security_schemes,
            "openapi_url": opts.openapi_url,
            "docs_url": opts.docs_url,
            "redoc_url": opts.redoc_url,
        }
        supplied = [name for name, value in legacy.items() if value is not _OPENAPI_UNSET]
        openapi = opts.openapi
        if openapi is not None:
            if not isinstance(openapi, OpenAPIConfig):
                raise OpenAPISchemaError(
                    "openapi= expects OpenAPIConfig", detail={"reason": "invalid_config"}
                )
            if supplied:
                raise OpenAPISchemaError(
                    "Pass openapi= or legacy OpenAPI kwargs, not both.",
                    detail={"reason": "conflicting_config", "options": supplied},
                )
            title = (openapi.info or {}).get("title", "lauren application")
            version = (openapi.info or {}).get("version", "1.0.0")
            description = (openapi.info or {}).get("description")
            openapi_url = openapi.url
            docs_url = next((ui.path for ui in openapi.ui if ui.kind == "swagger"), None)
            redoc_url = next((ui.path for ui in openapi.ui if ui.kind == "redoc"), None)
            servers = [dict(value) for value in openapi.servers] or None
            security_schemes = (
                dict(openapi.security_schemes) if openapi.security_schemes is not None else None
            )
        else:
            for pair in (("servers", "openapi_servers"), ("security_schemes", "openapi_security_schemes")):
                if all(legacy[name] is not _OPENAPI_UNSET for name in pair):
                    raise OpenAPISchemaError(
                        f"Pass {pair[0]}= or {pair[1]}=, not both.",
                        detail={"reason": "conflicting_config", "options": list(pair)},
                    )
            info_given = [
                name for name in ("title", "version", "description") if legacy[name] is not _OPENAPI_UNSET
            ]
            if info_given and opts.openapi_info is not _OPENAPI_UNSET:
                raise OpenAPISchemaError(
                    "Pass openapi_info= or title= / version= / description=, not both.",
                    detail={"reason": "conflicting_config", "options": [*info_given, "openapi_info"]},
                )
            info = dict(opts.openapi_info) if isinstance(opts.openapi_info, Mapping) else {}
            title = info.get("title", "lauren application") if title is _OPENAPI_UNSET else title
            version = info.get("version", "1.0.0") if version is _OPENAPI_UNSET else version
            description = info.get("description") if description is _OPENAPI_UNSET else description
            openapi_url = "/openapi.json" if opts.openapi_url is _OPENAPI_UNSET else opts.openapi_url
            docs_url = "/docs" if opts.docs_url is _OPENAPI_UNSET else opts.docs_url
            redoc_url = "/redoc" if opts.redoc_url is _OPENAPI_UNSET else opts.redoc_url
            servers = opts.openapi_servers if servers is _OPENAPI_UNSET else servers
            servers = None if servers is _OPENAPI_UNSET else servers
            security_schemes = (
                opts.openapi_security_schemes if security_schemes is _OPENAPI_UNSET else security_schemes
            )
            security_schemes = None if security_schemes is _OPENAPI_UNSET else security_schemes
        self._openapi_config = openapi
        self._title = title
        self._version = version
        self._description = description
        self._openapi_url = openapi_url
        self._docs_url = docs_url
        self._redoc_url = redoc_url
        self._servers = servers
        self._security_schemes = security_schemes
        #: Every other option, as the one model shared with ``LaurenFactory.create``.
        self._options: AppOptions = opts
        self._debug = opts.debug
        self._app_state: AppState = opts.app_state or AppState()

        # Pending registrations — flushed on first compile().
        self._route_buffer: list[_PendingRoute] = []
        self._modules: list[type] = []
        #: ``include_module(M, prefix=...)`` positions; unprefixed inclusions are absent.
        self._module_prefixes: dict[type, str] = {}
        self._middleware: list[type] = list(opts.global_middlewares or ())
        self._guards: list[type] = list(opts.global_guards or ())
        self._interceptors: list[type] = list(opts.global_interceptors or ())
        self._exception_filters: list[Any] = list(opts.global_exception_handlers or ())
        self._global_providers: list[Any] = list(opts.global_providers or ())
        self._ws_guards: list[type] = list(opts.global_ws_guards or ())
        self._ws_interceptors: list[type] = list(opts.global_ws_interceptors or ())
        self._mounts: dict[str, Any] = dict(opts.mounts or {})
        self._mount_lifespan: dict[str, bool] = {}
        self._plugins: list[LaurenPlugin] = list(plugins)
        self._startup_handlers: list[Callable[[], Any]] = []
        self._shutdown_handlers: list[Callable[[], Any]] = []

        # State after compile().
        self._compiled: Any | None = None  # LaurenApp
        self._compile_lock: asyncio.Lock | None = None

    # ------------------------------------------------------------------
    # Public property accessors (FastAPI parity)
    # ------------------------------------------------------------------

    @property
    def state(self) -> AppState:
        """Mutable application state, shared with every request."""
        return self._app_state

    @property
    def title(self) -> str:
        return self._title

    @property
    def version(self) -> str:
        return self._version

    @property
    def debug(self) -> bool:
        """Whether development error pages are enabled (``debug=True`` or a ``DebugConfig``).

        The value is forwarded to :meth:`LaurenFactory.create` when the app
        compiles, which validates it and logs a warning when it is on.
        """
        return self._debug is not False and self._debug is not None

    # ------------------------------------------------------------------
    # Route registration \u2014 FastAPI-style method decorators
    # ------------------------------------------------------------------

    def _make_route(
        self, method: str, path: str, **kwargs: Any
    ) -> Callable[[Callable[..., Any]], Callable[..., Any]]:
        if not isinstance(path, str):
            from .exceptions import DecoratorUsageError

            raise DecoratorUsageError(
                f"@app.{method.lower()} must be called with a path string: "
                f'write @app.{method.lower()}("/foo") not @app.{method.lower()}.',
                detail={"decorator": f"app.{method.lower()}"},
            )

        def decorator(fn: Callable[..., Any]) -> Callable[..., Any]:
            self._assert_not_compiled("register a route")
            # Route options and the path template fail here, at decoration
            # time, like ``@get(...)``.
            from .decorators import _check_path, _validate_route_options

            label = "app.any_method" if method == "*" else f"app.{method.lower()}"
            _check_path(label, fn, path)
            _validate_route_options(label, fn, kwargs)
            self._route_buffer.append(_PendingRoute(method=method, path=path, fn=fn, kwargs=kwargs))
            return fn

        return decorator

    def get(self, path: str = "/", **kw: Any) -> Callable[[Callable[..., Any]], Callable[..., Any]]:
        """Register a ``GET`` route. Mirrors FastAPI's ``@app.get``."""
        return self._make_route("GET", path, **kw)

    def post(self, path: str = "/", **kw: Any) -> Callable[[Callable[..., Any]], Callable[..., Any]]:
        return self._make_route("POST", path, **kw)

    def put(self, path: str = "/", **kw: Any) -> Callable[[Callable[..., Any]], Callable[..., Any]]:
        return self._make_route("PUT", path, **kw)

    def patch(self, path: str = "/", **kw: Any) -> Callable[[Callable[..., Any]], Callable[..., Any]]:
        return self._make_route("PATCH", path, **kw)

    def delete(self, path: str = "/", **kw: Any) -> Callable[[Callable[..., Any]], Callable[..., Any]]:
        return self._make_route("DELETE", path, **kw)

    def head(self, path: str = "/", **kw: Any) -> Callable[[Callable[..., Any]], Callable[..., Any]]:
        return self._make_route("HEAD", path, **kw)

    def options(self, path: str = "/", **kw: Any) -> Callable[[Callable[..., Any]], Callable[..., Any]]:
        return self._make_route("OPTIONS", path, **kw)

    def route(
        self, path: str = "/", *, methods: Any, **kw: Any
    ) -> Callable[[Callable[..., Any]], Callable[..., Any]]:
        """Register one handler for several methods, like :func:`lauren.route`."""
        from collections.abc import Iterable

        from .decorators import route as _route

        names = list(methods) if isinstance(methods, Iterable) and not isinstance(methods, str) else methods
        _route(path, methods=names, **kw)  # validates the method names now
        verbs = [self._make_route(m, path, **kw) for m in dict.fromkeys(str(m).upper() for m in names)]

        def decorator(fn: Callable[..., Any]) -> Callable[..., Any]:
            for verb in verbs:
                verb(fn)
            return fn

        return decorator

    def any_method(self, path: str = "/", **kw: Any) -> Callable[[Callable[..., Any]], Callable[..., Any]]:
        """Register a handler for every method at ``path``, like :func:`lauren.any_method`."""
        return self._make_route("*", path, **kw)

    # ------------------------------------------------------------------
    # Structured registration \u2014 modules & middleware
    # ------------------------------------------------------------------

    def include_module(self, module_cls: type, *, prefix: str | None = None) -> None:
        """Merge a NestJS-style ``@module`` class into this application.

        Every provider declared inside the included module (and anything it
        re-exports) becomes visible to the synthetic app-level module. Call
        as many times as needed before :meth:`startup`.

        ``prefix="/admin"`` mounts the module's own controllers and gateways
        under that path (before the module's own ``prefix=``), exactly like
        ``Route("/admin", module_cls)`` in a :class:`~lauren.RouterModule`
        tree, so the module's policies apply to everything under it. A module
        holds one position: including it again with a different prefix raises
        ``StartupError`` (``reason="module_routed_twice"``).
        """
        self._assert_not_compiled("include a module")
        if prefix is not None:
            from ._routing._compose import check_global_prefix

            prefix = check_global_prefix(prefix)
            if module_cls in self._modules and self._module_prefixes.get(module_cls) != prefix:
                self._raise_routed_twice(module_cls, prefix)
            self._module_prefixes[module_cls] = prefix
        elif module_cls in self._module_prefixes:
            self._raise_routed_twice(module_cls, None)
        if module_cls in self._modules:
            return
        self._modules.append(module_cls)

    def _raise_routed_twice(self, module_cls: type, prefix: str | None) -> None:
        from .exceptions import StartupError

        first = self._module_prefixes.get(module_cls)
        paths = [
            "(no prefix)" if first is None else first or "/",
            "(no prefix)" if prefix is None else prefix or "/",
        ]
        raise StartupError(
            f"module {module_cls.__name__} is included twice with different prefixes ({paths[0]} and "
            f"{paths[1]}); a module holds one position, so include it once",
            detail={"reason": "module_routed_twice", "module": module_cls.__name__, "paths": paths},
        )

    def include_router(self, other: "Lauren", *, prefix: str = "") -> None:
        """Merge another :class:`Lauren` instance's routes and modules.

        Every buffered route on ``other`` is copied into ``self`` with
        ``prefix`` prepended, and ``other``'s included modules are pulled
        in too. Neither instance compiles until :meth:`startup` runs on
        ``self``. ``other`` must itself be uncompiled.
        """
        self._assert_not_compiled("include a router")
        if not isinstance(other, Lauren):
            raise TypeError("include_router expects a Lauren instance")
        if other._compiled is not None:
            raise LifecycleViolationError(
                "Cannot include an already-compiled Lauren instance; "
                "combine routers before calling startup on either."
            )
        normalized = "/" + prefix.strip("/") if prefix else ""
        for r in other._route_buffer:
            merged_path = _join_paths(normalized, r.path)
            self._route_buffer.append(
                _PendingRoute(method=r.method, path=merged_path, fn=r.fn, kwargs=dict(r.kwargs))
            )
        for m in other._modules:
            if m in other._module_prefixes:
                self.include_module(m, prefix=other._module_prefixes[m])
            else:
                self.include_module(m)
        for mw in other._middleware:
            if mw not in self._middleware:
                self._middleware.append(mw)

    def add_middleware(self, cls: type) -> None:
        """Register a middleware class globally.

        The class must be decorated with ``@middleware()`` (defining a
        ``dispatch(request, call_next)`` coroutine). Middleware runs in
        insertion order around every request.
        """
        self._assert_not_compiled("add middleware")
        if cls not in self._middleware:
            self._middleware.append(cls)

    def add_guard(self, cls: type) -> None:
        """Register a guard class globally.

        The class must define ``can_activate(context)``. Global guards
        run before any per-route ``@use_guards`` chain on every request.
        Equivalent to passing ``global_guards=[...]`` to
        :meth:`LaurenFactory.create`.
        """
        self._assert_not_compiled("add a global guard")
        if cls not in self._guards:
            self._guards.append(cls)

    def add_interceptor(self, cls: type) -> None:
        """Register an interceptor class globally.

        The class must be decorated with ``@interceptor``. Global interceptors
        run after guards and before route handlers on every request. Equivalent
        to passing ``global_interceptors=[...]`` to :meth:`LaurenFactory.create`.
        """
        self._assert_not_compiled("add a global interceptor")
        if cls not in self._interceptors:
            self._interceptors.append(cls)

    def add_exception_handler(self, handler: Any) -> None:
        """Register an exception handler globally.

        ``handler`` must already be decorated with ``@exception_handler``.
        It runs whenever a request handler raises an exception that
        matches the handler's declared exception tuple, after any
        per-route or controller-level handlers have been tried.
        """
        self._assert_not_compiled("add a global exception handler")
        from .decorators import EXCEPTION_HANDLER_META

        if not hasattr(handler, EXCEPTION_HANDLER_META):
            from .exceptions import ExceptionHandlerConfigError

            raise ExceptionHandlerConfigError(
                f"{getattr(handler, '__name__', repr(handler))} is not decorated with @exception_handler.",
            )
        if handler not in self._exception_filters:
            self._exception_filters.append(handler)

    def add_provider(self, provider: Any) -> None:
        """Register a provider globally (visible to every module).

        Accepts the same shapes as the module ``providers=`` list: an
        ``@injectable`` class, a function provider, or the result of
        ``use_value`` / ``use_class`` / ``use_factory`` / ``use_existing``.
        Must be called before the application compiles.
        """
        self._assert_not_compiled("add a global provider")
        if provider not in self._global_providers:
            self._global_providers.append(provider)

    def mount(self, path: str, app: Any, *, lifespan: bool = True) -> None:
        """Mount an ASGI sub-application at *path* (see :meth:`LaurenApp.mount`).

        Buffered until the application compiles, like routes and modules;
        calling it afterwards raises :class:`LifecycleViolationError`. A mounted
        :class:`Lauren` / ``LaurenApp`` is started and stopped with this
        application, and a foreign ASGI app receives the lifespan protocol
        (``lifespan=False`` keeps it out).
        """
        self._assert_not_compiled("mount a sub-application")
        if not path:
            raise ValueError("mount path must not be empty")
        self._mounts[path] = app
        self._mount_lifespan[path] = lifespan

    def add_plugin(self, plugin: LaurenPlugin) -> None:
        """Install a :class:`~lauren.LaurenPlugin`, like ``plugins=[...]`` on the constructor.

        Plugins run in the order they were added (constructor ``plugins`` first)
        when the application compiles; calling this afterwards raises
        :class:`LifecycleViolationError`.
        """
        self._assert_not_compiled("add a plugin")
        self._plugins.append(plugin)

    def url_path_for(self, target: Any, /, *, route: str | None = None, **params: Any) -> Any:
        """The app-relative path of a route (see :meth:`LaurenApp.url_path_for`); compiles the app.

        Routes registered with ``@app.get`` are named after their function
        (``app.url_path_for("read_item", item_id=1)``) unless they pass
        ``name=``; the function itself works as a handler reference too.
        """
        return self._compile_now().url_path_for(target, route=route, **params)

    # ------------------------------------------------------------------
    # Lifecycle hooks
    # ------------------------------------------------------------------

    def on_startup(self, fn: Callable[[], Any]) -> Callable[[], Any]:
        """Register a callable to run when the application starts.

        Accepts both sync and async callables. Hooks run in registration order
        inside ``LaurenApp.startup()`` (the ASGI lifespan, ``TestClient``, an
        ``ApplicationContext``) after all ``@post_construct`` hooks have fired
        and before hosted services start or any request is dispatched. A
        failing hook aborts startup with a :class:`StartupError`.
        """
        self._assert_not_compiled("register an on_startup handler")
        self._startup_handlers.append(fn)
        return fn

    def on_shutdown(self, fn: Callable[[], Any]) -> Callable[[], Any]:
        """Register a callable to run during graceful shutdown.

        Executes after in-flight requests drain and before
        ``@pre_destruct`` hooks on singleton providers.
        """
        if self._compiled is not None:
            # After compile we can delegate to the underlying LaurenApp.
            self._compiled.on_shutdown(fn)
            return fn
        self._shutdown_handlers.append(fn)
        return fn

    # ------------------------------------------------------------------
    # Compilation & ASGI dispatch
    # ------------------------------------------------------------------

    def _assert_not_compiled(self, action: str) -> None:
        if self._compiled is not None:
            raise LifecycleViolationError(
                f"Cannot {action} after the application has compiled. "
                "All routes, modules and middleware must be registered "
                "before the first request or explicit startup() call.",
            )

    async def startup(self) -> Any:
        """Compile the application without starting it.

        Safe to call multiple times — later calls return the already-compiled
        :class:`LaurenApp`. Starting the app (building singletons, running
        ``@post_construct`` and then ``on_startup`` hooks) is the ASGI
        lifespan's job; :class:`~lauren.testing.TestClient` compiles and
        starts the app on its first request. Returns the underlying
        :class:`LaurenApp` so tests can introspect it.
        """
        return await self._compile()

    async def _ensure_started(self) -> Any:
        """Compile and start the app exactly once (used by ``TestClient``)."""
        compiled = await self._compile()
        if self._compile_lock is None:
            self._compile_lock = asyncio.Lock()
        async with self._compile_lock:
            if not compiled._started:
                await compiled.startup()
        return compiled

    async def shutdown(self, *, drain_timeout: float = 10.0) -> None:
        """Gracefully stop the underlying :class:`LaurenApp`.

        A no-op if the app never compiled (nothing to shut down).
        """
        if self._compiled is None:
            return
        await self._compiled.shutdown(drain_timeout=drain_timeout)

    async def _compile(self) -> Any:
        return self._compile_now()

    def _compile_now(self) -> Any:
        """Compile synchronously (once); building the app never awaits."""
        if self._compiled is None:
            self._compiled = self._build_compiled()
        return self._compiled

    def _build_compiled(self) -> Any:
        # Import locally to avoid circular imports at package load time.
        from ._asgi import LaurenFactory

        # --- Build the synthetic controller -------------------------------
        AppController = _build_app_controller(self._route_buffer)

        # --- Build the synthetic root module ------------------------------
        synth_module = type("_LaurenAppModule", (), {})
        imports: list[Any] = [m for m in self._modules if m not in self._module_prefixes]
        if self._module_prefixes:
            # ``include_module(M, prefix=...)`` is ``Route(prefix, M)`` in the root routing tree.
            from ._routing._tree import Route, RouterModule

            imports.append(RouterModule.register([Route(p, m) for m, p in self._module_prefixes.items()]))
        module(controllers=[AppController], imports=imports)(synth_module)

        # --- Compose OpenAPI info -----------------------------------------
        openapi_info: dict[str, Any] = {
            "title": self._title,
            "version": self._version,
        }
        if self._description is not None:
            openapi_info["description"] = self._description

        docs: dict[str, Any] = (
            {"openapi": self._openapi_config}
            if self._openapi_config is not None
            else {
                "openapi_info": openapi_info,
                "openapi_servers": self._servers,
                "openapi_security_schemes": self._security_schemes,
                "openapi_url": self._openapi_url,
                "docs_url": self._docs_url,
                "redoc_url": self._redoc_url,
            }
        )
        # --- Build via the canonical 7-phase pipeline ---------------------
        # Everything not tracked here travels untouched in ``self._options``.
        # Mounts that opt out of the lifespan are added after the build.
        app = LaurenFactory.create(
            synth_module,
            options=self._options.replace(
                global_middlewares=tuple(self._middleware),
                global_guards=tuple(self._guards),
                global_interceptors=tuple(self._interceptors),
                global_exception_handlers=tuple(self._exception_filters),
                global_providers=tuple(self._global_providers),
                global_ws_guards=tuple(self._ws_guards),
                global_ws_interceptors=tuple(self._ws_interceptors),
                app_state=self._app_state,
                mounts={p: m for p, m in self._mounts.items() if self._mount_lifespan.get(p, True)} or None,
                **docs,
            ),
            plugins=tuple(self._plugins),
        )
        for path, sub in self._mounts.items():
            if not self._mount_lifespan.get(path, True):
                app.mount(path, sub, lifespan=False)
        # --- Startup hooks run inside LaurenApp.startup(), after every
        # @post_construct hook (not here, before singletons exist) ---------
        app._startup_hooks.extend(self._startup_handlers)
        # --- Attach user shutdown hooks to the underlying LaurenApp ------
        for hook in self._shutdown_handlers:
            app.on_shutdown(hook)
        return app

    async def __call__(
        self,
        scope: dict[str, Any],
        receive: Callable[[], Awaitable[dict[str, Any]]],
        send: Callable[[dict[str, Any]], Awaitable[None]],
    ) -> None:
        """ASGI entry point \u2014 compiles lazily on first invocation."""
        if self._compiled is None:
            await self._compile()
        await self._compiled(scope, receive, send)  # type: ignore[misc]

    # ------------------------------------------------------------------
    # Introspection helpers \u2014 forwarded to the compiled LaurenApp
    # ------------------------------------------------------------------

    def openapi(self) -> dict[str, Any]:
        """Return the OpenAPI 3.1 document.

        Requires the app to have been compiled (either via :meth:`startup`
        or an ASGI request). Raises :class:`LifecycleViolationError` if
        called before compilation.
        """
        if self._compiled is None:
            raise LifecycleViolationError(
                "openapi() is available only after startup(). "
                "Await app.startup() first, or make at least one request."
            )
        return self._compiled.openapi()

    def asyncapi(self) -> dict[str, Any]:
        """Return the AsyncAPI 3.0 document of the WebSocket gateways.

        Like :meth:`openapi`, available once the app is compiled.
        """
        if self._compiled is None:
            raise LifecycleViolationError(
                "asyncapi() is available only after startup(). "
                "Await app.startup() first, or make at least one request."
            )
        return self._compiled.asyncapi()

    def routes(self) -> list[Any]:
        """Return the compiled route list.

        Before compilation this reflects buffered routes as a list of
        ``(method, path, handler)`` tuples; afterwards it returns the
        underlying :class:`LaurenApp`'s :class:`RouteEntry` objects for
        parity with the classic API.
        """
        if self._compiled is not None:
            return self._compiled.routes()
        return [(r.method, r.path, r.fn) for r in self._route_buffer]

    @property
    def container(self) -> Any:
        if self._compiled is None:
            raise LifecycleViolationError("container is only available after startup()")
        return self._compiled.container

    def scope(
        self, name: str = "operation", *, values: Mapping[Any, Any] | None = None
    ) -> _context.OperationScope:
        """Open an :class:`~lauren.context.OperationScope` on the compiled app.

        Same as :meth:`LaurenApp.scope`. Raises
        :class:`LifecycleViolationError` before the app has compiled.
        """
        if self._compiled is None:
            raise LifecycleViolationError("scope() is only available after startup()")
        scope: _context.OperationScope = self._compiled.scope(name, values=values)
        return scope

    @property
    def lifecycle_state(self) -> AppLifecycleState:
        """The compiled app's :attr:`LaurenApp.lifecycle_state` (``CREATED`` before it compiles)."""
        if self._compiled is None:
            return AppLifecycleState.CREATED
        state: AppLifecycleState = self._compiled.lifecycle_state
        return state

    def begin_draining(self, *, reason: str = "") -> bool:
        """Same as :meth:`LaurenApp.begin_draining`; ``False`` before the app has compiled."""
        if self._compiled is None:
            return False
        changed: bool = self._compiled.begin_draining(reason=reason)
        return changed

    async def close_websockets(self, *, timeout: float | None = None) -> None:
        """Same as :meth:`LaurenApp.close_websockets`; does nothing before the app has compiled."""
        if self._compiled is not None:
            await self._compiled.close_websockets(timeout=timeout)

    async def close_connections(self, *, timeout: float | None = None) -> None:
        """Same as :meth:`LaurenApp.close_connections`; does nothing before the app has compiled."""
        if self._compiled is not None:
            await self._compiled.close_connections(timeout=timeout)


# ---------------------------------------------------------------------------
# Internal helpers
# ---------------------------------------------------------------------------


class _PendingRoute:
    """Lightweight record of an un-compiled ``@app.get``-style registration."""

    __slots__ = ("method", "path", "fn", "kwargs")

    def __init__(
        self,
        *,
        method: str,
        path: str,
        fn: Callable[..., Any],
        kwargs: dict[str, Any],
    ) -> None:
        self.method = method
        self.path = path
        self.fn = fn
        self.kwargs = kwargs


def _build_app_controller(routes: list[_PendingRoute]) -> type:
    """Synthesize a controller class carrying the buffered app-level routes.

    Each pending route's handler is re-decorated with the matching HTTP verb
    decorator so that the normal Phase 5 router compilation picks it up,
    extractors run, pipes run, DI resolves, OpenAPI documents it \u2014
    everything flows through the canonical pipeline.

    Handlers originally registered as plain functions (not methods) are
    adapted so the controller instance is accepted as the first positional
    argument during dispatch. From the user's perspective the function
    keeps its original signature.
    """
    from .decorators import _route_decorator

    # Use a dict of attributes because we'll build the class type() style
    # and need to avoid re-decoration on the *original* function object
    # (callers may reuse it).
    attrs: dict[str, Any] = {}
    used_names: set[str] = set()
    for i, r in enumerate(routes):
        base = r.fn.__name__ if r.fn.__name__ != "<lambda>" else f"lambda_{i}"
        name = base
        n = 0
        while name in used_names:
            n += 1
            name = f"{base}_{n}"
        used_names.add(name)
        wrapped = _wrap_function_as_method(r.fn)
        decorated = _route_decorator(r.method)(r.path, **r.kwargs)(wrapped)
        # Preserve the original qualname so OpenAPI operationId generation
        # and request-log lines remain readable.
        decorated.__name__ = name
        decorated.__qualname__ = f"_LaurenAppController.{name}"
        attrs[name] = decorated

    cls = type("_LaurenAppController", (), attrs)
    # Route names derive from the function names (``@app.get`` style).
    setattr(cls, APP_ROUTES_FLAG, True)
    # Decorate as a controller at the app root; empty prefix keeps paths
    # exactly as the user wrote them.
    controller("")(cls)
    return cls


def _wrap_function_as_method(fn: Callable[..., Any]) -> Callable[..., Any]:
    """Return a new function that works as a method and calls ``fn``, which is left as it is.

    Lauren's Phase 5 introspection skips the leading ``self`` parameter when
    compiling extractors. Plain functions registered via ``@app.get`` have
    no ``self`` \u2014 so the wrapper inserts one while preserving the
    original signature for type-hint discovery.
    """
    sig = inspect.signature(fn)
    # A function that already takes ``self`` first (written like a method) gets
    # the controller instance. It is wrapped too: the caller renames the result
    # and attaches the route to it, and ``fn`` belongs to the user.
    params = list(sig.parameters.values())
    takes_self = bool(params) and params[0].name == "self"

    if inspect.iscoroutinefunction(fn):

        async def method(self, *args: Any, **kwargs: Any):  # type: ignore[no-redef, misc]
            return await (fn(self, *args, **kwargs) if takes_self else fn(*args, **kwargs))
    else:

        def method(self, *args: Any, **kwargs: Any):  # type: ignore[no-redef, misc]
            return fn(self, *args, **kwargs) if takes_self else fn(*args, **kwargs)

    # Forward annotations so ``_compile_handler_signature`` sees the real
    # parameter hints. ``__signature__`` is what ``inspect.signature`` uses.
    if not takes_self:
        params.insert(0, inspect.Parameter("self", inspect.Parameter.POSITIONAL_OR_KEYWORD))
    method.__signature__ = inspect.Signature(  # type: ignore[attr-defined]
        parameters=params, return_annotation=sig.return_annotation
    )
    method.__annotations__ = dict(getattr(fn, "__annotations__", {}))
    method.__wrapped__ = fn  # type: ignore[attr-defined]
    method.__name__ = fn.__name__
    method.__doc__ = fn.__doc__
    # Forward every ``__lauren_*`` marker the function carries so the per-route
    # decorators applied to it (@use_guards, @use_interceptors, @use_encoder,
    # @cache_control, @etag, @cache_response, ...) survive the wrap and reach
    # Phase 5. Copying them all (the way ``functools.wraps`` copies ``__dict__``)
    # means a decorator added to the framework later is never silently dropped
    # here; only the route registration itself is excluded, because
    # ``_route_decorator`` attaches it to the wrapper below.
    for marker, value in getattr(fn, "__dict__", {}).items():
        if marker.startswith("__lauren_") and marker != ROUTE_META:
            setattr(method, marker, value)
    return method


def _join_paths(prefix: str, path: str) -> str:
    """Join two URL fragments, normalising slashes."""
    p = prefix.rstrip("/")
    q = "/" + path.lstrip("/") if path else ""
    joined = f"{p}{q}" or "/"
    return joined


__all__ = ["Lauren"]
