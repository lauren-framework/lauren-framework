"""The networked test backend passes the suite, the order for shared recovery included."""

from __future__ import annotations

import pytest

from lauren.testing.channels_contract import (
    HISTORY_CONTRACT_CHECKS,
    ORDER_CONTRACT_CHECKS,
    PUBSUB_CONTRACT_CHECKS,
    run_pubsub_contract,
)

from .tcp_pubsub import TcpPubSub, serve_broker


@pytest.mark.parametrize("check", PUBSUB_CONTRACT_CHECKS + ORDER_CONTRACT_CHECKS + HISTORY_CONTRACT_CHECKS)
async def test_contract(check: str) -> None:
    broker = await serve_broker()
    port = broker.sockets[0].getsockname()[1]
    try:
        await run_pubsub_contract(lambda n: [TcpPubSub(port) for _ in range(n)], checks=[check])
    finally:
        broker.close()
