"""Configurable modules in a running application (F25, PRD section 5.3).

The shared-logging-module pattern (a ``for_root`` imported from two feature modules)
collided with itself; here the same configuration imported twice is one module,
different configurations fail with both call sites, services keep their
lifecycle, and the options of ``for_root_async`` come from DI.
"""

from dataclasses import dataclass
from typing import Annotated

import pytest

from lauren import (
    ConfigurableModule,
    LaurenFactory,
    controller,
    get,
    injectable,
    module,
    post_construct,
    pre_destruct,
)
from lauren.config import ConfigModule
from lauren.exceptions import ModuleExportViolation, StartupError
from lauren.testing import Test, TestClient
from lauren.validation import Ge

LIFECYCLE: list[str] = []


@dataclass(frozen=True, slots=True)
class MailerOptions:
    transport: str = "smtp"
    host: str = "localhost"
    port: Annotated[int, Ge(1)] = 25


@injectable()
class MailerService:
    def __init__(self, options: MailerOptions) -> None:
        self.options = options

    @post_construct
    async def connect(self) -> None:
        LIFECYCLE.append(f"connect:{self.options.host}")

    @pre_destruct
    async def close(self) -> None:
        LIFECYCLE.append(f"close:{self.options.host}")


@module(providers=[MailerService], exports=[MailerService])
class MailerModule(ConfigurableModule[MailerOptions]):
    """Configure with MailerModule.for_root(...) or MailerModule.for_root_async(...)."""


@pytest.fixture(autouse=True)
def _clear_lifecycle():
    LIFECYCLE.clear()


def _feature(name: str, mailer_module: type) -> tuple[type, type]:
    """A feature module with a controller that injects the mailer, importing ``mailer_module``."""

    @controller(f"/{name}")
    class Ctl:
        def __init__(self, mailer: MailerService) -> None:
            self.mailer = mailer

        @get("/host")
        async def host(self) -> dict:
            return {"host": self.mailer.options.host, "feature": name}

    @module(controllers=[Ctl], imports=[mailer_module])
    class Feature: ...

    Feature.__name__ = f"{name.title()}Feature"
    return Feature, Ctl


class TestSharedConfiguration:
    def test_two_feature_modules_import_the_same_configuration(self):
        """The shared-module probe: one ``for_root`` imported from two modules is one module."""
        options = MailerOptions(host="smtp.internal")
        users, _ = _feature("users", MailerModule.for_root(options))
        billing, _ = _feature("billing", MailerModule.for_root(MailerOptions(host="smtp.internal")))

        @module(imports=[users, billing])
        class Root: ...

        app = LaurenFactory.create(Root)

        with TestClient(app) as client:
            assert client.get("/users/host").json() == {"host": "smtp.internal", "feature": "users"}
            assert client.get("/billing/host").json() == {"host": "smtp.internal", "feature": "billing"}
        assert LIFECYCLE == ["connect:smtp.internal", "close:smtp.internal"]

    def test_services_inside_a_configured_module_run_their_lifecycle_once(self):
        users, _ = _feature("users", MailerModule.for_root(MailerOptions(host="once")))
        billing, _ = _feature("billing", MailerModule.for_root(MailerOptions(host="once")))

        @module(imports=[users, billing])
        class Root: ...

        with TestClient(LaurenFactory.create(Root)):
            pass

        assert LIFECYCLE.count("connect:once") == 1
        assert LIFECYCLE.count("close:once") == 1

    def test_different_configurations_fail_with_both_call_sites(self):
        users, _ = _feature("users", MailerModule.for_root(MailerOptions(host="one")))
        billing, _ = _feature("billing", MailerModule.for_root(MailerOptions(host="two")))

        @module(imports=[users, billing])
        class Root: ...

        with pytest.raises(ModuleExportViolation) as caught:
            LaurenFactory.create(Root)

        detail = caught.value.detail
        assert detail["template"] == "MailerModule"
        assert len(set(detail["call_sites"])) == 2
        assert "is_global=True" in detail["hints"][0]

    def test_one_global_configuration_serves_every_module_without_imports(self):
        @controller("/ping")
        class Ctl:
            def __init__(self, mailer: MailerService) -> None:
                self.mailer = mailer

            @get("/")
            async def ping(self) -> dict:
                return {"host": self.mailer.options.host}

        @module(controllers=[Ctl])
        class Feature: ...

        @module(imports=[Feature, MailerModule.for_root(MailerOptions(host="global"), is_global=True)])
        class Root: ...

        with TestClient(LaurenFactory.create(Root)) as client:
            assert client.get("/ping/").json() == {"host": "global"}

    def test_feature_modules_extend_the_global_configuration(self):
        @injectable()
        class WelcomeMailer:
            def __init__(self, mailer: MailerService) -> None:
                self.mailer = mailer

        WelcomeFeature = MailerModule.feature_module(
            name="welcome", providers=[WelcomeMailer], exports=[WelcomeMailer]
        )

        @controller("/welcome")
        class Ctl:
            def __init__(self, welcome: WelcomeMailer) -> None:
                self.welcome = welcome

            @get("/")
            async def host(self) -> dict:
                return {"host": self.welcome.mailer.options.host}

        @module(controllers=[Ctl], imports=[WelcomeFeature])
        class Feature: ...

        @module(imports=[Feature, MailerModule.for_root(MailerOptions(host="feature"), is_global=True)])
        class Root: ...

        with TestClient(LaurenFactory.create(Root)) as client:
            assert client.get("/welcome/").json() == {"host": "feature"}


class TestUnconfiguredTemplate:
    def test_importing_the_template_fails_startup_with_the_fix(self):
        @module(imports=[MailerModule])
        class Root: ...

        with pytest.raises(StartupError) as caught:
            LaurenFactory.create(Root)

        assert caught.value.detail["reason"] == "unconfigured_module"
        assert "MailerModule.for_root(...)" in str(caught.value)


@dataclass(frozen=True)
class AppSettings:
    smtp_host: str = "localhost"
    smtp_port: int = 25


class TestForRootAsync:
    def test_options_come_from_a_provider(self):
        mailer = MailerModule.for_root_async(
            use_factory=lambda s: MailerOptions(host=s.smtp_host, port=s.smtp_port),
            injects=[AppSettings],
            imports=[
                ConfigModule.for_root(
                    AppSettings, environ={"SMTP_HOST": "from-settings", "SMTP_PORT": "2525"}
                )
            ],
        )
        feature, _ = _feature("users", mailer)

        @module(imports=[feature])
        class Root: ...

        with TestClient(LaurenFactory.create(Root)) as client:
            assert client.get("/users/host").json()["host"] == "from-settings"
        assert LIFECYCLE == ["connect:from-settings", "close:from-settings"]

    def test_an_async_factory_works(self):
        async def build(settings: AppSettings) -> MailerOptions:
            return MailerOptions(host=f"async-{settings.smtp_host}")

        mailer = MailerModule.for_root_async(
            use_factory=build,
            injects=[AppSettings],
            imports=[ConfigModule.for_root(AppSettings, environ={"SMTP_HOST": "h"})],
        )
        feature, _ = _feature("users", mailer)

        @module(imports=[feature])
        class Root: ...

        with TestClient(LaurenFactory.create(Root)) as client:
            assert client.get("/users/host").json()["host"] == "async-h"

    def test_invalid_options_fail_when_the_factory_runs_naming_the_module(self):
        mailer = MailerModule.for_root_async(use_factory=lambda: {"port": 0})
        feature, _ = _feature("users", mailer)

        @module(imports=[feature])
        class Root: ...

        app = LaurenFactory.create(Root)  # building is synchronous: the factory has not run
        with pytest.raises(StartupError) as caught:
            with TestClient(app):
                pass

        assert caught.value.detail["module"] == "MailerModule"
        assert caught.value.detail["reason"] == "invalid_module_options"


class TestGlobalExportsOfConfiguredModules:
    def test_export_options_makes_the_options_injectable_everywhere(self):
        @module()
        class OptionsExportingMailer(ConfigurableModule[MailerOptions]):
            export_options = True

        @injectable()
        class ProbeService:
            def __init__(self, options: MailerOptions) -> None:
                self.options = options

        @controller("/probe")
        class Ctl:
            def __init__(self, probe: ProbeService) -> None:
                self.probe = probe

            @get("/")
            async def probe_host(self) -> dict:
                return {"host": self.probe.options.host}

        @module(controllers=[Ctl], providers=[ProbeService])
        class Feature: ...

        @module(imports=[Feature, OptionsExportingMailer.for_root(MailerOptions(host="opt"), is_global=True)])
        class Root: ...

        with TestClient(LaurenFactory.create(Root)) as client:
            assert client.get("/probe/").json() == {"host": "opt"}


class TestOverrides:
    def test_overriding_the_template_replaces_every_configured_instance(self):
        @module(providers=[MailerService], exports=[MailerService])
        class FakeMailer(ConfigurableModule[MailerOptions]): ...

        # The fake is itself configured; the override substitutes it for the template's instances.
        fake = FakeMailer.for_root(MailerOptions(host="fake"))
        users, _ = _feature("users", MailerModule.for_root(MailerOptions(host="real")))

        @module(imports=[users])
        class Root: ...

        app = Test.create_testing_module(Root).override_module(MailerModule).with_module(fake).compile()

        with TestClient(app) as client:
            assert client.get("/users/host").json()["host"] == "fake"
