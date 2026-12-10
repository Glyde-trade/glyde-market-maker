from __future__ import annotations

import asyncio
from dataclasses import replace
from decimal import Decimal as D

import pytest

from glyde_mm.models import Account, Book, CancelResult, Fill, Level, OpenOrder, OrderResult
from glyde_mm.risk import StaleMarket
from glyde_mm.strategies import (
    PureMarketMakingConfig,
    PureMarketMakingStrategy,
    StrategyContext,
)


def book(mid="100", timestamp=1):
    return Book(
        "BTC",
        (Level(D(mid) - 1, D(10)),),
        (Level(D(mid) + 1, D(10)),),
        timestamp,
        float(timestamp),
    )


class Client:
    def __init__(self):
        self.current = Account(D(10000))
        self.calls = []
        self.outcome = "resting"
        self.error = None
        self.code = None
        self.cancel_outcome = "cancelled"
        self.cancel_gate = None
        self.place_gate = None
        self.serial = 0
        self.on_account = None
        self.ioc = lambda order: OrderResult(
            "filled",
            f"ioc-{self.serial}",
            order.client_order_id,
            filled_quantity=order.quantity,
            average_price=order.price,
        )

    async def account(self):
        if self.on_account:
            await self.on_account()
        return self.current

    async def place_orders(self, orders):
        self.serial += 1
        if any(o.time_in_force == "Ioc" for o in orders):
            self.calls.append(("ioc", tuple(orders)))
            return [self.ioc(o) for o in orders]
        self.calls.append(("place", tuple(orders)))
        if self.place_gate:
            await self.place_gate.wait()
        if self.outcome == "timeout":
            raise TimeoutError("accepted, response lost")
        return [
            OrderResult(
                self.outcome, f"{self.serial}-{i}", o.client_order_id, self.error, self.code
            )
            for i, o in enumerate(orders)
        ]

    async def cancel_orders(self, requests):
        self.calls.append(("cancel", tuple(requests)))
        if self.cancel_gate:
            await self.cancel_gate.wait()
        assert all(o.order_id and o.client_order_id is None for o in requests)
        return [CancelResult(self.cancel_outcome, r.order_id) for r in requests]

    async def cancel_all(self, symbol=None):
        self.calls.append(("all", symbol))


def setup(**options):
    client = Client()
    context = StrategyContext(client, "BTC", D("0.01"), D("0.001"))
    config = PureMarketMakingConfig(
        order_amount=D("1"), bid_spread=D("0.01"), ask_spread=D("0.02"), **options
    )
    return client, PureMarketMakingStrategy(context, config)


def test_spreads_levels_amount_steps_and_passive_rounding():
    client, s = setup(order_levels=3, order_level_spread=D("0.01"), order_level_amount=D(1))
    q = s.quotes(book(), client.current)
    assert [(o.side, o.price, o.quantity) for o in q] == [
        ("buy", D(99), D(1)),
        ("sell", D(102), D(1)),
        ("buy", D(98), D(2)),
        ("sell", D(103), D(2)),
        ("buy", D(97), D(3)),
        ("sell", D(104), D(3)),
    ]
    assert all(o.time_in_force == "Alo" for o in q)
    rounded = s.quotes(book("100.005"), client.current)
    assert rounded[0].price <= D("100.005") * D("0.99")
    assert rounded[1].price >= D("100.005") * D("1.02")


def test_signed_perpetual_inventory_skew_saturates_and_targets_flat():
    client, s = setup(inventory_skew_enabled=True)
    long = s.quotes(book(), replace(client.current, positions={"BTC": D(1)}))
    short = s.quotes(book(), replace(client.current, positions={"BTC": D(-1)}))
    assert [o.quantity for o in long] == [D("0.5"), D("1.5")]
    assert [o.quantity for o in short] == [D("1.5"), D("0.5")]
    assert [o.side for o in s.quotes(book(), replace(client.current, positions={"BTC": D(2)}))] == [
        "sell"
    ]


def test_quote_size_shrinks_to_fit_the_order_size_cap_and_never_below_the_minimum():
    # 7 Dec 06:29: BTC rose until a skewed quote (2 x order_amount) cost over max_order_notional,
    # and every restart failed. A quote takes what fits under the cap at the guard's price.
    client, s = setup(inventory_skew_enabled=True)
    s.context = replace(s.context, max_order_notional=D(152), min_notional=D(10))
    short = s.quotes(book(), replace(client.current, positions={"BTC": D(-1)}))
    # The guard prices the bid's 1.5 at Glyde's ask (101): 151.5, under the cap.
    assert [(o.side, o.quantity) for o in short] == [("buy", D("1.5")), ("sell", D("0.5"))]
    s.context = replace(s.context, max_order_notional=D(120))
    capped = s.quotes(book(), replace(client.current, positions={"BTC": D(-1)}))
    # The guard prices a bid at Glyde's ask (101): 120 / 101 floors to 1.188.
    assert [(o.side, o.quantity) for o in capped] == [("buy", D("1.188")), ("sell", D("0.5"))]
    assert all(o.quantity * max(o.price, D(101)) <= D(120) for o in capped)
    s.context = replace(s.context, max_order_notional=D(9))
    assert s.quotes(book(), client.current) == ()
    assert set(s.unquoted.values()) == {"max_order_notional is below Glyde's minimum order value"}


def test_an_order_amount_short_of_the_minimum_at_the_current_price_is_sized_up_to_it():
    # 7 Dec 07:44: at a 40 bp spread, 0.00021 BTC fell under Glyde's $10 minimum whenever BTC
    # dipped below ~47.8k and the bid went unquoted. Each side lifts to the minimum plus 1%.
    client, s = setup(inventory_skew_enabled=False)
    s.context = replace(s.context, min_notional=D(150), max_order_notional=D(1000))
    quotes = s.quotes(book(), client.current)
    # 150 x 1.01 = 151.5: at the bid 99 that is 1.531; at the ask 102 it is 1.486.
    assert [(o.side, o.quantity) for o in quotes] == [("buy", D("1.531")), ("sell", D("1.486"))]
    assert all(o.quantity * o.price >= D("151.5") for o in quotes)
    # The order size cap still wins: a minimum it cannot fund leaves the side unquoted.
    s.context = replace(s.context, max_order_notional=D(140))
    assert s.quotes(book(), client.current) == ()
    assert set(s.unquoted.values()) == {"max_order_notional is below Glyde's minimum order value"}


def test_inventory_price_skew_moves_quotes_away_from_the_side_growing_the_position():
    # A short at half its skew range lifts both quotes by half the skew: the ask moves away from
    # rallies and the bid toward the market, so inventory heads back to target (1 Dec 2026).
    client, s = setup(inventory_price_skew_bps=D(100))
    prices = lambda position: [  # noqa: E731
        (o.side, o.price)
        for o in s.quotes(book(), replace(client.current, positions={"BTC": D(position)}))
    ]
    assert prices(0) == [("buy", D(99)), ("sell", D(102))]
    assert prices(-1) == [("buy", D("99.49")), ("sell", D("102.51"))]
    assert prices(1) == [("buy", D("98.50")), ("sell", D("101.49"))]
    assert prices(-5) == prices(-2)  # Saturates at the full range.
    # A skew past the spread never brings a quote inside minimum_spread of the real mid, which
    # would cancel and re-place it on every tick.
    client, s = setup(inventory_price_skew_bps=D(200), minimum_spread=D("0.005"))
    short = s.quotes(book(), replace(client.current, positions={"BTC": D(-1)}))
    assert [(o.side, o.price) for o in short] == [("buy", D("99.50")), ("sell", D("103.02"))]
    assert not any(s._order_must_go(order, D(100)) for order in short)


def test_side_bands_minimum_spread_and_small_order_refusal():
    c, high = setup(price_ceiling=D(100))
    assert [q.side for q in high.quotes(book(), c.current)] == ["sell"]
    c, low = setup(price_floor=D(100), minimum_spread=D("0.03"))
    assert [(q.side, q.price) for q in low.quotes(book(), c.current)] == [("buy", D(97))]
    # A minimum the order size cap cannot fund is refused; anything less is lifted to.
    unfunded = replace(high.context, min_notional=D(1000), max_order_notional=D(500))
    assert PureMarketMakingStrategy(unfunded, high.config).quotes(book(), c.current) == ()
    assert high.quotes(replace(book(), asks=()), c.current) == ()


@pytest.mark.parametrize(
    "options",
    [
        {"order_amount": D("NaN")},
        {"bid_spread": D(1)},
        {"order_levels": True},
        {"order_levels": 51},
        {"order_refresh_time": float("inf")},
        {"inventory_range_multiplier": D(0)},
        {"hanging_orders_enabled": True},
        {"inventory_target_position": D("Infinity")},
        {"price_floor": D(2), "price_ceiling": D(1)},
        {"inventory_price_skew_bps": D(-1)},
        {"inventory_price_skew_bps": D(1001)},
    ],
)
def test_bad_configuration_refuses(options):
    with pytest.raises(ValueError):
        PureMarketMakingConfig(**options)


@pytest.mark.asyncio
async def test_refresh_cancels_acknowledged_orders_before_new_quotes():
    c, s = setup(order_refresh_time=10)
    await s.on_book(book())
    await s.on_tick(0)
    await s.on_tick(9)
    assert [name for name, _ in c.calls] == ["place"]
    await s.on_tick(10)
    assert [name for name, _ in c.calls] == ["place", "cancel", "place"]
    first = {q.client_order_id for q in c.calls[0][1]}
    second = {q.client_order_id for q in c.calls[2][1]}
    assert not first & second


@pytest.mark.asyncio
async def test_fill_and_minimum_spread_trigger_refresh_before_deadline():
    c, s = setup(minimum_spread=D("0.005"))
    await s.on_book(book())
    await s.on_tick(0)
    await s.on_fill(Fill("BTC", "buy", D("0.1"), D(99), "1-0", trade_id="fill-one"))
    c.cancel_outcome = "already_closed"
    await s.on_tick(1)
    assert [name for name, _ in c.calls] == ["place", "cancel", "place"]
    await s.on_book(book("98", 2))
    await s.on_tick(2)
    assert [name for name, _ in c.calls][-2:] == ["cancel", "place"]


@pytest.mark.asyncio
@pytest.mark.parametrize("failure", ["cancel", "place"])
async def test_unknown_execution_freezes_without_replacement_or_retry(failure):
    c, s = setup(order_refresh_time=1)
    await s.on_book(book())
    if failure == "place":
        c.outcome = "timeout"
    else:
        await s.on_tick(0)
        c.cancel_outcome = "unknown"
    with pytest.raises((RuntimeError, TimeoutError)):
        await s.on_tick(1)
    assert s.blocked
    count = len(c.calls)
    await s.on_tick(100)
    assert len(c.calls) == count
    await s.stop()
    assert c.calls[-1] == ("all", "BTC")


@pytest.mark.asyncio
async def test_refresh_replans_after_cancel_await_and_stop_prevents_late_placement():
    c, s = setup(order_refresh_time=1)
    await s.on_book(book())
    await s.on_tick(0)
    c.cancel_gate = asyncio.Event()
    task = asyncio.create_task(s.on_tick(1))
    await asyncio.sleep(0)
    await s.on_book(book("200", 2))
    c.cancel_gate.set()
    await task
    assert c.calls[-1][1][0].price == D(198)

    async def stop_during_account():
        s.blocked = True

    c.on_account = stop_during_account
    before = sum(name == "place" for name, _ in c.calls)
    await s.on_tick(2)
    assert sum(name == "place" for name, _ in c.calls) == before


@pytest.mark.asyncio
async def test_invalid_and_regressed_books_do_not_restore_old_quotes():
    c, s = setup()
    await s.on_book(book(timestamp=2))
    await s.on_tick(0)
    await s.on_book(replace(book(timestamp=3), asks=()))
    await s.on_book(book(timestamp=1))
    await s.on_tick(1)
    assert [name for name, _ in c.calls] == ["place", "cancel"]


def test_yaml_strategy_factory_uses_exact_decimal_and_rejects_unknown_keys():
    from glyde_mm.strategies import create_strategy

    client, original = setup()
    s = create_strategy(
        "pure_market_making",
        original.context,
        {
            "order_amount": "0.123456789123456789",
            "order_refresh_time": "10",
        },
    )
    assert s.config.order_amount == D("0.123456789123456789")
    assert s.config.order_refresh_time == 10
    for values in (
        {"typo": 1},
        {"hanging_orders_enabled": True},
        {"order_levels": "2"},
    ):
        with pytest.raises(ValueError):
            create_strategy("pure_market_making", original.context, values)


@pytest.mark.asyncio
async def test_cancelled_submission_never_creates_a_fresh_attempt():
    client, strategy = setup()
    await strategy.on_book(book())
    client.place_gate = asyncio.Event()
    task = asyncio.create_task(strategy.on_tick(0))
    await asyncio.sleep(0)
    task.cancel()
    with pytest.raises(asyncio.CancelledError):
        await task
    assert strategy.blocked
    count = len(client.calls)
    await strategy.on_tick(100)
    assert len(client.calls) == count


async def test_refresh_tolerance_retains_ids_but_age_still_retires_them():
    c, s = setup(order_refresh_time=10, refresh_tolerance_pct=D("1"), max_order_age=25)
    await s.on_book(book())
    await s.on_tick(0)
    original = dict(s._active)
    await s.on_book(book("100.5", 2))
    await s.on_tick(10)
    await s.on_tick(20)
    assert s._active == original
    assert [kind for kind, _ in c.calls] == ["place"]
    await s.on_tick(25)
    assert [kind for kind, _ in c.calls] == ["place", "cancel", "place"]
    assert not set(original) & s._active.keys()


async def test_tolerance_uses_exact_percentage_boundary():
    c, s = setup(order_refresh_time=1, refresh_tolerance_pct=D("1"))
    await s.on_book(book())
    await s.on_tick(0)
    await s.on_book(book("101", 2))
    await s.on_tick(1)
    assert [kind for kind, _ in c.calls] == ["place"]
    await s.on_book(book("101.02", 3))
    await s.on_tick(2)
    assert [kind for kind, _ in c.calls] == ["place", "cancel", "place"]


async def test_inventory_size_change_bypasses_price_tolerance():
    c, s = setup(order_refresh_time=1, refresh_tolerance_pct=D("100"), inventory_skew_enabled=True)
    await s.on_book(book())
    await s.on_tick(0)
    c.current = replace(c.current, positions={"BTC": D(1)})
    await s.on_tick(1)
    assert [kind for kind, _ in c.calls] == ["place", "cancel", "place"]
    assert c.calls[-1][1][0].quantity == D("0.5")


async def test_fill_bypasses_tolerance_before_refresh_interval():
    c, s = setup(order_refresh_time=100, refresh_tolerance_pct=D("100"))
    await s.on_book(book())
    await s.on_tick(0)
    await s.on_fill(Fill("BTC", "buy", D(1), D(99), "1-0"))
    await s.on_tick(1)
    assert [kind for kind, _ in c.calls] == ["place", "cancel", "place"]


async def test_age_crossing_during_tolerance_account_wait_cannot_retain():
    c, s = setup(order_refresh_time=1, refresh_tolerance_pct=D("100"), max_order_age=10)
    clock = [0.0]
    s.context = replace(s.context, clock=lambda: clock[0])
    await s.on_book(book())
    await s.on_tick(0)

    async def advance_clock():
        clock[0] = 11

    c.on_account = advance_clock
    await s.on_tick(1)
    assert [kind for kind, _ in c.calls] == ["place", "cancel", "place"]


async def test_max_age_forces_cleanup_even_when_timer_is_not_due_and_cancel_is_unknown():
    c, s = setup(order_refresh_time=1000, refresh_tolerance_pct=D("100"), max_order_age=10)
    await s.on_book(book())
    await s.on_tick(0)
    c.cancel_outcome = "unknown"
    with pytest.raises(RuntimeError, match="cancellation not confirmed"):
        await s.on_tick(10)
    await s.on_tick(1000)
    assert s.blocked
    assert [kind for kind, _ in c.calls] == ["place", "cancel"]


@pytest.mark.parametrize(
    "name", ["pure_market_making", "avellaneda_market_making", "inventory_skewed", "grid"]
)
def test_all_strategy_configs_share_refresh_controls(name):
    from glyde_mm.strategies.factory import create_strategy

    values = {"refresh_tolerance_pct": "0.1", "max_order_age": 45}
    if name == "grid":
        values.update(lower_price="80", upper_price="120", order_amount="1")
    c, s = setup()
    selected = create_strategy(name, s.context, values)
    assert selected.config.refresh_tolerance_pct == D("0.1")
    assert selected.config.max_order_age == 45
    for field, value in (
        ("refresh_tolerance_pct", "-1"),
        ("max_order_age", True),
        ("max_order_age", 0),
    ):
        with pytest.raises(ValueError):
            create_strategy(name, s.context, {**values, field: value})


async def test_ping_pong_partials_alternate_and_duplicate_or_foreign_fills_cannot_turn_it():
    c, s = setup(ping_pong_enabled=True, order_refresh_time=1000, refresh_tolerance_pct=D(100))
    await s.on_book(book())
    await s.on_tick(0)
    buy = Fill("BTC", "buy", D(".1"), D(99), "1-0", trade_id="buy-one")
    sell = Fill("BTC", "sell", D(".1"), D(102), "1-1", trade_id="sell-one")
    await s.on_fill(buy)
    assert {order.side for order in s.quotes(book(), c.current)} == {"sell"}
    await s.on_fill(sell)
    await s.on_fill(buy)  # A duplicate must not override the subsequent opposite-side print.
    await s.on_fill(replace(buy, symbol="ETH", trade_id="foreign"))
    assert {order.side for order in s.quotes(book(), c.current)} == {"buy"}
    await s.on_tick(1)
    assert [kind for kind, _ in c.calls] == ["place", "cancel", "place"]
    assert {order.side for order in c.calls[-1][1]} == {"buy"}
    await s.on_fill(replace(sell, trade_id="late-cancelled-order"))
    assert {order.side for order in s.quotes(book(), c.current)} == {"buy"}
    await s.on_fill(Fill("BTC", "buy", D(".1"), D(99), "2-0", trade_id="buy-two"))
    await s.on_tick(2)
    assert {order.side for order in c.calls[-1][1]} == {"sell"}
    await s.on_tick(3)
    assert len(c.calls) == 5  # No opposite fill: no arbitrary return to two-sided quoting.


async def test_ping_pong_unknown_cancel_blocks_opposite_replacement():
    c, s = setup(ping_pong_enabled=True)
    await s.on_book(book())
    await s.on_tick(0)
    await s.on_fill(Fill("BTC", "buy", D(".1"), D(99), "1-0", trade_id="fill"))
    c.cancel_outcome = "unknown"
    with pytest.raises(RuntimeError, match="cancellation not confirmed"):
        await s.on_tick(1)
    await s.on_tick(100)
    assert s.blocked and [kind for kind, _ in c.calls] == ["place", "cancel"]


@pytest.mark.parametrize(
    "patch",
    [
        {"trade_id": None},
        {"side": "sell"},
        {"quantity": D(2)},
        {"price": D(100)},
        {"client_order_id": "different"},
    ],
)
async def test_ping_pong_unidentified_or_mismatched_own_fill_freezes(patch):
    c, s = setup(ping_pong_enabled=True)
    await s.on_book(book())
    await s.on_tick(0)
    with pytest.raises(RuntimeError, match="ping_pong_fill_evidence"):
        await s.on_fill(
            replace(Fill("BTC", "buy", D(".1"), D(99), "1-0", trade_id="fill"), **patch)
        )
    await s.on_tick(1)
    assert s.blocked and [kind for kind, _ in c.calls] == ["place"]
    await s.stop()
    assert c.calls[-1] == ("all", "BTC")


async def test_bands_pull_wrong_side_before_timer_and_restore_on_reentry():
    c, s = setup(
        price_floor=D(95),
        price_ceiling=D(105),
        order_refresh_time=1000,
        refresh_tolerance_pct=D(100),
        order_levels=3,
        order_level_amount=D(1),
    )
    await s.on_book(book())
    await s.on_tick(0)
    await s.on_book(book("105", 2))
    await s.on_tick(1)
    assert [kind for kind, _ in c.calls] == ["place", "cancel", "place"]
    assert [order.side for order in c.calls[-1][1]] == ["sell"] * 3
    assert [order.quantity for order in c.calls[-1][1]] == list(map(D, (1, 2, 3)))
    await s.on_book(book("95", 3))
    await s.on_tick(2)
    assert [order.side for order in c.calls[-1][1]] == ["buy"] * 3
    await s.on_book(book("100", 4))
    await s.on_tick(3)
    assert len(c.calls[-1][1]) == 6
    assert [kind for kind, _ in c.calls] == [
        "place",
        "cancel",
        "place",
        "cancel",
        "place",
        "cancel",
        "place",
    ]


async def test_ping_pong_never_overrides_a_price_band():
    c, s = setup(ping_pong_enabled=True, price_ceiling=D(105), order_refresh_time=1000)
    await s.on_book(book("105"))
    await s.on_tick(0)
    assert [order.side for order in c.calls[-1][1]] == ["sell"]
    await s.on_fill(Fill("BTC", "sell", D(".1"), D("107.1"), "1-0", trade_id="sell"))
    await s.on_tick(1)
    assert not s._active  # Opposite bids remain prohibited at the ceiling.
    assert [kind for kind, _ in c.calls] == ["place", "cancel"]
    await s.on_book(book("100", 2))
    await s.on_tick(2)
    assert [order.side for order in c.calls[-1][1]] == ["buy"]


@pytest.mark.parametrize("flag", ["true", 1, None])
def test_ping_pong_flag_refuses_boolean_coercion(flag):
    with pytest.raises(ValueError, match="boolean"):
        PureMarketMakingConfig(ping_pong_enabled=flag)


async def managed_paper_strategy(**values):
    from glyde_mm.paper import PaperExchange
    from glyde_mm.risk import RiskGuard, RiskLimits, RiskManagedClient

    clock = [1000.0]

    class Simulated(PaperExchange):
        async def account(self):
            return replace(await super().account(), received_at=clock[0])

    raw = Simulated(D(1000), clock_ms=lambda: int(clock[0] * 1000))
    raw.use_trade_tape()
    observed = replace(book(timestamp=1000000), received_at=1000.0)
    await raw.on_book(observed)
    guard = RiskGuard(
        RiskLimits(max_position=D("2.5"), max_order_notional=D(1000), max_daily_loss=D(100)),
        clock=lambda: clock[0],
        wall_clock=lambda: clock[0],
    )
    guard.update_book(observed)
    client = RiskManagedClient(raw, guard, cleanup_symbol="BTC")
    context = StrategyContext(client, "BTC", D(".01"), D(".001"), clock=lambda: clock[0])
    selected = PureMarketMakingConfig(
        **{"order_amount": D(1), "bid_spread": D(".01"), "ask_spread": D(".02"), **values}
    )
    strategy = PureMarketMakingStrategy(context, selected)
    await strategy.on_book(observed)
    return raw, client, strategy, clock


async def test_ping_pong_real_tape_partial_fills_and_risk_boundary_preserve_cash():
    from glyde_mm.models import Trade

    raw, client, s, clock = await managed_paper_strategy(ping_pong_enabled=True)
    try:
        await s.on_tick()
        assert {order.side for order in await raw.open_orders()} == {"buy", "sell"}
        clock[0] = 1000.001
        await raw.on_trade(Trade("BTC", "sell", D(".25"), D(98), 1000001, "first"))
        await s.on_fill(raw.fills[-1])
        clock[0] = 1000.25
        await s.on_tick()
        assert [order.side for order in await raw.open_orders()] == ["sell"]
        assert (await raw.account()).positions["BTC"] == D(".25")
        clock[0] = 1000.251
        await raw.on_trade(Trade("BTC", "buy", D(".25"), D(103), 1000251, "opposite"))
        await s.on_fill(raw.fills[-1])
        clock[0] = 1000.5
        await s.on_tick()
        assert [order.side for order in await raw.open_orders()] == ["buy"]
        assert (await raw.account()).positions["BTC"] == 0
        assert (await raw.account()).equity == D("1000.75")
        assert len(raw.fills) == 2 and len(client.guard._order_attempts) == 4
    finally:
        await s.stop()
        await client.close()
    assert not await raw.open_orders()


async def test_scaled_ladder_stays_within_shared_position_cap():
    raw, client, s, _ = await managed_paper_strategy(order_levels=2, order_level_amount=D(1))
    try:
        await s.on_tick()
        # Levels past the shared cap are dropped before sending; the rest quote.
        cap = client.guard.limits.max_position
        resting = await raw.open_orders()
        for side in ("buy", "sell"):
            assert sum((o.quantity for o in resting if o.side == side), D(0)) <= cap
        assert len(resting) < 4 and not s.blocked and client.guard.halted is None
        assert (await raw.account()).equity == 1000
    finally:
        await s.stop()
        await client.close()


def hl_strategy(center, **options):
    """GLYDE-438's 22:40:03 state: the live config quoting off Hyperliquid while long 0.00046."""
    client = Client()
    lines = []
    context = StrategyContext(
        client,
        "BTC",
        D("1"),
        D("0.00001"),
        D("10"),
        quote_center=lambda book: D(center),
        report=lines.append,
    )
    config = PureMarketMakingConfig(
        bid_spread=D("0.0005"),
        ask_spread=D("0.0005"),
        order_amount=D("0.00019"),
        minimum_spread=D("0.00005"),
        inventory_range_multiplier=D("12"),
        inventory_price_skew_bps=D("5"),
        reference_source="hyperliquid",
        **options,
    )
    account = replace(client.current, equity=D("46.39"), positions={"BTC": D("0.00046")})
    return PureMarketMakingStrategy(context, config), account, lines


def glyde_book(bid, ask):
    return Book("BTC", (Level(D(bid), D(1)),), (Level(D(ask), D(1)),), 1, 1.0)


def test_a_bid_through_glydes_ask_is_held_inside_the_book_not_dropped():
    # GLYDE-438: Hyperliquid at 59880 put the bid at 59847 while Glyde's ask had fallen to 59840;
    # the bid was dropped without a word and the book had no bid for two minutes.
    s, account, _ = hl_strategy("59880")
    quotes = s.quotes(glyde_book("59839", "59840"), account)
    assert [(o.side, o.price) for o in quotes][0] == ("buy", D("59839"))


def test_an_ask_through_glydes_bid_is_held_inside_the_book():
    s, account, _ = hl_strategy("59880")
    quotes = s.quotes(glyde_book("59950", "59951"), account)
    assert ("sell", D("59951")) in [(o.side, o.price) for o in quotes]


async def test_a_side_capped_by_other_clients_orders_says_so():
    # gmm#265: the unquoted reason names the other clients' orders that used up the cap.
    raw, client, s, _ = await managed_paper_strategy()
    foreign = OpenOrder("900", "BTC", "buy", D("2.5"), D(50))
    own_orders = raw.open_orders

    async def with_foreign():
        return [*await own_orders(), foreign]

    raw.open_orders = with_foreign
    try:
        await s.on_tick()
        assert s.unquoted["buy"] == (
            "max_position risk cap (cap 2.5: bot position 0 + own buys 1 "
            "+ other clients' 1 resting buys 2.5)"
        )
        assert "sell" not in s.unquoted
    finally:
        raw.open_orders = own_orders
        await s.stop()
        await client.close()


async def test_a_side_left_unquoted_is_reported_once_with_its_reason():
    s, account, lines = hl_strategy("59880", price_ceiling=D("59000"))
    s.context.client.current = account
    await s.on_book(glyde_book("59879", "59881"))
    await s.on_tick(100.0)
    assert [line for line in lines if "no bid" in line] == ["BTC: no bid quoted: price ceiling"]
    s._needs_refresh = True
    await s.on_tick(101.0)
    assert len([line for line in lines if "no bid" in line]) == 1


def test_a_side_under_the_minimum_says_so():
    s, account, _ = hl_strategy("59880")
    context = replace(s.context, min_notional=D("1000"), max_order_notional=D(500))
    tiny = PureMarketMakingStrategy(context, s.config)
    assert tiny.quotes(glyde_book("59879", "59881"), account) == ()
    assert tiny.unquoted == {
        "buy": "max_order_notional is below Glyde's minimum order value",
        "sell": "max_order_notional is below Glyde's minimum order value",
    }


def reporting(**options):
    client, s = setup(order_refresh_time=60, **options)
    lines = []
    s.context = replace(s.context, report=lines.append)
    return client, s, lines


@pytest.mark.parametrize("refresh", ["replace_all", "changed_levels"])
@pytest.mark.parametrize("status", ["canceled", "marginCanceled", "rejected"])
async def test_a_quote_glyde_closes_without_a_fill_is_dropped_and_requoted(refresh, status):
    # 2 Dec 02:32:37: Glyde cancelled bid 58936 and the bot held it as resting for 28s, silent.
    c, s, lines = reporting(quote_refresh=refresh)
    await s.on_book(book())
    await s.on_tick(0)
    s.on_order_closed("1-0", status)
    await s.on_tick(1)
    assert lines == [f"BTC: bid closed on Glyde ({status}); re-quoting"]
    cancelled = {r.order_id for name, rs in c.calls if name == "cancel" for r in rs}
    assert "1-0" not in cancelled  # Nothing is spent cancelling an order already gone.
    assert [o.side for o in c.calls[-1][1]][0] == "buy"
    assert "1-0" not in s._active and "buy" in {o.side for o in s._active.values()}


@pytest.mark.parametrize("refresh", ["replace_all", "changed_levels"])
async def test_a_fill_the_strategy_never_applied_is_dropped_and_requoted(refresh):
    # 2 Dec 03:18:46: the ask filled, only the bid was re-placed, and no ask rested for 48s.
    c, s, lines = reporting(quote_refresh=refresh)
    await s.on_book(book())
    await s.on_tick(0)
    s.on_order_closed("1-1", "filled")
    await s.on_tick(1)
    assert lines == ["BTC: ask closed on Glyde (filled); re-quoting"]
    assert "sell" in [o.side for o in c.calls[-1][1]]
    assert "1-1" not in s._active and "sell" in {o.side for o in s._active.values()}


async def test_a_fill_already_applied_or_an_own_cancel_closes_quietly_and_once():
    c, s, lines = reporting(quote_refresh="changed_levels")
    await s.on_book(book())
    await s.on_tick(0)
    fill = Fill("BTC", "sell", D(1), D(102), "1-1", trade_id="t1")
    await s.on_fill(fill)
    s.on_order_closed("1-1", "filled")
    await s.on_fill(fill)  # A replayed fill is not counted again.
    await s.on_tick(1)
    assert lines == []
    assert [name for name, _ in c.calls] == ["place", "place"]
    assert [o.side for o in c.calls[-1][1]] == ["sell"]
    s.on_order_closed("1-1", "filled")  # A repeat for an order already released.
    s.on_order_closed("unknown", "canceled")
    await s.on_tick(2)
    assert lines == [] and len(c.calls) == 2


async def test_hourly_quiet_window_holds_quotes_and_places_nothing(monkeypatch):
    # 2 Dec 13:00: a batch authorized at :59:59.8 and submitted after the hour latched Glyde.
    import glyde_mm.strategies.pure_market_making as pmm

    hour = 3600 * 5
    c, s = setup(order_refresh_time=10, quiet_before_hour_seconds=10, quiet_after_hour_seconds=5)
    await s.on_book(book())
    for wall, tick, expected in (
        (hour - 30, 0, ["place"]),
        (hour - 5, 20, ["place"]),
        (hour + 3, 21, ["place"]),
        (hour + 6, 22, ["place", "cancel", "place"]),
    ):
        monkeypatch.setattr(pmm, "wall_time", lambda wall=wall: float(wall))
        await s.on_tick(tick)
        assert [name for name, _ in c.calls] == expected


async def test_the_funding_cut_guard_is_on_by_default(monkeypatch):
    # GLYDE-916 (10 Dec 11:00): a routine requote at :59:59 straddled the funding cut and the
    # adapter's recovery crash-looped for hours. By default nothing is sent :59:50-:00:05.
    import glyde_mm.strategies.pure_market_making as pmm

    assert PureMarketMakingConfig().quiet_before_hour_seconds == 10
    assert PureMarketMakingConfig().quiet_after_hour_seconds == 5
    hour = 3600 * 11
    c, s = setup(order_refresh_time=10)
    await s.on_book(book())
    for wall, tick, expected in (
        (hour - 30, 0, ["place"]),
        (hour - 9, 20, ["place"]),  # :59:51, refresh due: the quotes stay resting
        (hour + 4, 21, ["place"]),  # :00:04, still inside the funding pause
        (hour + 6, 22, ["place", "cancel", "place"]),  # requoted once the cut has passed
    ):
        monkeypatch.setattr(pmm, "wall_time", lambda wall=wall: float(wall))
        await s.on_tick(tick)
        assert [name for name, _ in c.calls] == expected


@pytest.mark.parametrize("seconds", [-1, 601, True])
def test_hourly_quiet_window_refuses_bad_seconds(seconds):
    with pytest.raises(ValueError, match="quiet"):
        PureMarketMakingConfig(quiet_before_hour_seconds=seconds)


def fast_market(**options):
    # 3 Dec 05:00-06:10: BTC fell 3.4% and re-quoting into the move cost 189 fills.
    clock = [0.0]
    client, s = setup(order_refresh_time=60, fast_market_pause_bps=D(25), **options)
    # Quotes inside the 25 bp threshold, so it is not raised to the quote distance.
    s.config = replace(s.config, bid_spread=D("0.001"), ask_spread=D("0.002"))
    lines = []
    s.context = replace(s.context, clock=lambda: clock[0], report=lines.append)

    async def tick(t, mid=None):
        clock[0] = float(t)
        if mid is not None:
            await s.on_book(book(mid, timestamp=t + 1))
        await s.on_tick(float(t))

    return client, s, lines, tick


async def test_a_fast_market_pulls_the_quotes_and_says_so_once():
    c, s, lines, tick = fast_market()
    await tick(0, "100")
    await tick(10, "100.3")
    assert [name for name, _ in c.calls] == ["place", "cancel"]
    assert {r.order_id for r in c.calls[-1][1]} == {"1-0", "1-1"}
    assert lines == ["BTC: fast market (30 bp in 60 s); quotes pulled"]
    assert s._active == {}
    assert s.unquoted == {"buy": "fast market pause", "sell": "fast market pause"}
    await tick(11, "100.4")
    assert [name for name, _ in c.calls] == ["place", "cancel"] and len(lines) == 1


async def test_a_fast_market_places_nothing_after_a_fill_or_a_close():
    c, s, lines, tick = fast_market()
    await tick(0, "100")
    await s.on_fill(Fill("BTC", "buy", D(1), D(99), "1-0", trade_id="t1"))
    await tick(1, "100.3")
    s.on_order_closed("1-1", "canceled")
    await s.on_fill(Fill("BTC", "sell", D(1), D(102), "1-1", trade_id="t2"))
    await tick(2)
    await tick(30, "100.5")
    assert "place" not in [name for name, _ in c.calls[1:]]
    assert len(lines) == 1


async def test_quoting_resumes_once_the_market_stays_calm():
    c, s, lines, tick = fast_market()
    await tick(0, "100")
    await tick(10, "100.3")
    await tick(61)  # The window now holds only 100.3: calm from here.
    await tick(120, "100.6")  # 30 bp again inside the window: calm starts over.
    await tick(180)  # The window holds only 100.6: calm from here.
    await tick(299)
    assert [name for name, _ in c.calls] == ["place", "cancel"]
    await tick(300)
    assert [name for name, _ in c.calls] == ["place", "cancel", "place"]
    assert lines == [
        "BTC: fast market (30 bp in 60 s); quotes pulled",
        "BTC: market calm for 120 s; quoting resumed",
    ]
    await tick(361)
    assert len(lines) == 2 and len(s._active) == 2


async def test_the_pause_threshold_is_never_under_the_nearest_quote_distance():
    # 7 Dec 15:25-17:26: a 25 bp pause against quotes 40 bp out paused 16 times on moves that
    # could not reach the quotes, and the bot quoted about 40% of two hours.
    c, s, lines, tick = fast_market()
    s.config = replace(s.config, bid_spread=D("0.004"), ask_spread=D("0.005"))
    assert s.fast_market_threshold_bps() == D(40)
    await tick(0, "100")
    await tick(10, "100.3")  # 30 bp: over the configured 25, inside the 40 bp quotes.
    assert lines == [] and "cancel" not in [name for name, _ in c.calls]
    await tick(20, "100.41")
    assert lines == ["BTC: fast market (41 bp in 60 s); quotes pulled"]
    # A wider configured threshold is kept, and 0 still turns the pause off.
    assert replace_threshold(s, D(60)) == D(60) and replace_threshold(s, D(0)) == 0


def replace_threshold(s, bps):
    s.config = replace(s.config, fast_market_pause_bps=bps)
    return s.fast_market_threshold_bps()


async def test_a_move_under_the_threshold_keeps_quoting():
    c, s, lines, tick = fast_market()
    await tick(0, "100")
    await tick(10, "100.2")
    await tick(20, "99.98")
    assert [name for name, _ in c.calls] == ["place"] and lines == []


async def test_the_fast_market_pause_is_off_by_default():
    c, s = setup(order_refresh_time=60)
    lines = []
    s.context = replace(s.context, report=lines.append)
    assert s.config.fast_market_pause_bps == 0
    await s.on_book(book("100", timestamp=1))
    await s.on_tick(0)
    await s.on_book(book("103", timestamp=2))
    s._needs_refresh = True
    await s.on_tick(1)
    assert [name for name, _ in c.calls] == ["place", "cancel", "place"] and lines == []


@pytest.mark.parametrize(
    "options",
    [
        {"fast_market_pause_bps": D(-1)},
        {"fast_market_pause_bps": D(1001)},
        {"fast_market_pause_bps": D("NaN")},
        {"fast_market_pause_bps": 25},
        {"fast_market_window_seconds": 0},
        {"fast_market_window_seconds": 601},
        {"fast_market_window_seconds": True},
        {"fast_market_window_seconds": float("nan")},
        {"fast_market_calm_seconds": -1},
        {"fast_market_calm_seconds": 3601},
        {"fast_market_calm_seconds": True},
    ],
)
def test_fast_market_settings_refuse_bad_values(options):
    with pytest.raises(ValueError, match="fast_market"):
        PureMarketMakingConfig(**options)


def flattening(position, threshold="0.5", **options):
    # 3 Dec 07:13-08:13: a +0.0006 BTC long rode an 86 bp fall through the pause.
    c, s, lines, tick = fast_market(fast_market_flatten_threshold=D(threshold), **options)
    c.current = replace(c.current, positions={"BTC": D(position)})
    return c, s, lines, tick


def iocs(client):
    return [order for name, orders in client.calls if name == "ioc" for order in orders]


async def test_a_pause_flattens_a_long_with_one_reduce_only_ioc_sell_below_the_bid():
    c, s, lines, tick = flattening("2")
    await tick(0, "100")
    await tick(10, "100.3")  # Bid 99.3: the cap is 10 bp under it, rounded away from the bid.
    assert [name for name, _ in c.calls] == ["place", "cancel", "ioc"]
    [order] = iocs(c)
    assert (order.side, order.quantity, order.price) == ("sell", D(2), D("99.21"))
    assert order.reduce_only and order.time_in_force == "Ioc" and order.client_order_id
    assert lines[-2:] == [
        "BTC: fast market (30 bp in 60 s); quotes pulled",
        "BTC: fast market flatten 1/2: sell 2 @ ≥99.21 IOC reduce-only; filled 2 @ 99.21",
    ]
    # The long quotes only an ask; its place, its cancel and the flatten count to the budget.
    assert len(s._action_times) == 3
    await tick(11, "100.4")
    assert len(iocs(c)) == 1 and not s.blocked


async def test_a_pause_flattens_a_short_with_a_buy_above_the_ask():
    c, s, lines, tick = flattening("-2")
    await tick(0, "100")
    await tick(10, "100.3")
    [order] = iocs(c)
    assert (order.side, order.quantity, order.price) == ("buy", D(2), D("101.40"))
    assert order.reduce_only and order.time_in_force == "Ioc"
    assert lines[-1] == (
        "BTC: fast market flatten 1/2: buy 2 @ ≤101.4 IOC reduce-only; filled 2 @ 101.4"
    )


async def test_a_flatten_stays_within_the_order_size_cap():
    # The risk guard refuses an order over max_order_notional, priced at the higher of the
    # limit and Glyde's best ask, so the flatten sells only what fits; the retry takes the rest.
    c, s, lines, tick = flattening("2")
    s.context = replace(s.context, max_order_notional=D(150))
    await tick(0, "100")
    await tick(10, "100.3")
    [order] = iocs(c)
    assert (order.side, order.quantity, order.price) == ("sell", D("1.480"), D("99.21"))
    assert lines[-1] == (
        "BTC: fast market flatten 1/2: sell 1.48 @ ≥99.21 IOC reduce-only; filled 1.48 @ 99.21"
    )


async def test_a_position_within_the_threshold_is_not_flattened():
    c, s, lines, tick = flattening("0.5")
    await tick(0, "100")
    await tick(10, "100.3")
    await tick(45)
    assert iocs(c) == [] and len(lines) == 1


async def test_a_second_flatten_follows_30_s_into_the_pause_and_never_a_third():
    c, s, lines, tick = flattening("2")
    c.ioc = lambda order: OrderResult(
        "rejected", None, order.client_order_id, "order refused: IOC no match", "IOC_NO_MATCH"
    )
    await tick(0, "100")
    await tick(10, "100.3")
    assert lines[-1] == (
        "BTC: fast market flatten 1/2: sell 2 @ ≥99.21 IOC reduce-only; unfilled (IOC cancelled)"
    )
    await tick(39)
    assert len(iocs(c)) == 1
    c.ioc = lambda order: OrderResult(
        "filled",
        "9",
        order.client_order_id,
        filled_quantity=D("0.5"),
        average_price=D("99.25"),
    )
    await tick(40)
    assert len(iocs(c)) == 2
    assert lines[-1] == (
        "BTC: fast market flatten 2/2: sell 2 @ ≥99.21 IOC reduce-only; filled 0.5 @ 99.25"
    )
    await tick(70)
    await tick(100)
    assert len(iocs(c)) == 2 and not s.blocked


async def test_a_rebuilt_strategy_keeps_the_pause_and_its_flatten_count():
    # 3 Dec 08:39: a reconnect rebuilt the strategy mid-pause and it quoted again at once.
    c, s, lines, tick = flattening("2")
    await tick(0, "100")
    await tick(10, "100.3")
    await tick(40)
    assert len(iocs(c)) == 2
    now = [40.0]
    rebuilt = PureMarketMakingStrategy(replace(s.context, clock=lambda: now[0]), s.config)
    rebuilt.inherit_pause(s)
    for t in (41, 80, 199, 200):  # The window holds under 25 bp from 80 s: calm from there.
        now[0] = float(t)
        await rebuilt.on_book(book("100.4", timestamp=t + 1))
        await rebuilt.on_tick(float(t))
        if t == 199:
            assert [name for name, _ in c.calls] == ["place", "cancel", "ioc", "ioc"]
            assert rebuilt.unquoted == {"buy": "fast market pause", "sell": "fast market pause"}
    assert "BTC: market calm for 120 s; quoting resumed" in lines
    assert c.calls[-1][0] == "place"


async def test_no_second_flatten_once_the_position_is_back_within_the_threshold():
    c, s, lines, tick = flattening("2")
    await tick(0, "100")
    await tick(10, "100.3")
    c.current = replace(c.current, positions={"BTC": D("0.3")})
    await tick(40)
    assert len(iocs(c)) == 1


async def test_each_new_pause_may_flatten_again():
    c, s, lines, tick = flattening("2", fast_market_calm_seconds=0)
    await tick(0, "100")
    await tick(10, "100.3")
    await tick(80)  # Calm: quoting resumes.
    await tick(90, "100.7")
    assert len(iocs(c)) == 2


@pytest.mark.parametrize(
    ("target", "position", "side", "quantity"),
    [
        ("1", "3", "sell", "2"),  # Down to the target, never through it.
        ("-1", "2", "sell", "2"),  # Reduce-only stops at flat: never crosses zero.
        ("1", "-2", "buy", "2"),
        ("-1", "-3", "buy", "2"),
    ],
)
async def test_a_flatten_never_passes_the_target_or_zero(target, position, side, quantity):
    c, s, _, tick = flattening(position, inventory_target_position=D(target))
    await tick(0, "100")
    await tick(10, "100.3")
    [order] = iocs(c)
    assert (order.side, order.quantity, order.reduce_only) == (side, D(quantity), True)


async def test_a_flatten_toward_a_target_beyond_flat_has_nothing_to_reduce():
    c, s, lines, tick = flattening("0", inventory_target_position=D(1))
    await tick(0, "100")
    await tick(10, "100.3")
    assert iocs(c) == []
    assert lines[-1] == (
        "BTC: fast market flatten skipped: a reduce-only buy cannot move a flat position"
        " toward its target"
    )


async def test_a_flatten_too_small_for_glyde_is_skipped_and_says_why():
    c, s, lines, tick = flattening("2")
    s.context = replace(s.context, min_notional=D(1000))
    await tick(0, "100")
    await tick(10, "100.3")
    await tick(45)
    assert iocs(c) == []
    assert lines[-1] == (
        "BTC: fast market flatten skipped: sell 2 is below Glyde's minimum order value"
    )


async def test_a_refused_flatten_is_reported():
    c, s, lines, tick = flattening("2")
    c.ioc = lambda order: OrderResult("rejected", None, order.client_order_id, "max_position")
    await tick(0, "100")
    await tick(10, "100.3")
    assert lines[-1].endswith("; refused: max_position") and not s.blocked


@pytest.mark.parametrize("failure", ["unknown", "timeout"])
async def test_an_unknown_flatten_outcome_freezes_the_strategy(failure):
    c, s, _, tick = flattening("2")
    if failure == "unknown":
        c.ioc = lambda order: OrderResult("unknown", None, order.client_order_id)
    else:

        def lost(order):
            raise TimeoutError("accepted, response lost")

        c.ioc = lost
    await tick(0, "100")
    with pytest.raises((RuntimeError, TimeoutError)):
        await tick(10, "100.3")
    assert s.blocked


async def test_the_hyperliquid_reference_top_prices_the_flatten():
    clock = [0.0]
    lines = []
    client = Client()
    client.current = replace(client.current, positions={"BTC": D(2)})
    context = StrategyContext(
        client,
        "BTC",
        D("0.01"),
        D("0.001"),
        clock=lambda: clock[0],
        quote_center=lambda b: b.mid,
        quote_top=lambda b: (D(98), D(102), 0.0),
        report=lines.append,
    )
    config = PureMarketMakingConfig(
        order_amount=D(1),
        bid_spread=D("0.001"),
        ask_spread=D("0.002"),
        reference_source="hyperliquid",
        fast_market_pause_bps=D(25),
        fast_market_flatten_threshold=D("0.5"),
        fast_market_flatten_bps=D(20),
    )
    s = PureMarketMakingStrategy(context, config)
    for t, mid in ((0, "100"), (10, "100.3")):
        clock[0] = float(t)
        await s.on_book(book(mid, timestamp=t + 1))
        await s.on_tick(float(t))
    [order] = iocs(client)
    assert (order.side, order.price) == ("sell", D("97.81"))  # 98 x (1 - 20 bp), not Glyde's bid.


def hyperliquid_flattening(quote_top):
    clock = [0.0]
    lines = []
    client = Client()
    client.current = replace(client.current, positions={"BTC": D(2)})
    context = StrategyContext(
        client,
        "BTC",
        D("0.01"),
        D("0.001"),
        clock=lambda: clock[0],
        quote_center=lambda b: b.mid,
        quote_top=quote_top,
        report=lines.append,
    )
    config = PureMarketMakingConfig(
        order_amount=D(1),
        bid_spread=D("0.001"),
        ask_spread=D("0.002"),
        reference_source="hyperliquid",
        fast_market_pause_bps=D(25),
        fast_market_flatten_threshold=D("0.5"),
        fast_market_flatten_bps=D(20),
    )
    s = PureMarketMakingStrategy(context, config)

    async def run():
        for t, mid in ((0, "100"), (10, "100.3")):
            clock[0] = float(t)
            await s.on_book(book(mid, timestamp=t + 1))
            await s.on_tick(float(t))

    run.strategy, run.clock = s, clock
    return client, lines, run


async def test_a_flatten_fires_on_a_10_s_old_reference_with_a_wider_cap():
    # The cap widens 1 bp per second the Hyperliquid book has aged: 20 + 10 = 30 bp.
    client, lines, run = hyperliquid_flattening(lambda b: (D(98), D(102), 10.0))
    await run()
    [order] = iocs(client)
    assert (order.side, order.price) == ("sell", D("97.71"))  # 98 x (1 - 30 bp), rounded up.
    assert lines[-1] == (
        "BTC: fast market flatten 1/2: sell 2 @ ≥97.71 IOC reduce-only"
        " (Hyperliquid book 10.0 s old, cap 30 bp); filled 2 @ 97.71"
    )


async def test_a_flatten_that_cannot_be_priced_alerts():
    def stale(book):
        raise StaleMarket("BTC", "stale_reference", "Hyperliquid reference 16.0 s stale")

    client, lines, run = hyperliquid_flattening(stale)
    await run()
    assert iocs(client) == []
    assert lines[-1] == (
        "BTC: fast market flatten ALERT: cannot price a sell of 2 (Hyperliquid reference"
        " 16.0 s stale); the position is not being reduced"
    )


async def test_an_unpriced_flatten_retries_on_the_next_book_and_alerts_once():
    # Hyperliquid books 6-12 s apart: a pause may start on an old book and get a fresh one later.
    tops = [None, None, (D(98), D(102), 1.0)]

    def quote_top(book):
        top = tops.pop(0) if len(tops) > 1 else tops[0]
        if top is None:
            raise StaleMarket("BTC", "stale_reference", "Hyperliquid reference 16.0 s stale")
        return top

    client, lines, run = hyperliquid_flattening(quote_top)
    await run()
    assert iocs(client) == []
    strategy, clock = run.strategy, run.clock
    for t in (11, 12):
        clock[0] = float(t)
        await strategy.on_tick(float(t))
    [order] = iocs(client)
    assert (order.side, order.price) == ("sell", D("97.81"))
    assert sum("ALERT" in line for line in lines) == 1


async def test_flatten_on_pause_is_off_by_default():
    assert PureMarketMakingConfig().fast_market_flatten_threshold == 0
    assert PureMarketMakingConfig().fast_market_flatten_bps == 10
    c, s, _, tick = fast_market()
    c.current = replace(c.current, positions={"BTC": D(5)})
    await tick(0, "100")
    await tick(10, "100.3")
    await tick(45)
    assert iocs(c) == []


@pytest.mark.parametrize(
    "options",
    [
        {"fast_market_flatten_threshold": D(-1)},
        {"fast_market_flatten_threshold": D("NaN")},
        {"fast_market_flatten_threshold": 1},
        {"fast_market_flatten_bps": D(0)},
        {"fast_market_flatten_bps": D(201)},
        {"fast_market_flatten_bps": D("NaN")},
        {"fast_market_flatten_bps": 10},
    ],
)
def test_fast_market_flatten_settings_refuse_bad_values(options):
    with pytest.raises(ValueError, match="fast_market_flatten"):
        PureMarketMakingConfig(fast_market_pause_bps=D(25), **options)


def test_flatten_on_pause_needs_the_pause():
    with pytest.raises(ValueError, match="fast_market_flatten_threshold"):
        PureMarketMakingConfig(fast_market_flatten_threshold=D(1))


async def test_the_risk_layer_sends_a_reduce_only_ioc_flatten_within_max_position():
    from glyde_mm.models import Trade

    raw, client, s, clock = await managed_paper_strategy(
        fast_market_pause_bps=D(25),
        fast_market_flatten_threshold=D("0.5"),
        bid_spread=D("0.001"),
        ask_spread=D("0.002"),
    )
    lines = []
    s.context = replace(s.context, report=lines.append)
    try:
        await s.on_tick()
        clock[0] = 1000.001
        await raw.on_trade(Trade("BTC", "sell", D(1), D(98), 1000001, "into-the-bid"))
        await s.on_fill(raw.fills[-1])
        assert (await raw.account()).positions["BTC"] == 1
        clock[0] = 1000.5
        moved = replace(book("100.3", timestamp=1000500), received_at=1000.5)
        await raw.on_book(moved)
        client.guard.update_book(moved)
        await s.on_book(moved)
        await s.on_tick()
        assert (await raw.account()).positions.get("BTC", D(0)) == 0
        assert lines[-1] == (
            "BTC: fast market flatten 1/2: sell 1 @ ≥99.21 IOC reduce-only; filled 1 @ 99.3"
        )
        assert not s.blocked and client.guard.halted is None
        # The runner's watchdog checks this next; a stale account there reconnected the run.
        client.guard.check_fresh("BTC")
    finally:
        await s.stop()
        await client.close()
