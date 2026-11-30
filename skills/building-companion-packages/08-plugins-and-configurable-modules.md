# 08 — Plugins and configurable modules

A companion package installs itself into an application in two complementary
ways. Ship **both** when the package needs more than one wiring step:

| Mechanism | Use it for | Host writes |
|---|---|---|
| `ConfigurableModule[Options]` | Providers, controllers and services with options (`for_root`, `for_root_async`, `feature_module`) | `imports=[MailerModule.for_root(opts)]` |
| `LaurenPlugin` | App-level wiring: global middlewares / guards / interceptors, global providers, modules, mounts, lifecycle callbacks, OpenAPI and manifest contributions | `LaurenFactory.create(AppModule, plugins=[MailerPlugin(opts)])` |

The plugin is the one-line convenience that bundles the pieces (it typically
`add_module(...)`s the configurable module and adds the middleware); keep the pieces
importable on their own.

## A configurable module replaces a hand-rolled `for_root`

Do not manufacture a `@module` class per call, wire options with `use_value` of
pre-built services, or mutate `__signature__` / `__globals__` (the old patterns of
`lauren-logging` and `lauren-ai`). Subclass `ConfigurableModule`:

```python fragment
from dataclasses import dataclass

from lauren import ConfigurableModule, injectable, module


@dataclass(frozen=True, slots=True)
class MailerOptions:
    host: str = "localhost"
    port: int = 25


@injectable()
class MailerService:
    def __init__(self, options: MailerOptions) -> None:   # the options class is the token
        self._options = options


@module(providers=[MailerService], exports=[MailerService])
class MailerModule(ConfigurableModule[MailerOptions]):
    """Configure with MailerModule.for_root(...) or MailerModule.for_root_async(...)."""
```

What you get for free:

- `for_root(options)` validates struct options at the call (`ValueError` / `TypeError`
  at the host's line) and returns one class per equal configuration, so two feature
  modules importing the same configuration share one module — no
  `ModuleExportViolation` between them. Different configurations fail with both
  `file:line` call sites and the hint to use `is_global=True`.
- `for_root_async(use_factory=..., injects=[Settings], imports=[ConfigModule...])`
  builds the options through DI (the container passes `injects` positionally).
- Services are ordinary providers, so `@post_construct` / `@pre_destruct` and generator
  teardown run — do not pre-build services and register them with `use_value`.
- Test-only knobs (`transport_override=`) do not belong on the public signature:
  tests use `Test.create_testing_module(...).override_provider(Transport).use_value(fake)`.
- Per-configuration controllers or providers: override `module_parts(options)` and
  return a `ModuleParts`. A `for_root` with a different public signature builds its
  options and calls `cls.configure(options)` (as `StaticFilesModule` does).
- `@module(is_global=True)` / `for_root(opts, is_global=True)` make the exports visible
  everywhere — for infrastructure modules (configuration, logging, database) only.

## A plugin installs the package in one line

```python fragment
from lauren import AppBuilder, LaurenPlugin


class MailerPlugin(LaurenPlugin):
    name = "acme-mailer"                    # unique, package-prefixed
    requires = ("acme-logging",)            # must appear earlier in plugins=[...]

    def __init__(self, options: MailerOptions) -> None:
        self._options = options

    def on_app_init(self, app: AppBuilder) -> None:      # synchronous, before the module graph is built
        app.add_module(MailerModule.for_root(self._options), is_global=True)
        app.add_global_middleware(MailerMetrics, position="outer")
        app.on_startup(self._verify_connection)           # async work belongs in callbacks
        app.add_manifest_section("mailer", lambda built: {"host": self._options.host})

    def on_app_built(self, app) -> None:                  # optional: app-scoped signal listeners
        app.signals.on(RequestComplete)(self._record)
```

Rules for plugin authors:

- Contribute through `AppBuilder` only: no process-global state, no access to the
  container. Use `app.signals` in `on_app_built`, never the default signal bus.
- Middleware `position`: `"outermost"` (before the session engine) is for request ids and
  tracing, `"outer"` (default) for most things, `"inner"` for work that must see the
  user's middlewares' effects. The full order is
  `[outermost] + [session engine] + [outer] + [user global_middlewares] + [inner]`.
- `set_json_encoder` / `set_error_format` are exclusive; a conflict fails startup naming
  both parties, so call them only when the package truly needs that encoder.
- Validate your options in `__init__` or through the configurable module: an exception in
  `on_app_init` is re-raised as `StartupError(detail={"plugin", "phase"})`.
- Test with `LaurenFactory.create(AppModule, plugins=[YourPlugin(...)])` and `TestClient`;
  two apps with different plugin sets in one process stay isolated.

Plugins are passed explicitly. There is no entry-point discovery: installing a package
never changes an application.
