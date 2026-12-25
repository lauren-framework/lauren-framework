"""The signature of a class is read once, and building instances behaves as if it were read each time."""

from __future__ import annotations

import asyncio
import dataclasses
import functools
import gc
import inspect
import weakref
from collections.abc import Awaitable
from typing import Any, Optional

import pytest

from lauren import LaurenFactory, Scope, injectable, module, post_construct, use_class
from lauren._di import DIContainer
from lauren.testing import Test


@injectable()
class Dep:
    pass


@injectable()
class Other:
    pass


def _build(container: DIContainer, cls: Any) -> Any:
    return asyncio.run(container.resolve(cls, request_cache={}))


def _container(*classes: Any, compiled: bool = True) -> DIContainer:
    container = DIContainer()
    for cls in (Dep, Other, *classes):
        container.register(cls)
    if compiled:
        container.compile()
    return container


@pytest.fixture
def signatures(monkeypatch) -> list[Any]:
    """What ``inspect.signature`` is asked for from now on."""
    seen: list[Any] = []
    real = inspect.signature

    def counted(target: Any, **kwargs: Any) -> Any:
        seen.append(target)
        return real(target, **kwargs)

    monkeypatch.setattr(inspect, "signature", counted)
    return seen


@pytest.mark.parametrize("compiled", [True, False])
def test_the_signature_is_not_read_for_each_instance(signatures, compiled):
    @injectable(scope=Scope.REQUEST)
    class Handler:
        def __init__(self, dep: Dep, *, other: Other) -> None:
            self.got = dep, other

    container = _container(Handler, compiled=compiled)
    _build(container, Handler)
    signatures.clear()
    first, second = _build(container, Handler), _build(container, Handler)
    assert signatures == []
    assert first is not second and first.got == second.got
    assert isinstance(first.got[0], Dep) and isinstance(first.got[1], Other)


def test_a_compiled_container_reads_no_signature_for_the_first_instance(signatures):
    @injectable(scope=Scope.REQUEST)
    class Handler:
        def __init__(self, dep: Dep) -> None: ...

    container = _container(Handler)
    signatures.clear()
    _build(container, Handler)
    assert signatures == []


@pytest.mark.parametrize("compiled", [True, False])
def test_defaults_star_arguments_and_fields(compiled):
    class Missing: ...

    @injectable(scope=Scope.REQUEST)
    class Handler:
        field: Dep

        def __init__(
            self, dep: Dep, *args: Any, number: int = 3, missing: Optional[Missing] = None, **kwargs: Any
        ) -> None:
            self.got = dep, args, number, missing, kwargs

    container = _container(Handler, compiled=compiled)
    for _ in range(2):
        handler = _build(container, Handler)
        assert handler.got == (handler.field, (), 3, None, {})


def test_an_inherited_and_a_new_based_constructor():
    class Base:
        def __init__(self, dep: Dep) -> None:
            self.dep = dep

    @injectable(scope=Scope.REQUEST)
    class Child(Base): ...

    @injectable(scope=Scope.REQUEST)
    class ByNew:
        def __new__(cls, dep: Dep) -> Any:
            self = super().__new__(cls)
            self.dep = dep  # type: ignore[attr-defined]
            return self

    @injectable(scope=Scope.REQUEST)
    @dataclasses.dataclass
    class Data:
        dep: Dep

    container = _container(Child, ByNew, Data)
    for cls in (Child, ByNew, Data):
        assert isinstance(_build(container, cls).dep, Dep)


def _handler() -> Any:
    class Base:
        def __init__(self, dep: Dep, other: Other) -> None:
            self.got = {"dep", "other"}

    @injectable(scope=Scope.REQUEST)
    class Handler(Base): ...

    return Handler


def _one(self: Any, dep: Any) -> None:
    self.got = {"dep"}


def _any(self: Any, **kwargs: Any) -> None:
    self.got = {"any", *kwargs}


def _replace_init(cls: Any) -> set[str]:
    cls.__init__ = _one
    return {"dep"}


def _replace_inherited_init(cls: Any) -> set[str]:
    cls.__mro__[1].__init__ = _one
    return {"dep"}


def _replace_code(cls: Any) -> set[str]:
    cls.__init__.__code__ = _one.__code__  # what code reloaders do
    return {"dep"}


def _replace_by_any(cls: Any) -> set[str]:
    cls.__init__ = _any
    return {"any", "dep", "other"}


def _wrap(cls: Any) -> set[str]:
    init = cls.__init__

    @functools.wraps(init)
    def wrapped(self: Any, *args: Any, **kwargs: Any) -> None:
        init(self, *args, **kwargs)
        self.got.add("wrapped")

    cls.__init__ = wrapped
    return {"dep", "other", "wrapped"}


def _publish_a_signature(cls: Any) -> set[str]:
    cls.__init__ = _any
    parameter = inspect.Parameter("dep", inspect.Parameter.KEYWORD_ONLY)
    cls.__signature__ = inspect.Signature([parameter])
    return {"any", "dep"}


def _replace_new(cls: Any) -> set[str]:
    def new(cls: Any, dep: Any) -> Any:
        return object.__new__(cls)

    cls.__new__ = new
    cls.__init__ = _any
    # Python reads the signature of ``__new__`` or ``__init__`` here, depending on its version.
    return {"any", *(name for name in ("dep", "other") if name in _accepts(cls))}


def _accepts(cls: Any) -> set[str]:
    parameters = inspect.signature(cls).parameters
    if any(p.kind is p.VAR_KEYWORD for p in parameters.values()):
        return {"dep", "other"}
    return set(parameters)


@pytest.mark.parametrize("built_before", [True, False])
@pytest.mark.parametrize(
    "replace",
    [_replace_init, _replace_inherited_init, _replace_code, _replace_by_any, _wrap, _publish_a_signature, _replace_new],
)  # fmt: skip
def test_a_constructor_replaced_after_registration_counts(replace, built_before):
    """The dependencies stay those of registration; what the new signature refuses is dropped."""
    Handler = _handler()
    container = _container(Handler)
    if built_before:
        assert _build(container, Handler).got == {"dep", "other"}
    expected = replace(Handler)
    assert _build(container, Handler).got == expected
    assert _build(container, Handler).got == expected


def test_a_signature_that_cannot_be_read(signatures):
    class Meta(type):
        @property
        def __signature__(cls) -> Any:
            raise ValueError("unreadable")

    @injectable(scope=Scope.REQUEST)
    class Handler: ...

    container = _container(Handler)

    class Unreadable(metaclass=Meta):
        def __init__(self, **kwargs: Any) -> None:
            self.kwargs = kwargs

    provider = container._providers[Handler]
    provider.cls = Unreadable
    provider.deps = (("dep", Dep),)
    with pytest.raises(ValueError, match="unreadable"):
        inspect.signature(Unreadable)
    for _ in range(2):
        built = asyncio.run(container._construct(provider, Handler, {}, {}))
        assert isinstance(built.kwargs["dep"], Dep)


def test_a_metaclass_that_builds_the_instance():
    class Meta(type):
        def __call__(cls, dep: Dep) -> Any:
            instance = super().__call__()
            instance.dep = dep
            return instance

    @injectable(scope=Scope.REQUEST)
    class Handler(metaclass=Meta): ...

    container = _container(Handler)
    assert isinstance(_build(container, Handler).dep, Dep)
    assert isinstance(_build(container, Handler).dep, Dep)


def test_an_override_has_a_signature_of_its_own():
    @injectable(scope=Scope.REQUEST)
    class Handler:
        def __init__(self, dep: Dep) -> None: ...

    @injectable(scope=Scope.REQUEST)
    class Fake:
        def __init__(self, other: Other) -> None:
            self.other = other

    @module(providers=[Dep, Other, Handler])
    class App: ...

    app = LaurenFactory.create(App)
    assert isinstance(_build(app.container, Handler), Handler)
    overridden = Test.create_testing_module(App).override_provider(Handler).use_class(Fake).compile()
    for _ in range(2):
        assert isinstance(_build(overridden.container, Handler).other, Other)


def test_two_providers_of_one_token_and_a_class_registered_later():
    @injectable(scope=Scope.REQUEST)
    class Late:
        def __init__(self, dep: Dep) -> None:
            self.dep = dep

    class Impl:
        def __init__(self, other: Other) -> None:
            self.other = other

    @module(providers=[Dep, Other, use_class(provide="impl", use=Impl, scope=Scope.REQUEST)])
    class App: ...

    container = LaurenFactory.create(App).container
    assert isinstance(_build(container, "impl").other, Other)
    container.register(Late)
    for _ in range(2):
        assert isinstance(_build(container, Late).dep, Dep)


def test_the_class_is_not_touched_and_not_kept_alive():
    def use() -> weakref.ref[Any]:
        @injectable(scope=Scope.REQUEST)
        class Handler:
            def __init__(self, dep: Dep) -> None: ...

            @post_construct
            def ready(self) -> None: ...

        container = _container(Handler)
        before = dict(vars(Handler)), dict(vars(Handler.__init__))
        _build(container, Handler)
        assert (dict(vars(Handler)), dict(vars(Handler.__init__))) == before
        return weakref.ref(Handler)

    gone = use()
    gc.collect()
    assert gone() is None


def test_an_awaitable_instance_is_awaited_as_before():
    @injectable(scope=Scope.REQUEST)
    class Handler:
        def __await__(self) -> Any:
            yield from asyncio.sleep(0).__await__()
            return "awaited"

    container = _container(Handler)
    assert [_build(container, Handler) for _ in range(3)] == ["awaited"] * 3


def test_a_class_that_becomes_awaitable_for_isinstance_is_noticed():
    @injectable(scope=Scope.REQUEST)
    class Handler: ...

    container = _container(Handler)
    assert isinstance(_build(container, Handler), Handler)
    Awaitable.register(Handler)
    assert inspect.isawaitable(Handler())
    with pytest.raises(TypeError):  # it has no ``__await__``, but it was awaited
        _build(container, Handler)


def test_an_instance_that_claims_another_class_is_asked_each_time():
    class Coroutine:
        def __await__(self) -> Any:
            raise AssertionError("not used")

    @injectable(scope=Scope.REQUEST)
    class Handler:
        pretend = False

        @property
        def __class__(self) -> Any:
            return Coroutine if Handler.pretend else Handler

    container = _container(Handler)
    assert type(_build(container, Handler)) is Handler
    Handler.pretend = True
    with pytest.raises(TypeError):
        _build(container, Handler)
