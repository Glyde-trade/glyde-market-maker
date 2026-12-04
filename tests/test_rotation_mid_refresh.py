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
from glyde_mm.client import StreamDisconnected
from glyde_mm.live_state import LiveStateClient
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


async def test_deferred_sweep_after_a_failed_rotation_reconnect_is_retried(tmp_path, monkeypatch):
    # gmm#244: the rotation's adopt timed out, the kept ladder's cancels were proven closed, and
    # the venue sweep deferred on an incomplete live batch; that deferral ended the run.
    monkeypatch.setattr(runner, "RECONNECT_INITIAL_SECONDS", 0.05)
    wire, lines = RotatingWire(), []
    fault = {"refresh": True, "sweep": False}
    refresh_account = RiskManagedClient.refresh_account
    cancel_all = LiveStateClient.cancel_all

    async def timed_out_refresh(self):
        if fault["refresh"] and wire.connections == 2:  # The rotated socket's adopt read.
            fault["refresh"], fault["sweep"] = False, True
            raise TimeoutError
        await refresh_account(self)

    async def incomplete_batch(self, symbol=None):
        if fault["sweep"] and self._failure is None:  # A retired stream skips the snapshot wait.
            fault["sweep"] = False
            raise StreamDisconnected("incomplete live stream batch")
        await cancel_all(self, symbol)

    monkeypatch.setattr(RiskManagedClient, "refresh_account", timed_out_refresh)
    monkeypatch.setattr(LiveStateClient, "cancel_all", incomplete_batch)

    async def feed():
        while True:
            wire.refresh("BTC", "ETH")
            await asyncio.sleep(0.1)

    async with episode(wire, resilience_config(), tmp_path, report=lines.append) as (task, stop):
        await until(wire, lambda: len(wire.orders()) == 4)
        feeder = asyncio.create_task(feed())
        try:
            original = set(wire.orders())
            wire.socket.queue.put_nowait("ROTATE")
            await run_until(task, lambda: wire.connections == 3)
            await run_until(task, lambda: len(wire.orders()) == 4)
            assert set(wire.orders()).isdisjoint(original) and not task.done()
            assert any("attempt failed (TimeoutError)" in line for line in lines)
            stop.set()
            await asyncio.wait_for(task, 2)
        finally:
            feeder.cancel()
