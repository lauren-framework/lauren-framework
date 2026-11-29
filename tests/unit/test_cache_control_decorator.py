"""``@cache_control`` / ``@etag`` / ``@require_if_match`` and the ``Response.with_*`` validator builders."""

from __future__ import annotations

from datetime import datetime, timedelta, timezone

import pytest

from lauren import DecoratorUsageError, Response, StartupError, cache_control, etag, require_if_match
from lauren._http._cache_control import build_cache_control, has_directive, merge_vary, normalize_directives
from lauren._http._policy import AUTO_ETAG_MAX_SIZE, EtagSpec, parse_default_cache_control
from lauren.decorators import CACHE_CONTROL_META, ETAG_META, REQUIRE_IF_MATCH_META

# ---------------------------------------------------------------------------
# Serialization
# ---------------------------------------------------------------------------


@pytest.mark.parametrize(
    "directives,header",
    [
        ({"max_age": 60}, "max-age=60"),
        (
            {"public": True, "max_age": 300, "stale_while_revalidate": 60},
            "public, max-age=300, stale-while-revalidate=60",
        ),
        ({"max_age": 60, "private": True}, "private, max-age=60"),  # fixed order, not keyword order
        ({"no_store": True}, "no-store"),
        (
            {"no_cache": True, "no_store": True, "must_revalidate": True},
            "no-cache, no-store, must-revalidate",
        ),
        ({"max_age": 31536000, "public": True, "immutable": True}, "public, max-age=31536000, immutable"),
        (
            {
                "s_maxage": 10,
                "proxy_revalidate": True,
                "no_transform": True,
                "stale_if_error": 5,
                "max_age": 1,
            },
            "max-age=1, s-maxage=10, stale-if-error=5, proxy-revalidate, no-transform",
        ),
        ({"max_age": 0}, "max-age=0"),
        ({"max_age": timedelta(minutes=2)}, "max-age=120"),
    ],
)
def test_directives_serialize_in_a_stable_order(directives, header):
    assert build_cache_control(directives) == header


def test_false_and_none_drop_a_directive():
    assert (
        build_cache_control({"public": True, "immutable": False, "max_age": 5, "s_maxage": None})
        == "public, max-age=5"
    )


@pytest.mark.parametrize(
    "directives,message",
    [
        ({"public": True, "private": True}, "public and private"),
        ({"no_store": True, "max_age": 60}, "no-store contradicts max-age"),
        ({"no_store": True, "public": True}, "no-store contradicts public"),
        ({"no_store": True, "immutable": True}, "no-store contradicts immutable"),
        ({"max_age": -1}, "must not be negative"),
        ({"max_age": "60"}, "whole seconds"),
        ({"max_age": 1.5}, "whole seconds"),
        ({"max_age": True}, "whole seconds"),
        ({"public": "yes"}, "True or False"),
        ({"maxage": 5}, "unknown Cache-Control directive"),
        ({}, "at least one directive"),
        ({"public": False}, "at least one directive"),
    ],
)
def test_invalid_combinations_raise_value_error(directives, message):
    with pytest.raises(ValueError, match=message):
        build_cache_control(directives)


def test_no_store_with_no_cache_and_must_revalidate_is_allowed():
    assert normalize_directives({"no_store": True, "no_cache": True, "must_revalidate": True})


@pytest.mark.parametrize(
    "value,directive,expected",
    [
        ("public, max-age=60", "public", True),
        ("Public, Max-Age=60", "max-age", True),
        ("private, max-age=60", "public", False),
        ("no-store", "no-store", True),
        ("s-maxage=3", "max-age", False),
        ("", "public", False),
        (None, "public", False),
    ],
)
def test_has_directive(value, directive, expected):
    assert has_directive(value, directive) is expected


@pytest.mark.parametrize(
    "existing,names,expected",
    [
        ([], ["Accept"], "Accept"),
        (["Accept"], ["accept-language"], "Accept, accept-language"),
        (["Accept"], ["ACCEPT"], "Accept"),
        (["Accept, Origin"], ["origin", "Cookie"], "Accept, Origin, Cookie"),
        (["Accept", "Origin"], [], "Accept, Origin"),
        (["Accept"], ["*"], "*"),
        (["*"], ["Accept"], "*"),
        ([], [], ""),
        ([" , "], ["Accept"], "Accept"),
    ],
)
def test_merge_vary(existing, names, expected):
    assert merge_vary(existing, names) == expected


# ---------------------------------------------------------------------------
# @cache_control
# ---------------------------------------------------------------------------


def test_cache_control_records_a_spec_on_a_function():
    @cache_control(max_age=300, public=True)
    async def handler() -> None: ...

    spec = getattr(handler, CACHE_CONTROL_META)
    assert spec.header == "public, max-age=300"
    assert spec.allow_authenticated is False


def test_cache_control_returns_the_decorated_object_unchanged():
    def handler() -> None: ...

    assert cache_control(no_store=True)(handler) is handler

    class Controller: ...

    assert cache_control(no_store=True)(Controller) is Controller


def test_bare_usage_is_rejected():
    with pytest.raises(DecoratorUsageError, match="parentheses"):

        @cache_control  # type: ignore[call-overload]
        def handler() -> None: ...


@pytest.mark.parametrize(
    "kwargs",
    [{}, {"public": True, "private": True}, {"no_store": True, "max_age": 5}, {"max_age": -5}, {"bogus": 1}],
)
def test_invalid_directives_fail_at_decoration_time(kwargs):
    with pytest.raises(DecoratorUsageError) as caught:
        cache_control(**kwargs)
    assert caught.value.detail["decorator"] == "cache_control"
    assert caught.value.detail["reason"] == "invalid_cache_control"


def test_restacking_merges_directives_and_the_outer_decorator_wins():
    @cache_control(max_age=10, public=True)
    @cache_control(max_age=999, stale_if_error=30)
    def handler() -> None: ...

    assert getattr(handler, CACHE_CONTROL_META).header == "public, max-age=10, stale-if-error=30"


def test_restacking_can_switch_a_directive_off():
    @cache_control(immutable=False)
    @cache_control(max_age=60, immutable=True)
    def handler() -> None: ...

    assert getattr(handler, CACHE_CONTROL_META).header == "max-age=60"


def test_restacking_a_contradiction_fails_and_names_the_target():
    with pytest.raises(DecoratorUsageError) as caught:

        @cache_control(private=True)
        @cache_control(public=True)
        def handler() -> None: ...

    assert caught.value.detail["target"].endswith("handler")


def test_allow_authenticated_is_sticky_across_restacking():
    @cache_control(max_age=5)
    @cache_control(public=True, allow_authenticated=True)
    def handler() -> None: ...

    assert getattr(handler, CACHE_CONTROL_META).allow_authenticated is True


def test_controller_policy_is_not_inherited_by_a_subclass():
    @cache_control(max_age=60)
    class Base: ...

    class Child(Base): ...

    assert CACHE_CONTROL_META in Base.__dict__
    assert CACHE_CONTROL_META not in Child.__dict__


def test_a_subclass_merges_with_its_own_declaration_only():
    @cache_control(max_age=60, public=True)
    class Base: ...

    @cache_control(max_age=5)
    class Child(Base): ...

    assert Child.__dict__[CACHE_CONTROL_META].header == "max-age=5"
    assert Base.__dict__[CACHE_CONTROL_META].header == "public, max-age=60"


# ---------------------------------------------------------------------------
# @etag
# ---------------------------------------------------------------------------


def test_etag_auto_records_a_weak_body_hash_spec():
    @etag(auto=True)
    def handler() -> None: ...

    spec = getattr(handler, ETAG_META)
    assert spec.auto is True and spec.weak is True and spec.max_size == AUTO_ETAG_MAX_SIZE


def test_etag_func_is_strong_unless_asked():
    def tag(response: Response) -> str:
        return "t"

    @etag(func=tag)
    def strong() -> None: ...

    @etag(func=tag, weak=True)
    def weak() -> None: ...

    assert getattr(strong, ETAG_META).weak is False
    assert getattr(weak, ETAG_META).weak is True


@pytest.mark.parametrize(
    "kwargs,message",
    [
        ({}, "exactly one"),
        ({"auto": True, "func": lambda r: "x"}, "exactly one"),
        ({"func": "not callable"}, "callable"),
        ({"auto": True, "weak": False}, "always weak"),
        ({"auto": True, "max_size": 0}, "max_size"),
        ({"auto": True, "max_size": True}, "max_size"),
        ({"auto": True, "max_size": "big"}, "max_size"),
    ],
)
def test_etag_validates_its_arguments(kwargs, message):
    with pytest.raises(DecoratorUsageError, match=message):
        etag(**kwargs)


def test_etag_bare_usage_is_rejected():
    with pytest.raises(DecoratorUsageError, match="parentheses"):

        @etag  # type: ignore[call-overload]
        def handler() -> None: ...


def test_etag_max_size_none_means_unlimited():
    assert etag(auto=True, max_size=None)(lambda: None) is not None


def test_auto_tag_hashes_the_buffered_body():
    spec = EtagSpec(auto=True)
    first = spec.tag_for(Response.json({"a": 1}))
    assert first is not None and first.startswith('W/"') and first == spec.tag_for(Response.json({"a": 1}))
    assert first != spec.tag_for(Response.json({"a": 2}))


def test_auto_tag_skips_streams_errors_and_oversized_bodies():
    async def chunks():
        yield b"x"

    assert EtagSpec(auto=True).tag_for(Response.stream(chunks())) is None
    assert EtagSpec(auto=True).tag_for(Response(b"x", status=201)) is None
    assert EtagSpec(auto=True, max_size=3).tag_for(Response(b"abcd")) is None
    assert EtagSpec(auto=True, max_size=4).tag_for(Response(b"abcd")) is not None


def test_func_tag_may_decline():
    spec = EtagSpec(func=lambda response: None if response.status != 200 else "v9", weak=False)
    assert spec.tag_for(Response(b"x")) == '"v9"'
    assert spec.tag_for(Response(b"x", status=202)) is None


# ---------------------------------------------------------------------------
# @require_if_match
# ---------------------------------------------------------------------------


def test_require_if_match_marks_the_target():
    @require_if_match()
    def handler() -> None: ...

    assert getattr(handler, REQUIRE_IF_MATCH_META) is True


def test_require_if_match_bare_usage_is_rejected():
    with pytest.raises(DecoratorUsageError, match="parentheses"):

        @require_if_match  # type: ignore[call-overload]
        def handler() -> None: ...


# ---------------------------------------------------------------------------
# default_cache_control
# ---------------------------------------------------------------------------


def test_default_cache_control_accepts_a_mapping_or_a_header_string():
    assert parse_default_cache_control(None) is None
    mapped = parse_default_cache_control({"max_age": 0, "private": True})
    assert mapped is not None and mapped.header == "private, max-age=0"
    raw = parse_default_cache_control("Public, max-age=60, s-maxage=120")
    assert raw is not None and raw.header == "Public, max-age=60, s-maxage=120" and "public" in raw.directives
    assert parse_default_cache_control("private").directives == {}  # type: ignore[union-attr]


@pytest.mark.parametrize("value", ["", "  ", {}, {"public": True, "private": True}, 5, ["max-age=5"]])
def test_default_cache_control_rejects_bad_values(value):
    with pytest.raises(StartupError) as caught:
        parse_default_cache_control(value)
    assert caught.value.detail["reason"] == "invalid_cache_control"


# ---------------------------------------------------------------------------
# Response builders
# ---------------------------------------------------------------------------


def test_with_etag_quotes_and_weakens():
    assert Response(b"").with_etag("v42").headers.get("etag") == '"v42"'
    assert Response(b"").with_etag("v42", weak=True).headers.get("etag") == 'W/"v42"'
    assert Response(b"").with_etag('W/"v42"').headers.get("etag") == 'W/"v42"'


def test_with_etag_rejects_an_invalid_tag():
    with pytest.raises(ValueError):
        Response(b"").with_etag("has space")


def test_with_last_modified_formats_an_imf_fixdate():
    moment = datetime(2026, 11, 29, 8, 30, 15, tzinfo=timezone.utc)
    assert (
        Response(b"").with_last_modified(moment).headers.get("last-modified")
        == "Sun, 29 Nov 2026 08:30:15 GMT"
    )
    assert Response(b"").with_last_modified(moment.timestamp()).headers.get("last-modified") == (
        "Sun, 29 Nov 2026 08:30:15 GMT"
    )


def test_with_cache_control_replaces_and_validates():
    response = (
        Response(b"").with_header("cache-control", "no-cache").with_cache_control(max_age=60, private=True)
    )
    assert response.headers.getall("cache-control") == ["private, max-age=60"]
    with pytest.raises(ValueError):
        Response(b"").with_cache_control(public=True, private=True)


def test_with_vary_merges_case_insensitively():
    response = Response(b"").with_vary("Accept", "Accept-Language").with_vary("accept", "Origin")
    assert response.headers.getall("vary") == ["Accept, Accept-Language, Origin"]
    assert Response(b"").with_vary().headers.get("vary") is None


def test_builders_preserve_the_response_type():
    class Special(Response): ...

    built = (
        Special(b"x").with_etag("a").with_last_modified(0).with_cache_control(max_age=1).with_vary("Accept")
    )
    assert type(built) is Special
    assert built.body == b"x"
