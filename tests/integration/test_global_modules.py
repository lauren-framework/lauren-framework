"""``@module(is_global=True)``: a module's exports become visible app-wide (F25, PRD section 5.4)."""

import pytest

from lauren import (
    LaurenFactory,
    controller,
    get,
    injectable,
    module,
)
from lauren.exceptions import (
    DecoratorUsageError,
    MissingProviderError,
    ProtocolAmbiguityError,
)
from lauren.testing import TestClient


@injectable()
class ConfigService:
    value = "from-config"


@injectable()
class SecretService:
    value = "private"


@module(providers=[ConfigService, SecretService], exports=[ConfigService], is_global=True)
class CoreConfigModule: ...


def _consumer(name: str, service: type) -> type:
    @controller(f"/{name}")
    class Ctl:
        def __init__(self, dep: service) -> None:  # type: ignore[valid-type]
            self.dep = dep

        @get("/")
        async def read(self) -> dict:
            return {"value": self.dep.value}

    @module(controllers=[Ctl])
    class Feature: ...

    return Feature


class TestVisibility:
    def test_exports_are_visible_without_an_import(self):
        feature = _consumer("c", ConfigService)

        @module(imports=[feature, CoreConfigModule])
        class Root: ...

        with TestClient(LaurenFactory.create(Root)) as client:
            assert client.get("/c/").json() == {"value": "from-config"}

    def test_private_providers_stay_private(self):
        feature = _consumer("c", SecretService)

        @module(imports=[feature, CoreConfigModule])
        class Root: ...

        with pytest.raises(MissingProviderError):
            LaurenFactory.create(Root)

    def test_without_the_flag_an_import_is_required(self):
        @module(providers=[ConfigService], exports=[ConfigService])
        class PlainConfigModule: ...

        feature = _consumer("c", ConfigService)

        @module(imports=[feature, PlainConfigModule])
        class Root: ...

        with pytest.raises(MissingProviderError):
            LaurenFactory.create(Root)

    def test_a_global_module_must_still_be_reachable(self):
        feature = _consumer("c", ConfigService)

        @module(imports=[feature])  # CoreConfigModule is never imported: it is never compiled
        class Root: ...

        with pytest.raises(MissingProviderError):
            LaurenFactory.create(Root)

    def test_every_module_sees_the_export_including_transitive_ones(self):
        deep = _consumer("deep", ConfigService)

        @module(imports=[deep])
        class Middle: ...

        @module(imports=[Middle, CoreConfigModule])
        class Root: ...

        with TestClient(LaurenFactory.create(Root)) as client:
            assert client.get("/deep/").status_code == 200

    def test_global_modules_are_recorded_on_the_graph_and_in_the_manifest(self):
        @module(imports=[CoreConfigModule])
        class Root: ...

        app = LaurenFactory.create(Root)

        assert app.module_graph.global_modules == frozenset({CoreConfigModule})
        assert app.describe().sections["global_modules"] == [
            f"{CoreConfigModule.__module__}.CoreConfigModule"
        ]


class TestAmbiguity:
    def test_two_global_modules_exporting_one_token_are_ambiguous(self):
        class Greeter:
            value = "?"

        @injectable(provides=[Greeter])
        class English:
            value = "hello"

        @injectable(provides=[Greeter])
        class French:
            value = "bonjour"

        @module(providers=[English], exports=[English], is_global=True)
        class GlobalEnglish: ...

        @module(providers=[French], exports=[French], is_global=True)
        class GlobalFrench: ...

        feature = _consumer("c", Greeter)

        @module(imports=[feature, GlobalEnglish, GlobalFrench])
        class Root: ...

        with pytest.raises(ProtocolAmbiguityError):
            LaurenFactory.create(Root)

    def test_one_global_module_exporting_the_token_is_not_ambiguous(self):
        class Greeter:
            value = "?"

        @injectable(provides=[Greeter])
        class English:
            value = "hello"

        @module(providers=[English], exports=[English], is_global=True)
        class GlobalEnglish: ...

        feature = _consumer("c", Greeter)

        @module(imports=[feature, GlobalEnglish])
        class Root: ...

        with TestClient(LaurenFactory.create(Root)) as client:
            assert client.get("/c/").json() == {"value": "hello"}


class TestDecorator:
    def test_is_global_must_be_a_bool(self):
        with pytest.raises(DecoratorUsageError) as caught:

            @module(is_global="yes")  # type: ignore[arg-type]
            class Bad: ...

        assert caught.value.detail["reason"] == "invalid_is_global"

    def test_the_flag_is_recorded_on_the_module_metadata(self):
        from lauren.reflect import reflect_module

        assert reflect_module(CoreConfigModule).is_global is True

        @module()
        class Plain: ...

        assert reflect_module(Plain).is_global is False
