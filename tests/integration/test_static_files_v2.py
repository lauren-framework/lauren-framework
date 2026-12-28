"""The static-file rewrite: validators, ranges, index, SPA fallback, precompressed siblings, startup checks."""

from __future__ import annotations

import gzip
import logging
import os
import re
from pathlib import Path
from typing import Any

import pytest

from lauren import LaurenFactory, StartupError, module
from lauren.static_files import StaticFilesModule
from lauren.testing import TestClient
from tests.byteranges import parse_byteranges
from tests.rawasgi import raw_get

JS = b"console.log('app');"


def _tree(root: Path) -> Path:
    site = root / "site"
    (site / "docs").mkdir(parents=True)
    (site / "empty").mkdir()
    (site / "index.html").write_bytes(b"<h1>home</h1>")
    (site / "docs" / "index.html").write_bytes(b"<h1>docs</h1>")
    (site / "app.js").write_bytes(JS)
    (site / "app.js.gz").write_bytes(gzip.compress(JS))
    (site / "app.js.br").write_bytes(b"BROTLI")
    (site / "app.3f9a1c2b.js").write_bytes(JS)
    (site / "style.css").write_bytes(b"body { margin: 0 }")
    (site / "data.json").write_bytes(b'{"a": 1}')
    (site / "logo.svg").write_bytes(b"<svg/>")
    (site / "photo.png").write_bytes(b"\x89PNG")
    (site / ".env").write_bytes(b"SECRET=1")
    return site


def _client(site: Path, prefix: str = "/static", **options: Any) -> TestClient:
    @module(imports=[StaticFilesModule.for_root(prefix, directory=site, **options)])
    class App:
        pass

    return TestClient(LaurenFactory.create(App))


# ---------------------------------------------------------------------------
# Validators and conditional GET
# ---------------------------------------------------------------------------


def test_files_carry_stat_validators_and_length(tmp_path: Path) -> None:
    response = _client(_tree(tmp_path)).get("/static/style.css")

    assert response.status_code == 200
    assert response.header("content-length") == str(len(b"body { margin: 0 }"))
    assert (response.header("etag") or "").startswith('"')
    assert (response.header("last-modified") or "").endswith(" GMT")
    assert response.header("accept-ranges") == "bytes"
    assert response.header("cache-control") == "public, max-age=3600"


@pytest.mark.parametrize("variant", ["{etag}", "W/{etag}", "*", '"nope", {etag}', 'W/{etag}, "x"'])
def test_if_none_match_forms_that_match_are_304(tmp_path: Path, variant: str) -> None:
    client = _client(_tree(tmp_path))
    etag = client.get("/static/style.css").header("etag") or ""

    response = client.get("/static/style.css", headers={"if-none-match": variant.format(etag=etag)})

    assert response.status_code == 304
    assert response.body == b""
    assert response.header("etag") == etag
    assert response.header("cache-control") == "public, max-age=3600"


@pytest.mark.parametrize("header", ['"nope"', 'W/"nope"', "garbage"])
def test_if_none_match_that_does_not_match_serves_the_file(tmp_path: Path, header: str) -> None:
    assert (
        _client(_tree(tmp_path)).get("/static/style.css", headers={"if-none-match": header}).status_code
        == 200
    )


def test_if_modified_since_is_honoured(tmp_path: Path) -> None:
    client = _client(_tree(tmp_path))
    stamp = client.get("/static/style.css").header("last-modified") or ""

    assert client.get("/static/style.css", headers={"if-modified-since": stamp}).status_code == 304
    assert (
        client.get(
            "/static/style.css", headers={"if-modified-since": "Sat, 01 Jan 2000 00:00:00 GMT"}
        ).status_code
        == 200
    )


def test_a_conditional_get_never_opens_the_file(tmp_path: Path, monkeypatch: pytest.MonkeyPatch) -> None:
    client = _client(_tree(tmp_path))
    etag = client.get("/static/app.js").header("etag") or ""

    def boom(*args: Any, **kwargs: Any) -> Any:
        raise AssertionError("opened")

    monkeypatch.setattr("lauren._http._file_body.open", boom, raising=False)
    assert client.get("/static/app.js", headers={"if-none-match": etag}).status_code == 304
    assert client.head("/static/app.js").status_code == 200


def test_serving_never_reads_the_whole_file_into_memory(
    tmp_path: Path, monkeypatch: pytest.MonkeyPatch
) -> None:
    client = _client(_tree(tmp_path))

    def boom(self: Path) -> bytes:
        raise AssertionError("read_bytes() reads the whole file")

    monkeypatch.setattr(Path, "read_bytes", boom)
    response = client.get("/static/app.js")
    assert response.status_code == 200 and response.body == JS


def test_head_answers_with_the_headers_only(tmp_path: Path) -> None:
    response = _client(_tree(tmp_path)).head("/static/app.js")
    assert response.status_code == 200 and response.body == b""
    assert response.header("content-length") == str(len(JS))


def test_content_type_carries_a_charset_for_text_like_files(tmp_path: Path) -> None:
    client = _client(_tree(tmp_path))
    assert client.get("/static/style.css").header("content-type") == "text/css; charset=utf-8"
    assert client.get("/static/index.html").header("content-type") == "text/html; charset=utf-8"
    assert client.get("/static/data.json").header("content-type") == "application/json; charset=utf-8"
    assert client.get("/static/logo.svg").header("content-type") == "image/svg+xml; charset=utf-8"
    assert "charset" in (client.get("/static/app.js").header("content-type") or "")
    assert client.get("/static/photo.png").header("content-type") == "image/png"


# ---------------------------------------------------------------------------
# Ranges
# ---------------------------------------------------------------------------


def test_range_requests_are_206_and_416(tmp_path: Path) -> None:
    client = _client(_tree(tmp_path))

    part = client.get("/static/app.js", headers={"range": "bytes=0-6"})
    assert part.status_code == 206 and part.body == JS[:7]
    assert part.header("content-range") == f"bytes 0-6/{len(JS)}"
    assert client.get("/static/app.js", headers={"range": "bytes=-3"}).body == JS[-3:]

    refused = client.get("/static/app.js", headers={"range": "bytes=999-"})
    assert refused.status_code == 416 and refused.header("content-range") == f"bytes */{len(JS)}"


def test_several_ranges_of_a_plain_and_of_a_precompressed_file(tmp_path: Path) -> None:
    site = _tree(tmp_path)
    content = bytes(range(256)) * 8
    (site / "big.js").write_bytes(content)
    (site / "big.js.gz").write_bytes(content[::-1])  # stands in for the compressed bytes
    client = _client(site, precompressed=("gzip",))
    several = {"range": "bytes=0-9,100-109"}

    plain = client.get("/static/big.js", headers=several)
    assert plain.status_code == 206 and plain.header("vary") == "Accept-Encoding"
    parts = parse_byteranges(plain.header("content-type") or "", plain.body)
    assert [data for _, data in parts] == [content[:10], content[100:110]]
    assert parts[0][0]["content-type"] == client.get("/static/big.js").header("content-type")

    # Content-Encoding would describe the multipart body as well: the whole file is sent instead.
    coded = client.get("/static/big.js", headers={**several, "accept-encoding": "gzip"})
    assert (coded.status_code, coded.header("content-encoding")) == (200, "gzip")
    assert coded.body == content[::-1]
    one = client.get("/static/big.js", headers={"range": "bytes=0-9", "accept-encoding": "gzip"})
    assert (one.status_code, one.header("content-encoding")) == (206, "gzip")


def test_if_range_guards_a_resumed_download(tmp_path: Path) -> None:
    client = _client(_tree(tmp_path))
    etag = client.get("/static/app.js").header("etag") or ""
    assert client.get("/static/app.js", headers={"range": "bytes=0-3", "if-range": etag}).status_code == 206
    full = client.get("/static/app.js", headers={"range": "bytes=0-3", "if-range": '"changed"'})
    assert full.status_code == 200 and full.body == JS


# ---------------------------------------------------------------------------
# Directory index
# ---------------------------------------------------------------------------


def test_a_directory_serves_its_index_file(tmp_path: Path) -> None:
    client = _client(_tree(tmp_path))
    assert client.get("/static/docs/").body == b"<h1>docs</h1>"
    assert client.get("/static/").body == b"<h1>home</h1>"
    assert client.get("/static").body == b"<h1>home</h1>"


def test_a_directory_without_a_trailing_slash_redirects(tmp_path: Path) -> None:
    client = _client(_tree(tmp_path))
    response = client.get("/static/docs?x=1")
    assert response.status_code == 308
    assert response.header("location") == "/static/docs/?x=1"


@pytest.mark.parametrize(
    ("path", "location"),
    [
        ("//docs", "/docs/"),
        ("//evil.example/../docs", "/evil.example/../docs/"),
        ("///evil.example/%2e%2e/docs", "/evil.example/../docs/"),
        pytest.param(
            "/%5Cevil.example/../docs",
            "/%5Cevil.example/../docs/",
            marks=pytest.mark.skipif(os.name == "nt", reason="a backslash separates directories"),
        ),
    ],
)
def test_the_redirect_to_a_directory_stays_on_the_site(tmp_path: Path, path: str, location: str) -> None:
    app = LaurenFactory.create(StaticFilesModule.for_root("/", directory=_tree(tmp_path)))
    status, headers = raw_get(app, path)
    assert (status, headers["location"]) == (308, location)


def test_a_directory_without_an_index_is_a_404(tmp_path: Path) -> None:
    client = _client(_tree(tmp_path))
    assert client.get("/static/empty/").status_code == 404
    assert client.get("/static/empty").status_code == 404


def test_the_index_can_be_renamed_or_switched_off(tmp_path: Path) -> None:
    site = _tree(tmp_path)
    (site / "docs" / "home.htm").write_bytes(b"<h1>named</h1>")
    assert _client(site, index="home.htm").get("/static/docs/").body == b"<h1>named</h1>"
    off = _client(site, index=None)
    assert off.get("/static/").status_code == 404
    assert off.get("/static/docs/").status_code == 404
    assert off.get("/static/docs/index.html").status_code == 200  # still reachable by name


# ---------------------------------------------------------------------------
# SPA fallback
# ---------------------------------------------------------------------------


def test_spa_fallback_serves_the_shell_only_to_html_navigations(tmp_path: Path) -> None:
    client = _client(_tree(tmp_path), spa_fallback="index.html")

    nav = client.get(
        "/static/users/42/settings", headers={"accept": "text/html,application/xhtml+xml;q=0.9,*/*;q=0.8"}
    )
    assert nav.status_code == 200 and nav.body == b"<h1>home</h1>"
    assert nav.header("cache-control") == "no-cache"  # the shell must be revalidated

    assert client.get("/static/users/42/settings", headers={"accept": "application/json"}).status_code == 404
    assert client.get("/static/users/42/settings", headers={"accept": "*/*"}).status_code == 404
    assert client.get("/static/users/42/settings").status_code == 404


def test_spa_fallback_is_off_by_default(tmp_path: Path) -> None:
    assert _client(_tree(tmp_path)).get("/static/nope", headers={"accept": "text/html"}).status_code == 404


def test_spa_fallback_does_not_serve_dotfiles_or_hide_traversals(tmp_path: Path) -> None:
    client = _client(_tree(tmp_path), spa_fallback="index.html")
    hidden = client.get("/static/.env", headers={"accept": "text/html"})
    assert b"SECRET" not in hidden.body
    assert client.get("/static/../secret", headers={"accept": "text/html"}).status_code in (403, 404)


def test_a_real_file_beats_the_fallback(tmp_path: Path) -> None:
    client = _client(_tree(tmp_path), spa_fallback="index.html")
    assert (
        client.get("/static/style.css", headers={"accept": "text/html"})
        .header("content-type")
        .startswith("text/css")
    )


# ---------------------------------------------------------------------------
# Precompressed siblings
# ---------------------------------------------------------------------------


def test_a_precompressed_sibling_is_served_per_accept_encoding(tmp_path: Path) -> None:
    client = _client(_tree(tmp_path), precompressed=("br", "gzip"))

    brotli = client.get("/static/app.js", headers={"accept-encoding": "gzip, br"})
    assert brotli.body == b"BROTLI"
    assert brotli.header("content-encoding") == "br"
    assert "javascript" in (brotli.header("content-type") or "")

    gzipped = client.get("/static/app.js", headers={"accept-encoding": "gzip"})
    assert gzip.decompress(gzipped.body) == JS
    assert gzipped.header("content-encoding") == "gzip"

    plain = client.get("/static/app.js", headers={"accept-encoding": "identity"})
    assert plain.body == JS and plain.header("content-encoding") is None
    assert client.get("/static/app.js").body == JS


def test_a_refused_encoding_is_not_served_through_the_wildcard(tmp_path: Path) -> None:
    client = _client(_tree(tmp_path), precompressed=("gzip",))
    refused = client.get("/static/app.js", headers={"accept-encoding": "gzip;q=0, *"})
    assert refused.body == JS and refused.header("content-encoding") is None


def test_precompressed_responses_vary_and_have_their_own_etag(tmp_path: Path) -> None:
    client = _client(_tree(tmp_path), precompressed=("br", "gzip"))
    brotli = client.get("/static/app.js", headers={"accept-encoding": "br"})
    plain = client.get("/static/app.js")

    assert brotli.header("vary") == "Accept-Encoding" == plain.header("vary")
    assert brotli.header("etag") != plain.header("etag")
    again = client.get(
        "/static/app.js", headers={"accept-encoding": "br", "if-none-match": brotli.header("etag") or ""}
    )
    assert again.status_code == 304 and again.header("vary") == "Accept-Encoding"


def test_a_file_without_a_variant_is_served_as_is(tmp_path: Path) -> None:
    client = _client(_tree(tmp_path), precompressed=("br",))
    response = client.get("/static/style.css", headers={"accept-encoding": "br"})
    assert response.header("content-encoding") is None and response.body == b"body { margin: 0 }"
    assert response.header("vary") == "Accept-Encoding"


def test_without_precompressed_there_is_no_negotiation(tmp_path: Path) -> None:
    response = _client(_tree(tmp_path)).get("/static/app.js", headers={"accept-encoding": "br, gzip"})
    assert response.body == JS and response.header("vary") is None


@pytest.mark.parametrize(
    ("name", "media_type"),
    [
        ("app.js.gz", "application/gzip"),
        ("notes.txt.br", "application/x-brotli"),
        ("backup.tar.gz", "application/gzip"),
        ("backup.tgz", "application/gzip"),
        ("backup.tar.bz2", "application/x-bzip2"),
        ("backup.tar.xz", "application/x-xz"),
        ("old.tar.Z", "application/x-compress"),
        ("logo.svg.gz", "application/gzip"),
    ],
)
def test_a_compressed_file_asked_for_by_name_is_a_download(
    tmp_path: Path, name: str, media_type: str
) -> None:
    site = _tree(tmp_path)
    (site / name).write_bytes(b"compressed")
    response = _client(site).get(f"/static/{name}", headers={"accept-encoding": "gzip, br"})
    assert response.body == b"compressed"
    assert response.header("content-type") == media_type
    assert response.header("content-encoding") is None


@pytest.mark.parametrize("name", ["icon.svgz", "ICON.SVGZ"])
def test_svgz_is_an_svg_image_with_a_content_encoding(tmp_path: Path, name: str) -> None:
    site = _tree(tmp_path)
    (site / name).write_bytes(gzip.compress(b"<svg/>"))
    (site / f"{name}.br").write_bytes(b"compressed twice")
    response = _client(site, precompressed=("br",)).get(f"/static/{name}", headers={"accept-encoding": "br"})
    assert gzip.decompress(response.body) == b"<svg/>"
    assert response.header("content-type") == "image/svg+xml; charset=utf-8"
    assert response.header("content-encoding") == "gzip"


@pytest.mark.parametrize(
    ("target", "served_under"),
    [
        (".secret", {"allow"}),
        (".git/config", {"allow"}),
        (".well-known/app.css.gz", {"allow", "allow_well_known"}),
        ("build/app.css.gz", {"allow", "allow_well_known", "deny"}),
    ],
)
@pytest.mark.parametrize("dotfiles", ["allow_well_known", "deny", "allow"])
def test_the_dotfile_rule_covers_precompressed_variants(
    tmp_path: Path, target: str, served_under: set[str], dotfiles: str
) -> None:
    site = _tree(tmp_path)
    (site / target).parent.mkdir(exist_ok=True)
    (site / target).write_bytes(b"the target")
    try:
        (site / "style.css.gz").symlink_to(site / target)
    except (OSError, NotImplementedError):
        pytest.skip("symlinks are not available on this platform")
    client = _client(site, precompressed=("gzip",), dotfiles=dotfiles)
    response = client.get("/static/style.css", headers={"accept-encoding": "gzip"})
    assert response.status_code == 200
    if dotfiles in served_under:
        assert response.body == b"the target" and response.header("content-encoding") == "gzip"
    else:
        assert response.body == b"body { margin: 0 }" and response.header("content-encoding") is None


# ---------------------------------------------------------------------------
# Immutable assets and max-age
# ---------------------------------------------------------------------------


def test_fingerprinted_assets_are_immutable(tmp_path: Path) -> None:
    client = _client(_tree(tmp_path), immutable=r"\.[0-9a-f]{8,}\.", max_age=60)
    assert (
        client.get("/static/app.3f9a1c2b.js").header("cache-control") == "public, max-age=31536000, immutable"
    )
    assert client.get("/static/app.js").header("cache-control") == "public, max-age=60"


def test_immutable_accepts_a_compiled_pattern_and_works_without_max_age(tmp_path: Path) -> None:
    client = _client(_tree(tmp_path), immutable=re.compile(r"\.[0-9a-f]{8,}\."), max_age=0)
    assert (
        client.get("/static/app.3f9a1c2b.js").header("cache-control") == "public, max-age=31536000, immutable"
    )
    assert client.get("/static/app.js").header("cache-control") is None


# ---------------------------------------------------------------------------
# Paths
# ---------------------------------------------------------------------------


@pytest.mark.parametrize(
    "url", ["/static/..%5cdata.json", "/static/docs%5c..%5c..%5cdata.json", "/static/a%00b.js"]
)
def test_backslash_and_nul_tricks_never_serve_a_file(tmp_path: Path, url: str) -> None:
    site = _tree(tmp_path)
    (tmp_path / "data.json").write_bytes(b'{"secret": true}')
    response = _client(site).get(url)
    assert response.status_code in (400, 403, 404)
    assert b"secret" not in response.body


def test_symlinks_inside_the_tree_work_unless_refused(tmp_path: Path) -> None:
    site = _tree(tmp_path)
    try:
        (site / "alias.js").symlink_to(site / "app.js")
    except (OSError, NotImplementedError):
        pytest.skip("symlinks are not available on this platform")
    assert _client(site).get("/static/alias.js").status_code == 200
    strict = _client(site, follow_symlinks=False)
    assert strict.get("/static/alias.js").status_code == 404
    assert strict.get("/static/app.js").status_code == 200


def test_a_symlink_out_of_the_tree_is_forbidden(tmp_path: Path) -> None:
    site = _tree(tmp_path)
    (tmp_path / "outside.txt").write_bytes(b"outside")
    try:
        (site / "leak.txt").symlink_to(tmp_path / "outside.txt")
    except (OSError, NotImplementedError):
        pytest.skip("symlinks are not available on this platform")
    for follow in (True, False):
        assert _client(site, follow_symlinks=follow).get("/static/leak.txt").status_code in (403, 404)


def test_mounts_with_different_options_coexist(tmp_path: Path) -> None:
    site = _tree(tmp_path)

    @module(
        imports=[
            StaticFilesModule.for_root("/a", directory=site, max_age=10),
            StaticFilesModule.for_root(
                "/b", directory=site, immutable=r"\.[0-9a-f]{8,}\.", spa_fallback="index.html"
            ),
        ]
    )
    class App:
        pass

    client = TestClient(LaurenFactory.create(App))
    assert client.get("/a/app.js").header("cache-control") == "public, max-age=10"
    assert client.get("/b/app.3f9a1c2b.js").header("cache-control") == "public, max-age=31536000, immutable"
    assert client.get("/a/nope", headers={"accept": "text/html"}).status_code == 404
    assert client.get("/b/nope", headers={"accept": "text/html"}).status_code == 200


def test_a_mount_behind_a_root_path_redirects_directories_with_the_prefix(tmp_path: Path) -> None:
    site = _tree(tmp_path)

    @module(imports=[StaticFilesModule.for_root("/static", directory=site)])
    class App:
        pass

    client = TestClient(LaurenFactory.create(App, root_path="/api"))
    response = client.get("/api/static/docs")
    assert response.status_code == 308 and response.header("location") == "/api/static/docs/"


# ---------------------------------------------------------------------------
# Startup checks
# ---------------------------------------------------------------------------


def test_a_missing_directory_fails_when_check_dir_is_true(tmp_path: Path) -> None:
    with pytest.raises(StartupError) as caught:
        StaticFilesModule.for_root("/assets", directory=tmp_path / "missing", check_dir=True)

    assert caught.value.detail["reason"] == "static_dir_missing"
    assert caught.value.detail["directory"] == str((tmp_path / "missing").resolve())
    assert caught.value.detail["path"] == "/assets"


def test_a_missing_directory_only_warns_by_default(tmp_path: Path, caplog: pytest.LogCaptureFixture) -> None:
    with caplog.at_level(logging.WARNING, logger="lauren"):
        mount = StaticFilesModule.for_root("/assets", directory=tmp_path / "missing")
    assert any("does not exist" in record.getMessage() for record in caplog.records)
    assert isinstance(mount, type)


def test_check_dir_false_is_silent(tmp_path: Path, caplog: pytest.LogCaptureFixture) -> None:
    with caplog.at_level(logging.WARNING, logger="lauren"):
        StaticFilesModule.for_root("/assets", directory=tmp_path / "missing", check_dir=False)
    assert not caplog.records


def test_a_regular_file_is_not_a_directory(tmp_path: Path) -> None:
    (tmp_path / "file.txt").write_bytes(b"x")
    with pytest.raises(StartupError, match="does not exist"):
        StaticFilesModule.for_root("/assets", directory=tmp_path / "file.txt", check_dir=True)


def test_a_missing_spa_fallback_fails_the_check(tmp_path: Path) -> None:
    site = _tree(tmp_path)
    with pytest.raises(StartupError) as caught:
        StaticFilesModule.for_root("/", directory=site, spa_fallback="200.html", check_dir=True)
    assert caught.value.detail["reason"] == "static_fallback_missing"


def test_allowing_dotfiles_warns_about_the_ones_at_the_top_level(
    tmp_path: Path, caplog: pytest.LogCaptureFixture
) -> None:
    site = _tree(tmp_path)
    with caplog.at_level(logging.WARNING, logger="lauren"):
        StaticFilesModule.for_root("/assets", directory=site, dotfiles="allow")
    assert any(".env" in record.getMessage() for record in caplog.records)

    caplog.clear()
    with caplog.at_level(logging.WARNING, logger="lauren"):
        StaticFilesModule.for_root("/assets", directory=site)
    assert not caplog.records


@pytest.mark.parametrize(
    "options,option",
    [
        ({"immutable": "("}, "immutable"),
        ({"immutable": 5}, "immutable"),
        ({"index": "a/b.html"}, "index"),
        ({"index": ""}, "index"),
        ({"precompressed": ("deflate",)}, "precompressed"),
        ({"check_dir": "sometimes"}, "check_dir"),
    ],
)
def test_invalid_options_fail_at_for_root(tmp_path: Path, options: dict[str, Any], option: str) -> None:
    with pytest.raises(StartupError) as caught:
        StaticFilesModule.for_root("/assets", directory=tmp_path, **options)
    assert (
        caught.value.detail == {"reason": "invalid_static_option", "option": option}
        or caught.value.detail["option"] == option
    )


def test_precompressed_accepts_a_single_string(tmp_path: Path) -> None:
    site = _tree(tmp_path)
    client = _client(site, precompressed="gzip")
    assert (
        client.get("/static/app.js", headers={"accept-encoding": "gzip"}).header("content-encoding") == "gzip"
    )


def test_the_file_is_not_hashed_for_its_etag(tmp_path: Path, monkeypatch: pytest.MonkeyPatch) -> None:
    import hashlib

    def boom(*args: Any, **kwargs: Any) -> Any:
        raise AssertionError("static files must not hash their content")

    monkeypatch.setattr(hashlib, "md5", boom)
    assert _client(_tree(tmp_path)).get("/static/app.js").status_code == 200
    assert os.path.exists(tmp_path)
