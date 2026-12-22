"""``ChannelsModule`` and its factory hook (private module).

``for_root`` returns a generated ``@module()`` class carrying a spec.
``LaurenFactory.create`` calls :func:`install_channels` in Phase 2, which
builds the app's hub and registers ``Channels``, ``Presence``, ``PubSub`` and
``BroadcastGroup`` as global singletons, then ``Channels._bind`` in Phase 7.
Apps that do not import the module get a plain ``BroadcastGroup`` when they
have a WebSocket gateway, and nothing else.
"""

from __future__ import annotations

from collections.abc import Callable, Mapping, Sequence
from dataclasses import dataclass
from typing import Any

from ..decorators import module
from ..websockets import BroadcastGroup, is_ws_controller
from ._hub import ChannelBroadcastGroup, Channels, HubOptions
from ._policy import PolicyTable, TopicPolicy
from ._presence import Presence, PresenceConfig, build_store
from ._pubsub import HistoryPubSub, InMemoryPubSub, PubSub
from ._types import GlobTable, HistoryConfig, config_error, require_positive, require_positive_int

#: Attribute carrying a :class:`_ChannelsSpec` on a generated module class.
CHANNELS_SPEC_ATTR = "__lauren_channels_spec__"
_HELPER = "ChannelsModule.for_root"

PubSubSource = PubSub | Callable[[], PubSub] | None


@dataclass(frozen=True, eq=False)
class _ChannelsSpec:
    pubsub: PubSubSource
    presence: PresenceConfig
    history: GlobTable[HistoryConfig]
    policies: PolicyTable
    options: HubOptions


class ChannelsModule:
    """Real-time channels: import the module :meth:`for_root` returns, once, in any module."""

    @classmethod
    def for_root(
        cls,
        *,
        pubsub: PubSubSource = None,
        presence: PresenceConfig | None = None,
        history: Mapping[str, HistoryConfig] | None = None,
        policies: Sequence[type[TopicPolicy]] = (),
        default_policy: str = "allow",
        slow_consumer: str = "drop_oldest",
        outbox_size: int = 256,
        stream_buffer: int = 256,
        send_timeout: float = 10.0,
        max_topics_per_connection: int = 1000,
    ) -> type:
        """Return the module that makes ``Channels``, ``Presence`` and ``PubSub`` injectable everywhere.

        ``pubsub`` is a :class:`PubSub` or a zero-argument factory called once
        per app (default: a per-app :class:`InMemoryPubSub`, one process only).
        ``history`` keeps recent messages of matching topics (``"room:*"``) so SSE
        clients can resume. ``policies`` are :class:`TopicPolicy` classes;
        ``default_policy="deny"`` refuses joins to topics none of them covers.

        Memory per client is bounded: ``outbox_size`` messages per WebSocket,
        ``stream_buffer`` per SSE stream and ``max_topics_per_connection``.
        ``slow_consumer`` says what a full WebSocket outbox does:
        ``"drop_oldest"`` (then a ``channels.lagged`` event) or ``"close"`` (code
        1013). A frame a client does not take within ``send_timeout`` seconds
        closes its connection. Invalid arguments raise ``StartupError`` here.
        """
        if pubsub is not None and not isinstance(pubsub, PubSub) and not callable(pubsub):
            raise _invalid_backend(pubsub)
        if presence is not None and not isinstance(presence, PresenceConfig):
            raise config_error(
                f"{_HELPER}(presence=...) must be a PresenceConfig, got {presence!r}", option="presence"
            )
        entries = dict(history or {})
        for pattern, value in entries.items():
            if not isinstance(value, HistoryConfig):
                raise config_error(
                    f"{_HELPER}(history=...) maps topic patterns to HistoryConfig, got {pattern!r}: {value!r}",
                    option="history",
                )
        for name, option_value, allowed in (
            ("default_policy", default_policy, ("allow", "deny")),
            ("slow_consumer", slow_consumer, ("drop_oldest", "close")),
        ):
            if option_value not in allowed:
                raise config_error(
                    f"{_HELPER}({name}={option_value!r}) must be {allowed[0]!r} or {allowed[1]!r}",
                    option=name,
                )
        require_positive_int(_HELPER, "outbox_size", outbox_size)
        require_positive_int(_HELPER, "stream_buffer", stream_buffer)
        require_positive_int(_HELPER, "max_topics_per_connection", max_topics_per_connection)
        require_positive(_HELPER, "send_timeout", send_timeout)
        spec = _ChannelsSpec(
            pubsub=pubsub,
            presence=presence if presence is not None else PresenceConfig(),
            history=GlobTable(entries.items()),
            policies=PolicyTable(policies),
            options=HubOptions(
                default_policy=default_policy,
                slow_consumer=slow_consumer,
                outbox_size=outbox_size,
                stream_buffer=stream_buffer,
                send_timeout=float(send_timeout),
                max_topics_per_connection=max_topics_per_connection,
            ),
        )
        namespace = {
            "__doc__": "Generated ChannelsModule (real-time channels and presence).",
            "__module__": __name__,
            CHANNELS_SPEC_ATTR: spec,
        }
        generated: type = module()(type("ChannelsModule[root]", (), namespace))
        return generated


def _invalid_backend(value: Any) -> Exception:
    return config_error(
        f"{_HELPER}(pubsub=...) must implement PubSub (node_id, start, close, publish, subscribe) "
        f"or be a factory returning one, got {type(value).__name__}",
        reason="channels_backend_invalid",
        got=type(value).__name__,
    )


def _build_pubsub(spec: _ChannelsSpec) -> PubSub:
    source = spec.pubsub
    if source is None:
        return InMemoryPubSub()
    if isinstance(source, type) or not isinstance(source, PubSub):
        source = source()
        if not isinstance(source, PubSub):
            raise _invalid_backend(source)
    if spec.history and not isinstance(source, HistoryPubSub):
        raise config_error(
            f"{_HELPER}(history=...) needs a backend that keeps history (publish_retained, replay); "
            f"{type(source).__name__} does not",
            reason="channels_backend_invalid",
            got=type(source).__name__,
        )
    return source


def _build_hub(spec: _ChannelsSpec) -> Channels:
    pubsub = _build_pubsub(spec)
    store = build_store(spec.presence)
    shared_store = getattr(store, "distributed", True)
    if spec.presence.store is not None and shared_store != getattr(pubsub, "distributed", True):
        raise config_error(
            f"presence store {type(store).__name__} {'is' if shared_store else 'is not'} shared between "
            f"processes but the pub/sub backend {type(pubsub).__name__} {'is not' if shared_store else 'is'}; "
            "use a matching pair",
            reason="presence_backend_mismatch",
            store=type(store).__name__,
            pubsub=type(pubsub).__name__,
        )
    return Channels(
        pubsub=pubsub,
        # A fresh table per app: it holds the app's policy instances.
        policies=PolicyTable([cls for _, cls in spec.policies.entries]),
        history=spec.history,
        presence=spec.presence,
        presence_store=store,
        options=spec.options,
    )


def install_channels(graph: Any, container: Any) -> Channels | None:
    """Phase 2: register the hub (or, without the module, a default ``BroadcastGroup``)."""
    specs = {
        id(spec): spec for mod in graph.modules if (spec := mod.__dict__.get(CHANNELS_SPEC_ATTR)) is not None
    }
    if len(specs) > 1:
        raise config_error(
            f"{_HELPER}() is imported more than once with separate configurations; build the module once "
            "and import the same class everywhere"
        )
    hub: Channels | None = None
    if specs:
        (spec,) = specs.values()
        hub = _build_hub(spec)
        for _, policy in hub._policies.entries:
            if policy not in {p.cls for p in container.all_providers()}:
                from .._asgi import _ensure_injectable  # ``_asgi`` imports this module

                _ensure_injectable(policy)
                container.register(policy)
        container.register_value(PubSub, hub._pubsub)
        container.register_instance(Channels, hub)
        container.register_value(Presence, hub.presence)
    if not container.has_provider(BroadcastGroup):
        if hub is not None:
            container.register_instance(BroadcastGroup, ChannelBroadcastGroup(hub))
        elif any(is_ws_controller(cls) for cls in graph.iter_controllers()):
            container.register_instance(BroadcastGroup, BroadcastGroup())
    return hub


__all__ = ["CHANNELS_SPEC_ATTR", "ChannelsModule", "install_channels"]
