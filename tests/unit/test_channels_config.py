"""Topic names, topic patterns and startup validation of ``lauren.channels``."""

from __future__ import annotations

from typing import Any

import pytest

from lauren import (
    BadRequestError,
    BroadcastGroup,
    LaurenFactory,
    Scope,
    WebSocket,
    injectable,
    module,
    ws_controller,
)
from lauren._channels._types import GlobTable, TopicPattern, check_topic
from lauren.channels import (
    Channels,
    ChannelsModule,
    HistoryConfig,
    InMemoryPresenceStore,
    InMemoryPubSub,
    Presence,
    PresenceConfig,
    PubSub,
    TopicPolicy,
)
from lauren.exceptions import MissingProviderError, StartupError
from lauren.reflect import get_channels


# -- topics ----------------------------------------------------------------------


@pytest.mark.parametrize("topic", ["", "a\nb", "a\x00", "x" * 513, None, 3])
def test_invalid_topics_are_client_errors(topic: Any) -> None:
    with pytest.raises(BadRequestError) as excinfo:
        check_topic(topic)
    assert excinfo.value.detail["reason"] == "invalid_topic"


def test_dollar_topics_are_reserved() -> None:
    with pytest.raises(BadRequestError) as excinfo:
        check_topic("$internal")
    assert excinfo.value.detail["reason"] == "reserved_topic"


@pytest.mark.parametrize("topic", ["room:1", "salon été", "x" * 512, "a*b", "👋"])
def test_printable_topics_are_accepted(topic: str) -> None:
    assert check_topic(topic) == topic


# -- patterns ----------------------------------------------------------------------


@pytest.mark.parametrize(
    ("pattern", "topic", "expected"),
    [
        ("room:{id}", "room:7", {"id": "7"}),
        ("room:{id}", "room:", None),
        ("room:{id}", "room:7:x", None),
        ("room:{id}", "rooms:7", None),
        ("org:{org}:room:{id}", "org:a:room:b", {"org": "a", "id": "b"}),
        ("org:{org}:*", "org:a:x:y", {"org": "a"}),
        ("org:{org}:*", "org:a", None),
        ("*", "anything:at:all", {}),
        ("lobby", "lobby", {}),
    ],
)
def test_policy_patterns_match_whole_segments(
    pattern: str, topic: str, expected: dict[str, str] | None
) -> None:
    assert TopicPattern(pattern).match(topic) == expected


@pytest.mark.parametrize(
    "pattern", ["", "a::b", "room:{}", "room:{a b}", "{a}:{a}", "ro*m", "*:a", "room:x{id}", None]
)
def test_invalid_policy_patterns(pattern: Any) -> None:
    with pytest.raises(StartupError) as excinfo:
        TopicPattern(pattern)
    assert excinfo.value.detail["reason"] == "invalid_topic_pattern"


def test_the_longest_history_glob_wins() -> None:
    table = GlobTable([("room:*", 1), ("room:vip:*", 2), ("room:vip:9", 3), ("lobby", 4)])

    assert [table.match(t) for t in ("room:1", "room:vip:1", "room:vip:9", "lobby", "lobby2")] == [
        1,
        2,
        3,
        4,
        None,
    ]


# -- for_root ------------------------------------------------------------------------


def _policy(name: str, topic_pattern: str, **namespace: Any) -> type[TopicPolicy]:
    return type(
        name, (TopicPolicy,), {"pattern": topic_pattern, "can_join": lambda self, ctx, **p: True, **namespace}
    )


@injectable(scope=Scope.REQUEST)
class _RequestScoped(TopicPolicy):
    pattern = "r:{id}"


@pytest.mark.parametrize(
    ("options", "reason"),
    [
        ({"outbox_size": 0}, "channels_config"),
        ({"stream_buffer": True}, "channels_config"),
        ({"send_timeout": -1}, "channels_config"),
        ({"send_timeout": float("nan")}, "channels_config"),
        ({"max_topics_per_connection": 1.5}, "channels_config"),
        ({"slow_consumer": "block"}, "channels_config"),
        ({"default_policy": "maybe"}, "channels_config"),
        ({"presence": 30}, "channels_config"),
        ({"history": {"room:*": 5}}, "channels_config"),
        ({"history": {"ro*m": HistoryConfig()}}, "invalid_topic_pattern"),
        ({"history": {"$x": HistoryConfig()}}, "reserved_topic"),
        ({"pubsub": object()}, "channels_backend_invalid"),
        ({"policies": [object]}, "channels_config"),
        ({"policies": [_RequestScoped]}, "channels_config"),
        ({"policies": [_policy("P", "$x:{id}")]}, "reserved_topic"),
        ({"policies": [_policy("P", "a:{id}", can_join=lambda self, ctx: True)]}, "invalid_topic_pattern"),
        ({"policies": [_policy("P", "a:{x}"), _policy("Q", "a:{y}")]}, "invalid_topic_pattern"),
        ({"policies": [_policy("P", "a:{x}:c"), _policy("Q", "a:b:{y}")]}, "invalid_topic_pattern"),
    ],
)
def test_for_root_rejects_bad_configuration(options: dict[str, Any], reason: str) -> None:
    with pytest.raises(StartupError) as excinfo:
        ChannelsModule.for_root(**options)
    assert excinfo.value.detail["reason"] == reason


@pytest.mark.parametrize(
    "build", [lambda: HistoryConfig(size=0), lambda: HistoryConfig(ttl=0), lambda: PresenceConfig(ttl=0)]
)
def test_value_objects_validate_themselves(build: Any) -> None:
    with pytest.raises(StartupError):
        build()


def _create(*imports: type) -> Any:
    @module(imports=list(imports))
    class AppModule: ...

    return LaurenFactory.create(AppModule)


class _NoHistory:
    node_id = "n"

    async def start(self) -> None: ...
    async def close(self) -> None: ...
    async def publish(self, message: Any) -> str:
        return "1"

    def subscribe(self, *topics: str, patterns: Any = ()) -> Any: ...


@pytest.mark.parametrize(
    ("options", "reason"),
    [
        ({"pubsub": lambda: object()}, "channels_backend_invalid"),
        ({"pubsub": _NoHistory, "history": {"a": HistoryConfig()}}, "channels_backend_invalid"),
        ({"presence": PresenceConfig(store=lambda: object())}, "channels_backend_invalid"),  # type: ignore[arg-type,return-value]
        (
            {"presence": PresenceConfig(store=InMemoryPresenceStore(distributed=True))},
            "presence_backend_mismatch",
        ),
        (
            {
                "pubsub": lambda: InMemoryPubSub.cluster(2)[0],
                "presence": PresenceConfig(store=InMemoryPresenceStore),
            },
            "presence_backend_mismatch",
        ),
    ],
)
def test_create_rejects_unusable_backends(options: dict[str, Any], reason: str) -> None:
    with pytest.raises(StartupError) as excinfo:
        _create(ChannelsModule.for_root(**options))
    assert excinfo.value.detail["reason"] == reason


def test_one_configuration_per_app() -> None:
    with pytest.raises(StartupError, match="more than once"):
        _create(ChannelsModule.for_root(), ChannelsModule.for_root())


async def test_the_module_makes_every_token_injectable_from_any_module() -> None:
    @injectable()
    class Notifier:
        def __init__(
            self, channels: Channels, presence: Presence, pubsub: PubSub, groups: BroadcastGroup
        ) -> None:
            self.parts = (channels, presence, pubsub, groups)

    @module(providers=[Notifier])
    class Feature: ...

    app = _create(ChannelsModule.for_root(), Feature)
    channels, presence, pubsub, _ = (await app.container.resolve(Notifier)).parts

    assert channels.presence is presence
    assert channels.node_id == pubsub.node_id


async def test_apps_built_from_one_module_have_separate_hubs() -> None:
    shared = ChannelsModule.for_root()
    one, two = _create(shared), _create(shared)

    assert await one.container.resolve(Channels) is not await two.container.resolve(Channels)


def test_injecting_channels_without_the_module_names_the_fix() -> None:
    @injectable()
    class Service:
        def __init__(self, channels: Channels) -> None: ...

    @module(providers=[Service])
    class AppModule: ...

    with pytest.raises(MissingProviderError) as excinfo:
        LaurenFactory.create(AppModule)
    assert "ChannelsModule.for_root()" in " ".join(excinfo.value.detail["hints"])


# -- default BroadcastGroup -------------------------------------------------------------


@ws_controller("/ws")
class _Gateway:
    def __init__(self, rooms: BroadcastGroup) -> None: ...


async def test_an_app_with_a_gateway_gets_a_broadcast_group() -> None:
    @module(controllers=[_Gateway])
    class AppModule: ...

    app = LaurenFactory.create(AppModule)

    assert type(await app.container.resolve(BroadcastGroup)) is BroadcastGroup


async def test_a_provider_for_broadcast_group_wins_over_the_default() -> None:
    @injectable(provides=[BroadcastGroup])
    class Rooms(BroadcastGroup): ...

    @module(controllers=[_Gateway], providers=[Rooms])
    class AppModule: ...

    app = LaurenFactory.create(AppModule)

    assert isinstance(await app.container.resolve(BroadcastGroup), Rooms)


def test_an_app_without_gateways_has_no_broadcast_group() -> None:
    assert not _create().container.has_provider(BroadcastGroup)


# -- reflection ----------------------------------------------------------------------------


def test_get_channels_describes_the_configuration() -> None:
    narrow, wide = _policy("Narrow", "room:lobby"), _policy("Wide", "room:{id}")
    app = _create(
        ChannelsModule.for_root(
            policies=[wide, narrow], default_policy="deny", history={"room:*": HistoryConfig(size=9)}
        )
    )

    info = get_channels(app)

    assert info is not None
    assert info.backend is InMemoryPubSub and info.presence_store is InMemoryPresenceStore
    assert info.policies == (("room:lobby", narrow), ("room:{id}", wide))
    assert info.history == (("room:*", HistoryConfig(size=9)),)
    assert info.default_policy == "deny"
    assert get_channels(_create()) is None


def test_websocket_connection_ids_are_stable_and_unique() -> None:
    def socket() -> WebSocket:
        return WebSocket(scope={}, receive=None, send=None, path_template="/", path_params={})  # type: ignore[arg-type]

    one, two = socket(), socket()
    first = one.connection_id

    assert one.connection_id == first
    assert two.connection_id != first
