"""``AppOptions`` is the single options model of ``LaurenFactory.create`` and ``Lauren(...)``.

The imperative class used to copy ``create``'s parameter list by hand, so it
silently lacked every option added later. These tests fail the moment ``create``
gains an option that ``AppOptions`` (and therefore ``Lauren``) does not know —
the message names what to add.
"""

from __future__ import annotations

import dataclasses
import inspect
from typing import Any
from unittest import mock

import pytest

from lauren import AppOptions, Lauren, LaurenFactory, controller, get, module
from lauren.exceptions import DecoratorUsageError, OpenAPISchemaError
from lauren._plugins import APP_OPTION_NAMES, fold_options, is_default, option_default

#: ``create`` parameters that are not application options.
_NOT_OPTIONS = {"root_module", "options", "plugins"}


def create_option_parameters() -> dict[str, inspect.Parameter]:
    """The keyword parameters of ``LaurenFactory.create`` that are application options."""
    parameters = inspect.signature(LaurenFactory.create).parameters
    return {name: p for name, p in parameters.items() if name not in _NOT_OPTIONS}


def unmirrored(create_names: set[str], option_names: set[str]) -> str:
    """Describe the drift between ``create`` and ``AppOptions`` ('' when there is none)."""
    missing = sorted(create_names - option_names)
    extra = sorted(option_names - create_names)
    problems = []
    if missing:
        problems.append(
            f"LaurenFactory.create accepts {missing} but AppOptions has no such field: add each to "
            "lauren/_plugins/_options.py::AppOptions with the same default (Lauren(...) then accepts it)"
        )
    if extra:
        problems.append(f"AppOptions has {extra} that LaurenFactory.create does not accept")
    return "; ".join(problems)


class TestParity:
    def test_app_options_fields_are_exactly_the_create_options(self):
        drift = unmirrored(set(create_option_parameters()), {f.name for f in dataclasses.fields(AppOptions)})
        assert not drift, drift

    def test_every_default_matches_create(self):
        for name, parameter in create_option_parameters().items():
            assert parameter.default is option_default(name) or parameter.default == option_default(name), (
                f"{name}: create() defaults to {parameter.default!r}, AppOptions to {option_default(name)!r}"
            )

    def test_the_drift_helper_names_what_to_add(self):
        message = unmirrored({"max_body_size", "brand_new_option"}, {"max_body_size"})
        assert "brand_new_option" in message
        assert "AppOptions" in message

    def test_lauren_accepts_every_option(self):
        for name in APP_OPTION_NAMES:
            Lauren(**{name: option_default(name)})  # TypeError would mean the option is unknown

    def test_lauren_rejects_an_unknown_option(self):
        with pytest.raises(TypeError, match="bogus"):
            Lauren(bogus=1)

    def test_option_names_follow_the_dataclass_field_order(self):
        assert APP_OPTION_NAMES == tuple(f.name for f in dataclasses.fields(AppOptions))


def _is_sequence_option(name: str) -> bool:
    """Options AppOptions stores as tuples (``global_prefix`` itself is a plain string)."""
    return name.startswith("global_") and name != "global_prefix"


def _sample(name: str) -> Any:
    """A value for option ``name`` that differs from its default and survives ``Lauren`` unchanged."""
    default = option_default(name)
    if isinstance(default, bool):
        return not default
    if _is_sequence_option(name):
        return [type(f"Marker_{name}", (), {})]
    if name == "mounts":
        return {"/sub": object()}
    return object()


class TestLaurenForwardsEveryOption:
    @pytest.fixture
    def captured(self):
        """Run ``Lauren._build_compiled`` against a fake factory and return the options it was given."""
        seen: dict[str, Any] = {}

        def fake_create(root, **kwargs):
            seen.update(kwargs)
            return mock.MagicMock()

        with mock.patch.object(LaurenFactory, "create", staticmethod(fake_create)):
            yield seen

    @pytest.mark.parametrize(
        "name", [n for n in APP_OPTION_NAMES if not n.startswith(("openapi", "docs_url", "redoc_url"))]
    )
    def test_each_option_reaches_the_factory(self, name, captured):
        value = _sample(name)
        Lauren(**{name: value})._compile_now()

        forwarded = captured["options"].as_kwargs()[name]
        if _is_sequence_option(name):
            assert forwarded == tuple(value)
        elif name == "mounts":
            assert forwarded == value
        else:
            assert forwarded is value

    def test_options_object_is_forwarded_whole(self, captured):
        opts = AppOptions(max_body_size=7, error_format="rfc9457", root_path="/api", default_timeout=3.0)
        Lauren(options=opts)._compile_now()

        forwarded = captured["options"]
        assert (forwarded.max_body_size, forwarded.error_format, forwarded.root_path) == (
            7,
            "rfc9457",
            "/api",
        )
        assert forwarded.default_timeout == 3.0

    def test_lauren_keeps_its_docs_defaults(self, captured):
        Lauren()._compile_now()

        forwarded = captured["options"]
        assert (forwarded.openapi_url, forwarded.docs_url, forwarded.redoc_url) == (
            "/openapi.json",
            "/docs",
            "/redoc",
        )
        assert forwarded.openapi_info == {"title": "lauren application", "version": "1.0.0"}


class TestOpenApiSpellings:
    def test_openapi_info_is_accepted_directly(self):
        app = Lauren(openapi_info={"title": "Direct", "version": "9"})

        assert (app.title, app.version) == ("Direct", "9")

    def test_title_and_openapi_info_conflict(self):
        with pytest.raises(OpenAPISchemaError) as caught:
            Lauren(title="x", openapi_info={"title": "y"})

        assert caught.value.detail["reason"] == "conflicting_config"

    def test_servers_and_openapi_servers_conflict(self):
        with pytest.raises(OpenAPISchemaError):
            Lauren(servers=[{"url": "/a"}], openapi_servers=[{"url": "/b"}])

    def test_openapi_config_conflicts_with_every_legacy_spelling(self):
        from lauren import OpenAPIConfig

        with pytest.raises(OpenAPISchemaError) as caught:
            Lauren(openapi=OpenAPIConfig(), docs_url="/d", openapi_info={"title": "t"})

        assert caught.value.detail["options"] == ["openapi_info", "docs_url"]


class TestFoldingFlatKwargsAndOptions:
    def test_flat_keywords_become_the_options(self):
        assert fold_options(None, {"max_body_size": 5}).max_body_size == 5

    def test_an_options_value_is_returned_unchanged_when_nothing_else_is_given(self):
        opts = AppOptions(max_body_size=5)

        assert fold_options(opts, {"max_body_size": option_default("max_body_size")}) is opts

    def test_the_same_option_both_ways_is_an_error_naming_it(self):
        with pytest.raises(DecoratorUsageError) as caught:
            fold_options(AppOptions(max_body_size=5), {"max_body_size": 9, "debug": True})

        assert caught.value.detail["reason"] == "duplicate_option"
        assert caught.value.detail["options"] == ["debug", "max_body_size"]

    def test_options_must_be_an_app_options(self):
        with pytest.raises(DecoratorUsageError):
            fold_options({"max_body_size": 5}, {})  # type: ignore[arg-type]

    def test_unknown_names_are_a_type_error(self):
        with pytest.raises(TypeError, match="not_an_option"):
            fold_options(None, {"not_an_option": 1})

    def test_sequences_are_snapshotted_as_tuples(self):
        guards = [type("G", (), {"can_activate": lambda self, ctx: True})]
        opts = AppOptions(global_guards=guards, mounts={"/a": object()})
        guards.clear()

        assert len(opts.global_guards) == 1
        assert isinstance(opts.global_guards, tuple)

    @pytest.mark.parametrize(
        ("name", "value", "expected"),
        [
            ("max_body_size", 1_048_576, True),
            ("max_body_size", 5, False),
            ("global_guards", [], True),
            ("global_guards", (), True),
            ("global_guards", [object], False),
            ("debug", False, True),
            ("debug", True, False),
        ],
    )
    def test_is_default(self, name, value, expected):
        assert is_default(name, value) is expected

    def test_an_exotic_value_is_never_the_default(self):
        class Hostile:
            def __eq__(self, other):
                raise RuntimeError("no")

            __hash__ = None  # type: ignore[assignment]

        assert is_default("max_body_size", Hostile()) is False


@controller("/")
class _PingController:
    @get("/ping")
    async def ping(self) -> dict:
        return {"ok": True}


@module(controllers=[_PingController])
class _PingModule: ...


class TestCreateWithOptions:
    def test_options_give_the_same_app_as_flat_keywords(self):
        flat = LaurenFactory.create(_PingModule, max_body_size=77, error_format="rfc9457", root_path="/api")
        folded = LaurenFactory.create(
            _PingModule, options=AppOptions(max_body_size=77, error_format="rfc9457", root_path="/api")
        )

        assert (folded._max_body_size, folded.error_format, folded._root_path) == (
            flat._max_body_size,
            flat.error_format,
            flat._root_path,
        )

    def test_the_same_option_both_ways_fails_at_create(self):
        with pytest.raises(DecoratorUsageError) as caught:
            LaurenFactory.create(_PingModule, options=AppOptions(max_body_size=77), max_body_size=99)

        assert caught.value.detail["options"] == ["max_body_size"]

    def test_a_flat_keyword_equal_to_its_default_is_not_a_conflict(self):
        app = LaurenFactory.create(_PingModule, options=AppOptions(max_body_size=77), lazy_startup=True)

        assert app._max_body_size == 77

    def test_create_context_accepts_options(self):
        ctx = LaurenFactory.create_context(_PingModule, options=AppOptions(max_body_size=77))

        assert ctx is not None

    def test_one_options_value_configures_both_front_doors(self):
        opts = AppOptions(max_body_size=77, error_format="rfc9457")
        factory_app = LaurenFactory.create(_PingModule, options=opts)
        lauren = Lauren(options=opts)
        lauren_app = lauren._compile_now()

        assert factory_app._max_body_size == lauren_app._max_body_size == 77
        assert factory_app.error_format == lauren_app.error_format == "rfc9457"
