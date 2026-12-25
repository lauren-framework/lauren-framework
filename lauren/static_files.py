"""Public re-export of :class:`~lauren._staticfiles.StaticFilesModule` and its cache options.

Import from here for the cleanest import path::

    from lauren.static_files import StaticFilesModule
"""

from ._static_cache import StaticFileCache
from ._staticfiles import StaticFilesModule

__all__ = ["StaticFileCache", "StaticFilesModule"]
