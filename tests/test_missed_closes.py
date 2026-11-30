"""A quiet strategy's tracked orders are checked against the venue (30 Nov 10:09, 405s freeze)."""

from decimal import Decimal as D

from test_pure_market_making import Client, book

from glyde_mm.runner import MissedCloseDetector
from glyde_mm.strategies import PureMarketMakingConfig, PureMarketMakingStrategy, StrategyContext


def test_an_order_missing_from_the_venue_twice_running_is_reported():
    detector = MissedCloseDetector()
    tracked = {"1": 0.0, "2": 0.0}
    assert detector.check(tracked, {"2"}, 100.0) == []  # Once could be a fill in flight.
    assert detector.check(tracked, {"2"}, 130.0) == ["1"]


def test_a_young_order_or_one_that_reappears_is_not_reported():
    detector = MissedCloseDetector()
    assert detector.check({"1": 95.0}, set(), 100.0) == []  # Inside the 10s grace.
    assert detector.check({"1": 95.0}, set(), 130.0) == []  # First miss once old enough.
    assert detector.check({"1": 95.0}, {"1"}, 160.0) == []
    assert detector.check({"1": 95.0}, set(), 190.0) == []  # The streak restarted.


async def test_a_strategy_reports_its_orders_only_once_quiet():
    client, now = Client(), [0.0]
    context = StrategyContext(client, "BTC", D("0.01"), D("0.001"), clock=lambda: now[0])
    config = PureMarketMakingConfig(
        order_amount=D("1"), bid_spread=D("0.01"), ask_spread=D("0.01"), order_refresh_time=600
    )
    strategy = PureMarketMakingStrategy(context, config)
    await strategy.on_book(book("100"))
    await strategy.on_tick(0)
    assert strategy.quiet_orders(30.0, 60.0) == {}
    quiet = strategy.quiet_orders(61.0, 60.0)
    assert sorted(o.side for oid, o in strategy._active.items() if oid in quiet) == ["buy", "sell"]
