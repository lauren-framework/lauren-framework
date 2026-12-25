"""The values the command table, the compiler and the runner exchange (private).

A leaf: it imports neither the compiler nor the table, so both can depend on it.
"""

from __future__ import annotations

from collections.abc import Callable, Sequence
from dataclasses import dataclass
from typing import TYPE_CHECKING, Any

from ._context import CommandInfo

if TYPE_CHECKING:
    import argparse

    from .._discovery import DiscoveredMethod
    from ._meta import CommandMeta


@dataclass(frozen=True, slots=True)
class CompiledCommand:
    """One command: metadata, discovered method, parser and the function that applies it."""

    meta: CommandMeta
    entry: DiscoveredMethod
    parser: argparse.ArgumentParser
    #: Parses ``argv`` into the call's arguments; raises ``_HelpRequested`` / ``_UsageError``.
    parse: Callable[[Sequence[str]], dict[str, Any]]
    info: CommandInfo
    option_strings: frozenset[str]

    def format_help(self) -> str:
        return self.parser.format_help()


@dataclass(frozen=True, slots=True)
class CommandOutcome:
    """What :meth:`CommandRegistry.run` reports back to a runner."""

    exit_code: int
    value: Any = None
    exception: BaseException | None = None


@dataclass(frozen=True, slots=True)
class PreparedCommand:
    """A command whose ``argv`` parsed cleanly (``CommandRegistry.prepare``)."""

    command: CompiledCommand
    argv: tuple[str, ...]
    arguments: dict[str, Any]
    assume_yes: bool
    verbose: bool


__all__ = ["CommandOutcome", "CompiledCommand", "PreparedCommand"]
