"""GLYDE-367: a planned read rotation that interrupts a quote refresh must not wedge the market.

1 Dec 11:08:42 prod: the rotation cancelled a tick mid-refresh, the interrupted strategy marked
itself blocked, and the rotation adopted it anyway; BTC sat unquoted with no error until a
manual restart.
"""

import asyncio
from dataclasses import replace

from test_quote_resilience import RotatingWire, episode, offline, until  # noqa: F401
from test_quote_resilience import config as resilience_config
from test_stream_reconnect import until as run_until

from glyde_mm import runner
from glyde_mm.risk import RiskManagedClient


async def test_rotation_during_a_refresh_requotes_instead_of_wedging(tmp_path, monkeypatch):
    monkeypatch.setattr(runner, "RECONNECT_INITIAL_SECONDS", 0.05)
    selected = resilience_config()
    selected = replace(
        selected,
        markets=tuple(
            replace(m, strategy_config={**m.strategy_config, "order_refresh_time": 1})
            for m in selected.markets
        ),
    )
    wire, hang = RotatingWire(), {"armed": False, "entered": asyncio.Event()}
    account = RiskManagedClient.account

    async def stalled_account(self):
        if hang["armed"]:
            hang["armed"] = False
            hang["entered"].set()
            await asyncio.sleep(3600)  # The rotation lands while the refresh waits here.
        return await account(self)

    monkeypatch.setattr(RiskManagedClient, "account", stalled_account)

    async def feed():
        while True:
            wire.refresh("BTC", "ETH")
            await asyncio.sleep(0.1)

    async with episode(wire, selected, tmp_path) as (task, stop):
        await until(wire, lambda: len(wire.orders()) == 4)
        feeder = asyncio.create_task(feed())
        try:
            hang["armed"] = True
            await run_until(task, hang["entered"].is_set)
            wire.socket.queue.put_nowait("ROTATE")
            await run_until(task, lambda: wire.connections == 2)
            await run_until(task, lambda: len(wire.orders()) == 4)
            assert not task.done()
            stop.set()
            await asyncio.wait_for(task, 2)
        finally:
            feeder.cancel()
