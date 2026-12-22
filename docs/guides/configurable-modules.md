# Configurable & Global Modules

> `ConfigurableModule[Options]` gives a package a first-class
> `MailerModule.for_root(options)` — a dynamic module with validated options, a
> stable identity, services that keep their lifecycle, and a clear error when it is
> configured twice. `@module(is_global=True)` makes a module's exports visible to
> every module without an import.

Lauren's own `StaticFilesModule.for_root(...)` used to manufacture a fresh
`@module` class per call, and every extension package re-invented the pattern: a generated
module name that collides with itself when two feature modules import it, options
wired through `use_value` (so services skip their lifecycle hooks) or through
`__signature__` / `__globals__` tricks to get `for_root_async` working. A
`ConfigurableModule` replaces all of that with one contract.

---

## Quick start

<!-- docs-contract: run -->
```python
from dataclasses import dataclass

from lauren import ConfigurableModule, LaurenFactory, controller, get, injectable, module, post_construct
from lauren.testing import TestClient


@dataclass(frozen=True, slots=True)
class MailerOptions:
    host: str = "localhost"
    port: int = 25


@injectable()
class MailerService:
    def __init__(self, options: MailerOptions) -> None:      # the options class is the token
        self.options = options
        self.connected = False

    @post_construct
    async def connect(self) -> None:                          # ordinary lifecycle hooks run
        self.connected = True


@module(providers=[MailerService], exports=[MailerService])
class MailerModule(ConfigurableModule[MailerOptions]):
    """Configure with MailerModule.for_root(...) or MailerModule.for_root_async(...)."""


@controller("/mail")
class MailController:
    def __init__(self, mailer: MailerService) -> None:
        self.mailer = mailer

    @get("/")
    async def info(self) -> dict:
        return {"host": self.mailer.options.host, "connected": self.mailer.connected}


@module(
    controllers=[MailController],
    imports=[MailerModule.for_root(MailerOptions(host="smtp.internal"))],
)
class AppModule:
    pass


with TestClient(LaurenFactory.create(AppModule)) as client:
    assert client.get("/mail/").json() == {"host": "smtp.internal", "connected": True}
```

`MailerModule` is a **template**: its own `@module(...)` declares what is common to
every configuration. `for_root(...)` returns a *configured module*, a fresh class
named `MailerModule[root]` that carries the template's controllers, providers,
imports and exports plus an options provider, and that is what you import. Importing
the template itself fails startup:

```
StartupError: MailerModule is a configurable module template and cannot be imported
unconfigured; import MailerModule.for_root(...) (or MailerModule.for_root_async(...)), not MailerModule itself
```

(`detail["reason"] == "unconfigured_module"`.) `ConfigurableModule` is not
`@module`-decorated, so subclassing it never trips the strict-inheritance rule.

---

## Options

`ConfigurableModule[MailerOptions]` names the options type. `for_root` accepts an
instance, a mapping of its fields, or nothing (when every field has a default):

```python
MailerModule.for_root(MailerOptions(host="smtp.internal"))
MailerModule.for_root({"host": "smtp.internal", "port": "2525"})   # validated and coerced
MailerModule.for_root()                                            # all defaults
```

Struct options — dataclass, `TypedDict`, `msgspec.Struct`, pydantic — are validated
at the `for_root` call by the [native validation engine](validation.md), so a wrong
value is a plain `ValueError` / `TypeError` at the line that configured the module,
not a failure at the first request. Constraints from `lauren.validation` apply
(`port: Annotated[int, Ge(1)]`). Class attributes tune the behaviour:

| Attribute | Default | Meaning |
|---|---|---|
| `options_token` | the options class | The DI token the options are provided under (`Token("MAILER_OPTIONS")`) |
| `export_options` | `False` | Re-export the options provider so importing modules can inject it |
| `provide_options` | `True` | `False` registers no options provider (templates whose configured modules must coexist) |
| `validate_options` | `True` | `True` enforces the engine's rules; a `ValidationPolicy` picks its own; `False` trusts the value |

---

## Configure once, share everywhere

`for_root` memoises the configured class per `(template, options)` when the options
are hashable (a frozen dataclass is), so **the same configuration imported from
several modules is one module**:

```python
@module(imports=[MailerModule.for_root(MailerOptions(host="smtp.internal"))])
class UsersModule: ...

@module(imports=[MailerModule.for_root(MailerOptions(host="smtp.internal"))])
class BillingModule: ...        # same class as above: one MailerService
```

*Different* configurations of one template in one graph are an ownership conflict,
and the error says where each was configured and how to fix it:

```
ModuleExportViolation: Provider MailerService is declared in both MailerModule[root] and MailerModule[root]; ...
  detail["call_sites"] == ["app/users.py:12", "app/billing.py:9"]
  help: MailerModule is configured twice with different options (...); configure it once with
        is_global=True, or share one configured module, or use feature_module(...) for per-feature providers
```

Unhashable options (a dataclass with a list field) are not memoised; share one
variable instead.

### Global configuration and feature modules

Configure the root once with `is_global=True` and let any module use its exports:

```python
@module(imports=[MailerModule.for_root(MailerOptions(host="smtp.internal"), is_global=True)])
class AppModule: ...
```

`feature_module(...)` is the `forFeature` pattern: a module that relies on the root
configuration and adds feature-scoped providers.

```python
WelcomeMailModule = MailerModule.feature_module(
    name="welcome", providers=[WelcomeMailer], exports=[WelcomeMailer],
)
```

---

## `for_root_async`: options from DI

When the options depend on other providers (typed settings, a secrets client),
register a factory. The container passes `injects` positionally — no
`__signature__` or `__globals__` workarounds:

```python
MailerFromSettings = MailerModule.for_root_async(
    use_factory=lambda s: MailerOptions(host=s.smtp_host, port=s.smtp_port),
    injects=[AppSettings],
    imports=[ConfigModule.for_root(AppSettings)],
)
```

`use_factory` may be `async def`. `imports` names the modules that export the
injected tokens (a [`ConfigModule`](configuration.md) provides `AppSettings`
globally already). Because `LaurenFactory.create` is synchronous, the options are
validated when the factory runs — at lifespan startup — and an invalid value fails
startup with a `StartupError` naming the module (`reason="invalid_module_options"`).

---

## Configuration-dependent pieces: `module_parts`

Override `module_parts(options)` when a controller or provider depends on the
options — `StaticFilesModule` builds a controller bound to its URL prefix this way.
Start from `super()` and extend it:

```python
from dataclasses import replace
from lauren import ModuleParts

@module(providers=[MailerService])
class PrefixedModule(ConfigurableModule[MailerOptions]):
    @classmethod
    def module_parts(cls, options: MailerOptions) -> ModuleParts:
        base = super().module_parts(options)
        return replace(base, controllers=(*base.controllers, make_controller(options.host)))
```

A template that overrides `module_parts` needs the options value at import time and
cannot be configured with `for_root_async`.

---

## Global modules

```python
@module(providers=[ConfigService], exports=[ConfigService], is_global=True)
class CoreConfigModule: ...
```

A global module's **exports** (never its private providers) are visible to every
module without an import. The module must still be reachable from the root graph —
imported once (typically by the root module) or added by a [plugin](plugins.md) — and
two global modules exporting the same token raise the usual `ProtocolAmbiguityError`.
Reserve them for infrastructure (configuration, logging, a database): the module
boundary is the framework's selling point. `app.describe().sections["global_modules"]`
lists them.

---

## Testing

`Test.create_testing_module(AppModule).override_module(MailerModule).with_module(FakeMailerModule.for_root(...))`
replaces **every** configured instance of the template. `lauren.reflect.reflect_configured_module(cls)`
returns the template, options, `is_async`, `is_global` and the `file:line` of the
`for_root` call of any configured module class.

---

## Migrating a hand-rolled `for_root`

1. Turn the module into a template: subclass `ConfigurableModule[Options]`, keep the
   `@module(...)` declaration with what is common to every configuration.
2. Delete the generated `@module` class and the options wiring (`use_value` of
   pre-built services, `__signature__` / `__globals__` mutation): the options class is
   the token and the services are ordinary providers, so `@post_construct` /
   `@pre_destruct` and generator teardown run.
3. Keep a thin `for_root(...)` classmethod only if the public signature differs from
   the options (`StaticFilesModule.for_root(path, *, directory=...)` builds its options
   and calls `cls.configure(options)`).
4. Test-only parameters (`transport_override=`) belong in `override_provider(...)`, not
   on the public signature.
