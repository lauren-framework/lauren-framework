"""``@module(prefix=..., guards=..., ...)``: decoration-time validation and own-class metadata."""

from __future__ import annotations

import pytest

from lauren import (
    DecoratorUsageError,
    ExceptionHandlerConfigError,
    GuardConfigError,
    InterceptorConfigError,
    LaurenFactory,
    MetadataInheritanceError,
    MiddlewareConfigError,
    MetadataKey,
    controller,
    exception_handler,
    get,
    interceptor,
    middleware,
    module,
    set_metadata,
)
from lauren.reflect import get_module_metadata, reflect_module


class Allow:
    async def can_activate(self, ctx) -> bool:
        return True


class Wrap:
    async def intercept(self, ctx, call_handler):
        return await call_handler.handle()


@middleware()
class Pass:
    async def dispatch(self, request, call_next):
        return await call_next(request)


@exception_handler(KeyError)
class Handle:
    def catch(self, exc, request):
        return None


def test_module_without_routing_options_has_neutral_defaults() -> None:
    @module()
    class Plain: ...

    meta = reflect_module(Plain)
    assert meta is not None
    assert meta.prefix == ""
    assert (meta.guards, meta.interceptors, meta.middlewares, meta.exception_handlers) == ((), (), (), ())
    assert meta.tags == ()
    assert meta.metadata == {}
    assert meta.on_disconnect is None


def test_prefix_is_stored() -> None:
    @module(prefix="/admin")
    class Admin: ...

    assert reflect_module(Admin).prefix == "/admin"  # type: ignore[union-attr]


@pytest.mark.parametrize("prefix", ["/", "", "/tenants/{tenant_id}", "/a/b/", "/{version:int}"])
def test_prefix_accepts_paths_and_parameters(prefix: str) -> None:
    @module(prefix=prefix)
    class Ok: ...

    assert reflect_module(Ok).prefix == prefix  # type: ignore[union-attr]


@pytest.mark.parametrize(
    ("prefix", "reason"),
    [
        (42, "invalid_prefix"),
        (None, "invalid_prefix"),
        ("admin", "invalid_prefix"),
        ("/a/{*rest}", "wildcard_in_prefix"),
        ("/a/{rest:path}", "wildcard_in_prefix"),
        ("/a/{bad", "bad_template"),
    ],
)
def test_malformed_prefix_is_rejected_at_decoration(prefix: object, reason: str) -> None:
    with pytest.raises(DecoratorUsageError) as info:

        @module(prefix=prefix)  # type: ignore[arg-type]
        class Bad: ...

    assert info.value.detail["decorator"] == "module"
    assert info.value.detail["option"] == "prefix"
    assert info.value.detail["reason"] == reason
    assert "Bad" in info.value.message


def test_policy_classes_are_validated_like_the_use_decorators() -> None:
    class NoGuard: ...

    class NoInterceptor: ...

    class NoMiddleware: ...

    class NoHandler: ...

    with pytest.raises(GuardConfigError, match="can_activate"):
        module(guards=[NoGuard])
    with pytest.raises(InterceptorConfigError, match="intercept"):
        module(interceptors=[NoInterceptor])
    with pytest.raises(MiddlewareConfigError, match="dispatch"):
        module(middlewares=[NoMiddleware])
    with pytest.raises(ExceptionHandlerConfigError, match="exception_handler"):
        module(exception_handlers=[NoHandler])


def test_none_policy_entries_are_dropped() -> None:
    @module(
        guards=[Allow, None], interceptors=[None, Wrap], middlewares=[None], exception_handlers=[Handle, None]
    )
    class Mixed: ...

    meta = reflect_module(Mixed)
    assert meta.guards == (Allow,)  # type: ignore[union-attr]
    assert meta.interceptors == (Wrap,)  # type: ignore[union-attr]
    assert meta.middlewares == ()  # type: ignore[union-attr]
    assert meta.exception_handlers == (Handle,)  # type: ignore[union-attr]


@pytest.mark.parametrize(
    ("option", "error"),
    [
        ("guards", GuardConfigError),
        ("interceptors", InterceptorConfigError),
        ("middlewares", MiddlewareConfigError),
        ("exception_handlers", ExceptionHandlerConfigError),
    ],
)
def test_a_lone_class_instead_of_a_list_is_a_clear_error(option: str, error: type[Exception]) -> None:
    with pytest.raises(error, match=rf"{option}=\[") as info:
        module(**{option: Allow})  # type: ignore[arg-type]

    assert info.value.detail["option"] == option  # type: ignore[attr-defined]


def test_tags_must_be_a_list_of_strings() -> None:
    @module(tags=["admin", "internal"])
    class Tagged: ...

    assert reflect_module(Tagged).tags == ("admin", "internal")  # type: ignore[union-attr]
    for bad in ("admin", [1], [""], 5):
        with pytest.raises(DecoratorUsageError) as info:
            module(tags=bad)(type("Bad", (), {}))  # type: ignore[arg-type]
        assert info.value.detail["option"] == "tags"


def test_metadata_is_attached_as_set_metadata_and_declared_on_the_meta() -> None:
    @module(metadata={"audit": True, "tier": "gold"})
    class Meta: ...

    assert reflect_module(Meta).metadata == {"audit": True, "tier": "gold"}  # type: ignore[union-attr]
    # Routes read the module class's own set_metadata storage, which decorators stack onto.
    from lauren._metadata import own_metadata

    assert own_metadata(Meta)[0] == {"audit": True, "tier": "gold"}


def test_metadata_accepts_typed_keys_and_validates_the_mapping() -> None:
    Public = MetadataKey("test.module_public", default=False)

    @module(metadata={Public: True})
    class Typed: ...

    assert reflect_module(Typed).metadata == {"test.module_public": True}  # type: ignore[union-attr]
    from lauren._metadata import own_metadata

    values, keys = own_metadata(Typed)
    assert values == {"test.module_public": True}
    assert keys["test.module_public"] is Public
    with pytest.raises(DecoratorUsageError) as info:
        module(metadata={1: "x"})(type("Bad", (), {}))  # type: ignore[dict-item]
    assert info.value.detail["option"] == "metadata"
    with pytest.raises(DecoratorUsageError):
        module(metadata=["audit"])(type("Bad2", (), {}))  # type: ignore[arg-type]


def test_metadata_stacks_with_set_metadata_on_the_class() -> None:
    @set_metadata("owner", "platform")
    @module(metadata={"audit": True})
    class Both: ...

    from lauren._metadata import own_metadata

    assert own_metadata(Both)[0] == {"audit": True, "owner": "platform"}


def test_lifetime_defaults_are_validated_like_the_controller_options() -> None:
    @module(on_disconnect="cancel", timeout=2.5)
    class Fast: ...

    meta = reflect_module(Fast)
    assert (meta.on_disconnect, meta.timeout) == ("cancel", 2.5)  # type: ignore[union-attr]
    with pytest.raises(DecoratorUsageError) as info:
        module(on_disconnect="abort")(type("Bad", (), {}))
    assert info.value.detail["option"] == "on_disconnect"
    with pytest.raises(DecoratorUsageError) as info:
        module(timeout=-1)(type("Bad2", (), {}))
    assert info.value.detail["option"] == "timeout"


def test_bare_module_usage_is_still_rejected() -> None:
    with pytest.raises(DecoratorUsageError):
        module(type("Bare", (), {}))  # type: ignore[call-overload]


def test_get_module_metadata_exposes_the_routing_section() -> None:
    @module(prefix="/x", guards=[Allow], tags=["x"])
    class Reflected: ...

    reflected = get_module_metadata(Reflected)
    assert reflected is not None
    assert reflected.meta.prefix == "/x"
    assert reflected.meta.guards == (Allow,)


def test_a_subclass_of_a_prefixed_module_is_not_a_module_until_redecorated() -> None:
    @controller("/c")
    class C:
        @get("/")
        async def index(self) -> dict:
            return {}

    @module(controllers=[C], prefix="/admin", guards=[Allow])
    class Base: ...

    class Child(Base): ...

    @module(imports=[Child])
    class App: ...

    with pytest.raises(MetadataInheritanceError):
        LaurenFactory.create(App)


def test_a_redecorated_subclass_does_not_inherit_the_prefix() -> None:
    @module(prefix="/admin", guards=[Allow], tags=["a"], metadata={"k": 1})
    class Base: ...

    @module()
    class Child(Base): ...

    meta = reflect_module(Child)
    assert meta.prefix == ""  # type: ignore[union-attr]
    assert meta.guards == ()  # type: ignore[union-attr]
    assert meta.tags == ()  # type: ignore[union-attr]
    from lauren._metadata import own_metadata

    # The metadata storage is read from each class's own ``__dict__``.
    assert own_metadata(Child)[0] == {}


def test_policy_classes_need_no_injectable_decoration() -> None:
    # Guards named by a module are auto-registered at startup like controller guards.
    @controller("/ping")
    class Ping:
        @get("/")
        async def ping(self) -> dict:
            return {"ok": True}

    @interceptor()
    class Tag:
        async def intercept(self, ctx, call_handler):
            return await call_handler.handle()

    @module(controllers=[Ping], interceptors=[Tag], guards=[Allow])
    class App: ...

    app = LaurenFactory.create(App)
    assert Tag in {p.cls for p in app.container.all_providers()}
    assert Allow in {p.cls for p in app.container.all_providers()}
