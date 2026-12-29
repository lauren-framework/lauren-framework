"""String annotations of a class are looked up in the calling frames as if those were merged.

``_merged`` is how it used to be done. Every case below compares the two from the same frame.
"""

from __future__ import annotations

import asyncio
import inspect
import sys
import typing
from collections import ChainMap
from typing import Any, ForwardRef, NamedTuple

import pytest

from lauren import LaurenFactory, Scope, injectable, module
from lauren._di import _inspect_class_deps, _resolve_class_signature_hints
from lauren.exceptions import MissingProviderError


class Config:
    where = "module"


class Service:
    def __init__(self, config: Config) -> None:
        self.config = config


def _merged(cls: type) -> list[Any]:
    names: dict[str, Any] = {}
    frame: Any = sys._getframe(1)
    while frame is not None:
        for key, value in frame.f_locals.items():
            names.setdefault(key, value)
        frame = frame.f_back
    module_names = vars(sys.modules[cls.__module__])

    def resolve(annotation: str) -> Any:
        try:
            found = eval(annotation, module_names, names)
        except Exception:
            return annotation
        return resolve(found) if isinstance(found, str) and found != annotation else found

    return [
        resolve(getattr(p.annotation, "__forward_arg__", p.annotation))
        for p in inspect.signature(cls).parameters.values()
    ]


def _annotations(signature: inspect.Signature) -> list[Any]:
    return [p.annotation for p in signature.parameters.values()]


def _taking(*annotations: Any) -> type:
    """A class of this module whose constructor has these annotations."""

    class Taking:
        def __init__(self, **kwargs: Any) -> None: ...

    kind = inspect.Parameter.KEYWORD_ONLY
    Taking.__signature__ = inspect.Signature(  # type: ignore[attr-defined]
        [inspect.Parameter(f"p{i}", kind, annotation=a) for i, a in enumerate(annotations)]
    )
    return Taking


def _new(cls: type) -> list[Any]:
    # One frame more than ``_merged`` sees; it holds only ``cls``.
    return _annotations(_resolve_class_signature_hints(cls, inspect.signature(cls)))


def test_module_names_builtins_and_unknown_names():
    taking = _taking(
        "Config", "int", "list[Config]", "typing.Optional[Config]", "Nowhere", "1 +", "Config.nothing"
    )
    assert _new(taking) == _merged(taking)
    assert _new(taking)[:2] == [Config, int]
    assert _new(taking)[4:] == ["Nowhere", "1 +", "Config.nothing"]


def test_a_local_hides_the_module_name():
    module_config = Config

    def register() -> tuple[list[Any], list[Any]]:
        class Config:
            pass

        taking = _taking("Config", "dict[str, Config]")
        assert _new(taking)[0] is Config is not module_config
        return _new(taking), _merged(taking)

    new, old = register()
    assert new == old


def test_the_nearest_of_several_frames_wins():
    Local = Config  # noqa: F841

    def inner(depth: int) -> None:
        if depth:
            return inner(depth - 1)
        taking = _taking("Local", "Other")
        assert _new(taking) == _merged(taking) == [Config, Service]

    def outer() -> None:
        Other = Service  # noqa: F841
        inner(3)

    outer()

    def nearer() -> None:
        Local = Service  # noqa: F841
        taking = _taking("Local")
        assert _new(taking) == _merged(taking) == [Service]

    nearer()


def test_a_local_without_a_value_does_not_hide_anything():
    def register(assign: bool) -> None:
        if assign:
            Config = 1  # noqa: F841
        taking = _taking("Config")
        assert _new(taking) == _merged(taking) == ([1] if assign else [globals()["Config"]])

    register(True)
    register(False)


def test_none_and_other_false_values_are_values():
    Config = None  # noqa: F841
    taking = _taking("Config")
    assert _new(taking) == _merged(taking) == [None]


def test_closure_variables():
    Cell = Service

    def register() -> None:
        assert Cell is Service  # makes it a free variable here and a cell variable outside
        taking = _taking("Cell")
        assert _new(taking) == _merged(taking) == [Service]

    register()


def test_a_class_body():
    class Body:
        Inner = Service
        taking = _taking("Inner", "Config")
        new, old = _new(taking), _merged(taking)

    assert Body.new == Body.old == [Service, Config]


def test_code_with_a_namespace_of_its_own():
    class Namespace(ChainMap):
        pass

    names: Any = Namespace({}, {"Mapped": Service})
    code = "taking = _taking('Mapped', 'Config')\nresult.extend([_new(taking), _merged(taking)])"
    result: list[Any] = []
    exec(code, {"_taking": _taking, "_new": _new, "_merged": _merged, "result": result}, names)
    assert result[0] == result[1] == [Service, Config]


def test_a_comprehension_variable():
    results = [(_new(_taking("Item")), _merged(_taking("Item"))) for Item in (Config, Service)]
    assert results == [([Config], [Config]), ([Service], [Service])]


def test_quoted_twice_and_forward_references():
    Local = Service  # noqa: F841
    Alias = "Local"  # noqa: F841
    taking = _taking("'Local'", "'Nowhere'", ForwardRef("Local"), "Alias", int)
    assert _new(taking) == _merged(taking)[:4] + [int]
    assert _new(taking) == [Service, "Nowhere", Service, Service, int]


def test_a_named_tuple_of_local_types():
    class Local: ...

    class Pair(NamedTuple):
        first: Local
        second: typing.List[Config]

    assert _new(Pair) == _merged(Pair)
    assert _new(Pair)[0] is Local


def test_the_frames_are_not_kept_alive():
    import gc
    import weakref

    class Big: ...

    def register() -> weakref.ref[Any]:
        big = Big()
        _inspect_class_deps(Service)
        return weakref.ref(big)

    gc.disable()
    try:
        assert register()() is None
    finally:
        gc.enable()


def test_local_types_are_injected_and_the_class_is_not_changed():
    @injectable()
    class Repository: ...

    @injectable(scope=Scope.REQUEST)
    class Handler:
        def __init__(self, repository: Repository) -> None:
            self.repository = repository

    before = dict(Handler.__init__.__annotations__)

    @module(providers=[Repository, Handler])
    class App: ...

    app = LaurenFactory.create(App)
    handler = asyncio.run(app.container.resolve(Handler, request_cache={}))
    assert isinstance(handler.repository, Repository)
    assert Handler.__init__.__annotations__ == before == {"repository": "Repository", "return": "None"}


def test_annotations_are_not_resolved_again_for_each_instance(monkeypatch):
    @injectable(scope=Scope.REQUEST)
    class Handler:
        def __init__(self, config: Settings, unused: int = 1) -> None:
            self.config = config

    @injectable()
    class Settings: ...

    @module(providers=[Settings, Handler])
    class App: ...

    app = LaurenFactory.create(App)
    monkeypatch.setattr("lauren._di._resolve_class_signature_hints", lambda *_: pytest.fail("again"))
    handler = asyncio.run(app.container.resolve(Handler, request_cache={}))
    assert isinstance(handler.config, Settings)


def test_an_unknown_name_is_reported_by_name():
    @injectable()
    class Handler:
        def __init__(self, repository: Nowhere) -> None: ...  # noqa: F821

    @module(providers=[Handler])
    class App: ...

    with pytest.raises(MissingProviderError, match="Nowhere"):
        LaurenFactory.create(App)
