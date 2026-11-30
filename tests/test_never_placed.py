"""A latched cloid-only original Glyde has never seen is proven by two unknownOid answers."""

from glyde_mm.models import BOT_CLOID_PREFIX, CancelRequest, HistoricalOrder
from glyde_mm.risk import venue_proves_closed
from glyde_mm.runner import NEVER_PLACED_RECHECK_SECONDS, never_placed

CLOID = BOT_CLOID_PREFIX + "b2" * 12
REQUESTS = [CancelRequest("BTC", "84"), CancelRequest("BTC", None, CLOID)]
HISTORY = [HistoricalOrder("84", "BTC", "canceled")]


def answering(*answers):
    calls, slept = [], []

    async def order_status(cloid):
        calls.append(cloid)
        return answers[len(calls) - 1]

    async def sleep(seconds):
        slept.append(seconds)

    return order_status, sleep, calls, slept


async def test_two_unknown_oid_answers_apart_prove_a_cloid_only_original_never_rested():
    order_status, sleep, calls, slept = answering(
        {"status": "unknownOid"}, {"status": "unknownOid"}
    )
    absent = await never_placed(REQUESTS, [], HISTORY, order_status, sleep)
    assert absent == {CLOID} and calls == [CLOID, CLOID]
    assert slept == [NEVER_PLACED_RECHECK_SECONDS] and NEVER_PLACED_RECHECK_SECONDS >= 3
    assert venue_proves_closed(REQUESTS, [], HISTORY, absent)
    assert not venue_proves_closed(REQUESTS, [], HISTORY)


async def test_one_unknown_oid_then_a_status_is_not_proof():
    order_status, sleep, _, _ = answering(
        {"status": "unknownOid"}, {"status": "order", "order": {"status": "canceled"}}
    )
    assert await never_placed(REQUESTS, [], HISTORY, order_status, sleep) == frozenset()


async def test_a_cloid_the_venue_lists_is_never_asked_about():
    order_status, sleep, calls, _ = answering()
    history = [*HISTORY, HistoricalOrder("86", "BTC", "open", CLOID.upper())]
    assert await never_placed(REQUESTS, [], history, order_status, sleep) == frozenset()
    assert calls == []
    assert not venue_proves_closed(REQUESTS, [], history, frozenset({CLOID}))
