"""RFC 6266 / RFC 8187 ``Content-Disposition`` serialization."""

from __future__ import annotations

import re
from urllib.parse import unquote

import pytest

from lauren._http._disposition import content_disposition


def _extended(value: str) -> str:
    match = re.search(r"filename\*=UTF-8''([^;]*)", value)
    assert match is not None, value
    return unquote(match.group(1), encoding="utf-8", errors="strict")


def test_plain_ascii_name_is_a_simple_quoted_filename():
    assert content_disposition("report.pdf") == 'attachment; filename="report.pdf"'
    assert (
        content_disposition("my report (final).pdf", inline=True)
        == 'inline; filename="my report (final).pdf"'
    )
    assert content_disposition("a'b(c)*d,e;f.txt") == 'attachment; filename="a\'b(c)*d,e;f.txt"'


def test_no_filename_is_just_the_disposition_type():
    assert content_disposition(None) == "attachment"
    assert content_disposition(None, inline=True) == "inline"


@pytest.mark.parametrize(
    "name",
    [
        'say "hi".txt',
        "back\\slash.txt",
        "100%.txt",
        "%41.txt",
        "résumé.txt",
        "naïve café.txt",
        "報告書.txt",
        "файл.txt",
        "🙂 smile.txt",
        'mixed é 報 🙂 "q" \\ %.txt',
    ],
)
def test_other_names_get_an_ascii_fallback_and_an_exact_extended_filename(name):
    value = content_disposition(name)
    assert _extended(value) == name
    fallback = re.match(r'attachment; filename="((?:[^"\\]|\\.)*)"; filename\*=', value)
    assert fallback is not None, value
    assert fallback.group(1).isascii()


@pytest.mark.parametrize(
    "name",
    ["a.txt", 'q"uote.txt', "résumé.txt", "報告書.txt", "🙂.png", "a%b", "x\\y", "ünïcödé " * 20],
)
def test_output_is_always_latin1_encodable(name):
    content_disposition(name).encode("latin-1")
    content_disposition(name, inline=True).encode("latin-1")


def test_quotes_and_backslashes_are_escaped_in_the_fallback():
    value = content_disposition('say "hi"\\.txt')
    assert 'filename="say \\"hi\\"\\\\.txt"' in value


def test_accents_are_folded_in_the_fallback():
    assert content_disposition("résumé.txt").startswith('attachment; filename="resume.txt"; ')


def test_cjk_fallback_keeps_the_extension():
    value = content_disposition("報告書.txt")
    assert 'filename="___.txt"' in value
    assert "filename*=UTF-8''%E5%A0%B1%E5%91%8A%E6%9B%B8.txt" in value


@pytest.mark.parametrize("name", ["a\r\nb.txt", "a\nb", "a\rb", "a\x00b", "tab\there", "\x7f", "x\x1f"])
def test_control_characters_are_rejected(name):
    with pytest.raises(ValueError, match="control"):
        content_disposition(name)


def test_unencodable_surrogates_are_rejected():
    with pytest.raises(ValueError):
        content_disposition("bad\ud800.txt")


def test_attr_chars_are_not_percent_encoded():
    # RFC 8187 attr-char keeps ! # $ & + ^ ` | unescaped; everything else outside the unreserved set is escaped.
    value = content_disposition("é!#$&+^`|-._~.txt")
    assert "filename*=UTF-8''%C3%A9!#$&+^`|-._~.txt" in value
