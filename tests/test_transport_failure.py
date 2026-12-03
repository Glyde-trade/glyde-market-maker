"""gmm#233: one failed HTTP read mid-run is a drop that reconnects, never the end of the run."""

import asyncio
import json
import socket

import httpx
import pytest
from test_quote_resilience import CANCEL_BOUND_SECONDS, FreshWire, config, episode, until
from test_stream_reconnect import until as run_until

from glyde_mm import runner
from glyde_mm.client import OneApiClient, OutcomeUnknown, reconnectable


@pytest.fixture(autouse=True)
def offline(monkeypatch):
    def denied(*args, **kwargs):
        raise AssertionError("transport tests cannot open network sockets")

    monkeypatch.setattr(socket.socket, "connect", denied)
    monkeypatch.setattr(socket.socket, "connect_ex", denied)
    monkeypatch.setenv("GLYDE_API_PRIVATE_KEY", "0x" + "3" * 64)
    monkeypatch.setenv("GLYDE_READ_API_KEY", "read-fixture")
    monkeypatch.setattr(runner, "RECONNECT_INITIAL_SECONDS", 0.05)


class FlakyReadWire(FreshWire):
    def __init__(self, failure):
        super().__init__()
        self.failure, self.fail_open_orders = failure, 0

    def http(self, request):
        envelope = json.loads(request.content or b"{}")
        if self.fail_open_orders and envelope.get("type") == "openOrders":
            self.fail_open_orders -= 1
            if self.failure == "reset":
                raise httpx.ConnectError("synthetic connection reset", request=request)
            return httpx.Response(503, json={"code": "SESSION_UNAVAILABLE"})
        return super().http(request)


@pytest.mark.parametrize("failure", ["reset", "503"])
async def test_a_failed_read_mid_run_reconnects_and_reconciles_instead_of_stopping(
    tmp_path, monkeypatch, failure
):
    """3 Dec 08:10: a missed-close check's openOrders read lost its connection; the run ended."""
    monkeypatch.setattr(runner, "MISSED_CLOSE_QUIET_SECONDS", 0.0)
    monkeypatch.setattr(runner, "MISSED_CLOSE_CHECK_SECONDS", 0.2)
    wire, selected, lines = FlakyReadWire(failure), config(), []
    async with episode(wire, selected, tmp_path, report=lines.append) as (task, stop):
        await until(wire, lambda: len(wire.orders()) == 4)
        originals = set(wire.orders())
        wire.fail_open_orders = 1
        await run_until(task, lambda: wire.connections == 2 and len(wire.orders()) == 4, seconds=4)
        # The reconnect reconciled the venue from a fresh snapshot before quoting again.
        assert set(wire.orders()).isdisjoint(originals)
        stop.set()
        await asyncio.wait_for(task, CANCEL_BOUND_SECONDS)
    assert any("stream disconnected" in line for line in lines)
    wire.assert_no_duplicate_cancels()


async def test_a_read_transport_failure_reconnects_but_an_action_one_stays_unknown():
    def reset(request):
        raise httpx.ConnectError("synthetic connection reset", request=request)

    async with httpx.AsyncClient(transport=httpx.MockTransport(reset)) as http:
        client = OneApiClient(config(), http_client=http)
        with pytest.raises(Exception) as read:
            await client._post("/info", {"type": "openOrders"})
        with pytest.raises(OutcomeUnknown):
            await client._post("/exchange", {"action": {}}, action=True)
    assert reconnectable(read.value)
