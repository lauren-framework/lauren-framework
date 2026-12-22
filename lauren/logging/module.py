"""``LoggingModule``: provide :class:`LoggingService` through dependency injection.

A :class:`~lauren.plugins.ConfigurableModule` template. ``for_root(config)`` takes a
ready :class:`LoggingConfig`; ``for_root_async(factory)`` builds one at startup from
other providers. Each returns a module class to list in ``imports=[...]``. Configure it
once and share the result, or pass ``is_global=True`` so that every module can inject
the service.
"""

from __future__ import annotations

import inspect
from collections.abc import Callable, Iterable
from dataclasses import dataclass
from typing import Any, NoReturn

from .._modules.configurable import ConfigurableModule
from ..decorators import module
from .config import LoggingConfig
from .service import LoggingService


@dataclass(frozen=True, slots=True)
class _CheckedFactory:
    """A config factory whose result must be a :class:`LoggingConfig`.

    Compares equal for the same factory, so configuring twice with it is one module.
    """

    factory: Callable[..., Any]

    def __call__(self, *dependencies: Any) -> Any:
        result = self.factory(*dependencies)
        return self._awaited(result) if inspect.isawaitable(result) else _check_config(result)

    @staticmethod
    async def _awaited(result: Any) -> LoggingConfig:
        return _check_config(await result)


def _check_config(value: Any) -> LoggingConfig:
    if not isinstance(value, LoggingConfig):
        raise TypeError(f"LoggingModule factory must return LoggingConfig; got {type(value).__name__}")
    return value


@module(providers=[LoggingService], exports=[LoggingService])
class LoggingModule(ConfigurableModule[LoggingConfig]):
    """Provides :class:`LoggingService`; import what ``for_root`` returns, not this class.

    Example::

        LogModule = LoggingModule.for_root(
            LoggingConfig(
                level="INFO",
                backend=StdlibBackend(format="json"),
                global_tags={"service": "billing"},
            )
        )

        @module(imports=[LogModule], controllers=[BillingController])
        class AppModule: ...

    The configuration itself is reachable as ``LoggingService.config``.
    """

    # LoggingConfig checks itself, and holds live objects that must keep their identity.
    validate_options = False

    def __new__(cls) -> NoReturn:
        raise TypeError("LoggingModule is a namespace. Call LoggingModule.for_root(...) instead.")

    @classmethod
    def for_root(cls, options: Any = None, *, is_global: bool = False) -> type:
        """Return the module that provides a service configured with ``options``.

        ``options`` is a :class:`LoggingConfig`. ``is_global=True`` lets every module
        inject the service without importing this one.
        """
        if not isinstance(options, LoggingConfig):
            raise TypeError(
                f"LoggingModule.for_root expects a LoggingConfig, got {type(options).__name__}. "
                "Build one with LoggingConfig(backend=..., level=..., ...)"
            )
        return cls.configure(options, is_global=is_global)

    @classmethod
    def for_root_async(
        cls,
        factory: Callable[..., Any] | None = None,
        *,
        use_factory: Callable[..., Any] | None = None,
        injects: Iterable[Any] = (),
        imports: Iterable[Any] = (),
        is_global: bool = False,
    ) -> type:
        """Build the configuration at startup from injected dependencies.

        ``factory`` (or ``use_factory=``, the name every configurable module accepts) is
        called with the providers named in ``injects``, in that order, and returns a
        :class:`LoggingConfig`; it may be ``async``. ``imports`` lists the modules that
        export those providers::

            def make_config(settings: Settings) -> LoggingConfig:
                return LoggingConfig(level=settings.log_level, backend=StdlibBackend())

            LogModule = LoggingModule.for_root_async(
                make_config, injects=[Settings], imports=[CoreModule]
            )
        """
        if (factory is None) == (use_factory is None):
            raise TypeError("LoggingModule.for_root_async expects one factory")
        chosen = factory if factory is not None else use_factory
        if not callable(chosen):
            raise TypeError(
                f"LoggingModule.for_root_async expects a callable factory, got {type(chosen).__name__}"
            )
        return super().for_root_async(
            use_factory=_CheckedFactory(chosen),
            injects=injects or (),
            imports=imports or (),
            is_global=is_global,
        )


__all__ = ["LoggingModule"]
