from __future__ import annotations

import asyncio
import socket
from decimal import Decimal as D

import pytest
from hypothesis import given
from hypothesis import strategies as st

from glyde_mm import cli
from glyde_mm.config import Config, RiskConfig
from glyde_mm.flatten import FLATTEN_ATTEMPTS, flatten_order, flatten_positions
from glyde_mm.models import Account, Book, Level, OrderResult, is_bot_order
from glyde_mm.risk import RiskViolation
from glyde_mm.shutdown import RunnerControl


@pytest.fixture(autouse=True)
def no_network(monkeypatch):
    monkeypatch.setattr("glyde_mm.flatten.FLATTEN_RETRY_SECONDS", 0)

    def refused(*args, **kwargs):
        raise AssertionError("flatten tests must be offline")

    monkeypatch.setattr(socket.socket, "connect", refused)
    monkeypatch.setattr(socket.socket, "connect_ex", refused)


def selected(**strategy):
    return Config(
        mode="live",
        owner="0x" + "1" * 40,
        vault_address="0x" + "2" * 40,
        risk=RiskConfig(max_order_notional=D(25)),
        strategy_config={"fast_market_flatten_bps": "10", **strategy},
    )


def book(bid, ask):
    return Book("BTC", (Level(D(bid), D(1)),), (Level(D(ask), D(1)),), 0, 0.0)


steps = st.sampled_from([D("0.00001"), D("0.001"), D("0.1")])
sizes = st.decimals(min_value=D("-5"), max_value=D("5"), places=5, allow_nan=False)
prices = st.decimals(min_value=D("0.01"), max_value=D("200000"), places=2, allow_nan=False)


@given(
    position=sizes,
    bid=prices,
    spread=st.decimals(min_value=D(0), max_value=D(100), places=2),
    cap=st.decimals(min_value=D(1), max_value=D(200), places=0),
    notional=st.one_of(st.none(), st.decimals(min_value=D(1), max_value=D(1000), places=2)),
    step=steps,
)
def test_a_flatten_order_can_never_increase_the_position(
    position, bid, spread, cap, notional, step
):
    position = (position / step).to_integral_value() * step
    order = flatten_order(
        "BTC",
        position,
        bid,
        bid + spread,
        cap_bps=cap,
        price_tick=D("0.01"),
        quantity_step=step,
        max_order_notional=notional,
        glyde_ask=bid + spread,
    )
    if order is None:
        return
    signed = order.quantity if order.side == "buy" else -order.quantity
    after = position + signed
    assert order.reduce_only and order.time_in_force == "Ioc"
    assert is_bot_order(order.client_order_id)
    assert order.quantity > 0 and abs(after) < abs(position)
    assert after == 0 or (after > 0) == (position > 0)  # Never through zero to the other side.
    if notional is not None and order.quantity < abs(position):
        assert order.quantity * max(order.price, bid + spread) <= notional


def test_a_flat_position_sends_nothing():
    assert (
        flatten_order(
            "BTC", D(0), D(100), D(101), cap_bps=D(10), price_tick=D("0.01"), quantity_step=D(1)
        )
        is None
    )


def test_a_flatten_is_priced_off_the_reference_with_the_pause_flatten_cap():
    sell = flatten_order(
        "BTC",
        D("0.00017"),
        D(44000),
        D(44010),
        cap_bps=D(10),
        price_tick=D(1),
        quantity_step=D("0.00001"),
    )
    buy = flatten_order(
        "BTC",
        D("-0.00017"),
        D(44000),
        D(44010),
        cap_bps=D(10),
        price_tick=D(1),
        quantity_step=D("0.00001"),
    )
    assert sell is not None and (sell.side, sell.quantity, sell.price) == (
        "sell",
        D("0.00017"),
        D(43956),
    )
    assert buy is not None and (buy.side, buy.quantity, buy.price) == (
        "buy",
        D("0.00017"),
        D(44054),
    )


class Venue:
    """A one-symbol venue: IOCs fill up to fills[n] of their size, reduce-only enforced."""

    def __init__(self, position, *, fills=None, top=("44000", "44010")):
        self.position = D(position)
        self.fills = list(fills or [])
        self.placed, self.events = [], []
        self.top = top

    async def __aenter__(self):
        return self

    async def __aexit__(self, *_):
        pass

    async def meta(self):
        return {"universe": [{"name": "BTC", "szDecimals": 5}]}

    async def cancel_all(self, symbol):
        self.events.append(("cancel_all", symbol))

    async def account(self):
        return Account(D(25), {"BTC": self.position} if self.position else {})

    async def book(self, symbol):
        return book(*self.top)

    async def place_orders(self, orders):
        (order,) = orders
        assert order.reduce_only and order.time_in_force == "Ioc"
        self.placed.append(order)
        fraction = self.fills.pop(0) if self.fills else D(1)
        size = min(order.quantity * fraction, abs(self.position))
        self.position += size if order.side == "buy" else -size
        if size == 0:
            return [
                OrderResult("rejected", client_order_id=order.client_order_id, code="IOC_NO_MATCH")
            ]
        return [
            OrderResult(
                "filled",
                client_order_id=order.client_order_id,
                filled_quantity=size,
                average_price=D(44000),
            )
        ]


async def test_flatten_cancels_the_bots_orders_then_closes_the_exact_position(tmp_path):
    venue, lines = Venue("0.00017"), []
    remaining = await flatten_positions(
        selected(), tmp_path, client_factory=lambda _: venue, report=lines.append
    )
    assert remaining == {"BTC": 0}
    assert venue.events == [("cancel_all", "BTC")]
    assert [(o.side, o.quantity) for o in venue.placed] == [("sell", D("0.00017"))]
    assert lines == [
        "FLATTEN BTC 1/4: sell 0.00017 @ ≥43956 IOC reduce-only; filled 0.00017 @ 44000"
    ]


async def test_a_partial_fill_is_retried_and_an_unfilled_close_reports_what_remains(tmp_path):
    venue = Venue("-0.0004", fills=[D("0.5")] + [D(0)] * FLATTEN_ATTEMPTS)
    remaining = await flatten_positions(
        selected(), tmp_path, client_factory=lambda _: venue, report=lambda _: None
    )
    assert remaining == {"BTC": D("-0.0002")}
    assert [o.quantity for o in venue.placed] == [D("0.0004")] + [D("0.0002")] * 3
    assert all(o.side == "buy" for o in venue.placed)


async def test_a_position_over_the_order_cap_closes_in_parts(tmp_path):
    venue = Venue("0.001")  # $44 against a $25 max_order_notional.
    config = selected()
    remaining = await flatten_positions(
        config, tmp_path, client_factory=lambda _: venue, report=lambda _: None
    )
    assert remaining == {"BTC": 0}
    assert [o.quantity for o in venue.placed] == [D("0.00056"), D("0.00044")]


async def test_flatten_is_refused_while_a_runner_owns_the_session(tmp_path):
    config, venue, stop = selected(), Venue("0.0001"), asyncio.Event()
    async with RunnerControl(config, tmp_path, stop):
        with pytest.raises(RiskViolation, match="local_session_busy"):
            await flatten_positions(config, tmp_path, client_factory=lambda _: venue)
    assert not venue.placed and not venue.events


async def test_flatten_refuses_paper_mode(tmp_path):
    with pytest.raises(RiskViolation, match="flatten_requires_live"):
        await flatten_positions(Config(), tmp_path, client_factory=lambda _: Venue("1"))


def test_flatten_cli_exits_nonzero_while_a_position_remains(tmp_path, monkeypatch, capsys):
    path = tmp_path / "bot.yaml"
    path.write_text("mode: live\n")

    async def fake(config, directory):
        return {"BTC": D("0.00005")}

    monkeypatch.setattr(cli, "load_config", lambda _: selected())
    monkeypatch.setattr("glyde_mm.flatten.flatten_positions", fake)
    assert cli.main(["flatten", str(path)]) == 1
    captured = capsys.readouterr()
    assert "FLATTEN BTC: position 0.00005" in captured.out
    assert "Position NOT closed" in captured.err


class Reference:
    def __init__(self, bid, ask):
        self.top = (bid, ask)
        self.configs = []

    async def __aenter__(self):
        return self

    async def __aexit__(self, *_):
        pass

    async def book(self, symbol):
        return book(*self.top)


def factory(venue, reference):
    def build(config):
        if config.base_url == "https://api.hyperliquid.xyz":
            assert config.mode == "paper" and not config.owner and config.vault_address is None
            return reference
        return venue

    return build


async def test_a_hyperliquid_reference_prices_the_close(tmp_path):
    venue, reference = Venue("0.00017"), Reference("44100", "44110")
    await flatten_positions(
        selected(reference_source="hyperliquid"),
        tmp_path,
        client_factory=factory(venue, reference),
        report=lambda _: None,
    )
    assert [(o.side, o.price) for o in venue.placed] == [("sell", D(44056))]


async def test_a_reference_far_from_glyde_sends_nothing(tmp_path):
    venue, reference, lines = Venue("0.00017"), Reference("42000", "42010"), []
    remaining = await flatten_positions(
        selected(reference_source="hyperliquid", max_reference_deviation_bps="100"),
        tmp_path,
        client_factory=factory(venue, reference),
        report=lines.append,
    )
    assert remaining == {"BTC": D("0.00017")} and not venue.placed
    assert lines == [
        "FLATTEN BTC: Hyperliquid 476 bp from Glyde (limit 100 bp); position 0.00017 held"
    ]


async def test_a_resting_result_is_an_unknown_outcome(tmp_path):
    venue = Venue("0.00017")

    async def resting(orders):
        return [OrderResult("resting", client_order_id=orders[0].client_order_id)]

    venue.place_orders = resting
    with pytest.raises(RiskViolation, match="order_outcome_unknown"):
        await flatten_positions(selected(), tmp_path, client_factory=lambda _: venue)


async def test_a_flatten_cap_outside_the_pause_flatten_range_is_refused(tmp_path):
    with pytest.raises(ValueError, match="fast_market_flatten_bps"):
        await flatten_positions(
            selected(fast_market_flatten_bps="500"), tmp_path, client_factory=lambda _: Venue("1")
        )
