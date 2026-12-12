"""gmm#191: a cancel whose outcome the venue later proves closed never ends the run."""

import asyncio
from dataclasses import replace
from decimal import Decimal as D
from types import SimpleNamespace

import pytest
from test_multi_symbol import guard as multi_guard
from test_risk import FakeClient, guard

from glyde_mm.client import (
    CleanupUnconfirmed,
    OutcomeUnknown,
    ReadTransportFailed,
    StreamDisconnected,
    reconnectable,
)
from glyde_mm.models import (
    CancelRequest,
    HistoricalOrder,
    OpenOrder,
    OrderRequest,
    bot_client_order_id,
)
from glyde_mm.risk import (
    OUTCOME_LATCHES,
    RiskManagedClient,
    RiskViolation,
    StaleMarket,
    VenueSweepDeferred,
)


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


class UnknownSweep(FakeClient):
    """Order cancels land; the first `lost` venue cancel-alls come back outcome-unknown."""

    def __init__(self, lost, orders):
        super().__init__()
        self.lost, self.orders = lost, orders
        self.cancel_result = "already_closed"

    async def cancel_all(self, symbol=None):
        self.all_cancels += 1
        if self.lost > 0:
            self.lost -= 1
            raise OutcomeUnknown("exchange outcome unknown; reconcile the original request")


def leftover(symbol="BTC"):
    return OpenOrder("78", symbol, "buy", D("0.01"), D("90"), bot_client_order_id())


def test_a_reconnect_sweep_latch_the_halt_sweep_resolves_continues_the_run():
    # gmm#217 (0.7.28): a reconnect's sweep came back outcome-unknown, the halt sweep then
    # logged "resolved", and the run still stopped on cancel_outcome_unknown.
    async def scenario():
        g, _ = guard()
        g.set_open_orders([leftover()])
        proof, calls = history_proof(g, unavailable_first=0)
        client = UnknownSweep(lost=1, orders=[leftover()])
        await managed(g, client, proof).cancel_all("BTC")
        assert g.halted is None and g.execution_cancellations(None) == ()
        assert client.all_cancels == 2 and len(calls) == 1
        assert not g.open_orders

    asyncio.run(scenario())


def test_a_reconnect_sweep_the_venue_never_proves_closed_still_stops():
    async def scenario():
        g, _ = guard()
        g.set_open_orders([leftover()])
        proof, _ = history_proof(g, unavailable_first=99)
        client = UnknownSweep(lost=99, orders=[leftover()])
        with pytest.raises(RiskViolation, match="cancel_outcome_unknown"):
            await managed(g, client, proof).cancel_all("BTC")
        assert g.halted == "cancel_outcome_unknown" and g.execution_cancellations(None)

    asyncio.run(scenario())


def test_a_stale_market_sweep_the_halt_sweep_resolves_pauses_only_that_market():
    # The same latch on a stale market's isolation sweep: proven, it pauses that market.
    async def scenario():
        g = multi_guard()
        g.books["ETH"] = replace(g.books["ETH"], received_at=90)
        g.set_open_orders([leftover("ETH")])
        proof, _ = history_proof(g, unavailable_first=0)
        client = UnknownSweep(lost=1, orders=[leftover("ETH")])
        client.current_account = g.account_state
        risk = RiskManagedClient(
            client,
            g,
            order_proof=proof,
            proof_window_seconds=0,
            cleanup_symbols=("BTC", "ETH"),
            isolate_stale_markets=True,
        )
        with pytest.raises(StaleMarket):
            await risk.place_orders([OrderRequest("BTC", "buy", D("0.01"), D(99))])
        assert g.halted is None and g.execution_cancellations(None) == ()
        assert not client.placed

    asyncio.run(scenario())


class LostPlacement(FakeClient):
    """A post-wake placement's transport fails, its cloid cancels are refused (Glyde never saw
    them), and the venue cancel-all read fails while the socket is still down."""

    async def place_orders(self, orders):
        self.placed.extend(orders)
        raise OutcomeUnknown("exchange transport failed; reconcile the original request")

    async def cancel_orders(self, orders):
        self.cancelled.extend(orders)
        return [SimpleNamespace(status="rejected") for _ in orders]

    async def cancel_all(self, symbol=None):
        self.all_cancels += 1
        raise StreamDisconnected("WebSocket disconnected (close 1012 service_restart)")


def never_seen_proof(g, *, available=True):
    """The runner's prove_closed when orderStatus answers unknownOid for every latched cloid."""
    calls = []

    async def proof(requests):
        calls.append(list(requests))
        if not available:
            return False
        absent = frozenset(row.client_order_id.lower() for row in g.execution_cancellations(None))
        assert g.halted not in OUTCOME_LATCHES or g.resolve_cancel_latch([], [], absent)
        return True

    return proof, calls


def test_a_placement_latch_proven_closed_with_a_deferred_sweep_reconnects():
    # gmm#217 (2 Dec 07:53): after a 30 min sleep the latch resolved ("never seen 4 latched
    # placements"), the venue sweep deferred, and OutcomeUnknown still ended the run.
    async def scenario():
        g, _ = guard()
        proof, calls = never_seen_proof(g)
        client = LostPlacement()
        with pytest.raises(VenueSweepDeferred):
            await managed(g, client, proof).place_orders(
                [OrderRequest("BTC", "buy", D("0.01"), D(99))]
            )
        assert g.halted is None and g.execution_cancellations(None) == ()
        assert g.resume_after_disconnect() and len(calls) == 1 and not g.pending

    asyncio.run(scenario())


def test_a_placement_latch_proven_closed_reconnects_to_reconcile():
    # The same latch proven with the sweep landing: reconnect and reconcile, never a stop.
    async def scenario():
        g, _ = guard()
        proof, _ = never_seen_proof(g)
        client = LostPlacement()
        client.cancel_all = FakeClient.cancel_all.__get__(client)
        with pytest.raises(StreamDisconnected) as raised:
            await managed(g, client, proof).place_orders(
                [OrderRequest("BTC", "buy", D("0.01"), D(99))]
            )
        assert isinstance(raised.value.__cause__, OutcomeUnknown)
        assert g.halted is None and g.resume_after_disconnect()

    asyncio.run(scenario())


def test_a_placement_latch_the_venue_never_proves_closed_still_stops():
    async def scenario():
        g, _ = guard()
        proof, _ = never_seen_proof(g, available=False)
        with pytest.raises(OutcomeUnknown):
            await managed(g, LostPlacement(), proof).place_orders(
                [OrderRequest("BTC", "buy", D("0.01"), D(99))]
            )
        assert g.halted == "order_outcome_unknown" and g.execution_cancellations(None)

    asyncio.run(scenario())


class UnknownCancelAll(LostReceipts):
    """Every cancel batch loses its receipt; the venue cancel-all then comes back
    outcome-unknown too, while `resting` still shows on Glyde."""

    def __init__(self, lost, resting=()):
        super().__init__(lost)
        self.orders = list(resting)

    async def cancel_all(self, symbol=None):
        self.all_cancels += 1
        raise OutcomeUnknown("exchange outcome unknown; reconcile the original request")


def test_a_latch_the_halt_sweep_resolves_survives_an_unknown_cancel_all_that_left_nothing():
    # gmm#242 (3 Dec 08:44): the halt sweep logged "cancel_outcome_unknown resolved", then its
    # venue cancel-all came back OutcomeUnknown with nothing of the bot's resting, and the run
    # stopped on cancel_outcome_unknown (cause OutcomeUnknown).
    async def scenario():
        g, _ = guard()
        proof, calls = history_proof(g, unavailable_first=1)
        client = UnknownCancelAll(lost=3)  # The cancel, its single retry, the sweep's batch.
        results = await managed(g, client, proof).cancel_orders([CancelRequest("BTC", "84")])
        assert [r.status for r in results] == ["already_closed"]
        assert g.halted is None and g.execution_cancellations(None) == ()
        assert client.all_cancels == 1 and len(calls) == 2

    asyncio.run(scenario())


def test_an_unknown_cancel_all_that_left_a_quote_resting_still_stops_after_the_latch_resolved():
    async def scenario():
        g, _ = guard()
        proof, _ = history_proof(g, unavailable_first=1)
        client = UnknownCancelAll(lost=3, resting=[leftover()])
        with pytest.raises(RiskViolation, match="cancel_outcome_unknown"):
            await managed(g, client, proof).cancel_orders([CancelRequest("BTC", "84")])
        assert g.halted == "cancel_outcome_unknown"

    asyncio.run(scenario())


def test_a_reconnect_sweep_whose_retry_leaves_a_quote_resting_still_stops():
    # The reconnect sweep's retry resolves the first sweep's latch, but its own cancel-all
    # outcome is unknown with a bot quote still resting: that is not proven closed.
    class SecondBatchLost(UnknownCancelAll):
        async def cancel_orders(self, orders):
            self.cancelled.extend(orders)
            if len(self.cancelled) > 1:
                raise OutcomeUnknown("exchange outcome unknown; reconcile the original request")
            return [SimpleNamespace(status="already_closed") for _ in orders]

    async def scenario():
        g, _ = guard()
        g.set_open_orders([leftover()])
        proof, calls = history_proof(g, unavailable_first=0)
        stray = OpenOrder("79", "BTC", "sell", D("0.01"), D("110"), bot_client_order_id())
        client = SecondBatchLost(lost=0, resting=[stray])
        with pytest.raises(RiskViolation, match="cancel_outcome_unknown"):
            await managed(g, client, proof).cancel_all("BTC")
        assert g.halted == "cancel_outcome_unknown" and len(calls) == 1

    asyncio.run(scenario())


class WokenLiveCleanup(LostReceipts):
    """gmm#253: after a host wake and reconnect, the live cleanup cancel-all is unconfirmed for
    originals the venue already closed, and the read stream cannot answer a fresh read."""

    def __init__(self, lost, unconfirmed):
        super().__init__(lost)
        self.unconfirmed = list(unconfirmed)
        self.closed = []

    async def cancel_all(self, symbol=None):
        self.all_cancels += 1
        pending = [row for row in self.unconfirmed if row not in self.closed]
        if pending:
            raise CleanupUnconfirmed(pending)

    def mark_closed(self, requests):
        self.closed.extend(requests)

    async def open_orders(self):
        raise StreamDisconnected("live stream disconnected")


def woken_proof(g, client, *, closed=True, unavailable_first=0):
    """The runner's prove_closed: history shows every original closed and marks them so."""
    calls = []

    async def proof(requests):
        calls.append(list(requests))
        if not closed or len(calls) <= unavailable_first:
            return False
        if g.halted in OUTCOME_LATCHES:
            history = [
                HistoricalOrder(row.order_id, row.symbol, "canceled")
                for row in g.execution_cancellations(None)
            ]
            g.resolve_cancel_latch([], history)
        client.mark_closed(requests)
        return True

    return proof, calls


def test_an_unconfirmed_cleanup_after_a_wake_that_history_proves_closed_keeps_running():
    # gmm#253 (7 Dec 01:52): after 9-18 min host suspends and a reconnect that failed twice,
    # latches resolved ("order history shows every original closed"), then the live cleanup
    # cancel-all was unconfirmed and the run stopped holding a long position.
    async def scenario():
        g, _ = guard()
        original = CancelRequest("BTC", "84")
        remembered = CancelRequest("BTC", "83")  # Live client's pre-wake original; venue closed it.
        client = WokenLiveCleanup(lost=3, unconfirmed=[remembered])  # Cancel, retry, sweep batch.
        proof, calls = woken_proof(g, client, unavailable_first=1)
        results = await managed(g, client, proof).cancel_orders([original])
        assert [r.status for r in results] == ["already_closed"]
        assert g.halted is None and g.execution_cancellations(None) == ()
        assert client.all_cancels == 2  # The unconfirmed sweep, then its retry once proven.
        assert [remembered] in calls

    asyncio.run(scenario())


def test_an_unconfirmed_cleanup_history_cannot_prove_closed_still_stops():
    async def scenario():
        g, _ = guard()
        client = WokenLiveCleanup(lost=0, unconfirmed=[CancelRequest("BTC", "83")])
        proof, _ = woken_proof(g, client, closed=False)
        with pytest.raises(RiskViolation, match="cancel_outcome_unknown") as stopped:
            await managed(g, client, proof).cancel_all("BTC")
        assert isinstance(stopped.value.__cause__, CleanupUnconfirmed)
        assert g.halted == "cancel_outcome_unknown"

    asyncio.run(scenario())


class LostPlacementClosedOnVenue(LostPlacement):
    """gmm#257: the placement's transport fails, but its cancel answers already_closed (the
    venue closed it), and the venue cancel-all read fails while the stream is down."""

    async def cancel_orders(self, orders):
        self.cancelled.extend(orders)
        return [SimpleNamespace(status="already_closed") for _ in orders]


def placement_history_proof(g):
    """The runner's prove_closed when historicalOrders lists every latched placement closed."""
    calls = []

    async def proof(requests):
        calls.append(list(requests))
        if g.halted in OUTCOME_LATCHES:
            closed = [
                HistoricalOrder(str(90 + i), row.symbol, "canceled", row.client_order_id)
                for i, row in enumerate(g.execution_cancellations(None))
            ]
            assert g.resolve_cancel_latch([], closed)
        return True

    return proof, calls


def test_a_placement_latch_with_confirmed_cancels_and_a_deferred_sweep_reconnects():
    # gmm#257 (7 Dec 11:12): an order action's transport failed, its originals were closed on
    # the venue, the venue sweep deferred, and OutcomeUnknown (cause VenueSweepDeferred) ended
    # the run holding a position.
    async def scenario():
        g, _ = guard()
        proof, calls = placement_history_proof(g)
        client = LostPlacementClosedOnVenue()
        with pytest.raises(VenueSweepDeferred):
            await managed(g, client, proof).place_orders(
                [OrderRequest("BTC", "buy", D("0.01"), D(99))]
            )
        assert g.halted is None and g.execution_cancellations(None) == ()
        assert g.resume_after_disconnect() and len(calls) == 1 and not g.pending

    asyncio.run(scenario())


class WokenHostTransport(FakeClient):
    """gmm#426: a laptop wakes from a 17 min suspend with its network not yet back. The first
    `lost` cancel batches and every venue cancel-all fail in transport, and reads fail too."""

    def __init__(self, lost, *, reads=False):
        super().__init__()
        self.lost, self.reads = lost, reads

    async def cancel_orders(self, orders):
        self.cancelled.extend(orders)
        if self.lost > 0:
            self.lost -= 1
            raise OutcomeUnknown("exchange transport failed; reconcile the original request")
        return [SimpleNamespace(status="already_closed") for _ in orders]

    async def cancel_all(self, symbol=None):
        self.all_cancels += 1
        raise OutcomeUnknown("exchange transport failed; reconcile the original request")

    async def open_orders(self):
        if not self.reads:
            raise ReadTransportFailed("One API transport failed")
        return []


def woken_quotes(count=11):
    return [
        OpenOrder(
            str(70 + i),
            "BTC",
            "buy" if i % 2 else "sell",
            D("0.01"),
            D("90"),
            bot_client_order_id(),
        )
        for i in range(count)
    ]


def test_a_wake_sweep_whose_cancels_history_proves_closed_reconnects_on_a_transport_failure():
    # gmm#426 (12 Dec 21:46): after a 17 min suspend the bot logged "order history proves 11
    # late-receipt cancel(s) closed", then "cancel_outcome_unknown resolved", then stopped on
    # cancel_outcome_unknown (cause OutcomeUnknown: exchange transport failed), holding a short.
    async def scenario():
        g, _ = guard()
        g.set_open_orders(woken_quotes())
        proof, calls = history_proof(g, unavailable_first=0)
        client = WokenHostTransport(lost=1)
        risk = managed(g, client, proof)
        with pytest.raises(VenueSweepDeferred):
            await risk.cancel_all("BTC")
        assert g.halted is None and g.execution_cancellations(None) == ()
        assert g.resume_after_disconnect() and len(calls) == 1
        # The reconnect's sweep, once the network is back, lands and the run carries on.
        client.cancel_all = FakeClient.cancel_all.__get__(client)
        client.reads = True
        await risk.cancel_all("BTC")
        assert g.halted is None and not g.open_orders

    asyncio.run(scenario())


def test_an_unknown_wake_sweep_whose_read_shows_a_bot_quote_resting_still_stops():
    # The deferral needs proof that only the venue read is missing: a quote seen resting is not.
    class Resting(WokenHostTransport):
        async def open_orders(self):
            return [leftover()]

    async def scenario():
        g, _ = guard()
        g.set_open_orders(woken_quotes())
        proof, _ = history_proof(g, unavailable_first=0)
        with pytest.raises(RiskViolation, match="cancel_outcome_unknown"):
            await managed(g, Resting(lost=1), proof).cancel_all("BTC")
        assert g.halted == "cancel_outcome_unknown"

    asyncio.run(scenario())


ENTRIES = ("cancel_all", "cancel_orders", "place_orders")


@pytest.mark.parametrize("entry", ENTRIES)
@pytest.mark.parametrize("lost", [0, 1, 2, 5])
@pytest.mark.parametrize("sweep_unknown", [False, True])
@pytest.mark.parametrize("reads", [False, True])
def test_no_outcome_unknown_for_a_request_history_proves_closed_ends_the_run(
    entry, lost, sweep_unknown, reads
):
    # gmm#242/#253/#257/#269/#426 invariant: whichever path raises it, an OutcomeUnknown whose
    # every original history proves closed, with nothing of the bot's resting, never stops.
    class Woken(WokenHostTransport):
        async def place_orders(self, orders):
            self.placed.extend(orders)
            raise OutcomeUnknown("exchange transport failed; reconcile the original request")

    async def scenario():
        g, _ = guard()
        g.set_open_orders(woken_quotes(3))
        proof, _ = placement_history_proof(g)
        client = Woken(lost, reads=reads)
        if not sweep_unknown:
            client.cancel_all = FakeClient.cancel_all.__get__(client)
        risk = managed(g, client, proof)
        try:
            if entry == "cancel_all":
                await risk.cancel_all("BTC")
            elif entry == "cancel_orders":
                await risk.cancel_orders([CancelRequest("BTC", "70")])
            else:
                await risk.place_orders([OrderRequest("BTC", "buy", D("0.01"), D(99))])
        except Exception as error:
            assert reconnectable(error), error  # Reconnect and reconcile: the run carries on.
        # No latch survives, so the reconnect resumes (a refused pretrade read is a drop too).
        assert g.execution_cancellations(None) == () and g.resume_after_disconnect()

    asyncio.run(scenario())
