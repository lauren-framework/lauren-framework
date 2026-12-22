"""Topic authorization: ``TopicPolicy`` and the compiled policy table (private module)."""

from __future__ import annotations

import inspect
from collections.abc import Sequence
from typing import TYPE_CHECKING, Any, ClassVar

from ..decorators import INJECTABLE_META
from ..types import Scope
from ._types import TopicPattern, config_error

if TYPE_CHECKING:
    from .._di import DIContainer


class TopicPolicy:
    """Decides which clients may join, or publish to, the topics matching ``pattern``.

    Subclass it, decorate it with ``@injectable()`` (singleton: constructor
    dependencies are injected) and list it in
    ``ChannelsModule.for_root(policies=[...])``::

        @injectable()
        class RoomPolicy(TopicPolicy):
            pattern = "room:{room_id}"

            def __init__(self, rooms: RoomRepository) -> None:
                self.rooms = rooms

            async def can_join(self, ctx, room_id: str) -> bool:
                return await self.rooms.is_member(room_id, ctx.connection.state.get("user_id"))

    ``ctx`` is the connection's ``WsConnectionContext`` (or whatever was passed to
    ``Channels.authorize``); every ``{name}`` of the pattern is a keyword
    argument. Both methods may be sync or async. Joining is denied unless
    ``can_join`` is overridden; publishing is allowed unless ``can_publish`` is.
    """

    pattern: ClassVar[str] = ""

    def can_join(self, ctx: Any, **params: str) -> Any:
        """Whether this client may receive the topic's messages."""
        return False

    def can_publish(self, ctx: Any, **params: str) -> Any:
        """Whether this client may publish to the topic."""
        return True


def _check_policy(cls: Any) -> TopicPattern:
    name = getattr(cls, "__name__", repr(cls))
    if not isinstance(cls, type) or not issubclass(cls, TopicPolicy):
        raise config_error(
            f"ChannelsModule.for_root(policies=[...]) takes TopicPolicy subclasses, got {name}", policy=name
        )
    pattern = TopicPattern(cls.pattern)
    for method in ("can_join", "can_publish"):
        signature = inspect.signature(getattr(cls, method))
        try:
            signature.bind(None, None, **dict.fromkeys(pattern.names, ""))
        except TypeError as exc:
            raise config_error(
                f"{name}.{method}() does not accept (ctx{''.join(', ' + n for n in pattern.names)}) "
                f"for the pattern {pattern.source!r}: {exc}",
                reason="invalid_topic_pattern",
                policy=name,
                pattern=pattern.source,
            ) from exc
    meta = cls.__dict__.get(INJECTABLE_META)
    if meta is not None and meta.scope is not Scope.SINGLETON:
        raise config_error(
            f"{name} must be a singleton: a policy is shared by every connection "
            "(read per-connection data from ctx)",
            policy=name,
            scope=meta.scope.value,
        )
    return pattern


class PolicyTable:
    """The policies of an app, most specific pattern first."""

    __slots__ = ("entries", "_container", "_instances")

    def __init__(self, classes: Sequence[type]) -> None:
        entries = [(_check_policy(cls), cls) for cls in dict.fromkeys(classes)]
        for index, (pattern, cls) in enumerate(entries):
            for other, other_cls in entries[:index]:
                if not pattern.overlaps(other):
                    continue
                if pattern.within(other) != other.within(pattern):
                    continue  # one refines the other: the narrower pattern wins
                raise config_error(
                    f"{other_cls.__name__} ({other.source!r}) and {cls.__name__} ({pattern.source!r}) "
                    "match the same topics and neither is more specific",
                    reason="invalid_topic_pattern",
                    patterns=[other.source, pattern.source],
                )
        entries.sort(key=lambda entry: entry[0].rank)
        self.entries: tuple[tuple[TopicPattern, type], ...] = tuple(entries)
        self._container: DIContainer | None = None
        self._instances: dict[type, Any] = {}

    def bind(self, container: DIContainer) -> None:
        self._container = container

    def match(self, topic: str) -> tuple[type, dict[str, str]] | None:
        for pattern, cls in self.entries:
            params = pattern.match(topic)
            if params is not None:
                return cls, params
        return None

    async def allows(self, cls: type, action: str, ctx: Any, params: dict[str, str]) -> bool:
        """Ask the policy. Only a true answer allows; an exception propagates (fails closed)."""
        policy = self._instances.get(cls)
        if policy is None:
            assert self._container is not None
            policy = self._instances[cls] = await self._container.resolve(cls)
        verdict = (policy.can_join if action == "join" else policy.can_publish)(ctx, **params)
        if inspect.isawaitable(verdict):
            verdict = await verdict
        return bool(verdict)
