"""``ConfigurableModule`` — first-class dynamic modules (F25).

A package that wants ``MailerModule.for_root(...)`` used to manufacture a fresh
``@module`` class per call, wire options through ``use_value`` or a hand-made
``__signature__``, and collide with itself when two modules imported it. A
``ConfigurableModule[Options]`` subclass is a *template*: its own ``@module(...)``
declaration lists what is common to every configuration, and ``for_root`` /
``for_root_async`` return a configured module class built from it::

    @dataclass(frozen=True, slots=True)
    class MailerOptions:
        host: str = "localhost"
        port: int = 25

    @module(providers=[MailerService], exports=[MailerService])
    class MailerModule(ConfigurableModule[MailerOptions]): ...

    @module(imports=[MailerModule.for_root(MailerOptions(host="smtp.internal"), is_global=True)])
    class AppModule: ...

The configured class carries the template's controllers, providers, imports and
exports plus a provider for the options (the options class is the token, or
``options_token``), is memoised per ``(template, options)`` so the same
configuration imported from several modules is *one* module, and records where it
was configured for the duplicate-configuration error. Services inside it are
ordinary providers: ``@post_construct`` / ``@pre_destruct`` run normally.
"""

from __future__ import annotations

import copy
import dataclasses
import sys
import weakref
from collections.abc import Callable, Iterable, Mapping
from dataclasses import dataclass
from typing import Any, ClassVar, ForwardRef, Generic, TypeVar, get_args, get_origin

from .._di.custom import CustomProvider, use_factory as _use_factory, use_value
from ..decorators import MODULE_META, ModuleMeta, module
from ..exceptions import DecoratorUsageError, StartupError

#: Marker set on every template (a class deriving from ``ConfigurableModule``).
TEMPLATE_FLAG = "__lauren_configurable__"
#: The options type of a template (``ConfigurableModule[Options]``).
OPTIONS_TYPE = "__lauren_options_type__"
#: On a configured class: the template it was built from.
CONFIGURED_FROM = "__lauren_configured_from__"
#: On a configured class: the options value (``None`` for ``for_root_async``).
MODULE_OPTIONS = "__lauren_module_options__"
#: On a configured class: ``"file:line"`` of the ``for_root`` call.
CONFIGURED_AT = "__lauren_configured_at__"
#: On a configured class: whether its options come from ``for_root_async``.
MODULE_ASYNC = "__lauren_module_async__"
#: On a feature module: the template it extends.
FEATURE_OF = "__lauren_feature_of__"
#: Per-template memo of configured classes (a ``WeakValueDictionary``).
_MEMO = "__lauren_configured_memo__"

OptionsT = TypeVar("OptionsT")


@dataclass(frozen=True, slots=True)
class ModuleParts:
    """The configuration-dependent pieces of a configured module.

    Override :meth:`ConfigurableModule.module_parts` to build controllers or
    providers that depend on the options (a prefix-bound controller, a provider per
    configured backend). The default returns what the template's own ``@module``
    declares; call ``super().module_parts(options)`` and extend it with
    :func:`dataclasses.replace`.
    """

    controllers: tuple[type, ...] = ()
    providers: tuple[Any, ...] = ()
    exports: tuple[Any, ...] = ()
    imports: tuple[Any, ...] = ()


class ConfigurableModule(Generic[OptionsT]):
    """Base class of a module template configured with ``for_root`` / ``for_root_async``.

    Subclass it with the options type, decorate the subclass with ``@module(...)``
    (``ConfigurableModule`` itself is not decorated, so subclassing it never trips
    the strict-inheritance rule) and import a *configured* module, never the
    template: importing the template fails startup with
    ``reason="unconfigured_module"``.

    Class attributes tune the options provider: ``options_token`` (default: the
    options class), ``export_options`` (re-export the options provider so importing
    modules can inject it), ``provide_options`` (``False`` for templates whose
    configured modules must coexist without declaring a shared token, such as
    :class:`~lauren.static_files.StaticFilesModule`) and ``validate_options``.
    """

    #: Token the options are provided under; ``None`` means the options class.
    options_token: ClassVar[Any] = None
    #: Re-export the options provider from the configured module.
    export_options: ClassVar[bool] = False
    #: Register the options provider at all.
    provide_options: ClassVar[bool] = True
    #: How ``for_root`` validates options: ``True`` enforces the native engine's
    #: rules, a ``ValidationPolicy`` picks its own, ``False`` trusts the value.
    validate_options: ClassVar[Any] = True

    def __init_subclass__(cls, **kwargs: Any) -> None:
        super().__init_subclass__(**kwargs)
        setattr(cls, TEMPLATE_FLAG, True)
        for base in cls.__dict__.get("__orig_bases__", ()):
            if get_origin(base) is ConfigurableModule:
                (arg,) = get_args(base)
                setattr(cls, OPTIONS_TYPE, arg)

    # -- configuration ----------------------------------------------------------

    @classmethod
    def for_root(cls, options: Any = None, *, is_global: bool = False) -> type:
        """Return the module configured with ``options``.

        ``options`` is an instance of the options type, a mapping of its fields, or
        ``None`` for an options type whose fields all have defaults. Struct options
        (dataclass, ``TypedDict``, msgspec, pydantic) are validated here by the
        native engine, so a bad value raises ``ValueError`` / ``TypeError`` at the
        call site. Equal options give the *same* class, so importing one
        configuration from several modules is one module. ``is_global=True`` makes
        its exports visible to every module.
        """
        return cls.configure(options, is_global=is_global)

    @classmethod
    def configure(cls, options: Any = None, *, is_global: bool = False) -> type:
        """Build (or fetch) the configured module for ``options``; ``for_root`` delegates here.

        A template whose public ``for_root`` takes its own arguments (as
        ``StaticFilesModule.for_root(path, directory=...)`` does) builds its options
        value and calls this.
        """
        _require_template(cls)
        value = _validate_options(cls, options)
        return _configured(cls, value, is_global=bool(is_global), factory=None, call_site=call_site())

    @classmethod
    def for_root_async(
        cls,
        *,
        use_factory: Callable[..., Any],
        injects: Iterable[Any] = (),
        imports: Iterable[Any] = (),
        is_global: bool = False,
    ) -> type:
        """Return the module whose options come from ``use_factory`` (sync or async) at startup.

        ``injects`` lists the tokens passed to the factory positionally;
        ``imports`` adds the modules that export them. The options produced are
        validated when the factory runs (lifespan startup, because
        ``LaurenFactory.create`` is synchronous) and an invalid value fails startup
        with a :class:`~lauren.exceptions.StartupError` naming the module::

            MailerModule.for_root_async(
                use_factory=lambda s: MailerOptions(host=s.smtp_host),
                injects=[AppSettings],
                imports=[ConfigModule],
            )

        A template that overrides :meth:`module_parts` needs the options value at
        import time and cannot be configured this way.
        """
        _require_template(cls)
        if not callable(use_factory):
            raise DecoratorUsageError(
                f"{cls.__name__}.for_root_async(use_factory=...) expects a callable, got {use_factory!r}",
                detail={"reason": "invalid_factory", "module": cls.__name__},
            )
        if cls.module_parts.__func__ is not ConfigurableModule.module_parts.__func__:  # type: ignore[attr-defined, unused-ignore]
            raise DecoratorUsageError(
                f"{cls.__name__}.module_parts() builds its pieces from the options value, which "
                "for_root_async only has at startup; configure it with for_root(...)",
                detail={"reason": "module_parts_needs_options", "module": cls.__name__},
            )
        return _configured(
            cls,
            None,
            is_global=bool(is_global),
            factory=(use_factory, tuple(injects), tuple(imports)),
            call_site=call_site(),
        )

    @classmethod
    def feature_module(
        cls,
        *,
        name: str,
        providers: Iterable[Any] = (),
        exports: Iterable[Any] = (),
        controllers: Iterable[type] = (),
        imports: Iterable[Any] = (),
    ) -> type:
        """Build a feature module that relies on this template's root configuration.

        The TypeORM ``forFeature`` pattern: the root module is configured once
        (``is_global=True``, or imported explicitly through ``imports=``) and each
        feature adds its own providers, exports and controllers::

            MailerModule.for_root(options, is_global=True)
            WelcomeMail = MailerModule.feature_module(name="welcome", providers=[WelcomeMailer])

        Call it once per feature and share the class: two feature modules declaring
        one provider are an ordinary ownership error.
        """
        _require_template(cls)
        if not isinstance(name, str) or not name.isidentifier():
            raise DecoratorUsageError(
                f"{cls.__name__}.feature_module(name=...) expects an identifier, got {name!r}",
                detail={"reason": "invalid_feature_name", "module": cls.__name__},
            )
        qualified = f"{cls.__name__}.{name}"
        feature = type(
            qualified,
            (),
            {"__module__": cls.__module__, "__qualname__": qualified, FEATURE_OF: cls},
        )
        module(
            controllers=list(controllers),
            providers=list(providers),
            imports=list(imports),
            exports=list(exports),
        )(feature)
        return feature

    @classmethod
    def module_parts(cls, options: Any) -> ModuleParts:
        """The controllers, providers, exports and imports of the module configured with ``options``.

        The default is what the template's ``@module(...)`` declares. Override to
        add configuration-dependent pieces; the result replaces the declaration, so
        start from ``super().module_parts(options)``.
        """
        meta = _template_meta(cls)
        return ModuleParts(
            controllers=meta.controllers,
            providers=meta.providers,
            exports=meta.exports,
            imports=meta.imports,
        )


# ---------------------------------------------------------------------------
# Building configured classes
# ---------------------------------------------------------------------------


def _template_meta(cls: type) -> ModuleMeta:
    meta = cls.__dict__.get(MODULE_META)
    if meta is None:
        raise DecoratorUsageError(
            f"{cls.__name__} derives from ConfigurableModule but is not decorated with @module(...); "
            "declare the parts common to every configuration with @module",
            detail={"reason": "template_not_a_module", "module": cls.__name__},
        )
    assert isinstance(meta, ModuleMeta)
    return meta


def _require_template(cls: type) -> None:
    if cls is ConfigurableModule or TEMPLATE_FLAG not in cls.__dict__:
        raise DecoratorUsageError(
            f"{cls.__name__} is not a configurable module template; subclass ConfigurableModule[Options] "
            "and decorate the subclass with @module(...)",
            detail={"reason": "not_a_template", "module": cls.__name__},
        )
    _template_meta(cls)


def _options_type(cls: type) -> Any:
    """The options class of ``cls`` (resolving a string / ``ForwardRef`` in its module), or ``None``."""
    arg = getattr(cls, OPTIONS_TYPE, None)
    if isinstance(arg, (str, ForwardRef)):
        name = arg if isinstance(arg, str) else arg.__forward_arg__
        resolved = getattr(sys.modules.get(cls.__module__), name, None)
        if resolved is None:
            raise DecoratorUsageError(
                f"{cls.__name__}: cannot resolve the options type {name!r} in module {cls.__module__!r}",
                detail={"reason": "unresolvable_options_type", "module": cls.__name__},
            )
        return resolved
    if arg is None or isinstance(arg, TypeVar):
        return None
    return arg


def _is_instance(value: Any, options_type: Any) -> bool:
    try:
        return isinstance(value, options_type)
    except TypeError:  # a TypedDict or a generic alias does not support isinstance
        return False


def _validate_options(cls: type[ConfigurableModule[Any]], value: Any) -> Any:
    """Check ``value`` against the template's options type with the native validation engine."""
    options_type = _options_type(cls)
    if options_type is None:
        if value is None:
            raise TypeError(f"{cls.__name__}.for_root() needs options")
        return value
    name = getattr(options_type, "__name__", options_type)
    if value is None:
        try:
            value = options_type()
        except TypeError as exc:
            raise TypeError(f"{cls.__name__}.for_root() needs {name} options: {exc}") from exc
    policy = cls.validate_options
    if policy is False:
        return value
    from .._schema._compiler import TypeCompiler
    from .._schema._markers import ValidationPolicy

    if isinstance(value, Mapping):
        target, data = options_type, value
    elif _is_instance(value, options_type):
        if not dataclasses.is_dataclass(value):
            return value  # pydantic validates on construction; msgspec / others trust their annotations
        target = type(value)
        data = {f.name: getattr(value, f.name) for f in dataclasses.fields(value) if f.init}
    else:
        raise TypeError(
            f"{cls.__name__}.for_root() expects {name} or a mapping of its fields, got {type(value).__name__}"
        )
    compiler = TypeCompiler(
        policy if isinstance(policy, ValidationPolicy) else ValidationPolicy(stdlib_models="enforce")
    )
    try:
        return compiler.compile(target).validate(data)
    except ValueError as exc:
        raise ValueError(f"invalid options for {cls.__name__}: {exc}") from exc


def _options_token(cls: type[ConfigurableModule[Any]]) -> Any:
    token = cls.options_token
    return token if token is not None else _options_type(cls)


def _memo(cls: type) -> weakref.WeakValueDictionary[Any, type]:
    memo = cls.__dict__.get(_MEMO)
    if memo is None:
        memo = weakref.WeakValueDictionary()
        setattr(cls, _MEMO, memo)
    assert isinstance(memo, weakref.WeakValueDictionary)
    return memo


def _configured(
    cls: type[ConfigurableModule[Any]],
    options: Any,
    *,
    is_global: bool,
    factory: tuple[Callable[..., Any], tuple[Any, ...], tuple[Any, ...]] | None,
    call_site: str,
) -> type:
    """The configured class for ``(cls, options)``, memoised when the key is hashable."""
    key: Any = (is_global, options) if factory is None else (is_global, factory)
    memo = _memo(cls)
    try:
        hit = memo.get(key)
    except TypeError:  # unhashable options: no identity, the duplicate error explains
        hit, key = None, None
    if hit is not None:
        return hit
    configured = _build_configured(cls, options, is_global=is_global, factory=factory, call_site=call_site)
    if key is not None:
        memo[key] = configured
    return configured


def _build_configured(
    cls: type[ConfigurableModule[Any]],
    options: Any,
    *,
    is_global: bool,
    factory: tuple[Callable[..., Any], tuple[Any, ...], tuple[Any, ...]] | None,
    call_site: str,
) -> type:
    template_meta = _template_meta(cls)
    parts = cls.module_parts(options)
    token = _options_token(cls)
    providers = list(parts.providers)
    imports = list(parts.imports)
    exports = list(parts.exports)
    if cls.provide_options:
        if token is None:
            raise DecoratorUsageError(
                f"{cls.__name__} has no options token; parameterize it (ConfigurableModule[Options]) "
                "or set options_token = Token(...)",
                detail={"reason": "missing_options_token", "module": cls.__name__},
            )
        provider: CustomProvider
        if factory is None:
            provider = use_value(provide=token, value=options)
        else:
            produce, injects, extra_imports = factory
            provider = _use_factory(provide=token, factory=_checked_factory(cls, produce), injects=injects)
            imports.extend(extra_imports)
        providers.append(provider)
        if cls.export_options:
            exports.append(token)
    elif factory is not None:
        imports.extend(factory[2])

    meta = copy.copy(template_meta)  # keeps every field the template's @module declared
    meta.controllers = tuple(parts.controllers)
    meta.providers = tuple(providers)
    meta.imports = tuple(imports)
    meta.exports = tuple(exports)
    meta.is_global = is_global or template_meta.is_global

    suffix = "root" if factory is None else "root_async"
    name = f"{cls.__name__}[{suffix}]"
    return type(
        name,
        (),
        {
            "__module__": cls.__module__,
            "__qualname__": name,
            "__doc__": cls.__doc__,
            MODULE_META: meta,
            CONFIGURED_FROM: cls,
            MODULE_OPTIONS: options,
            MODULE_ASYNC: factory is not None,
            CONFIGURED_AT: call_site,
        },
    )


def _checked_factory(cls: type[ConfigurableModule[Any]], produce: Callable[..., Any]) -> Callable[..., Any]:
    """Wrap an options factory so its result is validated when it runs (sync or async)."""

    def check(value: Any) -> Any:
        try:
            return _validate_options(cls, value)
        except (TypeError, ValueError) as exc:
            raise StartupError(
                f"{cls.__name__}.for_root_async produced invalid options: {exc}",
                detail={"reason": "invalid_module_options", "module": cls.__name__},
            ) from exc

    def produce_and_check(*dependencies: Any) -> Any:
        result = produce(*dependencies)
        if hasattr(result, "__await__"):

            async def finish() -> Any:
                return check(await result)

            return finish()
        return check(result)

    produce_and_check.__name__ = getattr(produce, "__name__", "options_factory")
    return produce_and_check


# ---------------------------------------------------------------------------
# Identity, overrides and diagnostics
# ---------------------------------------------------------------------------


def configured_from(module_cls: type) -> type | None:
    """The template a configured module class was built from, or ``None``."""
    template = module_cls.__dict__.get(CONFIGURED_FROM)
    return template if isinstance(template, type) else None


def unconfigured_template_error(module_cls: type) -> StartupError | None:
    """The startup error for importing a template instead of a configured module, if ``module_cls`` is one."""
    if TEMPLATE_FLAG not in module_cls.__dict__ or CONFIGURED_FROM in module_cls.__dict__:
        return None
    name = module_cls.__name__
    hint = f"import {name}.for_root(...) (or {name}.for_root_async(...)), not {name} itself"
    return StartupError(
        f"{name} is a configurable module template and cannot be imported unconfigured; {hint}",
        detail={"reason": "unconfigured_module", "module": name, "hint": hint, "hints": [hint]},
    )


def duplicate_ownership_detail(first: type, second: type) -> dict[str, Any]:
    """Extra ``detail`` for a provider declared by two configurations of one template (else empty)."""
    template = configured_from(first)
    if template is None or configured_from(second) is not template:
        return {}
    sites = [first.__dict__.get(CONFIGURED_AT, "?"), second.__dict__.get(CONFIGURED_AT, "?")]
    hint = (
        f"{template.__name__} is configured twice with different options ({sites[0]} and {sites[1]}); "
        "configure it once with is_global=True, or share one configured module, "
        "or use feature_module(...) for per-feature providers"
    )
    return {"template": template.__name__, "call_sites": sites, "hints": [hint]}


def call_site() -> str:
    """``"file:line"`` of the first caller outside the framework (where ``for_root`` was called)."""
    frame = sys._getframe(1)
    while frame is not None:
        module_name = frame.f_globals.get("__name__", "")
        if module_name != "lauren" and not module_name.startswith("lauren."):
            return f"{frame.f_code.co_filename}:{frame.f_lineno}"
        frame = frame.f_back  # type: ignore[assignment]
    return "?"


__all__ = [
    "CONFIGURED_AT",
    "CONFIGURED_FROM",
    "ConfigurableModule",
    "FEATURE_OF",
    "MODULE_OPTIONS",
    "ModuleParts",
    "call_site",
    "configured_from",
    "duplicate_ownership_detail",
    "unconfigured_template_error",
]
