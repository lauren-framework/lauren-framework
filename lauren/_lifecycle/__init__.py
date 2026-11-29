"""Lifecycle scheduler — runs ``@post_construct`` / ``@pre_destruct`` hooks."""

from __future__ import annotations

import asyncio
import inspect
from dataclasses import dataclass

from .._di import DIContainer, Provider
from .._di._advanced import FactorySpec, KeyedMapSpec, LazySpec, OptionalSpec
from ..exceptions import (
    CircularDependencyError,
    DestructError,
    DestructTimeoutError,
)
from ..types import Scope


def _token_name(token: object) -> str:
    """Name a provider token in messages — tokens need not be classes."""
    return getattr(token, "__name__", None) or repr(token)


@dataclass
class _Node:
    provider: Provider
    deps: list[Provider]


class LifecycleScheduler:
    """Computes topological order and invokes lifecycle hooks."""

    def __init__(self, container: DIContainer) -> None:
        self._container = container
        self._order: list[Provider] = []

    def compute_order(self) -> list[Provider]:
        """Return providers in topological order (deps first)."""
        providers = self._container.all_providers()
        # Build map class -> provider
        by_cls = {p.cls: p for p in providers}

        WHITE, GRAY, BLACK = 0, 1, 2
        color: dict[type, int] = {}
        order: list[Provider] = []
        path: list[type] = []

        def visit(p: Provider) -> None:
            c = color.get(p.cls, WHITE)
            if c == GRAY:
                cycle = [x.__name__ for x in path[path.index(p.cls) :] + [p.cls]]
                raise CircularDependencyError(
                    "Circular lifecycle dependency: " + " -> ".join(cycle),
                    detail={"cycle": cycle},
                )
            if c == BLACK:
                return
            color[p.cls] = GRAY
            path.append(p.cls)
            for _, dep_type in p.deps:
                if isinstance(dep_type, (LazySpec, FactorySpec)):
                    continue  # built on demand, never before this provider: no ordering edge
                if isinstance(dep_type, KeyedMapSpec):
                    for _, keyed in self._container._keyed_providers(dep_type.token, p.owning_module):
                        visit(keyed)
                    continue
                if isinstance(dep_type, OptionalSpec):
                    dep_type = dep_type.token
                dep = by_cls.get(dep_type)
                if dep:
                    visit(dep)
                else:
                    # May be a protocol / token. Resolve if possible.
                    try:
                        prov = self._container.get_provider(dep_type)
                        visit(prov)
                    except Exception:
                        continue
            path.pop()
            color[p.cls] = BLACK
            order.append(p)

        for p in providers:
            visit(p)
        # Pre-built instances (value providers: a store handed to StoresModule /
        # SessionConfig / CacheModule, ``use_value`` rows) have no dependencies,
        # so moving them to the front keeps the order topological — and makes a
        # store's ``startup()`` run before any constructed provider's
        # ``@post_construct`` can use it, however the two are wired (shutdown,
        # in reverse, stops them last).
        order = [p for p in order if p.provider_kind == "value"] + [
            p for p in order if p.provider_kind != "value"
        ]
        self._order = order
        return order

    async def run_post_construct(self) -> None:
        """Instantiate singleton providers and invoke ``@post_construct`` hooks.

        Singleton hooks are invoked in topological (deps-first) order. The
        container is told explicitly that the hook has fired so that a later
        ad-hoc ``resolve()`` (e.g. from a middleware that eagerly fetches a
        service) does not re-invoke it.

        Request- and transient-scoped providers are not touched here; their
        hooks fire inside :meth:`DIContainer._instantiate` each time an
        instance is constructed during request handling.
        """
        if not self._order:
            self.compute_order()
        from ..types import Scope

        for provider in self._order:
            if provider.scope != Scope.SINGLETON:
                continue
            instance = await self._container.resolve(provider.cls)
            # Every hook of the class, base classes first, then definition order.
            for hook in provider.post_construct_chain:
                bound = getattr(instance, hook.__name__)
                result = bound()
                if inspect.isawaitable(result):
                    await result
            # Tell the container we've run the hook — prevents double-fire if
            # anyone resolves this singleton post-startup.
            self._container.mark_singleton_initialized(provider.cls)

    async def run_pre_destruct(self, *, timeout: float = 10.0) -> list[Exception]:
        """Invoke ``@pre_destruct`` hooks in reverse topological order.

        Returns a list of exceptions raised by hooks (best-effort shutdown).

        Both sync and async hooks are supported:

        * **Async hooks** are awaited through :func:`asyncio.wait_for` so
          they are cancelled if they exceed *timeout* seconds.
        * **Sync hooks** are run in a thread pool via
          :func:`asyncio.to_thread` so they do **not** block the event loop
          and also respect the *timeout* via :func:`asyncio.wait_for`.
          Without this, a blocking sync hook (e.g. a DB ``close()`` call
          that hangs) would stall the event loop indefinitely with no way to
          cancel it.
        """
        errors: list[Exception] = []
        singletons = self._container.singletons()
        for provider in reversed(self._order):
            hooks = provider.pre_destruct_chain
            if not hooks:
                continue
            instance = singletons.get(provider.cls)
            if instance is None:
                continue
            # Every hook runs (subclasses first, then definition order), each
            # with its own timeout; a failing hook does not skip the next one.
            for hook in hooks:
                try:
                    bound = getattr(instance, hook.__name__)
                    if inspect.iscoroutinefunction(bound):
                        # Async hook — call to get the coroutine, then wait with timeout.
                        coro = bound()
                    else:
                        # Sync hook — run in a thread so the event loop stays live
                        # and asyncio.wait_for can cancel if it takes too long.
                        coro = asyncio.to_thread(bound)
                    try:
                        await asyncio.wait_for(coro, timeout=timeout)
                    except asyncio.TimeoutError:
                        errors.append(
                            DestructTimeoutError(
                                f"pre_destruct on {_token_name(provider.cls)} timed out after {timeout}s",
                                detail={"class": _token_name(provider.cls), "timeout": timeout},
                            )
                        )
                except Exception as e:
                    errors.append(
                        DestructError(
                            f"pre_destruct on {_token_name(provider.cls)} failed: {e}",
                            detail={"class": _token_name(provider.cls), "cause": str(e)},
                        )
                    )

        # Second pass: run teardown (code after yield) for SINGLETON generator providers.
        # The wrapper stored in the singletons cache exposes aclose() which advances
        # the generator past its yield point. This mirrors how ASGI/WS cleanup handles
        # REQUEST-scoped generator providers automatically via the same aclose() protocol.
        for provider in reversed(self._order):
            if not provider.is_generator_provider or provider.scope != Scope.SINGLETON:
                continue
            raw = singletons.get(provider.cls)
            if raw is None:
                continue
            aclose_fn = getattr(raw, "aclose", None)
            if not callable(aclose_fn):
                continue
            try:
                coro = aclose_fn()
                try:
                    await asyncio.wait_for(coro, timeout=timeout)
                except asyncio.TimeoutError:
                    cls_name = getattr(provider.cls, "__name__", repr(provider.cls))
                    errors.append(
                        DestructTimeoutError(
                            f"generator teardown on {cls_name!r} timed out after {timeout}s",
                            detail={"class": cls_name, "timeout": timeout},
                        )
                    )
            except Exception as e:
                cls_name = getattr(provider.cls, "__name__", repr(provider.cls))
                errors.append(
                    DestructError(
                        f"generator teardown on {cls_name!r} failed: {e}",
                        detail={"class": cls_name, "cause": str(e)},
                    )
                )

        return errors


__all__ = ["LifecycleScheduler"]
