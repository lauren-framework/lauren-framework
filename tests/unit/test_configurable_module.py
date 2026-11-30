"""``ConfigurableModule`` templates: ``for_root``, ``for_root_async``, identity and diagnostics (F25)."""

from dataclasses import dataclass, replace
from typing import Annotated, TypedDict

import pytest

from lauren import (
    ConfigurableModule,
    LaurenFactory,
    ModuleParts,
    controller,
    get,
    injectable,
    module,
)
from lauren._di.custom import CustomProvider, Token
from lauren._modules import ModuleGraph
from lauren._modules.configurable import call_site
from lauren.decorators import MODULE_META
from lauren.exceptions import DecoratorUsageError, ModuleExportViolation, StartupError
from lauren.reflect import reflect_configured_module, reflect_module
from lauren.validation import Ge, ValidationPolicy


@dataclass(frozen=True, slots=True)
class MailerOptions:
    host: str = "localhost"
    port: Annotated[int, Ge(1)] = 25


@injectable()
class MailerService:
    def __init__(self, options: MailerOptions) -> None:
        self.options = options


@module(providers=[MailerService], exports=[MailerService])
class MailerModule(ConfigurableModule[MailerOptions]):
    """Mailer template."""


def _meta(cls):
    return cls.__dict__[MODULE_META]


class TestForRoot:
    def test_returns_a_configured_module_built_from_the_template(self):
        configured = MailerModule.for_root(MailerOptions(host="smtp.internal"))
        meta = _meta(configured)

        assert configured.__name__ == "MailerModule[root]"
        assert MailerService in meta.providers
        assert MailerService in meta.exports
        assert configured.__lauren_configured_from__ is MailerModule
        assert configured.__lauren_module_options__ == MailerOptions(host="smtp.internal")

    def test_adds_an_options_provider_under_the_options_class(self):
        meta = _meta(MailerModule.for_root(MailerOptions(host="h")))
        options_providers = [p for p in meta.providers if isinstance(p, CustomProvider)]

        assert len(options_providers) == 1
        assert options_providers[0].provide is MailerOptions
        assert options_providers[0].value == MailerOptions(host="h")

    def test_the_template_is_left_untouched(self):
        before = _meta(MailerModule).providers
        MailerModule.for_root(MailerOptions(host="a"))

        assert _meta(MailerModule).providers == before

    def test_no_arguments_use_the_option_defaults(self):
        configured = MailerModule.for_root()

        assert configured.__lauren_module_options__ == MailerOptions()

    def test_a_mapping_is_validated_into_the_options_type(self):
        configured = MailerModule.for_root({"host": "mapped", "port": "2525"})

        assert configured.__lauren_module_options__ == MailerOptions(host="mapped", port=2525)

    def test_is_global_sets_the_module_flag(self):
        assert _meta(MailerModule.for_root(MailerOptions(), is_global=True)).is_global is True
        assert _meta(MailerModule.for_root(MailerOptions(), is_global=False)).is_global is False

    def test_records_where_it_was_configured(self):
        configured = MailerModule.for_root(MailerOptions(host="where"))

        path, line = configured.__lauren_configured_at__.rsplit(":", 1)
        assert path.endswith("test_configurable_module.py")
        assert int(line) > 0

    def test_call_site_skips_framework_frames(self):
        assert call_site().rsplit(":", 1)[0].endswith("test_configurable_module.py")


class TestIdentity:
    def test_equal_options_give_the_same_class(self):
        assert MailerModule.for_root(MailerOptions(host="same")) is MailerModule.for_root(
            MailerOptions(host="same")
        )

    def test_different_options_give_different_classes(self):
        assert MailerModule.for_root(MailerOptions(host="a")) is not MailerModule.for_root(
            MailerOptions(host="b")
        )

    def test_is_global_is_part_of_the_identity(self):
        assert MailerModule.for_root(MailerOptions(), is_global=True) is not MailerModule.for_root(
            MailerOptions(), is_global=False
        )

    def test_unhashable_options_are_not_memoised(self):
        @dataclass
        class Loose:
            hosts: list

        @module()
        class LooseModule(ConfigurableModule[Loose]): ...

        assert LooseModule.for_root(Loose(["a"])) is not LooseModule.for_root(Loose(["a"]))

    def test_each_template_has_its_own_memo(self):
        @module(providers=[MailerService])
        class OtherModule(ConfigurableModule[MailerOptions]): ...

        assert OtherModule.for_root(MailerOptions(host="m")) is not MailerModule.for_root(
            MailerOptions(host="m")
        )


class TestValidation:
    def test_a_marker_violation_is_a_value_error_at_the_call_site(self):
        with pytest.raises(ValueError, match="MailerModule"):
            MailerModule.for_root(MailerOptions(port=0))

    def test_a_mapping_with_a_bad_value_is_a_value_error(self):
        with pytest.raises(ValueError, match="port"):
            MailerModule.for_root({"port": 0})

    def test_the_wrong_type_is_a_type_error(self):
        with pytest.raises(TypeError, match="MailerOptions"):
            MailerModule.for_root(42)

    def test_options_without_defaults_cannot_be_omitted(self):
        @dataclass(frozen=True)
        class Required:
            dsn: str

        @module()
        class RequiredModule(ConfigurableModule[Required]): ...

        with pytest.raises(TypeError, match="needs Required options"):
            RequiredModule.for_root()

    def test_typeddict_options_are_validated(self):
        class Dict(TypedDict):
            host: str

        @module()
        class DictModule(ConfigurableModule[Dict]): ...

        assert DictModule.for_root({"host": "x"}).__lauren_module_options__ == {"host": "x"}
        with pytest.raises(ValueError, match="host"):
            DictModule.for_root({})

    def test_validation_can_be_switched_off(self):
        @module()
        class TrustingModule(ConfigurableModule[MailerOptions]):
            validate_options = False

        bad = MailerOptions(port=0)
        assert TrustingModule.for_root(bad).__lauren_module_options__ is bad

    def test_a_custom_validation_policy_is_used(self):
        @module()
        class WarnModule(ConfigurableModule[MailerOptions]):
            validate_options = ValidationPolicy(stdlib_models="warn")

        assert WarnModule.for_root({"host": "ok"}).__lauren_module_options__.host == "ok"

    def test_an_untyped_template_passes_the_value_through(self):
        token = Token("UNTYPED_OPTIONS")

        @module()
        class UntypedModule(ConfigurableModule):  # type: ignore[type-arg]
            options_token = token

        assert UntypedModule.for_root({"any": "thing"}).__lauren_module_options__ == {"any": "thing"}
        with pytest.raises(TypeError, match="needs options"):
            UntypedModule.for_root()


class TestTemplateRules:
    def test_a_template_must_be_decorated_with_module(self):
        class Undecorated(ConfigurableModule[MailerOptions]): ...

        with pytest.raises(DecoratorUsageError) as caught:
            Undecorated.for_root()

        assert caught.value.detail["reason"] == "template_not_a_module"

    def test_the_base_class_is_not_a_template(self):
        with pytest.raises(DecoratorUsageError) as caught:
            ConfigurableModule.for_root()

        assert caught.value.detail["reason"] == "not_a_template"

    def test_importing_the_template_fails_phase_one(self):
        @module(imports=[MailerModule])
        class BadRoot: ...

        with pytest.raises(StartupError) as caught:
            LaurenFactory.create(BadRoot)

        assert caught.value.detail["reason"] == "unconfigured_module"
        assert "MailerModule.for_root" in caught.value.detail["hint"]

    def test_a_template_as_the_root_fails_too(self):
        with pytest.raises(StartupError) as caught:
            ModuleGraph().compile(MailerModule)

        assert caught.value.detail["reason"] == "unconfigured_module"

    def test_a_missing_options_token_is_reported(self):
        @module()
        class TokenlessModule(ConfigurableModule):  # type: ignore[type-arg]
            pass

        with pytest.raises(DecoratorUsageError) as caught:
            TokenlessModule.for_root("anything")

        assert caught.value.detail["reason"] == "missing_options_token"

    def test_a_string_options_type_is_resolved_in_the_templates_module(self):
        @module()
        class LazyModule(ConfigurableModule["MailerOptions"]): ...

        assert LazyModule.for_root({"host": "lazy"}).__lauren_module_options__.host == "lazy"


class TestOptionsToken:
    def test_options_token_overrides_the_options_class(self):
        token = Token("MAILER_OPTIONS")

        @module(providers=[MailerService])
        class TokenModule(ConfigurableModule[MailerOptions]):
            options_token = token

        provider = next(p for p in _meta(TokenModule.for_root()).providers if isinstance(p, CustomProvider))
        assert provider.provide is token

    def test_export_options_re_exports_the_provider(self):
        @module()
        class ExportingModule(ConfigurableModule[MailerOptions]):
            export_options = True

        assert MailerOptions in _meta(ExportingModule.for_root()).exports

    def test_provide_options_false_registers_no_provider(self):
        @module(providers=[MailerService])
        class QuietModule(ConfigurableModule[MailerOptions]):
            provide_options = False

        assert all(not isinstance(p, CustomProvider) for p in _meta(QuietModule.for_root()).providers)


class TestModuleParts:
    def test_the_default_parts_are_the_templates_declaration(self):
        parts = MailerModule.module_parts(MailerOptions())

        assert isinstance(parts, ModuleParts)
        assert parts.providers == (MailerService,)
        assert parts.exports == (MailerService,)

    def test_an_override_builds_configuration_dependent_controllers(self):
        def build(prefix: str) -> type:
            @controller(prefix)
            class Prefixed:
                @get("/")
                async def index(self) -> dict:
                    return {}

            return Prefixed

        @module(providers=[MailerService])
        class PrefixedModule(ConfigurableModule[MailerOptions]):
            @classmethod
            def module_parts(cls, options):
                base = super().module_parts(options)
                return replace(base, controllers=(*base.controllers, build(f"/{options.host}")))

        configured = PrefixedModule.for_root(MailerOptions(host="alpha"))

        assert [c.__lauren_controller__.prefix for c in _meta(configured).controllers] == ["/alpha"]

    def test_an_override_blocks_for_root_async(self):
        @module()
        class NeedsValue(ConfigurableModule[MailerOptions]):
            @classmethod
            def module_parts(cls, options):
                return ModuleParts()

        with pytest.raises(DecoratorUsageError) as caught:
            NeedsValue.for_root_async(use_factory=lambda: MailerOptions())

        assert caught.value.detail["reason"] == "module_parts_needs_options"


class TestForRootAsync:
    def test_registers_a_factory_provider_and_merges_imports(self):
        @module(exports=[])
        class SettingsModule: ...

        configured = MailerModule.for_root_async(
            use_factory=lambda host: MailerOptions(host=host),
            injects=["HOST"],
            imports=[SettingsModule],
            is_global=True,
        )
        meta = _meta(configured)
        factory_provider = next(p for p in meta.providers if isinstance(p, CustomProvider))

        assert configured.__name__ == "MailerModule[root_async]"
        assert factory_provider.kind == "factory"
        assert factory_provider.provide is MailerOptions
        assert factory_provider.inject == ("HOST",)
        assert SettingsModule in meta.imports
        assert meta.is_global is True
        assert configured.__lauren_module_options__ is None

    def test_the_factory_must_be_callable(self):
        with pytest.raises(DecoratorUsageError):
            MailerModule.for_root_async(use_factory="nope")  # type: ignore[arg-type]

    def test_the_same_factory_is_one_module(self):
        def factory() -> MailerOptions:
            return MailerOptions()

        assert MailerModule.for_root_async(use_factory=factory) is MailerModule.for_root_async(
            use_factory=factory
        )

    def test_produced_options_are_validated_when_the_factory_runs(self):
        configured = MailerModule.for_root_async(use_factory=lambda: {"port": 0})
        provider = next(p for p in _meta(configured).providers if isinstance(p, CustomProvider))

        with pytest.raises(StartupError) as caught:
            provider.factory()

        assert caught.value.detail["reason"] == "invalid_module_options"
        assert caught.value.detail["module"] == "MailerModule"

    def test_async_factories_are_validated_too(self):
        import asyncio

        async def produce() -> dict:
            return {"port": 0}

        provider = next(
            p
            for p in _meta(MailerModule.for_root_async(use_factory=produce)).providers
            if isinstance(p, CustomProvider)
        )

        with pytest.raises(StartupError):
            asyncio.run(provider.factory())

        good = next(
            p
            for p in _meta(MailerModule.for_root_async(use_factory=lambda: {"host": "ok"})).providers
            if isinstance(p, CustomProvider)
        )
        assert good.factory().host == "ok"


class TestFeatureModule:
    def test_builds_a_named_module_with_its_own_providers(self):
        @injectable()
        class WelcomeMailer:
            def __init__(self, mailer: MailerService) -> None:
                self.mailer = mailer

        feature = MailerModule.feature_module(
            name="welcome", providers=[WelcomeMailer], exports=[WelcomeMailer]
        )
        meta = _meta(feature)

        assert feature.__name__ == "MailerModule.welcome"
        assert meta.providers == (WelcomeMailer,)
        assert meta.exports == (WelcomeMailer,)
        assert feature.__lauren_feature_of__ is MailerModule

    def test_the_name_must_be_an_identifier(self):
        with pytest.raises(DecoratorUsageError):
            MailerModule.feature_module(name="not valid")


class TestReflection:
    def test_reflect_configured_module(self):
        configured = MailerModule.for_root(MailerOptions(host="reflected"), is_global=True)
        info = reflect_configured_module(configured)

        assert info is not None
        assert info.template is MailerModule
        assert info.options == MailerOptions(host="reflected")
        assert (info.is_async, info.is_global) == (False, True)
        assert info.configured_at.endswith(tuple("0123456789"))

    def test_async_configuration_is_flagged(self):
        info = reflect_configured_module(MailerModule.for_root_async(use_factory=MailerOptions))

        assert info is not None and info.is_async and info.options is None

    def test_plain_modules_are_not_configured(self):
        assert reflect_configured_module(MailerModule) is None
        assert reflect_module(MailerModule.for_root()) is not None


class TestEnrichedDuplicateConfiguration:
    def test_two_configurations_name_both_call_sites_and_the_way_out(self):
        @module(imports=[MailerModule.for_root(MailerOptions(host="one"))])
        class FeatureA: ...

        @module(imports=[MailerModule.for_root(MailerOptions(host="two"))])
        class FeatureB: ...

        @module(imports=[FeatureA, FeatureB])
        class Root: ...

        with pytest.raises(ModuleExportViolation) as caught:
            LaurenFactory.create(Root)

        detail = caught.value.detail
        assert detail["template"] == "MailerModule"
        assert len(detail["call_sites"]) == 2
        assert all("test_configurable_module.py" in site for site in detail["call_sites"])
        assert "is_global=True" in detail["hints"][0]
        assert any("is_global=True" in note for note in caught.value.__notes__)

    def test_unrelated_duplicates_keep_the_plain_message(self):
        @module(providers=[MailerService])
        class A: ...

        @module(providers=[MailerService])
        class B: ...

        @module(imports=[A, B])
        class Root: ...

        with pytest.raises(ModuleExportViolation) as caught:
            LaurenFactory.create(Root)

        assert "template" not in caught.value.detail
        assert "declare it once" in caught.value.detail["hints"][0]


class TestEdges:
    def test_an_extra_generic_base_does_not_hide_the_options_type(self):
        from typing import Generic, TypeVar

        extra = TypeVar("extra")

        @module()
        class Mixed(ConfigurableModule[MailerOptions], Generic[extra]): ...

        assert Mixed.for_root({"host": "mixed"}).__lauren_module_options__.host == "mixed"

    def test_an_unresolvable_string_options_type_is_reported(self):
        @module()
        class Ghost(ConfigurableModule["NoSuchOptionsClass"]): ...

        with pytest.raises(DecoratorUsageError) as caught:
            Ghost.for_root({})

        assert caught.value.detail["reason"] == "unresolvable_options_type"

    def test_a_non_dataclass_options_instance_is_trusted(self):
        class Plain:
            def __init__(self, host: str) -> None:
                self.host = host

        @module()
        class PlainModule(ConfigurableModule[Plain]): ...

        value = Plain("p")
        assert PlainModule.for_root(value).__lauren_module_options__ is value

    def test_a_generic_alias_options_type_rejects_a_foreign_value_with_a_type_error(self):
        @module()
        class ListModule(ConfigurableModule[list[str]]): ...

        with pytest.raises(TypeError, match="expects list"):
            ListModule.for_root(5)

    def test_for_root_async_without_an_options_provider_still_merges_imports(self):
        @module()
        class Support: ...

        @module(providers=[MailerService])
        class Quiet(ConfigurableModule[MailerOptions]):
            provide_options = False

        configured = Quiet.for_root_async(use_factory=lambda: MailerOptions(), imports=[Support])

        assert Support in _meta(configured).imports
        assert all(not isinstance(p, CustomProvider) for p in _meta(configured).providers)

    def test_call_site_falls_back_when_every_frame_is_the_framework(self):
        from types import SimpleNamespace
        from unittest import mock

        inner = SimpleNamespace(f_globals={"__name__": "lauren._modules.configurable"}, f_back=None)
        with mock.patch("lauren._modules.configurable.sys._getframe", return_value=inner):
            assert call_site() == "?"
