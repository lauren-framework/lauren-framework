"""Unit tests for :class:`lauren.StaticFilesModule`."""

from __future__ import annotations

import asyncio
import re
import tempfile
from pathlib import Path
from typing import Any

import pytest

from lauren import LaurenFactory, Response, module
from lauren._staticfiles import _Options, _serve_file
from lauren.types import Headers, Request
from lauren.static_files import StaticFilesModule
from lauren.decorators import MODULE_META


# ---------------------------------------------------------------------------
# for_root — return-value contract
# ---------------------------------------------------------------------------


def test_for_root_returns_a_class() -> None:
    d = Path(tempfile.mkdtemp())
    result = StaticFilesModule.for_root("/static", directory=d)
    assert isinstance(result, type)


def test_for_root_returns_module_class() -> None:
    d = Path(tempfile.mkdtemp())
    result = StaticFilesModule.for_root("/static", directory=d)
    assert hasattr(result, MODULE_META)


def test_two_calls_produce_distinct_module_classes() -> None:
    d = Path(tempfile.mkdtemp())
    m1 = StaticFilesModule.for_root("/a", directory=d)
    m2 = StaticFilesModule.for_root("/b", directory=d)
    assert m1 is not m2


def test_different_directories_produce_distinct_classes() -> None:
    d1 = Path(tempfile.mkdtemp())
    d2 = Path(tempfile.mkdtemp())
    m1 = StaticFilesModule.for_root("/s", directory=d1)
    m2 = StaticFilesModule.for_root("/s", directory=d2)
    assert m1 is not m2


# ---------------------------------------------------------------------------
# Module can be built into a LaurenApp (no errors at startup)
# ---------------------------------------------------------------------------


def test_module_compiles_successfully(tmp_path: Path) -> None:
    (tmp_path / "index.html").write_bytes(b"<html/>")

    StaticMod = StaticFilesModule.for_root("/static", directory=tmp_path)

    @module(imports=[StaticMod])
    class _App:
        pass

    app = LaurenFactory.create(_App)
    assert app is not None


def test_multiple_mounts_compile_successfully(tmp_path: Path) -> None:
    pub = tmp_path / "pub"
    pub.mkdir()
    assets = tmp_path / "assets"
    assets.mkdir()
    (pub / "index.html").write_bytes(b"<html/>")
    (assets / "logo.png").write_bytes(b"\xff\xd8")

    @module(
        imports=[
            StaticFilesModule.for_root("/public", directory=pub),
            StaticFilesModule.for_root("/assets", directory=assets),
        ]
    )
    class _App:
        pass

    app = LaurenFactory.create(_App)
    assert app is not None


# ---------------------------------------------------------------------------
# _serve_file helper (internal — tests the core logic directly)
# ---------------------------------------------------------------------------


def _serve(root: Path, relative: str, *, headers: dict[str, str] | None = None, **options: Any) -> Response:
    request = Request(
        method="GET",
        path=f"/static/{relative}",
        headers=Headers([(k, v) for k, v in (headers or {}).items()]),
    )
    return asyncio.run(_serve_file(_Options(base=root.resolve(), **options), relative, request))


def _body(response: Response) -> bytes:
    async def read() -> bytes:
        assert response.stream_body is not None
        return b"".join([chunk async for chunk in response.stream_body])

    return asyncio.run(read())


def test_serve_file_200(tmp_path: Path) -> None:
    (tmp_path / "hello.txt").write_bytes(b"hello")
    resp = _serve(tmp_path, "hello.txt")
    assert resp.status == 200
    assert _body(resp) == b"hello"
    assert resp.headers.get("content-length") == "5"


def test_serve_file_404_missing(tmp_path: Path) -> None:
    resp = _serve(tmp_path, "nope.txt")
    assert resp.status == 404


def test_serve_file_403_traversal(tmp_path: Path) -> None:
    secret = tmp_path.parent / "secret.txt"
    secret.write_bytes(b"TOP SECRET")
    static_dir = tmp_path / "static"
    static_dir.mkdir()
    resp = _serve(static_dir, "../secret.txt")
    assert resp.status == 403


@pytest.mark.parametrize("relative", ["..\\secret.txt", "sub\\..\\..\\secret.txt"])
def test_serve_file_403_backslash_traversal(tmp_path: Path, relative: str) -> None:
    (tmp_path / "secret.txt").write_bytes(b"TOP SECRET")
    static_dir = tmp_path / "static"
    (static_dir / "sub").mkdir(parents=True)
    assert _serve(static_dir, relative).status == 403


def test_serve_file_rejects_a_nul_byte(tmp_path: Path) -> None:
    (tmp_path / "a.txt").write_bytes(b"x")
    assert _serve(tmp_path, "a.txt\x00.png").status == 404


def test_serve_file_etag_present(tmp_path: Path) -> None:
    (tmp_path / "f.txt").write_bytes(b"data")
    resp = _serve(tmp_path, "f.txt")
    etag = resp.headers.get("etag", "")
    assert etag.startswith('"') and etag.endswith('"')
    assert resp.headers.get("last-modified", "").endswith("GMT")


def test_serve_file_etag_comes_from_stat_not_content(tmp_path: Path) -> None:
    # The old ETag was an MD5 of the whole file, read on every request.
    (tmp_path / "f.txt").write_bytes(b"data")
    first = _serve(tmp_path, "f.txt").headers.get("etag")
    (tmp_path / "f.txt").write_bytes(b"other-data")
    assert _serve(tmp_path, "f.txt").headers.get("etag") != first


def test_serve_file_cache_control(tmp_path: Path) -> None:
    (tmp_path / "f.txt").write_bytes(b"x")
    resp = _serve(tmp_path, "f.txt", max_age=3600)
    assert resp.headers.get("cache-control") == "public, max-age=3600"


def test_serve_file_no_cache_when_zero(tmp_path: Path) -> None:
    (tmp_path / "f.txt").write_bytes(b"x")
    resp = _serve(tmp_path, "f.txt", max_age=0)
    assert resp.headers.get("cache-control", "") == ""


def test_serve_file_immutable_pattern(tmp_path: Path) -> None:
    (tmp_path / "app.3f9a1c2b.js").write_bytes(b"x")
    (tmp_path / "plain.js").write_bytes(b"x")
    pattern = re.compile(r"\.[0-9a-f]{8,}\.")
    hashed = _serve(tmp_path, "app.3f9a1c2b.js", immutable=pattern, max_age=0)
    plain = _serve(tmp_path, "plain.js", immutable=pattern, max_age=60)
    assert hashed.headers.get("cache-control") == "public, max-age=31536000, immutable"
    assert plain.headers.get("cache-control") == "public, max-age=60"


def test_serve_file_index_html_fallback(tmp_path: Path) -> None:
    (tmp_path / "index.html").write_bytes(b"<html/>")
    resp = _serve(tmp_path, "")
    assert resp.status == 200
    assert _body(resp) == b"<html/>"


def test_serve_file_no_index_when_disabled(tmp_path: Path) -> None:
    (tmp_path / "index.html").write_bytes(b"<html/>")
    assert _serve(tmp_path, "", index=None).status == 404


def test_serve_file_content_type_css(tmp_path: Path) -> None:
    (tmp_path / "app.css").write_bytes(b"body{}")
    resp = _serve(tmp_path, "app.css")
    assert resp.headers.get("content-type") == "text/css; charset=utf-8"


def test_serve_file_unknown_type_octet_stream(tmp_path: Path) -> None:
    (tmp_path / "data.xyzzy").write_bytes(b"\xff")
    resp = _serve(tmp_path, "data.xyzzy")
    assert resp.headers.get("content-type") == "application/octet-stream"


@pytest.mark.parametrize(
    "name,expected",
    [
        ("a.html", "text/html; charset=utf-8"),
        ("a.js", "charset=utf-8"),
        ("a.json", "application/json; charset=utf-8"),
        ("a.svg", "image/svg+xml; charset=utf-8"),
        ("a.png", "image/png"),
    ],
)
def test_content_type_adds_charset_for_text_like_types(name: str, expected: str) -> None:
    from lauren._staticfiles import _content_type

    assert expected in _content_type(name)


# ---------------------------------------------------------------------------
# Header parsing helpers
# ---------------------------------------------------------------------------


@pytest.mark.parametrize(
    "header,expected",
    [
        (None, set()),
        ("", set()),
        ("gzip", {"gzip"}),
        ("gzip, br;q=0.8, deflate", {"gzip", "br", "deflate"}),
        ("br;q=0, gzip", {"gzip"}),
        ("x-gzip", {"gzip"}),
        ("GZIP", {"gzip"}),
        ("br;q=oops", set()),
        ("*", {"*", "br", "gzip", "zstd"}),
        ("gzip;q=0, *", {"*", "br", "zstd"}),
        ("*, x-gzip;q=0", {"*", "br", "zstd"}),
        ("*;q=0, br", {"br"}),
    ],
)
def test_accepted_encodings(header: str | None, expected: set[str]) -> None:
    from lauren._staticfiles import _accepted_encodings

    assert _accepted_encodings(header) == expected


@pytest.mark.parametrize(
    "header,expected",
    [
        (None, False),
        ("*/*", False),
        ("application/json", False),
        ("text/html", True),
        ("text/html,application/xhtml+xml;q=0.9,*/*;q=0.8", True),
        ("application/json, text/html;q=0.5", True),
        ("text/html;q=0", False),
        ("text/html;q=bad", False),
        ("TEXT/HTML", True),
    ],
)
def test_wants_html(header: str | None, expected: bool) -> None:
    from lauren._staticfiles import _wants_html

    assert _wants_html(header) is expected


# ---------------------------------------------------------------------------
# Dotfile policy (D03 §5.2)
# ---------------------------------------------------------------------------


@pytest.mark.parametrize(
    "relative,allow_well_known,hidden",
    [
        (".env", True, True),
        (".git/config", True, True),
        ("a/.hidden/b.txt", True, True),
        ("a/b/.DS_Store", True, True),
        (".well-known/security.txt", True, False),
        (".well-known/acme-challenge/token", True, False),
        (".well-known/.secret", True, True),
        (".well-known/security.txt", False, True),
        ("a/../.env", True, True),
        ("./.env", True, True),
        ("a\\.env", True, True),
        ("app.css", True, False),
        ("sub/page.html", True, False),
        ("file.with.dots.txt", True, False),
        ("../secret.txt", True, False),
    ],
)
def test_is_hidden(relative: str, allow_well_known: bool, hidden: bool) -> None:
    from lauren._staticfiles import _is_hidden

    assert _is_hidden(relative, allow_well_known=allow_well_known) is hidden


def test_serve_file_hides_dotfiles_by_default(tmp_path: Path) -> None:
    (tmp_path / ".env").write_bytes(b"SECRET")
    resp = _serve(tmp_path, ".env")
    assert resp.status == 404
    assert resp.body == b""


def test_serve_file_allow_policy_serves_dotfiles(tmp_path: Path) -> None:
    (tmp_path / ".env").write_bytes(b"SECRET")
    resp = _serve(tmp_path, ".env", dotfiles="allow")
    assert resp.status == 200


def test_serve_file_traversal_is_still_403_under_every_policy(tmp_path: Path) -> None:
    (tmp_path / "secret.txt").write_bytes(b"TOP SECRET")
    static_dir = tmp_path / "static"
    static_dir.mkdir()
    for policy in ("deny", "allow_well_known", "allow"):
        resp = _serve(static_dir, "../secret.txt", dotfiles=policy)
        assert resp.status == 403


def test_serve_file_judges_the_resolved_path(tmp_path: Path) -> None:
    static_dir = tmp_path / "static"
    static_dir.mkdir()
    (static_dir / ".env").write_bytes(b"SECRET")
    resp = _serve(static_dir, "../static/.env")
    assert resp.status == 404
    assert resp.body == b""


# ---------------------------------------------------------------------------
# Symlinks, directory index, precompressed siblings
# ---------------------------------------------------------------------------


def _symlink(link: Path, target: Path) -> None:
    try:
        link.symlink_to(target, target_is_directory=target.is_dir())
    except (OSError, NotImplementedError):
        pytest.skip("symlinks are not available on this platform")


def test_symlink_inside_the_tree_is_followed_by_default(tmp_path: Path) -> None:
    (tmp_path / "real.txt").write_bytes(b"real")
    _symlink(tmp_path / "alias.txt", tmp_path / "real.txt")
    assert _serve(tmp_path, "alias.txt").status == 200


def test_symlink_inside_the_tree_is_refused_when_not_followed(tmp_path: Path) -> None:
    (tmp_path / "real.txt").write_bytes(b"real")
    _symlink(tmp_path / "alias.txt", tmp_path / "real.txt")
    assert _serve(tmp_path, "alias.txt", follow_symlinks=False).status == 404
    assert _serve(tmp_path, "real.txt", follow_symlinks=False).status == 200


def test_symlink_out_of_the_tree_is_forbidden(tmp_path: Path) -> None:
    outside = tmp_path / "outside.txt"
    outside.write_bytes(b"secret")
    root = tmp_path / "root"
    root.mkdir()
    _symlink(root / "leak.txt", outside)
    assert _serve(root, "leak.txt").status == 403


def test_directory_serves_its_index(tmp_path: Path) -> None:
    (tmp_path / "docs").mkdir()
    (tmp_path / "docs" / "index.html").write_bytes(b"<h1>docs</h1>")
    request_path = "/static/docs/"
    request = Request(method="GET", path=request_path, headers=Headers([]))
    resp = asyncio.run(_serve_file(_Options(base=tmp_path.resolve()), "docs/", request))
    assert resp.status == 200
    assert _body(resp) == b"<h1>docs</h1>"


def test_directory_without_trailing_slash_redirects(tmp_path: Path) -> None:
    (tmp_path / "docs").mkdir()
    (tmp_path / "docs" / "index.html").write_bytes(b"<h1>docs</h1>")
    request = Request(
        method="GET", path="/static/docs", headers=Headers([]), raw_query_string=b"v=1", root_path="/api"
    )
    resp = asyncio.run(_serve_file(_Options(base=tmp_path.resolve()), "docs", request))
    assert resp.status == 308
    assert resp.headers.get("location") == "/api/static/docs/?v=1"


def test_directory_without_index_is_404(tmp_path: Path) -> None:
    (tmp_path / "docs").mkdir()
    assert _serve(tmp_path, "docs/").status == 404


def test_precompressed_sibling_is_selected_by_accept_encoding(tmp_path: Path) -> None:
    (tmp_path / "app.js").write_bytes(b"plain")
    (tmp_path / "app.js.br").write_bytes(b"BR")
    (tmp_path / "app.js.gz").write_bytes(b"GZ")
    options = {"precompressed": ("br", "gzip")}
    brotli = _serve(tmp_path, "app.js", headers={"accept-encoding": "gzip, br"}, **options)
    gzipped = _serve(tmp_path, "app.js", headers={"accept-encoding": "gzip"}, **options)
    plain = _serve(tmp_path, "app.js", headers={"accept-encoding": "identity"}, **options)
    assert (brotli.headers.get("content-encoding"), _body(brotli)) == ("br", b"BR")
    assert (gzipped.headers.get("content-encoding"), _body(gzipped)) == ("gzip", b"GZ")
    assert (plain.headers.get("content-encoding"), _body(plain)) == (None, b"plain")
    assert all(r.headers.get("vary") == "Accept-Encoding" for r in (brotli, gzipped, plain))
    assert "javascript" in brotli.headers.get("content-type", "")


def test_precompressed_variant_without_an_original_is_ignored(tmp_path: Path) -> None:
    (tmp_path / "ghost.js.br").write_bytes(b"BR")
    assert (
        _serve(tmp_path, "ghost.js", headers={"accept-encoding": "br"}, precompressed=("br",)).status == 404
    )


def test_precompressed_symlink_out_of_the_tree_is_not_served(tmp_path: Path) -> None:
    outside = tmp_path / "outside.br"
    outside.write_bytes(b"BR")
    root = tmp_path / "root"
    root.mkdir()
    (root / "app.js").write_bytes(b"plain")
    _symlink(root / "app.js.br", outside)
    resp = _serve(root, "app.js", headers={"accept-encoding": "br"}, precompressed=("br",))
    assert resp.headers.get("content-encoding") is None
    assert _body(resp) == b"plain"


def test_spa_fallback_serves_the_shell_only_for_html_requests(tmp_path: Path) -> None:
    (tmp_path / "index.html").write_bytes(b"<app/>")
    html = _serve(tmp_path, "deep/route", headers={"accept": "text/html"}, spa_fallback="index.html")
    api = _serve(tmp_path, "deep/route", headers={"accept": "application/json"}, spa_fallback="index.html")
    assert html.status == 200 and _body(html) == b"<app/>"
    assert html.headers.get("cache-control") == "no-cache"
    assert api.status == 404


def test_spa_fallback_does_not_hide_a_traversal_403(tmp_path: Path) -> None:
    static_dir = tmp_path / "static"
    static_dir.mkdir()
    (static_dir / "index.html").write_bytes(b"<app/>")
    resp = _serve(static_dir, "../x", headers={"accept": "text/html"}, spa_fallback="index.html")
    assert resp.status == 403
