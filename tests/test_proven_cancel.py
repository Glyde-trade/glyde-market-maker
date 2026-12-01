"""gmm#191: a cancel whose outcome the venue later proves closed never ends the run."""

import asyncio
from types import SimpleNamespace

import pytest
from test_risk import FakeClient, guard

from glyde_mm.client import OutcomeUnknown
from glyde_mm.models import CancelRequest, HistoricalOrder
from glyde_mm.risk import OUTCOME_LATCHES, RiskManagedClient, RiskViolation


class LostReceipts(FakeClient):
    """The first `lost` cancel calls lose their receipts (a Prime roll), later ones land."""

    def __init__(self, lost):
        super().__init__()
        self.lost = lost

    async def cancel_orders(self, orders):
        self.cancelled.extend(orders)
        if self.lost > 0:
            self.lost -= 1
            raise OutcomeUnknown("exchange outcome unknown; reconcile the original request")
        return [SimpleNamespace(status="already_closed") for _ in orders]


def history_proof(g, *, unavailable_first):
    """The runner's prove_closed: history clears a latch; it is unreachable for the first call."""
    calls = []

    async def proof(requests):
        calls.append(list(requests))
        if len(calls) <= unavailable_first:
            return False
        if g.halted in OUTCOME_LATCHES:
            closed = [
                HistoricalOrder(row.order_id, row.symbol, "canceled")
                for row in g.execution_cancellations(None)
            ]
            assert g.resolve_cancel_latch([], closed)
        return True

    return proof, calls


def managed(g, client, proof):
    return RiskManagedClient(
        client, g, order_proof=proof, proof_window_seconds=0, cleanup_symbols=("BTC",)
    )


def test_a_cancel_proven_closed_by_the_halt_sweep_continues_the_run():
    # 1 Dec 04:28 (gmm#191): across a Prime roll the cancel's proof timed out, the halt sweep's
    # history check then logged "resolved", and the original OutcomeUnknown still ended the run.
    async def scenario():
        g, _ = guard()
        proof, calls = history_proof(g, unavailable_first=1)
        client = LostReceipts(lost=2)  # The batch and its single retry.
        results = await managed(g, client, proof).cancel_orders([CancelRequest("BTC", "84")])
        assert [r.status for r in results] == ["already_closed"]
        assert g.halted is None and g.execution_cancellations(None) == ()
        assert len(calls) == 2  # The timed-out proof, then the sweep's latch check.

    asyncio.run(scenario())


def test_a_cancel_the_venue_never_proves_closed_still_stops():
    async def scenario():
        g, _ = guard()
        proof, _ = history_proof(g, unavailable_first=99)
        client = LostReceipts(lost=99)
        with pytest.raises(Exception, match="outcome unknown|cancel_outcome_unknown"):
            await managed(g, client, proof).cancel_orders([CancelRequest("BTC", "84")])
        assert g.halted == "cancel_outcome_unknown"

    asyncio.run(scenario())


def test_a_cancel_identity_mismatch_stops_even_when_history_clears_the_latch():
    class Mismatched(FakeClient):
        async def cancel_orders(self, orders):
            self.cancelled.extend(orders)
            if len(self.cancelled) == 1:  # Only the strategy's cancel answers for another order.
                return [SimpleNamespace(status="cancelled", order_id="99", client_order_id=None)]
            return [SimpleNamespace(status="already_closed") for _ in orders]

    async def scenario():
        g, _ = guard()
        proof, _ = history_proof(g, unavailable_first=0)
        with pytest.raises(RiskViolation, match="cancel_identity_mismatch"):
            await managed(g, Mismatched(), proof).cancel_orders([CancelRequest("BTC", "84")])

    asyncio.run(scenario())
