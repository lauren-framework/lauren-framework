"""An application assembled from plugins and configurable modules, end to end (F25).

Three plugins (request id, logging, security headers) and two configurable
modules (the mailer configured statically, the logging module configured from the
typed settings with ``for_root_async``) make one app. The manifest reports the
final global middleware order and the global modules, so the assembly is
auditable.
"""

from dataclasses import dataclass

from lauren import (
    AppBuilder,
    ConfigurableModule,
    LaurenFactory,
    LaurenPlugin,
    controller,
    get,
    injectable,
    middleware,
    module,
    post_construct,
)
from lauren.config import ConfigModule
from lauren.testing import TestClient


@dataclass(frozen=True)
class AppSettings:
    log_level: str = "info"
    smtp_host: str = "localhost"


@dataclass(frozen=True, slots=True)
class LoggingOptions:
    level: str = "info"


@injectable()
class AuditLog:
    def __init__(self, options: LoggingOptions) -> None:
        self.level = options.level
        self.lines: list[str] = []
        self.started = False

    @post_construct
    async def start(self) -> None:
        self.started = True


@module(providers=[AuditLog], exports=[AuditLog])
class LoggingModule(ConfigurableModule[LoggingOptions]):
    """Configure with for_root / for_root_async."""


@dataclass(frozen=True, slots=True)
class MailerOptions:
    host: str = "localhost"


@injectable()
class Mailer:
    def __init__(self, options: MailerOptions) -> None:
        self.options = options


@module(providers=[Mailer], exports=[Mailer])
class MailerModule(ConfigurableModule[MailerOptions]): ...


@middleware()
class RequestId:
    async def dispatch(self, request, call_next):
        response = await call_next(request)
        return response.with_header("x-request-id", "req-1")


@middleware()
class RequestLog:
    def __init__(self, log: AuditLog) -> None:
        self.log = log

    async def dispatch(self, request, call_next):
        response = await call_next(request)
        self.log.lines.append(f"{request.method} {request.path} {response.status}")
        return response


@middleware()
class SecurityHeaders:
    async def dispatch(self, request, call_next):
        response = await call_next(request)
        return response.with_header("x-content-type-options", "nosniff")


@middleware()
class UserMiddleware:
    async def dispatch(self, request, call_next):
        response = await call_next(request)
        return response.with_header("x-user-mw", "1")


class RequestIdPlugin(LaurenPlugin):
    name = "request-id"

    def on_app_init(self, app: AppBuilder) -> None:
        app.add_global_middleware(RequestId, position="outermost")


class LoggingPlugin(LaurenPlugin):
    name = "logging"
    requires = ("request-id",)

    def on_app_init(self, app: AppBuilder) -> None:
        app.add_module(
            LoggingModule.for_root_async(
                use_factory=lambda settings: LoggingOptions(level=settings.log_level),
                injects=[AppSettings],
            ),
            is_global=True,
        )
        app.add_global_middleware(RequestLog)  # "outer": after the session engine, before the user's list


class SecurityHeadersPlugin(LaurenPlugin):
    name = "security-headers"

    def on_app_init(self, app: AppBuilder) -> None:
        app.add_global_middleware(SecurityHeaders, position="inner")
        app.add_manifest_section("security", lambda built: {"headers": ["x-content-type-options"]})


@controller("/")
class HomeController:
    def __init__(self, mailer: Mailer, log: AuditLog) -> None:
        self.mailer = mailer
        self.log = log

    @get("/")
    async def home(self) -> dict:
        return {"smtp": self.mailer.options.host, "log_level": self.log.level, "started": self.log.started}


@module(
    controllers=[HomeController],
    imports=[
        ConfigModule.for_root(AppSettings, environ={"LOG_LEVEL": "debug", "SMTP_HOST": "mail.internal"}),
        MailerModule.for_root(MailerOptions(host="mail.internal"), is_global=True),
    ],
)
class AppModule: ...


def _build():
    return LaurenFactory.create(
        AppModule,
        global_middlewares=[UserMiddleware],
        plugins=[RequestIdPlugin(), LoggingPlugin(), SecurityHeadersPlugin()],
    )


def test_the_assembled_app_serves_requests_through_the_documented_chain():
    app = _build()

    with TestClient(app) as client:
        response = client.get("/")

        assert response.json() == {"smtp": "mail.internal", "log_level": "debug", "started": True}
        assert response.headers["x-request-id"] == "req-1"
        assert response.headers["x-user-mw"] == "1"
        assert response.headers["x-content-type-options"] == "nosniff"
        log = client.resolve(AuditLog)
        assert log.lines == ["GET / 200"]


def test_the_manifest_reports_the_final_order_the_plugins_and_the_global_modules():
    manifest = _build().describe()
    qualified = lambda cls: f"{cls.__module__}.{cls.__qualname__}"  # noqa: E731

    assert manifest.globals.middlewares == (
        qualified(RequestId),
        qualified(RequestLog),
        qualified(UserMiddleware),
        qualified(SecurityHeaders),
    )
    plugins = manifest.sections["plugins"]
    assert [p["name"] for p in plugins["installed"]] == ["request-id", "logging", "security-headers"]
    assert plugins["middlewares"] == {
        "outermost": [qualified(RequestId)],
        "outer": [qualified(RequestLog)],
        "inner": [qualified(SecurityHeaders)],
    }
    assert [m["global"] for m in plugins["modules"]] == [True]
    assert len(manifest.sections["global_modules"]) == 2  # the mailer and the plugin's logging module
    assert manifest.sections["security"] == {"headers": ["x-content-type-options"]}
    assert manifest.to_json() == _build().describe().to_json()


def test_two_apps_in_one_process_do_not_share_plugin_state():
    first, second = _build(), _build()

    with TestClient(first) as a, TestClient(second) as b:
        a.get("/")
        assert a.resolve(AuditLog).lines == ["GET / 200"]
        assert b.resolve(AuditLog).lines == []
