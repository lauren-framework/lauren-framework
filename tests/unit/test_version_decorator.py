"""``@version`` / ``@deprecated``: declaration, stacking, precedence and startup validation."""

from __future__ import annotations

import copy
import pickle
from datetime import date, datetime
from typing import Any

import pytest

from lauren import (
    VERSION_NEUTRAL,
    ApiVersion,
    AppOptions,
    Deprecation,
    LaurenFactory,
    Versioning,
    controller,
    deprecated,
    get,
    module,
    version,
)
from lauren._versioning._model import DEPRECATION_META, VERSION_META, natural_key
from lauren.exceptions import DecoratorUsageError, RouterConflictError, StartupError


def _app(*controllers: type, versioning: Any = None, module_options: Any = None, **options: Any) -> Any:
    root = type("Root", (), {})
    return LaurenFactory.create(
        module(controllers=list(controllers), **(module_options or {}))(root),
        versioning=versioning,
        **options,
    )


def _paths(app: Any) -> set[str]:
    return {entry.path_template for entry in app.routes()}


def test_the_decorator_returns_the_same_object_and_stacks() -> None:
    def handler() -> None: ...

    assert version("2")(version("1")(handler)) is handler
    assert getattr(handler, VERSION_META) == ("1", "2")
    assert version("2")(handler) is handler and getattr(handler, VERSION_META) == ("1", "2")


def test_a_class_declaration_is_not_inherited() -> None:
    @version("1")
    class Base: ...

    @version("2")
    class Child(Base): ...

    assert Child.__dict__[VERSION_META] == ("2",)
    assert Base.__dict__[VERSION_META] == ("1",)


@pytest.mark.parametrize(
    "bad", [(), ("",), ("v 1",), ("1/2",), (2,), (None,), ("1,2",), ("-1",), ("1.",), ("é",)]
)
def test_an_invalid_version_fails_at_decoration(bad: tuple[Any, ...]) -> None:
    with pytest.raises(DecoratorUsageError) as info:
        version(*bad)
    assert info.value.detail["reason"] == "invalid_version"


@pytest.mark.parametrize("decorator", [version, deprecated])
def test_bare_usage_is_rejected(decorator: Any) -> None:
    with pytest.raises(DecoratorUsageError, match="parentheses"):

        @decorator
        def handler() -> None: ...


@pytest.mark.parametrize("decorator", [version("1"), deprecated()])
def test_only_functions_and_classes_can_be_decorated(decorator: Any) -> None:
    with pytest.raises(DecoratorUsageError) as info:
        decorator(42)
    assert info.value.detail["reason"] == "not_decoratable"


def test_the_neutral_sentinel_is_a_singleton() -> None:
    assert repr(VERSION_NEUTRAL) == "VERSION_NEUTRAL"
    assert copy.deepcopy(VERSION_NEUTRAL) is VERSION_NEUTRAL
    assert pickle.loads(pickle.dumps(VERSION_NEUTRAL)) is VERSION_NEUTRAL


def test_versions_sort_naturally() -> None:
    assert sorted(["10", "2", "2.1", "2024-02-01", "beta", "1"], key=natural_key) == [
        "1",
        "2",
        "2.1",
        "10",
        "2024-02-01",
        "beta",
    ]


def test_the_closest_declaration_wins() -> None:
    @version("2")
    @controller("/a")
    class A:
        @get("/ctrl")
        async def ctrl(self) -> dict:
            return {}

        @version("3")
        @get("/route")
        async def route(self) -> dict:
            return {}

    @controller("/b")
    class B:
        @get("/mod")
        async def mod(self) -> dict:
            return {}

    app = _app(A, B, versioning=Versioning.uri(default="9"), module_options={"version": "1"})
    assert _paths(app) == {"/v2/a/ctrl", "/v3/a/route", "/v1/b/mod"}


def test_the_default_version_covers_undeclared_routes() -> None:
    @controller("/a")
    class A:
        @get("/")
        async def a(self) -> dict:
            return {}

    assert _paths(_app(A, versioning=Versioning.uri(default="1"))) == {"/v1/a"}
    assert _paths(_app(A, versioning=Versioning.uri())) == {"/a"}


def test_static_and_class_methods_accept_the_decorators_on_either_side() -> None:
    @controller("/a")
    class A:
        @version("1")
        @staticmethod
        @get("/s")
        async def s() -> dict:
            return {}

        @classmethod
        @version("2")
        @get("/c")
        async def c(cls) -> dict:
            return {}

    assert _paths(_app(A, versioning=Versioning.uri())) == {"/v1/a/s", "/v2/a/c"}


def test_module_version_accepts_a_list_and_stacks_with_the_decorator() -> None:
    @controller("/a")
    class A:
        @get("/")
        async def a(self) -> dict:
            return {}

    app = _app(A, versioning=Versioning.uri(), module_options={"version": ["1", "2"]})
    assert _paths(app) == {"/v1/a", "/v2/a"}


def test_a_version_without_versioning_fails_startup() -> None:
    @version("2")
    @controller("/a")
    class A:
        @get("/")
        async def a(self) -> dict:
            return {}

    with pytest.raises(StartupError) as info:
        _app(A)
    assert info.value.detail["reason"] == "versioning_disabled"
    assert "A.a" in str(info.value)


def test_a_neutral_route_needs_no_versioning() -> None:
    @version(VERSION_NEUTRAL)
    @controller("/a")
    class A:
        @get("/")
        async def a(self) -> dict:
            return {}

    assert _paths(_app(A)) == {"/a"}


def test_a_version_outside_supported_fails_startup() -> None:
    @version("4")
    @controller("/a")
    class A:
        @get("/")
        async def a(self) -> dict:
            return {}

    with pytest.raises(StartupError) as info:
        _app(A, versioning=Versioning.header(supported=["1", "2"]))
    assert info.value.detail["reason"] == "unsupported_version_declared"
    assert info.value.detail["version"] == "4"


@pytest.mark.parametrize("strategy", [Versioning.uri(), Versioning.header()])
def test_one_version_declared_twice_conflicts(strategy: Versioning) -> None:
    @version("1")
    @controller("/a")
    class A:
        @get("/{id}")
        async def a(self, id: str) -> dict:
            return {}

    @version("1", "2")
    @controller("/a")
    class B:
        @get("/{key}")
        async def b(self, key: str) -> dict:
            return {}

    with pytest.raises(RouterConflictError) as info:
        _app(A, B, versioning=strategy)
    assert any("A.a" in h for h in info.value.detail["handlers"])
    assert any("B.b" in h for h in info.value.detail["handlers"])


def test_versioning_is_an_app_option() -> None:
    @version("1")
    @controller("/a")
    class A:
        @get("/")
        async def a(self) -> dict:
            return {}

    @module(controllers=[A])
    class Root: ...

    app = LaurenFactory.create(Root, options=AppOptions(versioning=Versioning.uri()))
    assert _paths(app) == {"/v1/a"}


def test_a_wrong_versioning_value_fails_startup() -> None:
    @module()
    class Root: ...

    with pytest.raises(StartupError) as info:
        LaurenFactory.create(Root, versioning="uri")  # type: ignore[arg-type]
    assert info.value.detail["reason"] == "invalid_versioning"


def test_a_required_api_version_on_a_route_without_one_fails_startup() -> None:
    @version(VERSION_NEUTRAL)
    @controller("/a")
    class A:
        @get("/")
        async def a(self, v: ApiVersion) -> dict:
            return {}

    for strategy in (None, Versioning.uri(default="1")):
        with pytest.raises(StartupError) as info:
            _app(A, versioning=strategy)
        assert info.value.detail["reason"] == "api_version_unavailable"
        assert info.value.detail["parameter"] == "v"


# -- @deprecated ---------------------------------------------------------------------------


def test_deprecated_stacks_and_refuses_conflicts() -> None:
    @deprecated(sunset=date(2027, 1, 1), after_sunset="gone")
    @deprecated(on=date(2026, 1, 1), link="https://example.com/migrate")
    def handler() -> None: ...

    assert getattr(handler, DEPRECATION_META) == Deprecation(
        on=date(2026, 1, 1),
        sunset=date(2027, 1, 1),
        link="https://example.com/migrate",
        after_sunset="gone",
    )
    with pytest.raises(DecoratorUsageError) as info:
        deprecated(on=date(2026, 2, 1))(handler)
    assert info.value.detail["reason"] == "conflicting_deprecation"
    assert info.value.detail["option"] == "on"


@pytest.mark.parametrize(
    "options",
    [
        {"on": date(2027, 1, 1), "sunset": date(2026, 1, 1)},
        {"on": "2026-01-01"},
        {"sunset": datetime(2026, 1, 1)},
        {"link": "migrate.html"},
        {"link": "//evil.example/x"},
        {"link": "https://"},
        {"link": "https://example.com/a>; rel=x"},
        {"link": "javascript:alert(1)"},
        {"successor": 3},
        {"successor": ""},
        {"sunset": date(2026, 1, 1), "after_sunset": "explode"},
        {"after_sunset": "gone"},
    ],
)
def test_an_inconsistent_deprecation_is_rejected(options: dict[str, Any]) -> None:
    with pytest.raises(StartupError) as info:
        Deprecation(**options)
    assert info.value.detail["reason"] == "invalid_deprecation"
    if options != {"after_sunset": "gone"}:
        with pytest.raises(DecoratorUsageError):
            deprecated(**options)


def test_after_sunset_without_any_sunset_fails_on_the_target() -> None:
    with pytest.raises(DecoratorUsageError) as info:

        @deprecated(after_sunset="gone")
        def handler() -> None: ...

    assert info.value.detail["target"].endswith("handler")
