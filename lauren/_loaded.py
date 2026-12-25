"""Whether an optional subsystem has been imported (private).

Imports nothing from ``lauren``, so any module can ask without joining an import cycle.
"""

from __future__ import annotations

import importlib
import sys
from typing import Any


def loaded(name: str) -> Any | None:
    """``lauren.<name>`` when something has imported it, else ``None``.

    Goes through :func:`importlib.import_module` so that a module another thread is still
    importing is waited for rather than returned half-initialised.
    """
    full_name = f"{__package__}.{name}"
    return importlib.import_module(full_name) if full_name in sys.modules else None


__all__ = ["loaded"]
