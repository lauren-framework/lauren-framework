"""``Link`` values: format, defaults, and refusal of anything that could break out of the header."""

from __future__ import annotations

import pytest

from lauren import Link, controller, early_hints
from lauren._http._early_hints import EARLY_HINTS_META
from lauren._urls._url import URL
from lauren.exceptions import DecoratorUsageError


@pytest.mark.parametrize(
    ("link", "value"),
    [
        (Link.preload("/app.css", as_="style"), "</app.css>; rel=preload; as=style"),
        (Link.preload("/a.woff2", as_="font"), "</a.woff2>; rel=preload; as=font; crossorigin"),
        (Link.preload("/a.woff2", as_="font", crossorigin=False), "</a.woff2>; rel=preload; as=font"),
        (
            Link.preload(
                "/hero.avif", as_="image", type="image/avif", fetchpriority="high", crossorigin="anonymous"
            ),
            '</hero.avif>; rel=preload; as=image; crossorigin; type="image/avif"; fetchpriority=high',
        ),
        (
            Link.preload("/v.mp4", as_="video", type="video/mp4; codecs=avc1.42E01E"),
            '</v.mp4>; rel=preload; as=video; type="video/mp4; codecs=avc1.42E01E"',
        ),
        (Link.preconnect("https://cdn.example.com"), "<https://cdn.example.com>; rel=preconnect"),
        (
            Link.preconnect("https://api.example.com", crossorigin="use-credentials"),
            "<https://api.example.com>; rel=preconnect; crossorigin=use-credentials",
        ),
        (Link("/app.js", rel="modulepreload"), "</app.js>; rel=modulepreload"),
        (Link.preload(URL("/a?x=1&y=%20"), as_="fetch"), "</a?x=1&y=%20>; rel=preload; as=fetch"),
    ],
)
def test_values(link: Link, value: str) -> None:
    assert str(link) == value


def test_a_url_cannot_end_the_target_or_add_a_parameter() -> None:
    link = Link.preload('/a>; rel=preconnect, <//evil/é "\\', as_="style")
    assert str(link) == "</a%3E;%20rel=preconnect,%20%3C//evil/%C3%A9%20%22%5C>; rel=preload; as=style"


@pytest.mark.parametrize(
    "url", ["", "  ", "/a\r\nset-cookie: x=1", "/a\n", "/a\x00", "/a\x85", "/a\x7f", "/\ud800"]
)
def test_unusable_urls_are_refused(url: str) -> None:
    with pytest.raises(ValueError):
        Link.preload(url, as_="style")


def test_a_non_ascii_host_is_refused() -> None:
    with pytest.raises(ValueError, match="xn--"):
        Link.preconnect("https://bücher.example")


@pytest.mark.parametrize(
    "kwargs",
    [
        {"rel": "preload"},
        {"rel": "preload", "as_": "css"},
        {"rel": 'next"; x'},
        {"rel": "next\n"},
        {"rel": "next", "crossorigin": "yes"},
        {"rel": "next", "type": 'text/css"; rel=x'},
        {"rel": "next", "type": "text/css\r\nx: y"},
        {"rel": "next", "type": "css"},
        {"rel": "next", "fetchpriority": "urgent"},
    ],
)
def test_invalid_parameters_are_refused(kwargs: dict) -> None:
    with pytest.raises(ValueError):
        Link("/a", **kwargs)


@pytest.mark.parametrize("origin", ["/path", "cdn.example.com", "https://"])
def test_preconnect_needs_an_origin(origin: str) -> None:
    with pytest.raises(ValueError, match="origin"):
        Link.preconnect(origin)


def test_equality_and_repr() -> None:
    a, b = Link("/a", rel="next"), Link("/a", rel="next")
    assert a == b and hash(a) == hash(b) and a != Link("/b", rel="next") and a != str(a)
    assert repr(a) == "Link('</a>; rel=next')"


CSS = Link.preload("/app.css", as_="style")
JS = Link.preload("/app.js", as_="script")


def test_decorator_only_attaches_metadata_and_stacks_top_down() -> None:
    def handler() -> None: ...

    assert early_hints(CSS)(early_hints(JS)(handler)) is handler
    assert vars(handler) == {EARLY_HINTS_META: (CSS, JS)}


def test_a_subclass_does_not_add_to_its_parents_links() -> None:
    @early_hints(CSS)
    class Parent: ...

    @early_hints(JS)
    class Child(Parent): ...

    assert Parent.__dict__[EARLY_HINTS_META] == (CSS,)
    assert Child.__dict__[EARLY_HINTS_META] == (JS,)


def test_misuse_is_refused() -> None:
    with pytest.raises(DecoratorUsageError, match="parentheses"):

        @early_hints  # type: ignore[arg-type]
        @controller("/x")
        class Bare: ...

    with pytest.raises(DecoratorUsageError, match="at least one"):
        early_hints()
    with pytest.raises(DecoratorUsageError, match="Link objects, got str"):
        early_hints("</a>; rel=preload")  # type: ignore[arg-type]
