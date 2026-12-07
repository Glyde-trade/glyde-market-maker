"""Changed-level refreshes, the quote action cap and rate/budget back-off (27 Nov 2026).

The live bot cancelled and re-placed every quote every 30s while Glyde's shared Hyperliquid
request budget was exhausted. These pin the cheaper refresh and the back-off.
"""

from __future__ import annotations

import asyncio
import json
from decimal import Decimal as D

import httpx
import pytest
from test_pure_market_making import Client, book
from test_risk import FakeClient, guard

from glyde_mm import client as client_module
from glyde_mm.client import EntryBucket, OneApiClient, RateLimited
from glyde_mm.config import Config
from glyde_mm.models import Account, CancelRequest, Fill, OrderRequest, bot_client_order_id
from glyde_mm.risk import RiskManagedClient
from glyde_mm.strategies import PureMarketMakingConfig, PureMarketMakingStrategy, StrategyContext


def setup(**options):
    options.setdefault("order_levels", 2)
    options.setdefault("order_refresh_tolerance_pct", D("0.5"))
    client, now = Client(), [0.0]
    context = StrategyContext(client, "BTC", D("0.01"), D("0.001"), clock=lambda: now[0])
    config = PureMarketMakingConfig(
        order_amount=D("1"),
        bid_spread=D("0.01"),
        ask_spread=D("0.01"),
        order_level_spread=D("0.01"),
        quote_refresh="changed_levels",
        **options,
    )
    return client, now, PureMarketMakingStrategy(context, config)


def actions(client):
    return [(kind, len(rows)) for kind, rows in client.calls]


async def test_changed_levels_keeps_quotes_within_tolerance_and_replaces_the_rest():
    client, now, strategy = setup()
    await strategy.on_book(book("100"))
    await strategy.on_tick(0)
    assert actions(client) == [("place", 4)]

    now[0] = 31.0
    await strategy.on_book(book("100.2", timestamp=2))  # 0.2% move: inside 0.5% tolerance.
    await strategy.on_tick(31)
    assert actions(client) == [("place", 4)]

    now[0] = 62.0
    await strategy.on_book(book("102", timestamp=3))  # 2% move: every level is out.
    await strategy.on_tick(62)
    assert actions(client) == [("place", 4), ("cancel", 4), ("place", 4)]
    assert len(strategy._active) == 4


async def test_action_cap_defers_a_refresh_until_the_minute_budget_frees():
    client, now, strategy = setup(max_quote_actions_per_minute=6)
    await strategy.on_book(book("100"))
    await strategy.on_tick(0)
    assert actions(client) == [("place", 4)]

    now[0] = 31.0
    await strategy.on_book(book("102", timestamp=2))
    await strategy.on_tick(31)
    # Two entries left this minute: the ask now inside the spread must go and is replaced at
    # once; quotes that are only re-priced keep resting.
    assert actions(client) == [("place", 4), ("cancel", 1), ("place", 1)]
    assert sorted(o.side for o in strategy._active.values()) == ["buy", "buy", "sell", "sell"]
    assert not strategy.blocked

    for t in (45.0, 61.0):
        now[0] = t
        await strategy.on_tick(t)  # Half of the cap stays free to refill levels fills empty.
        assert len(client.calls) == 3

    now[0] = 92.0
    await strategy.on_tick(92)
    # Re-prices go one quote at a time beside that reserve, the book two-sided throughout.
    assert actions(client)[3:] == [("cancel", 1), ("place", 1)]
    assert D("100.98") in [o.price for o in strategy._active.values()]
    assert sorted(o.side for o in strategy._active.values()) == ["buy", "buy", "sell", "sell"]


async def test_rate_limit_refusal_backs_off_and_keeps_resting_quotes():
    client, now, strategy = setup()
    await strategy.on_book(book("100"))
    await strategy.on_tick(0)
    resting = dict(strategy._active)

    async def refused(requests):
        client.calls.append(("cancel", tuple(requests)))
        raise RateLimited("exchange refused the action: rate limited", 5.0)

    client.cancel_orders = refused
    now[0] = 31.0
    await strategy.on_book(book("102", timestamp=2))
    await strategy.on_tick(31)
    assert not strategy.blocked and strategy._active == resting
    calls = len(client.calls)

    now[0] = 45.0
    await strategy.on_tick(45)  # Inside the 30s back-off.
    assert len(client.calls) == calls

    now[0] = 62.0
    await strategy.on_tick(62)
    assert len(client.calls) == calls + 1  # Retried once, refused again: back-off doubles.
    assert strategy._throttled_until == pytest.approx(62.0 + 60.0)


def live_client(handler):
    config = Config(
        mode="live",
        base_url="https://offline.invalid/v1",
        owner="0x" + "1" * 40,
        vault_address="0x" + "2" * 40,
    )
    client = OneApiClient(config, http_client=httpx.AsyncClient(transport=handler))
    client._wallet = object()
    client._agent_wallet = lambda: None
    return client


@pytest.fixture
def unsigned(monkeypatch):
    monkeypatch.setattr("glyde_mm.client.sign_l1_action", lambda *args: {"r": "0x0"})


async def test_http_429_on_an_action_is_a_definite_rate_limit_refusal(unsigned):
    client = live_client(
        httpx.MockTransport(lambda request: httpx.Response(429, headers={"Retry-After": "7"}))
    )
    with pytest.raises(RateLimited) as refused:
        await client.exchange({"type": "cancel", "cancels": []})
    assert refused.value.retry_after == 7.0


async def test_order_rate_limit_names_its_wait(unsigned):
    body = {
        "status": "err",
        "code": "ORDER_RATE_LIMITED",
        "response": "Glyde: ORDER_RATE_LIMITED; retry in 3s",
        "retryAfter": 3,
    }
    client = live_client(
        httpx.MockTransport(
            lambda request: httpx.Response(429, headers={"Retry-After": "3"}, json=body)
        )
    )
    with pytest.raises(RateLimited) as refused:
        await client.exchange({"type": "cancel", "cancels": []})
    assert refused.value.retry_after == 3.0
    assert str(refused.value) == "exchange refused the action: rate limited, retry in 3s"
    with pytest.raises(RateLimited) as in_body:
        OneApiClient._statuses(body, 1)
    assert in_body.value.retry_after == 3.0
    assert "retry in 3s" in str(in_body.value)


def test_budget_refusal_text_is_a_rate_limit():
    with pytest.raises(RateLimited):
        OneApiClient._statuses({"status": "err", "response": "HL request budget exhausted"}, 1)


async def test_cancels_share_one_signed_action(unsigned, monkeypatch):
    sent = []

    def handler(request):
        sent.append(request)
        count = len(__import__("json").loads(request.content)["action"]["cancels"])
        return httpx.Response(
            200,
            json={"status": "ok", "response": {"data": {"statuses": ["success"] * count}}},
        )

    client = live_client(httpx.MockTransport(handler))

    async def asset(symbol):
        return 0, None

    monkeypatch.setattr(client, "_asset", asset)
    results = await client.cancel_orders([CancelRequest("BTC", order_id=str(i)) for i in range(10)])
    assert len(sent) == 1 and [r.status for r in results] == ["cancelled"] * 10


def cancel_receipts(sent, limits=None):
    """An exchange that records cancel batch sizes; /info answers glydeOrderRateLimits."""

    def handler(request):
        body = json.loads(request.content)
        if request.url.path.endswith("/info"):
            if limits is None:
                return httpx.Response(400, text="Glyde: unsupported request")
            return httpx.Response(200, json=limits)
        count = len(body["action"]["cancels"])
        sent.append(count)
        return httpx.Response(
            200,
            json={"status": "ok", "response": {"data": {"statuses": ["success"] * count}}},
        )

    return httpx.MockTransport(handler)


async def asset(symbol):
    return 0, None


@pytest.mark.paced
async def test_cancels_split_to_the_cancel_burst(unsigned, monkeypatch):
    # 28 Nov 2026 (#120): a 16-entry cancel used 16 of the account's 10-entry cancel burst.
    monkeypatch.setattr(client_module, "ORDER_ENTRY_RATES", {"cancel": (600, 10)})
    sent = []
    client = live_client(cancel_receipts(sent))
    monkeypatch.setattr(client, "_asset", asset)
    await client.cancel_orders([CancelRequest("BTC", order_id=str(i)) for i in range(25)])
    assert sent == [10, 10, 5]  # An older server reports no limits: the defaults apply.


@pytest.mark.paced
async def test_server_reported_limits_replace_the_defaults(unsigned, monkeypatch):
    sent = []
    limits = {
        "place": {"perMinute": 600, "burst": 30, "maxBatch": 40},
        "cancel": {"perMinute": 600, "burst": 4, "maxBatch": 6},
        "maxDebtSeconds": 10,
    }
    client = live_client(cancel_receipts(sent, limits))
    monkeypatch.setattr(client, "_asset", asset)
    await client.cancel_orders([CancelRequest("BTC", order_id=str(i)) for i in range(6)])
    assert sent == [4, 2]
    assert client._buckets["place"].burst == 30


@pytest.mark.paced
async def test_entry_bucket_paces_instead_of_asking_past_the_burst():
    bucket = EntryBucket(per_minute=600, burst=2)  # 10 entries a second.
    loop = asyncio.get_running_loop()
    started = loop.time()
    for _ in range(3):
        await bucket.take(2)
    assert loop.time() - started >= 0.35  # The burst, then two waits of 0.2s.
    bucket.refused(1.0)
    started = loop.time()
    await bucket.take(1)
    assert loop.time() - started >= 1.0


@pytest.mark.paced
async def test_client_waits_out_a_refusal_before_the_next_action(unsigned, monkeypatch):
    sent = []

    def handler(request):
        if request.url.path.endswith("/info"):
            return httpx.Response(400, text="Glyde: unsupported request")
        sent.append(asyncio.get_running_loop().time())
        if len(sent) == 1:
            return httpx.Response(429, headers={"Retry-After": "1"})
        return httpx.Response(
            200, json={"status": "ok", "response": {"data": {"statuses": ["success"]}}}
        )

    client = live_client(httpx.MockTransport(handler))
    with pytest.raises(RateLimited):
        await client.exchange({"type": "cancel", "cancels": [{"a": 0, "o": 1}]})
    await client.exchange({"type": "cancel", "cancels": [{"a": 0, "o": 1}]})
    assert sent[1] - sent[0] >= 1.0


async def test_rate_limited_sweep_cancel_is_resent_not_an_unknown_outcome(monkeypatch):
    # #120: a rate-refused cancel latched cancel_outcome_unknown and stopped the run.
    monkeypatch.setattr("glyde_mm.risk.asyncio.sleep", _no_sleep)
    g, _ = guard()
    raw = RateLimitedOnce()
    managed = RiskManagedClient(raw, g, cleanup_symbols=("BTC",))
    cloid = bot_client_order_id()
    g.pending[cloid] = OrderRequest("BTC", "buy", D("0.01"), D("99"), client_order_id=cloid)
    await managed.cancel_all("BTC")
    assert g.halted is None and raw.refusals == 2 and raw.all_cancels == 1


async def _no_sleep(seconds):
    return None


class RateLimitedOnce(FakeClient):
    def __init__(self):
        super().__init__()
        self.refusals = 0

    async def cancel_orders(self, orders):
        if self.refusals == 0:
            self.refusals += 1
            raise RateLimited("exchange refused the action: rate limited", 1.0)
        return await super().cancel_orders(orders)

    async def cancel_all(self, symbol=None):
        if self.refusals == 1:
            self.refusals += 1
            raise RateLimited("exchange refused the action: rate limited", 1.0)
        await super().cancel_all(symbol)


async def test_a_filled_quote_is_replaced_on_the_next_tick_not_the_next_refresh():
    # 30 Nov 01:33: the bot's bid filled and the book had no bid until 01:36:46. The filled
    # order still matched its target level, so changed-levels refreshes kept it as if resting.
    client, now, strategy = setup(order_refresh_time=60)
    await strategy.on_book(book("100"))
    await strategy.on_tick(0)
    bid_id, bid = next((oid, o) for oid, o in strategy._active.items() if o.side == "buy")

    now[0] = 5.0
    await strategy.on_fill(
        Fill("BTC", "buy", bid.quantity, bid.price, bid_id, client_order_id=bid.client_order_id)
    )
    await strategy.on_tick(6)
    # A fully filled order rests no longer: no cancel is spent on it, only the re-quote.
    assert actions(client) == [("place", 4), ("place", 1)]
    placed = client.calls[-1][1]
    assert [o.side for o in placed] == ["buy"]
    assert bid_id not in strategy._active
    assert sorted(o.side for o in strategy._active.values()) == ["buy", "buy", "sell", "sell"]


async def test_a_refused_re_quote_is_retried_within_seconds_not_at_the_next_refresh():
    # 30 Nov 03:37: a bid filled, its post-only replacement was refused ("order refused") and
    # the book had no bot bid until the 60s refresh. A refused placement now retries in ~1s.
    client, now, strategy = setup(order_refresh_time=60, order_levels=1)
    await strategy.on_book(book("100"))
    await strategy.on_tick(0)
    bid_id, bid = next((oid, o) for oid, o in strategy._active.items() if o.side == "buy")

    now[0] = 5.0
    await strategy.on_fill(Fill("BTC", "buy", bid.quantity, bid.price, bid_id))
    client.outcome, client.error = "rejected", "order refused"
    await strategy.on_tick(5)
    assert actions(client) == [("place", 2), ("place", 1)]
    assert [o.side for o in strategy._active.values()] == ["sell"]

    client.outcome, client.error = "resting", None
    now[0] = 5.5
    await strategy.on_tick(5.5)
    assert actions(client) == [("place", 2), ("place", 1)]  # Not before the retry delay.
    now[0] = 6.5
    await strategy.on_tick(6.5)
    assert actions(client) == [("place", 2), ("place", 1), ("place", 1)]
    assert sorted(o.side for o in strategy._active.values()) == ["buy", "sell"]


async def test_a_refill_after_a_fill_rests_one_tick_behind_the_trade():
    # 30 Nov 03:37 and 03:41: a taker traded through the filled bid (or ask), and the refill,
    # priced from a book that did not show it yet, was refused as crossing. It now starts
    # one tick behind the trade.
    client, now, strategy = setup(order_refresh_time=60, order_levels=1)
    await strategy.on_book(book("100"))
    await strategy.on_tick(0)
    bid_id, bid = next((oid, o) for oid, o in strategy._active.items() if o.side == "buy")

    now[0] = 5.0
    await strategy.on_fill(Fill("BTC", "buy", bid.quantity, bid.price, bid_id))
    await strategy.on_tick(5)
    placed = client.calls[-1][1]
    assert [(o.side, o.price) for o in placed] == [("buy", bid.price - D("0.01"))]


async def test_a_refused_re_quote_steps_back_a_widening_spread_and_backs_off():
    client, now, strategy = setup(order_refresh_time=60, order_levels=1)
    await strategy.on_book(book("100"))
    await strategy.on_tick(0)
    bid_id, bid = next((oid, o) for oid, o in strategy._active.items() if o.side == "buy")

    now[0] = 5.0
    await strategy.on_fill(Fill("BTC", "buy", bid.quantity, bid.price, bid_id))
    client.outcome, client.error = "rejected", "order refused: Post only order would cross"
    attempts = []
    for tick in range(5, 25):
        now[0] = float(tick)
        await strategy.on_tick(float(tick))
        if client.calls[-1][0] == "place" and len(client.calls) - 1 > len(attempts):
            attempts.append((tick, client.calls[-1][1][0].price))
    # Retries back off 1s, 2s, then every 4s: 30 Nov 05:30 a fast fall refused retries until
    # an uncapped backoff summed to a minute. 30 Nov 04:27: the venue's book ran several
    # dollars ahead and one-tick steps were refused until the action cap ran out, so each
    # retry steps back a quote spread (1%), doubling up to 8 spreads.
    assert [t for t, _ in attempts] == [5, 6, 8, 12, 16, 20, 24]
    prices = [p for _, p in attempts]
    steps = [a - b for a, b in zip(prices, prices[1:], strict=False)]
    assert steps[0] >= prices[0] * D("0.01")
    assert all(b > a for a, b in zip(steps[:3], steps[1:3], strict=False))
    assert all(step <= p * D("0.08") + D("0.02") for step, p in zip(steps, prices, strict=False))
    assert prices[-1] > 0

    client.outcome, client.error = "resting", None
    now[0] = 36.0
    await strategy.on_tick(36)
    assert sorted(o.side for o in strategy._active.values()) == ["buy", "sell"]
    assert strategy._refused_streak == 0


async def test_a_risk_guard_refusal_waits_for_the_next_refresh():
    client, now, strategy = setup(order_refresh_time=60, order_levels=1)
    await strategy.on_book(book("100"))
    await strategy.on_tick(0)
    bid_id, bid = next((oid, o) for oid, o in strategy._active.items() if o.side == "buy")

    now[0] = 5.0
    await strategy.on_fill(Fill("BTC", "buy", bid.quantity, bid.price, bid_id))
    client.outcome, client.error = "rejected", "max_position"
    await strategy.on_tick(5)
    for t in (6.5, 30.0):
        now[0] = t
        await strategy.on_tick(t)
    assert actions(client) == [("place", 2), ("place", 1)]


async def test_a_partly_filled_quote_is_topped_back_up_to_full_size():
    client, now, strategy = setup()
    await strategy.on_book(book("100"))
    await strategy.on_tick(0)
    ask_id, ask = next((oid, o) for oid, o in strategy._active.items() if o.side == "sell")

    now[0] = 5.0
    await strategy.on_fill(Fill("BTC", "sell", ask.quantity / 2, ask.price, ask_id))
    await strategy.on_tick(6)
    assert actions(client)[-2:] == [("cancel", 1), ("place", 1)]
    assert [o.quantity for o in client.calls[-1][1]] == [ask.quantity]


async def test_repeated_fills_keep_both_sides_quoted_under_the_action_cap():
    # 30 Nov 02:1x on 0.7.7: inventory skew moved both quotes after every fill, so each fill
    # cost four entries; by the third fill the 10/min cap was spent and the filled side waited
    # ~61s. A closed order costs no cancel, and an empty side is placed before any re-price.
    client, now, strategy = setup(
        order_levels=1,
        max_quote_actions_per_minute=10,
        inventory_skew_enabled=True,
        order_refresh_tolerance_pct=D("0.02"),
    )
    await strategy.on_book(book("100"))
    await strategy.on_tick(0)
    for step in range(1, 5):  # Four fills in four seconds; prod saw bursts of two or three.
        now[0] = float(step)
        side = "buy" if step % 2 else "sell"
        oid, order = next((o, q) for o, q in strategy._active.items() if q.side == side)
        delta = order.quantity if side == "buy" else -order.quantity
        held = client.current.positions.get("BTC", D(0))
        client.current = Account(D(10000), {"BTC": held + delta})
        await strategy.on_fill(
            Fill("BTC", side, order.quantity, order.price, oid, trade_id=f"t{step}")
        )
        await strategy.on_tick(now[0])
        assert oid not in strategy._active, step
        assert sorted(o.side for o in strategy._active.values()) == ["buy", "sell"], step
    assert sum(len(rows) for _, rows in client.calls) <= 10


async def test_a_steady_stream_of_fills_is_re_quoted_without_waiting_for_the_minute():
    # 30 Nov 02:5x on 0.7.8: fills every 10-60s each also re-priced the other side, which spent
    # the 10/min cap; the next fill's empty level then waited ~61s for the minute to roll.
    client, now, strategy = setup(
        order_levels=1,
        max_quote_actions_per_minute=10,
        inventory_skew_enabled=True,
        order_refresh_tolerance_pct=D("0.02"),
    )
    await strategy.on_book(book("100"))
    await strategy.on_tick(0)
    for step in range(1, 13):
        now[0] = 10.0 * step
        side = "buy" if step % 3 else "sell"
        oid, order = next((o, q) for o, q in strategy._active.items() if q.side == side)
        delta = order.quantity if side == "buy" else -order.quantity
        held = client.current.positions.get("BTC", D(0))
        client.current = Account(D(10000), {"BTC": held + delta})
        await strategy.on_fill(
            Fill("BTC", side, order.quantity, order.price, oid, trade_id=f"t{step}")
        )
        await strategy.on_tick(now[0])
        assert oid not in strategy._active, step
        assert sorted(o.side for o in strategy._active.values()) == ["buy", "sell"], step


async def test_replace_all_under_the_action_cap_never_empties_the_ladder():
    # 30 Nov: tight-ladder (12 levels, cap 20) cancelled all 20 quotes at its refresh and had
    # no budget left to re-place them, so the book stayed empty until the minute freed.
    client, now = Client(), [0.0]
    context = StrategyContext(client, "BTC", D("0.01"), D("0.001"), clock=lambda: now[0])
    config = PureMarketMakingConfig(
        order_amount=D("1"),
        bid_spread=D("0.01"),
        ask_spread=D("0.01"),
        order_level_spread=D("0.001"),
        order_levels=12,
        order_refresh_time=90,
        max_quote_actions_per_minute=20,
    )
    strategy = PureMarketMakingStrategy(context, config)
    await strategy.on_book(book("100"))
    for t in range(0, 300, 5):
        now[0] = float(t)
        if t == 90:
            await strategy.on_book(book("101", timestamp=2))  # Every level now off its target.
        await strategy.on_tick(float(t))
        assert strategy._active, f"no quotes rest at {t}s"
    # Re-prices go a few pairs per refresh inside the cap; the ladder stays full meanwhile.
    bids = [o.price for o in strategy._active.values() if o.side == "buy"]
    assert len(strategy._active) == 24
    assert sum(price > D("99.5") for price in bids) >= 4


def test_order_receipts_carry_glyde_refusal_codes():
    client = live_client(httpx.MockTransport(lambda request: httpx.Response(500)))
    orders = [
        OrderRequest("BTC", side, D("0.00018"), D(price), client_order_id=bot_client_order_id())
        for side, price in (("buy", "60357"), ("sell", "60400"), ("sell", "60410"))
    ]
    receipt = {
        "status": "ok",
        "response": {
            "type": "order",
            "data": {
                "statuses": [
                    {"error": "Post-only order would cross best ask 60350 on Hyperliquid"},
                    {"resting": {"oid": 7}},
                    {"error": "Insufficient margin"},
                ],
                "codes": ["POST_ONLY_WOULD_CROSS", None, "INSUFFICIENT_MARGIN"],
            },
        },
    }
    results = client._order_results(receipt, orders)
    assert [(r.status, r.code) for r in results] == [
        ("rejected", "POST_ONLY_WOULD_CROSS"),
        ("resting", None),
        ("rejected", "INSUFFICIENT_MARGIN"),
    ]
    assert results[0].error == (
        "order refused: Post-only order would cross best ask 60350 on Hyperliquid"
    )
    del receipt["response"]["data"]["codes"]
    assert client._order_results(receipt, orders)[0].code is None


async def test_a_refused_side_never_rests_further_than_eight_spreads_from_its_target():
    # 30 Nov 16:54: bids refused for something other than a cross walked to 22% under the market.
    client, now, strategy = setup(order_refresh_time=60, order_levels=1)
    await strategy.on_book(book("100"))
    await strategy.on_tick(0)
    bid_id, bid = next((oid, o) for oid, o in strategy._active.items() if o.side == "buy")
    now[0] = 5.0
    await strategy.on_fill(Fill("BTC", "buy", bid.quantity, bid.price, bid_id))
    client.outcome, client.error = "rejected", "order refused: Order rejected by current engine"
    client.code = "POST_ONLY_WOULD_CROSS"
    prices = []
    for tick in range(5, 200):
        now[0] = float(tick)
        calls = len(client.calls)
        await strategy.on_tick(float(tick))
        if len(client.calls) > calls and client.calls[-1][0] == "place":
            prices.append(client.calls[-1][1][0].price)
    target = D("99")  # 1% under the 100 mid.
    assert len(prices) > 20
    assert min(prices) >= target - target * D("0.08") - D("0.01")


def test_order_receipts_keep_glyde_refusal_text_with_prices_and_amounts():
    # 30 Nov 20:29 (#9832): refusals name their reason, with "@" and "$" the filter dropped.
    client = live_client(httpx.MockTransport(lambda request: httpx.Response(500)))
    reasons = [
        "Post only order would have immediately matched, bbo was 58099@58100.",
        "Order must have minimum value of $10.",
    ]
    orders = [
        OrderRequest("BTC", "buy", D("0.00018"), D("58100"), client_order_id=bot_client_order_id())
        for _ in reasons
    ]
    receipt = {
        "status": "ok",
        "response": {
            "type": "order",
            "data": {"statuses": [{"error": reason} for reason in reasons]},
        },
    }
    results = client._order_results(receipt, orders)
    assert [r.error for r in results] == [f"order refused: {reason}" for reason in reasons]


async def refused_attempts(client, now, strategy, ticks, error):
    await strategy.on_book(book("100"))
    await strategy.on_tick(0)
    bid_id, bid = next((oid, o) for oid, o in strategy._active.items() if o.side == "buy")
    now[0] = 5.0
    await strategy.on_fill(Fill("BTC", "buy", bid.quantity, bid.price, bid_id))
    client.outcome, client.error = "rejected", error
    attempts = []
    for tick in ticks:
        now[0] = float(tick)
        calls = len(client.calls)
        await strategy.on_tick(float(tick))
        if len(client.calls) > calls and client.calls[-1][0] == "place":
            attempts.append((tick, client.calls[-1][1][0].price))
    return attempts


async def test_a_would_match_refusal_re_prices_its_retry():
    client, now, strategy = setup(order_refresh_time=60, order_levels=1)
    refusal = "order refused: Post only order would have immediately matched, bbo was 99@100."
    attempts = await refused_attempts(client, now, strategy, range(5, 9), refusal)
    assert [t for t, _ in attempts] == [5, 6, 8]
    assert attempts[1][1] < attempts[0][1] - D("0.5")


async def test_a_refusal_that_is_not_a_cross_keeps_its_price_and_backs_off_to_the_refresh():
    # Re-pricing cannot clear a minimum-value, margin or engine-constraint refusal, and on
    # 30 Nov 16:54 stepping on one walked a bid 22% under the market.
    client, now, strategy = setup(order_refresh_time=20, order_levels=1)
    refusal = "order refused: Order must have minimum value of $10."
    attempts = await refused_attempts(client, now, strategy, range(5, 60), refusal)
    assert [t for t, _ in attempts] == [5, 6, 8, 12, 20, 36, 56]
    assert len({price for _, price in attempts}) == 1


def test_a_side_skewed_under_the_venue_minimum_quotes_the_minimum():
    # 30 Nov 20:46: short 0.0014 BTC, skew shrank the 0.00018 ask to about $9.9 and Glyde
    # refused it as under its $10 minimum for two minutes. It now rests at the minimum.
    client = Client()
    context = StrategyContext(client, "BTC", D("1"), D("0.00001"), min_notional=D("10"))
    config = PureMarketMakingConfig(
        order_amount=D("0.00018"), bid_spread=D("0.0002"), ask_spread=D("0.0002")
    )
    strategy = PureMarketMakingStrategy(context, config)
    short = Account(D("60"), {"BTC": D("-0.00015")})
    sides = {q.side: q for q in strategy.quotes(book("58370"), short)}
    assert sides["buy"].quantity > D("0.00018")
    assert sides["sell"].quantity == D("0.00018")  # Skewed to 0.0001 ($5.8), lifted.
    # A side the skew empties stays empty.
    emptied = Account(D("60"), {"BTC": D("-1")})
    assert [q.side for q in strategy.quotes(book("58370"), emptied)] == ["buy"]


async def test_a_trading_disabled_code_retries_shortly_at_the_same_price():
    # GLYDE-324 (live 1 Dec 09:43): TRADING_DISABLED* means "pause, retry shortly".
    client, now, strategy = setup(order_refresh_time=60, order_levels=1)
    client.code = "TRADING_DISABLED_FUNDING"
    refusal = "order refused: Trading is paused for this account while hourly funding settles"
    attempts = await refused_attempts(client, now, strategy, range(5, 22), refusal)
    assert [t for t, _ in attempts] == [5, 6, 8, 12, 16, 20]
    assert len({price for _, price in attempts}) == 1


async def test_a_pool_refresh_backs_off_exponentially_instead_of_every_4_s():
    # GLYDE-744 (7 Dec 19:00:16-19:00:57): POOL_REFRESHING lasted 41 s; retrying both sides
    # every 4 s spent 24 orders and ran into the bot's own rate limit.
    client, now, strategy = setup(order_refresh_time=60, order_levels=1)
    client.code = "POOL_REFRESHING"
    refusal = "order refused: Pool state is refreshing; retry shortly"
    attempts = await refused_attempts(client, now, strategy, range(5, 100), refusal)
    assert [t for t, _ in attempts] == [5, 6, 8, 12, 20, 36, 66, 96]
    assert len({price for _, price in attempts}) == 1


async def test_a_min_notional_code_keeps_the_long_backoff():
    client, now, strategy = setup(order_refresh_time=20, order_levels=1)
    client.code = "MIN_NOTIONAL"
    refusal = "order refused: Order must have minimum value of $10."
    attempts = await refused_attempts(client, now, strategy, range(5, 60), refusal)
    assert [t for t, _ in attempts] == [5, 6, 8, 12, 20, 36, 56]


@pytest.mark.parametrize(
    ("code", "paused"),
    [
        ("TRADING_DISABLED", True),
        ("TRADING_DISABLED_RESTART", True),
        ("TRADING_HALTED", True),
        ("ENGINE_NOT_READY", True),
        ("MIN_NOTIONAL", False),
        (None, False),
    ],
)
def test_a_whole_action_refusal_code_names_an_engine_pause(code, paused):
    from glyde_mm.client import ActionRefused, EngineUnavailable

    result = {"status": "err", "response": "Order refused", "code": code}
    with pytest.raises(ActionRefused) as refused:
        OneApiClient._statuses(result, 1)
    assert isinstance(refused.value, EngineUnavailable) is paused
