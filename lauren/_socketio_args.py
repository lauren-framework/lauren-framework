"""The arguments of a Socket.IO event that its handler marked with ``Json[...]`` (private).

``socketio.py`` asks for the plans once, at startup. A handler without a marked parameter has none, and its
events are dispatched as if this module did not exist.
"""

from __future__ import annotations

import inspect
from collections.abc import Callable
from typing import Any, Optional

from ._json_rules import from_json
from ._schema._issues import ValidationIssue, make_issue
from ._schema._params import (
    ItemFailure,
    ItemPlan,
    ValidationRuntime,
    _target_with,
    build_item_plan,
    validation_metadata,
)
from .exceptions import StartupError, UnresolvableParameterError
from .extractors import FieldDescriptor, _OptionalFieldDescriptor, _ParamSpec, parse_extractor_hint
from .extractors import _peel_optional
from .websockets import WebSocketValidationError

#: The client must send this argument.
_REQUIRED: Any = object()


class EventArgument:
    """One positional argument. Without a ``plan`` it reaches the handler as the client sent it."""

    __slots__ = ("plan", "type", "default")

    def __init__(self, plan: ItemPlan | None = None, tp: Any = Any, default: Any = None) -> None:
        self.plan = plan
        self.type = tp
        #: What the handler gets when the client sent fewer arguments.
        self.default = default

    @property
    def required(self) -> bool:
        return self.default is _REQUIRED


class EventArguments:
    """What the arguments of one event have to be."""

    __slots__ = ("event", "arguments", "summary", "_runtime")

    def __init__(
        self,
        event: str,
        arguments: tuple[EventArgument, ...],
        runtime: ValidationRuntime,
        summary: str | None = None,
    ) -> None:
        self.event = event
        self.arguments = arguments
        self.summary = summary
        self._runtime = runtime

    def validate(self, sent: tuple[Any, ...]) -> tuple[Any, ...]:
        """The handler's arguments, or :class:`WebSocketValidationError` with every issue of all of them.

        Surplus arguments are dropped, as for any other handler.
        """
        values: list[Any] = []
        issues: list[ValidationIssue] = []
        for index, argument in enumerate(self.arguments):
            if index >= len(sent):
                if argument.required:
                    issues.append(make_issue("missing", loc=("args", index)))
                values.append(argument.default)
                continue
            value = sent[index]
            if argument.plan is not None:
                try:
                    value = _validate(argument.plan, value)
                except ItemFailure as failure:
                    issues.extend(issue.prefixed("args", index) for issue in failure.issues)
            values.append(value)
        if issues:
            raise WebSocketValidationError.from_issues(
                issues[: self._runtime.max_issues],
                event=self.event,
                include_input=self._runtime.include_input,
            )
        return tuple(values)


def _validate(plan: ItemPlan, value: Any) -> Any:
    if not plan.has_strict_model:
        return plan.validate(value)
    token = from_json.set(True)  # strict Pydantic types take the JSON form of dates, UUIDs, ...
    try:
        return plan.validate(value)
    finally:
        from_json.reset(token)


def compile_event_arguments(
    fn: Callable[..., Any], *, event: str, owner: str, route: str, runtime: ValidationRuntime, reserved: bool
) -> tuple[EventArgument, ...] | None:
    """Read the ``Json[...]`` parameters of a handler; ``None`` when it has none.

    A marker that could not do anything fails startup, so nobody relies on a check that never runs.
    """
    from ._asgi import _has_unresolved_hints, _safe_type_hints  # noqa: PLC0415 - import cycle

    hints = _safe_type_hints(fn)
    parameters = [p for p in inspect.signature(fn).parameters.values() if p.name != "self"]
    arguments: list[EventArgument] = []
    marked = False
    for parameter in parameters[1:]:  # the first one is ``conn``
        annotation = hints.get(parameter.name, parameter.annotation)
        where = {"class": owner, "handler": fn.__name__, "param": parameter.name, "route": route}
        source, inner, _, _, descriptor, pipes = parse_extractor_hint(annotation)
        text = getattr(annotation, "__forward_arg__", annotation)
        if source != "json" and not (isinstance(text, str) and "Json[" in text):
            arguments.append(EventArgument())
            continue
        problem = None
        if source != "json" or _has_unresolved_hints({"": annotation}):
            problem = f"its annotation {parameter.annotation!r} cannot be resolved"
        elif reserved:
            raise StartupError(
                f"{owner}.{fn.__name__} handles {event!r}, which carries no arguments: Json[...] has nothing to "
                "validate there (the client's auth payload is conn.auth)",
                detail=where,
            )
        elif parameter.kind not in (parameter.POSITIONAL_ONLY, parameter.POSITIONAL_OR_KEYWORD):
            problem = "Json[...] marks one positional argument"
        elif (
            pipes
            or isinstance(parameter.default, (FieldDescriptor, _ParamSpec))
            or (descriptor is not None and not isinstance(descriptor, _OptionalFieldDescriptor))
        ):
            problem = "fields and pipes are not supported here; put constraints into the type of Json[...]"
        if problem is not None:
            raise UnresolvableParameterError(
                f"parameter {parameter.name!r} of {owner}.{fn.__name__}: {problem}", detail=where
            )
        marked = True
        target = _target_with(inner, validation_metadata(annotation))
        if _peel_optional(annotation)[1]:  # ``Json[T] | None``
            target = Optional[target]
        default = parameter.default
        if default is parameter.empty:
            default = None if _peel_optional(target)[1] else _REQUIRED
        plan = build_item_plan(target, runtime, route=route, where=where)
        arguments.append(EventArgument(plan, target, default))
    return tuple(arguments) if marked else None


__all__ = ["EventArgument", "EventArguments", "compile_event_arguments"]
