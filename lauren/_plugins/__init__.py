"""Application plugins and the shared application options model (F25, private).

The public surface is :mod:`lauren.plugins`.
"""

from __future__ import annotations

from ._builder import AppBuilder, LaurenPlugin, PluginRun, Position, plugin_error, run_plugins
from ._options import (
    APP_OPTION_NAMES,
    AppOptions,
    explicit_options,
    fold_options,
    is_default,
    option_default,
)

__all__ = [
    "APP_OPTION_NAMES",
    "AppBuilder",
    "AppOptions",
    "LaurenPlugin",
    "PluginRun",
    "Position",
    "explicit_options",
    "fold_options",
    "is_default",
    "option_default",
    "plugin_error",
    "run_plugins",
]
