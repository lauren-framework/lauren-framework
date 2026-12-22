# Plugins & Application Options

> An extension package installs itself with **one line**:
> `LaurenFactory.create(AppModule, plugins=[AuthPlugin(...), TenancyPlugin(...)])`.
> A plugin contributes global middlewares, guards, providers, modules, mounts,
> lifecycle callbacks and OpenAPI / manifest sections through a small, validated
> builder — before the module graph is built, never on the request path.

Cross-cutting concerns that are not [built in](middlewares.md) (authentication, telemetry
exporters, your company's conventions) live in extension packages, so *how a package installs itself* is one of the framework's
most important APIs. Without a plugin, a package hands you instructions for
several places: an `imports=[...]` entry in one module, a
`global_middlewares=[...]` entry on the factory, a provider in
`global_providers=[...]`. A plugin turns that into a single, ordered,
startup-validated entry.

---

## Quick start

<!-- docs-contract: run -->
```python
from lauren import AppBuilder, LaurenFactory, LaurenPlugin, controller, get, middleware, module
from lauren.testing import TestClient


@middleware()
class PoweredBy:
    async def dispatch(self, request, call_next):
        response = await call_next(request)
        return response.with_header("x-powered-by", "lauren")


class PoweredByPlugin(LaurenPlugin):
    name = "powered-by"

    def on_app_init(self, app: AppBuilder) -> None:
        app.add_global_middleware(PoweredBy, position="outermost")


@controller("/")
class HelloController:
    @get("/")
    async def hello(self) -> dict:
        return {"hello": "world"}


@module(controllers=[HelloController])
class AppModule:
    pass


app = LaurenFactory.create(AppModule, plugins=[PoweredByPlugin()])

with TestClient(app) as client:
    assert client.get("/").headers["x-powered-by"] == "lauren"
```

A plugin is any object with a `name` and an `on_app_init(app)` method.
`LaurenPlugin` is a `Protocol`, so subclassing it is optional — it only supplies
the defaults for `requires` and `on_app_built`.

---

## What a plugin can contribute

`on_app_init(app: AppBuilder)` runs synchronously, in `plugins=[...]` order,
**before** the module graph is built. `AppBuilder` is the only thing a plugin can
touch:

| Method | Effect |
|---|---|
| `add_global_middleware(cls, *, position="outer")` | A global middleware at `"outermost"`, `"outer"` or `"inner"` (see [order](#middleware-order)) |
| `add_global_guard(cls)` / `add_global_interceptor(cls)` / `add_global_exception_handler(h)` | Appended after the application's own list, in plugin order |
| `add_global_ws_guard(cls)` / `add_global_ws_interceptor(cls)` | The same for WebSocket gateways |
| `add_provider(provider)` | A global provider (`use_value`, `use_class`, `use_factory`, an `@injectable` class), visible to every module |
| `add_module(module_cls, *, is_global=False)` | Import a module into the application; `is_global=True` exposes its exports to every module |
| `mount(path, app, *, lifespan=True)` | Mount an ASGI sub-application (started and stopped with the app) |
| `set_json_encoder(enc)` / `set_error_format(fmt)` | **Exclusive** options — see [conflicts](#conflicts-and-ordering-rules) |
| `on_startup(fn)` / `on_shutdown(fn)` | App-scoped callbacks (sync or async); startup runs after every `@post_construct`, shutdown before `@pre_destruct` |
| `extend_openapi(fn)` | `fn(doc)` returns the OpenAPI document (or mutates it and returns `None`) when the cached document is built |
| `add_manifest_section(name, fn)` / `add_advisory(message, code=...)` | A section of `app.describe()`, and a startup warning also listed there |
| `options` | The resolved, read-only [`AppOptions`](#one-options-model-appoptions) — e.g. `app.options.sessions is not None` |

A plugin that needs a service of its own ships a module and adds it:

```python
class MailerPlugin(LaurenPlugin):
    name = "mailer"

    def __init__(self, options: MailerOptions) -> None:
        self._options = options

    def on_app_init(self, app: AppBuilder) -> None:
        app.add_module(MailerModule.for_root(self._options), is_global=True)
        app.on_startup(self._verify_connection)
```

(`MailerModule` is a [configurable module](configurable-modules.md).)

The plugin's modules join the graph through a synthetic root that wraps your root
module, so everything the plugin adds is validated like the rest of the graph.

---

## Middleware order

The order of global middlewares is fully determined:

```
[plugin "outermost"…] + [session engine] + [plugin "outer"…] + [global_middlewares…] + [plugin "inner"…]
```

Within one position, plugins keep their list order and then their call order.
`app.describe()` reports the final list (`globals.middlewares`) and, in
`sections["plugins"]`, which plugin contributed which position. The other global
lists (`global_guards`, `global_interceptors`, `global_exception_handlers`,
`global_providers`, `global_ws_guards`, `global_ws_interceptors`) are your list
followed by the plugins' contributions.

---

## Conflicts and ordering rules

Everything a plugin does is checked inside `LaurenFactory.create`, so a mistake
fails startup, not the first request:

| Mistake | Error |
|---|---|
| Two *different* plugins with the same `name` | `StartupError`, `detail["reason"] == "duplicate_plugin"` (the same *instance* listed twice is installed once) |
| `requires=("acme-logging",)` names a plugin that is absent or listed later | `StartupError`, `reason="plugin_dependency"` (`detail["problem"]` is `"missing"` or `"misordered"`) |
| A second plugin calls `set_json_encoder` / `set_error_format`, or the application passed `json_encoder=` / `error_format=` | `StartupError`, `reason="option_conflict"`, naming both parties |
| Two `mount()`s of one prefix | `StartupError`, `reason="option_conflict"` |
| An exception inside `on_app_init` or `on_app_built` | `StartupError` with `detail["plugin"]` and `detail["phase"]`, chained `from` the original so the traceback points at the plugin |
| A class (not an instance) or an object without `on_app_init` in `plugins=[...]` | `StartupError`, `reason="invalid_plugin"` |

```python
class RequestIdPlugin(LaurenPlugin):
    name = "request-id"

class TracingPlugin(LaurenPlugin):
    name = "tracing"
    requires = ("request-id",)   # must appear earlier in plugins=[...]
```

---

## Reacting to the built app

`on_app_built(app)` receives the finished `LaurenApp`. Register app-scoped
signal listeners there — not on the process-wide default bus, so two apps in one
process stay isolated:

```python
class AuditPlugin(LaurenPlugin):
    name = "audit"

    def on_app_built(self, app) -> None:
        app.signals.on(RequestComplete)(self._record)
```

---

## One options model: `AppOptions`

`LaurenFactory.create(...)` and the imperative `Lauren(...)` accept the same
application options. `AppOptions` is that one model — a frozen dataclass whose
fields are exactly the factory's options:

```python
from lauren import AppOptions, Lauren, LaurenFactory

opts = AppOptions(error_format="rfc9457", root_path="/api", default_timeout=5.0)

app1 = LaurenFactory.create(AppModule, options=opts, plugins=[...])
app2 = Lauren(options=opts, plugins=[...])
```

* `LaurenFactory.create` keeps its flat, typed keyword arguments; `options=` is the
  same options as one value. Passing one option both ways raises
  `DecoratorUsageError` (`detail["reason"] == "duplicate_option"`).
* `Lauren(...)` accepts every `AppOptions` field as a keyword argument — plus its
  own FastAPI-style `title`, `version`, `description`, `servers` and
  `security_schemes` — and an unknown name is a `TypeError`. A new factory option
  is therefore available on `Lauren` the moment it exists; a parity test fails when
  the factory gains an option `AppOptions` does not list.
* `Lauren` also takes `plugins=[...]`, `app.add_plugin(plugin)` and
  `app.mount(path, sub_app)`.

---

## Mounted sub-applications share the lifecycle

`app.mount("/billing", billing_app)` used to route requests only; the mounted
app's `@post_construct` hooks never ran. Now the parent owns the sub-application's
lifetime:

* `startup()` starts every mounted `LaurenApp` / `Lauren` before the parent reports
  ready; `shutdown()` stops them after the parent's drain and before its own
  `@pre_destruct` hooks. A sub-app that is already running is left alone.
* A **foreign ASGI** sub-application receives the ASGI lifespan protocol
  (`lifespan.startup` / `lifespan.shutdown`); one that does not speak lifespan is
  tolerated, as ASGI servers do. `mount(path, app, lifespan=False)` keeps an app
  out of it.
* A sub-application that fails to start fails the parent's startup with a
  `StartupError` whose `detail["mount"]` is the prefix, chained from the cause.

---

## Writing an extension plugin

1. Export one class (`AuthPlugin`, `TenancyPlugin`) with a stable, package-prefixed
   `name`, and `requires` for plugins it depends on.
2. Take configuration in `__init__`; do all contributions in `on_app_init`. Keep
   it synchronous — async work belongs in `app.on_startup(...)`.
3. Contribute through `AppBuilder` only; never reach into the container or a
   process-global.
4. Keep the individual pieces (the middleware factory, the module) importable on
   their own: the plugin is the one-line convenience, not the only way in.
5. Test it with `LaurenFactory.create(AppModule, plugins=[YourPlugin(...)])` and
   `TestClient`; the plugin is a plain object, so no framework patching is needed.

Plugins are passed explicitly: installing a package never changes an application,
and there is no entry-point discovery or runtime registration.
