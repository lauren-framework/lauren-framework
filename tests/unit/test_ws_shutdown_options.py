"""``WsShutdown`` validates itself, and ``ws_shutdown=`` accepts nothing else."""

from __future__ import annotations

import asyncio
import math
import signal
import sys
from typing import Any

import pytest

from lauren import DecoratorUsageError, LaurenFactory, StartupError, WsShutdown, module
from lauren.signals import install_signal_handlers


@pytest.mark.parametrize(
    ("field", "value"),
    [
        ("code", 1006),
        ("code", 1008),
        ("code", 5000),
        ("code", True),
        ("code", "1001"),
        ("reason", None),
        ("reason", "é" * 62),
        ("grace", -1),
        ("grace", math.inf),
        ("grace", None),
        ("spread", math.nan),
        ("spread", True),
    ],
)
def test_invalid_values_are_refused(field: str, value: Any) -> None:
    with pytest.raises(DecoratorUsageError, match=rf"WsShutdown\.{field}"):
        WsShutdown(**{field: value})


@pytest.mark.parametrize("code", [1000, 1001, 1012, 1013, 3000, 4999])
def test_codes_a_server_may_send_are_accepted(code: int) -> None:
    assert WsShutdown(code=code, reason="x" * 123, grace=0, spread=0).code == code


def test_the_factory_wants_a_ws_shutdown() -> None:
    @module()
    class AppModule: ...

    with pytest.raises(StartupError, match="must be a WsShutdown, got dict"):
        LaurenFactory.create(AppModule, ws_shutdown={"code": 1012})  # type: ignore[arg-type]


# -- install_signal_handlers(hand_over=True) ---------------------------------


class _App:
    def __init__(self) -> None:
        from lauren.logging import NullLogger

        self.logger = NullLogger()
        self.calls: list[str] = []

    def begin_draining(self, *, reason: str = "") -> bool:
        self.calls.append("begin_draining")
        return True

    async def close_websockets(self) -> None:
        self.calls.append("close_websockets")

    async def shutdown(self, *, drain_timeout: float) -> None:
        self.calls.append("shutdown")


class _Loop:
    """Records the installed handlers, so that no real signal is needed."""

    def __init__(self) -> None:
        self.handlers: dict[int, Any] = {}
        self.work: list[Any] = []

    def add_signal_handler(self, sig: int, handler: Any, *args: Any) -> None:
        self.handlers[sig] = lambda: handler(*args)

    def create_task(self, work: Any) -> Any:
        task = asyncio.ensure_future(work)
        self.work.append(task)
        return task


@pytest.mark.parametrize("server_handles_it", [True, False])
async def test_the_servers_own_handler_takes_over(
    monkeypatch: pytest.MonkeyPatch, server_handles_it: bool
) -> None:
    app, loop = _App(), _Loop()

    def server(signum: int, frame: Any) -> None:
        app.calls.append(f"server {signum}")

    monkeypatch.setattr(signal, "getsignal", lambda _: server if server_handles_it else signal.SIG_DFL)
    install_signal_handlers(app, signals=[signal.SIGTERM], hand_over=True, loop=loop)  # type: ignore[arg-type]

    loop.handlers[signal.SIGTERM]()
    await loop.work[0]

    ends = ["close_websockets", f"server {int(signal.SIGTERM)}"] if server_handles_it else ["shutdown"]
    assert app.calls == ["begin_draining", *ends]
    loop.handlers[signal.SIGTERM]()  # again: the server decides, at once
    assert app.calls.count(f"server {int(signal.SIGTERM)}") == (2 if server_handles_it else 0)


async def test_a_second_signal_reaches_the_server_at_once_and_only_once(
    monkeypatch: pytest.MonkeyPatch,
) -> None:
    """uvicorn takes a repeated SIGINT as the order to skip the rest of its shutdown."""
    app, loop = _App(), _Loop()
    monkeypatch.setattr(signal, "getsignal", lambda _: lambda signum, frame: app.calls.append("server"))
    install_signal_handlers(app, signals=[signal.SIGINT], hand_over=True, loop=loop)  # type: ignore[arg-type]

    loop.handlers[signal.SIGINT]()
    loop.handlers[signal.SIGINT]()
    assert app.calls == ["begin_draining", "server"]
    await loop.work[0]

    assert app.calls == ["begin_draining", "server", "close_websockets"]


@pytest.mark.skipif(sys.platform == "win32", reason="POSIX signals")
@pytest.mark.parametrize("module", ["asyncio", "uvloop"])
def test_a_handler_of_the_event_loop_is_left_alone(module: str) -> None:
    """hypercorn uses ``loop.add_signal_handler``: replacing its handler would keep it running for good."""
    app, calls = _App(), []

    async def main() -> None:
        loop = asyncio.get_running_loop()
        loop.add_signal_handler(signal.SIGUSR1, calls.append, "server")
        install_signal_handlers(app, signals=[signal.SIGUSR1], hand_over=True)  # type: ignore[arg-type]
        signal.raise_signal(signal.SIGUSR1)
        await asyncio.sleep(0.05)
        loop.remove_signal_handler(signal.SIGUSR1)

    loop = pytest.importorskip(module).new_event_loop()
    try:
        loop.run_until_complete(main())
    finally:
        loop.close()

    assert calls == ["server"]
    assert app.calls == []
