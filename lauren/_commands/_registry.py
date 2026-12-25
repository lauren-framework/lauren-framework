"""The per-app command table (private).

Every app has a :class:`CommandRegistry`, most of them an empty one. The class lives apart
from the compiler so that only an app with ``@command`` methods (or a runner asking for one)
imports :mod:`lauren._commands._compile` and its ``argparse``.
"""

from __future__ import annotations

from collections.abc import Sequence
from typing import TYPE_CHECKING, TextIO

if TYPE_CHECKING:
    from .._asgi import LaurenApp
    from ._compile import CommandOutcome, CompiledCommand, PreparedCommand
    from ._context import CommandInfo


class CommandRegistry:
    """The commands of one app, by name and alias (built once per app)."""

    __slots__ = ("_commands", "_aliases")

    def __init__(
        self, commands: dict[str, CompiledCommand] | None = None, aliases: dict[str, str] | None = None
    ) -> None:
        self._commands: dict[str, CompiledCommand] = dict(commands or {})
        self._aliases: dict[str, str] = dict(aliases or {})

    def lookup(self, name: str) -> CompiledCommand | None:
        """The command called ``name`` (or aliased so), else ``None``."""
        found = self._commands.get(name)
        if found is None and name in self._aliases:
            found = self._commands[self._aliases[name]]
        return found

    def infos(self, *, include_hidden: bool = False) -> tuple[CommandInfo, ...]:
        """Every command's :class:`CommandInfo`, sorted by name."""
        return tuple(
            command.info
            for name, command in sorted(self._commands.items())
            if include_hidden or not command.meta.hidden
        )

    def unknown(self, name: str) -> str:
        """The message for an unknown command name (with close matches)."""
        import difflib

        visible = [n for n, c in self._commands.items() if not c.meta.hidden]
        visible += [a for a, n in self._aliases.items() if not self._commands[n].meta.hidden]
        close = difflib.get_close_matches(name, visible, n=3)
        if close:
            return f"unknown command {name!r}; did you mean {', '.join(repr(c) for c in close)}?"
        known = (
            ", ".join(sorted(n for n, c in self._commands.items() if not c.meta.hidden)) or "none declared"
        )
        return f"unknown command {name!r} (known commands: {known})"

    def prepare(
        self, name: str, argv: Sequence[str], *, stdout: TextIO, stderr: TextIO
    ) -> PreparedCommand | CommandOutcome:
        """Look up ``name`` and parse ``argv`` without touching the app.

        Returns a :class:`PreparedCommand`, or the final :class:`CommandOutcome`
        for an unknown command (2), ``--help`` (0, help on ``stdout``) and a
        usage error (2, usage on ``stderr``). ``--yes`` / ``--verbose`` in
        ``argv`` are runner flags unless the command declares those options.
        """
        from ._compile import CommandOutcome, prepare_command
        from ._context import _write

        command = self.lookup(name)
        if command is None:
            _write(stderr, self.unknown(name) + "\n")
            return CommandOutcome(2)
        return prepare_command(command, argv, stdout=stdout, stderr=stderr)

    async def execute(
        self,
        app: LaurenApp,
        prepared: PreparedCommand,
        *,
        stdout: TextIO,
        stderr: TextIO,
        stdin: TextIO | None = None,
        interactive: bool = False,
        assume_yes: bool = False,
        verbose: bool = False,
    ) -> CommandOutcome:
        """Run a prepared command in a fresh operation scope (the app must be started).

        Command failures become exit codes and are never raised;
        ``asyncio.CancelledError`` propagates after the scope is torn down.
        """
        from ._compile import execute_command

        return await execute_command(
            app,
            prepared,
            stdout=stdout,
            stderr=stderr,
            stdin=stdin,
            interactive=interactive,
            assume_yes=assume_yes,
            verbose=verbose,
        )

    async def run(
        self,
        app: LaurenApp,
        name: str,
        argv: Sequence[str],
        *,
        stdout: TextIO,
        stderr: TextIO,
        stdin: TextIO | None = None,
        interactive: bool = False,
        assume_yes: bool = False,
        verbose: bool = False,
    ) -> CommandOutcome:
        """:meth:`prepare` then :meth:`execute`."""
        from ._compile import CommandOutcome

        prepared = self.prepare(name, argv, stdout=stdout, stderr=stderr)
        if isinstance(prepared, CommandOutcome):
            return prepared
        return await self.execute(
            app,
            prepared,
            stdout=stdout,
            stderr=stderr,
            stdin=stdin,
            interactive=interactive,
            assume_yes=assume_yes,
            verbose=verbose,
        )


__all__ = ["CommandRegistry"]
