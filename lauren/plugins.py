"""Installing a package into an application with one line (F25).

An extension package ships a :class:`LaurenPlugin`; the application lists it::

    from lauren import AppBuilder, LaurenFactory, LaurenPlugin

    class RequestIdPlugin(LaurenPlugin):
        name = "request-id"

        def on_app_init(self, app: AppBuilder) -> None:
            app.add_global_middleware(RequestIdMiddleware, position="outermost")
            app.add_provider(use_value(provide=IdGenerator, value=make_generator()))

    app = LaurenFactory.create(AppModule, plugins=[RequestIdPlugin()])

``AppBuilder`` is all a plugin can touch before the module graph is built; its
contributions are validated at startup like the application's own lists, and the
final global middleware order is
``[plugin "outermost"] + [session engine] + [plugin "outer"] + [global_middlewares] +
[plugin "inner"]``. :class:`AppOptions` is the single options model shared by
``LaurenFactory.create(options=...)`` and ``Lauren(options=...)``.
"""

from __future__ import annotations

from ._modules.configurable import ConfigurableModule, ModuleParts
from ._plugins import APP_OPTION_NAMES, AppBuilder, AppOptions, LaurenPlugin, Position

__all__ = [
    "APP_OPTION_NAMES",
    "AppBuilder",
    "AppOptions",
    "ConfigurableModule",
    "LaurenPlugin",
    "ModuleParts",
    "Position",
]
