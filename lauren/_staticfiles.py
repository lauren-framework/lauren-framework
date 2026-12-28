"""Static file serving for lauren applications — NestJS-inspired module API.

:class:`StaticFilesModule` mirrors NestJS's ``ServeStaticModule``: a call to
:meth:`StaticFilesModule.for_root` returns a fully configured ``@module``
class that can be imported like any other feature module.

Usage::

    from lauren import LaurenFactory, module
    from lauren.static_files import StaticFilesModule

    @module(
        imports=[
            StaticFilesModule.for_root("/static", directory="./public"),
        ],
        controllers=[...],
    )
    class AppModule:
        pass

    app = LaurenFactory.create(AppModule)

Requests whose path starts with the configured prefix are handled by a
generated controller and served directly from the filesystem.  All other
requests pass through to the normal router.

Delivery
--------
Files are streamed (never read whole into memory) through
:class:`~lauren.http_caching.FileResponse`: ``Content-Length``, a stat-based
``ETag`` and ``Last-Modified``, ``Accept-Ranges: bytes``, ``304`` for
``If-None-Match`` (weak comparison and ``*`` included) and
``If-Modified-Since``, and ``206`` / ``416`` for ``Range``. The filesystem is
touched in a worker thread, once per request.  ``text/*``, JavaScript, JSON and
SVG files are sent with ``charset=utf-8``.  A directory request serves its
``index`` file (``/docs`` redirects to ``/docs/`` first); ``spa_fallback`` serves
one file for unknown paths a browser asks for as ``text/html``; ``precompressed``
serves ``app.js.br`` / ``app.js.gz`` siblings by ``Accept-Encoding``;
``immutable`` marks fingerprinted names as cacheable for a year.  A compressed file
requested by its own name (``app.js.gz``) is a download of type ``application/gzip``;
``.svgz`` is an SVG image sent with ``Content-Encoding: gzip``.

Security
--------
Path traversal is blocked: the resolved file path must remain inside the
configured directory.  Paths that escape (``../../`` tricks) receive a 403.
A NUL byte or a backslash-separated detour is judged like its ``/`` form.
Missing files return a plain 404 with an empty body.  ``follow_symlinks=False``
also refuses a symlink *inside* the tree.

Dotfiles are not served by default: a request whose path has *any* segment
starting with ``.`` (``/.env``, ``/.git/config``, ``/a/.hidden/b.txt``) gets
the same empty 404 as a missing file, so existence is not revealed. The
policy is checked on the request path and again on the resolved path, so
``..`` detours and symlinks into dot-directories are covered, also for the
``precompressed`` variant of a file.  The
``dotfiles=`` option of :meth:`StaticFilesModule.for_root` selects the policy:
``"allow_well_known"`` (default) still serves ``/.well-known/**`` (RFC 8615),
``"deny"`` blocks it too, and ``"allow"`` serves every dotfile.

Caching
-------
A ``Cache-Control: public, max-age=<max_age>`` header (default one hour) is
attached to every served file; ``max_age=0`` omits it.  Clients that echo the
``ETag`` or ``Last-Modified`` back receive a 304 Not Modified without the body.
"""

from __future__ import annotations

import logging
import mimetypes
import os
import posixpath
import re
import stat as stat_module
import time
from dataclasses import dataclass
from pathlib import Path as _FSPath
from typing import Any, Literal
from urllib.parse import quote

from ._http._encoding import accepted_codings
from ._http._file import FileResponse
from ._modules.configurable import ConfigurableModule, ModuleParts
from ._static_cache import FileStore, Identity, StaticFileCache, StoredFile, identity, read_small_file
from ._urls._url import PATH_SAFE, same_site_location
from .decorators import controller, get, module
from .exceptions import StartupError
from .extractors import Path as PathParam
from .types import Headers, Request, Response
from .versioning import VERSION_NEUTRAL, version


DotfilesPolicy = Literal["deny", "allow_well_known", "allow"]

_DOTFILES_POLICIES: frozenset[str] = frozenset({"deny", "allow_well_known", "allow"})

#: ``precompressed`` encodings and the file suffix of their variant.
_ENCODING_SUFFIX: dict[str, str] = {"br": ".br", "gzip": ".gz", "zstd": ".zst"}

#: Media types sent with ``charset=utf-8`` besides ``text/*``.
_CHARSET_TYPES: frozenset[str] = frozenset(
    {"application/javascript", "application/json", "application/xml", "image/svg+xml"}
)

#: What a compressed file is when it is asked for by its own name. The keys are the codings of ``mimetypes``.
_COMPRESSED_TYPES: dict[str, str] = {
    "br": "application/x-brotli",
    "bzip2": "application/x-bzip2",
    "compress": "application/x-compress",
    "gzip": "application/gzip",
    "xz": "application/x-xz",
}

#: ``Cache-Control`` lifetime of a fingerprinted (``immutable=``) asset: one year.
_IMMUTABLE_MAX_AGE = 31_536_000


def _is_hidden(relative: str, *, allow_well_known: bool) -> bool:
    """Return whether *relative* names a dotfile path the policy must hide.

    Applied twice: to the normalized URL path before the filesystem is
    touched, and to the resolved path relative to the served root, which is
    what actually decides. A request path that escapes the root (``../x``)
    passes the first check and is judged after resolution — it either lands
    outside the root (403) or back inside it, where its real segments count.
    """
    segments = posixpath.normpath(relative.replace("\\", "/")).split("/")
    if segments[0] == "..":
        return False
    if allow_well_known and segments[0] == ".well-known":
        segments = segments[1:]
    return any(segment.startswith(".") for segment in segments)


@dataclass(frozen=True, slots=True)
class _Options:
    """The immutable configuration of one mounted static tree."""

    base: _FSPath
    max_age: int = 3600
    dotfiles: DotfilesPolicy = "allow_well_known"
    index: str | None = "index.html"
    spa_fallback: str | None = None
    precompressed: tuple[str, ...] = ()
    immutable: re.Pattern[str] | None = None
    follow_symlinks: bool = True
    #: The URL prefix the tree is mounted at (``"/"`` for the root).
    prefix: str = "/"
    cache: StaticFileCache | None = None


@dataclass(frozen=True, slots=True)
class _Hit:
    """A file to serve: its path, its ``stat`` and the ``Content-Encoding`` of a precompressed variant or ``.svgz``."""

    path: str
    stat: os.stat_result
    media_path: str
    encoding: str | None = None


@dataclass(frozen=True, slots=True)
class _Redirect:
    """A directory requested without its trailing slash."""


def _accepted_encodings(header: str | None) -> frozenset[str]:
    """The content-codings a client accepts; ``*`` stands for every one we serve that it does not name."""
    if not header:
        return frozenset()
    weights = accepted_codings((header,))
    accepted = {coding for coding, weight in weights.items() if coding and weight > 0}
    if "*" in accepted:
        accepted.update(coding for coding in _ENCODING_SUFFIX if weights.get(coding, 1.0) > 0)
    return frozenset(accepted - {"x-gzip"})


def _wants_html(header: str | None) -> bool:
    """Whether an ``Accept`` header asks for ``text/html`` explicitly (``*/*`` does not count)."""
    if not header:
        return False
    for part in header.split(","):
        media, _, params = part.partition(";")
        if media.strip().lower() != "text/html":
            continue
        quality = 1.0
        for param in params.split(";"):
            name, _, value = param.partition("=")
            if name.strip().lower() == "q":
                try:
                    quality = float(value)
                except ValueError:
                    quality = 0.0
        if quality > 0:
            return True
    return False


def _inside(base: _FSPath, path: _FSPath) -> _FSPath | None:
    try:
        return path.relative_to(base)
    except ValueError:
        return None


def _variant(opts: _Options, resolved: _FSPath, encoding: str) -> tuple[_FSPath, os.stat_result] | None:
    """The precompressed sibling of *resolved* for *encoding* (``app.js.br``), if a regular file inside the tree."""
    sibling = resolved.with_name(resolved.name + _ENCODING_SUFFIX[encoding])
    try:
        inside = _inside(opts.base, sibling.resolve())
        if inside is None:
            return None
        if opts.dotfiles != "allow" and _is_hidden(
            inside.as_posix(), allow_well_known=opts.dotfiles == "allow_well_known"
        ):
            return None
        if not opts.follow_symlinks and sibling.is_symlink():
            return None
        info = sibling.stat()
    except OSError:
        return None
    return (sibling, info) if stat_module.S_ISREG(info.st_mode) else None


def _lookup(
    opts: _Options, relative: str, accepted: frozenset[str], *, directory_slash: bool, subpath: bool = False
) -> _Hit | _Redirect | int:
    """Resolve *relative* inside the served tree (blocking filesystem work, run in a thread).

    Returns the :class:`_Hit` to serve, a :class:`_Redirect` for a directory
    spelled without its trailing slash, or a status code: ``403`` when the
    path escapes the root, ``404`` for everything else that cannot be served
    (missing, a dotfile the policy hides, a refused symlink, a directory
    without an index).
    """
    relative = relative.replace("\\", "/")
    if "\x00" in relative:
        return 404
    relative = relative.lstrip("/")
    base = opts.base
    allow_well_known = opts.dotfiles == "allow_well_known"
    check_dots = opts.dotfiles != "allow"
    if check_dots and relative and _is_hidden(relative, allow_well_known=allow_well_known):
        return 404
    try:
        candidate = base / relative
        resolved = candidate.resolve()
    except (ValueError, OSError):
        return 404
    inside = _inside(base, resolved)
    if inside is None:
        return 403
    # Judge the path that will actually be read: ``/../public/.env`` or a
    # symlink into a dot-directory must not get past the policy.
    if check_dots and inside.parts and _is_hidden(inside.as_posix(), allow_well_known=allow_well_known):
        return 404
    if not opts.follow_symlinks and os.path.normcase(os.path.normpath(candidate)) != os.path.normcase(
        str(resolved)
    ):
        return 404
    try:
        info = resolved.stat()
    except OSError:
        return 404
    if stat_module.S_ISDIR(info.st_mode):
        if subpath or opts.index is None:
            return 404
        found = _lookup(
            opts,
            (inside / opts.index).as_posix() if inside.parts else opts.index,
            accepted,
            directory_slash=True,
            subpath=True,
        )
        if isinstance(found, _Hit) and relative and not directory_slash:
            return _Redirect()
        return found
    if not stat_module.S_ISREG(info.st_mode):
        return 404
    if _is_svgz(resolved.name):
        return _Hit(str(resolved), info, str(resolved), "gzip")
    if opts.precompressed and accepted:
        for encoding in opts.precompressed:
            if encoding in accepted:
                variant = _variant(opts, resolved, encoding)
                if variant is not None:
                    return _Hit(str(variant[0]), variant[1], str(resolved), encoding)
    return _Hit(str(resolved), info, str(resolved))


def _is_svgz(path: str) -> bool:
    return path.lower().endswith(".svgz")


def _content_type(path: str) -> str:
    """The media type of ``path``, which for ``app.js.gz`` is that of a gzip file and not of a script.

    Whoever asks for such a file by name wants it as it is, so it gets no
    ``Content-Encoding`` that a browser would undo. ``.svgz`` is the exception:
    it is an image, and browsers show it only with ``Content-Encoding: gzip``.
    """
    guessed, coding = mimetypes.guess_type(path)
    if _is_svgz(path):
        guessed = "image/svg+xml"
    elif coding is not None:
        guessed = _COMPRESSED_TYPES.get(coding)
    guessed = guessed or "application/octet-stream"
    if guessed.startswith("text/") or guessed in _CHARSET_TYPES:
        return f"{guessed}; charset=utf-8"
    return guessed


def _cache_control(opts: _Options, relative: str) -> str | None:
    if opts.immutable is not None and opts.immutable.search(relative):
        return f"public, max-age={_IMMUTABLE_MAX_AGE}, immutable"
    if opts.max_age > 0:
        return f"public, max-age={opts.max_age}"
    return None


def _redirect_to_directory(request: Request) -> Response:
    path = quote(request.root_path.rstrip("/") + request.path + "/", safe=PATH_SAFE)
    location = same_site_location(path, request._raw_query_string)
    return Response(b"", status=308, headers=Headers([("location", location)]))


async def _serve_file(
    opts: _Options, relative: str, request: Request, store: FileStore | None = None
) -> Response:
    """Resolve *relative* inside the served tree and return the appropriate response.

    Returns a streaming :class:`~lauren.http_caching.FileResponse` (the
    dispatcher then answers ``304`` / ``206`` / ``416`` from the request's
    conditional and range headers), ``308`` for a directory without its
    trailing slash, ``403`` on path traversal, or ``404`` for missing files
    and for dotfile paths the *dotfiles* policy hides.
    """
    request_headers = request.headers
    accepted = (
        _accepted_encodings(request_headers.get("accept-encoding")) if opts.precompressed else frozenset()
    )
    slash = request.path.endswith("/")
    found = await _find(opts, store, relative, accepted, directory_slash=slash)
    if found == 404 and opts.spa_fallback and _wants_html(request_headers.get("accept")):
        found = await _find(opts, store, opts.spa_fallback, accepted, directory_slash=True, fallback=True)
    if isinstance(found, _Redirect):
        return _redirect_to_directory(request)
    if isinstance(found, int):
        return Response(b"", status=found)
    return found


async def _find(
    opts: _Options,
    store: FileStore | None,
    relative: str,
    accepted: frozenset[str],
    *,
    directory_slash: bool,
    fallback: bool = False,
) -> FileResponse | _Redirect | int:
    """:func:`_lookup` in a worker thread, or a response from ``store`` without one."""
    import anyio

    def look() -> _Hit | _Redirect | int:
        return _lookup(opts, relative, accepted, directory_slash=directory_slash, subpath=fallback)

    if store is None:
        found = await anyio.to_thread.run_sync(look)
        return _file_response(opts, found, relative, fallback) if isinstance(found, _Hit) else found

    accepted = accepted.intersection(opts.precompressed)  # other codings make no difference
    key = (relative, accepted, directory_slash, fallback)
    cached = store.fresh(key)
    if cached is not None:
        return cached._clone()  # type: ignore[return-value]
    if opts.spa_fallback and not fallback and store.is_missing(relative.lstrip("/")):
        return 404

    def look_and_read() -> FileResponse | _Redirect | int:
        looked_at = time.monotonic()
        found = look()
        if not isinstance(found, _Hit):
            store.confirm(key, None, looked_at)
            if found == 404 and opts.spa_fallback and not fallback:
                missing = _first_missing(opts.base, relative.lstrip("/"))
                if missing is not None:
                    store.put_missing(missing, looked_at)
            return found
        current: Identity = (found.path, *identity(found.stat))
        response = store.confirm(key, current, looked_at)
        if response is not None:
            return response
        response = _file_response(opts, found, relative, fallback)
        content, keep = store.content(current), True
        if content is None:
            read = read_small_file(found.path, found.stat, store.options.max_file_size)
            if read is None:
                return response
            content, keep = read
        response._hold(content, StoredFile(store, current, content) if keep else None)
        if keep and _is_plain(relative):
            store.put(key, response, content, current, looked_at, key_size=len(relative) * 4)
        return response

    loaded = await anyio.to_thread.run_sync(look_and_read)
    return loaded._clone() if isinstance(loaded, FileResponse) else loaded  # type: ignore[return-value]


def _is_plain(relative: str) -> bool:
    """Whether a path is written the usual way. Anyone can make up others, such as ``a//b`` or ``x/../a/b``."""
    return not (
        relative.startswith(("/", "./"))
        or "//" in relative
        or "/./" in relative
        or relative.endswith("/.")
        or ".." in relative.split("/")
        or "\\" in relative
    )


def _first_missing(base: _FSPath, relative: str) -> str | None:
    """The start of ``relative`` up to the first name that does not exist, if everything below it is a 404 too."""
    if not _is_plain(relative) or "\x00" in relative:
        return None
    names = relative.split("/")
    path = base
    for count, name in enumerate(names, 1):
        parent, path = path, path / name
        try:
            os.lstat(path)
        except (FileNotFoundError, NotADirectoryError):
            # Below a symlink that leaves the tree, the answer is a 403.
            return "/".join(names[:count]) if _inside(base, parent.resolve()) is not None else None
        except OSError:
            return None
    return None


def _file_response(opts: _Options, found: _Hit, relative: str, fallback: bool) -> FileResponse:
    extra: list[tuple[str, str]] = []
    if found.encoding is not None:
        extra.append(("content-encoding", found.encoding))
    if opts.precompressed:
        extra.append(("vary", "Accept-Encoding"))
    # The fallback shell names fingerprinted assets: it must be revalidated, not cached for max_age.
    cache = "no-cache" if fallback else _cache_control(opts, relative.lstrip("/"))
    if cache is not None:
        extra.append(("cache-control", cache))
    return FileResponse.from_stat(
        found.path, found.stat, media_type=_content_type(found.media_path), headers=Headers(extra)
    )


def _warn(message: str) -> None:
    logging.getLogger("lauren").warning(message)


def _option_error(option: str, message: str, **detail: Any) -> StartupError:
    return StartupError(
        f"StaticFilesModule.for_root({option}=...): {message}",
        detail={"reason": "invalid_static_option", "option": option, **detail},
    )


def _static_controller(opts: _Options) -> type:
    """The controller serving one configured tree: ``GET <prefix>/`` and ``GET <prefix>/{*filepath}``."""

    store = FileStore(opts.cache) if opts.cache is not None else None

    @version(VERSION_NEUTRAL)
    @controller(opts.prefix)
    class _StaticFilesController:
        @get("/", include_in_schema=False)
        async def serve_index(self, request: Request) -> Response:
            return await _serve_file(opts, "", request, store)

        @get("/{*filepath}", include_in_schema=False)
        async def serve_file(
            self,
            filepath: PathParam[str],  # type: ignore[type-arg]
            request: Request,  # type: ignore[arg-type]
        ) -> Response:
            return await _serve_file(opts, filepath, request, store)  # type: ignore[arg-type]

    return _StaticFilesController


@module()
class StaticFilesModule(ConfigurableModule[_Options]):
    """Factory for a static-file-serving feature module.

    A :class:`~lauren.ConfigurableModule` template: call :meth:`for_root` to
    obtain a configured ``@module`` class you can import into your application
    module (the template itself cannot be imported)::

        @module(imports=[StaticFilesModule.for_root("/assets", directory="dist")])
        class AppModule:
            pass

    Each distinct configuration is its own module, so several trees (``/static``
    and ``/assets``) coexist; the same configuration imported twice is one module.
    """

    # Configured trees must coexist, so there is no shared options provider; the
    # options are validated by ``for_root`` itself.
    provide_options = False
    validate_options = False

    @classmethod
    def module_parts(cls, options: _Options) -> ModuleParts:
        return ModuleParts(controllers=(_static_controller(options),))

    @classmethod
    def for_root(  # type: ignore[override]
        cls,
        path: str,
        *,
        directory: str | os.PathLike[str],
        max_age: int = 3600,
        dotfiles: DotfilesPolicy = "allow_well_known",
        immutable: str | re.Pattern[str] | None = None,
        index: str | None = "index.html",
        spa_fallback: str | None = None,
        precompressed: tuple[str, ...] | list[str] = (),
        follow_symlinks: bool = True,
        check_dir: bool | Literal["warn"] = "warn",
        cache: StaticFileCache | None = None,
    ) -> type:
        """Return a configured module that serves *directory* at *path*.

        Parameters
        ----------
        path:
            URL prefix to mount the static tree at (leading slash required).
            Example: ``"/static"`` maps ``/static/css/app.css`` →
            ``<directory>/css/app.css``.
        directory:
            Path to the directory whose contents will be served.  Resolved to
            an absolute path at call time.
        max_age:
            Seconds for ``Cache-Control: public, max-age=<max_age>``.
            Defaults to 3600 (one hour).  Pass ``0`` to omit caching headers.
        dotfiles:
            What to do with paths that have a segment starting with ``.``:
            ``"allow_well_known"`` (default) serves ``/.well-known/**`` and
            answers 404 for every other dotfile path; ``"deny"`` answers 404
            for all of them; ``"allow"`` serves them like any other file.
        immutable:
            A regular expression (``str`` or compiled) searched in the
            requested path; matching files (``app.3f9a1c2b.js``) are sent with
            ``Cache-Control: public, max-age=31536000, immutable``.
        index:
            The file a directory request serves (``/``, ``/docs/``);
            ``None`` serves no directory index.
        spa_fallback:
            A file (``"index.html"``) served instead of a 404 for a ``GET`` /
            ``HEAD`` whose ``Accept`` header asks for ``text/html`` — the
            history-API routes of a single-page app. Off by default.
        precompressed:
            Content-codings (``"br"``, ``"gzip"``, ``"zstd"``, in preference
            order) to serve from ``<file>.br`` / ``.gz`` / ``.zst`` siblings
            when the client accepts them; the response says
            ``Content-Encoding`` and ``Vary: Accept-Encoding``.
        follow_symlinks:
            ``False`` also refuses a symlink *inside* the tree (a link out of
            it is always a 403). Defaults to ``True``, the long-standing
            behaviour.
        check_dir:
            ``True`` fails (``StartupError``, ``reason="static_dir_missing"``)
            when *directory* is not a directory (or *spa_fallback* is not a
            file in it); ``"warn"`` (default) logs a warning instead; ``False``
            skips the checks.
        cache:
            A :class:`~lauren.static_files.StaticFileCache` keeps small files in
            memory. A changed file is then served as it was for up to its
            ``check_interval`` (one second by default). Off by default.

        Returns
        -------
        type
            A ``@module``-decorated class suitable for
            ``@module(imports=[...])``.
        """
        if dotfiles not in _DOTFILES_POLICIES:
            raise ValueError(
                f"StaticFilesModule.for_root(dotfiles={dotfiles!r}) is not a valid policy; "
                'use "allow_well_known" (default), "deny" or "allow"'
            )
        if check_dir not in (True, False, "warn"):
            raise _option_error("check_dir", f"expected True, False or 'warn', got {check_dir!r}")
        if cache is not None and not isinstance(cache, StaticFileCache):
            raise _option_error("cache", f"expected a StaticFileCache, got {type(cache).__name__}")
        if index is not None and (not isinstance(index, str) or not index or "/" in index or "\\" in index):
            raise _option_error("index", f"expected a file name without a path, got {index!r}")
        pattern: re.Pattern[str] | None = None
        if immutable is not None:
            try:
                pattern = re.compile(immutable) if isinstance(immutable, str) else immutable
            except re.error as exc:
                raise _option_error("immutable", f"not a valid regular expression: {exc}") from exc
            if not isinstance(pattern, re.Pattern):
                raise _option_error("immutable", f"expected a regular expression, got {immutable!r}")
        encodings = (precompressed,) if isinstance(precompressed, str) else tuple(precompressed)
        unknown = [name for name in encodings if name not in _ENCODING_SUFFIX]
        if unknown:
            raise _option_error(
                "precompressed", f"unknown encoding {unknown[0]!r}; use {', '.join(sorted(_ENCODING_SUFFIX))}"
            )
        _base = _FSPath(directory).resolve()
        _prefix = path.rstrip("/") or "/"

        if check_dir:
            problems: list[tuple[str, str]] = []
            if not _base.is_dir():
                problems.append(("static_dir_missing", f"static directory {str(_base)!r} does not exist"))
            elif spa_fallback is not None and not (_base / spa_fallback).is_file():
                problems.append(
                    (
                        "static_fallback_missing",
                        f"spa_fallback {spa_fallback!r} is not a file in {str(_base)!r}",
                    )
                )
            for reason, message in problems:
                if check_dir is True:
                    raise StartupError(
                        f"StaticFilesModule.for_root({_prefix!r}): {message}",
                        detail={"reason": reason, "directory": str(_base), "path": _prefix},
                    )
                _warn(f"StaticFilesModule.for_root({_prefix!r}): {message}; every request will be a 404")
        if dotfiles == "allow" and _base.is_dir():
            hidden = sorted(entry.name for entry in _base.iterdir() if entry.name.startswith("."))
            if hidden:
                _warn(
                    f"StaticFilesModule.for_root({_prefix!r}, dotfiles='allow') serves dotfiles from "
                    f"{str(_base)!r}: {', '.join(hidden[:5])}{', ...' if len(hidden) > 5 else ''}"
                )

        opts = _Options(
            base=_base,
            max_age=max_age,
            dotfiles=dotfiles,
            index=index,
            spa_fallback=spa_fallback,
            precompressed=encodings,
            immutable=pattern,
            follow_symlinks=follow_symlinks,
            prefix=_prefix,
            cache=cache,
        )
        return cls.configure(opts)


__all__ = ["StaticFileCache", "StaticFilesModule"]
