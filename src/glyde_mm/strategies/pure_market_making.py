# Copyright 2026 Glyde. Licensed under the Apache License, Version 2.0.
# Strategy logic adapted from Hummingbot (Apache-2.0), revision 9af100d6822d.
# Original implementation: hummingbot/strategy/pure_market_making.
"""Decimal quote planning and cancel-before-replace lifecycle for perpetual markets."""

from __future__ import annotations

import asyncio
import math
import re
from collections import Counter, deque
from collections.abc import Callable
from dataclasses import dataclass, replace
from decimal import ROUND_CEILING, ROUND_FLOOR, Decimal
from time import monotonic
from time import time as wall_time

from glyde_mm.client import RateLimited, retry_shortly
from glyde_mm.models import (
    Account,
    Book,
    CancelRequest,
    Fill,
    OrderRequest,
    OrderResult,
    TradingClient,
    bot_client_order_id,
)
from glyde_mm.reference import ExternalReference
from glyde_mm.risk import RiskViolation

ZERO = Decimal("0")
ONE = Decimal("1")
TWO = Decimal("2")


def require_decimal(value: Decimal, name: str, *, minimum: Decimal = ZERO) -> None:
    if not isinstance(value, Decimal) or not value.is_finite() or value < minimum:
        raise ValueError(f"{name} must be a finite Decimal >= {minimum}")


@dataclass(frozen=True)
class StrategyContext:
    """The client must be risk-managed; strategies never access credentials or signing."""

    client: TradingClient
    symbol: str
    price_tick: Decimal
    quantity_step: Decimal
    min_notional: Decimal = ZERO
    # The risk guard's per-order cap; a flatten sends only what fits under it.
    max_order_notional: Decimal | None = None
    clock: Callable[[], float] = monotonic
    quote_center: Callable[[Book], Decimal] | None = None
    # The quote centre's best bid and ask when it is an external reference (Hyperliquid).
    quote_top: Callable[[Book], tuple[Decimal, Decimal, float]] | None = None
    # Told once, in plain words, why a side of the book has no quote (GLYDE-438).
    report: Callable[[str], object] | None = None

    def __post_init__(self) -> None:
        if not self.symbol:
            raise ValueError("symbol is required")
        for name in ("price_tick", "quantity_step"):
            value = getattr(self, name)
            require_decimal(value, name)
            if value == ZERO:
                raise ValueError(f"{name} must be positive")
        require_decimal(self.min_notional, "min_notional")


RATE_BACKOFF_SECONDS = 30.0
# A post-only quote refused just after a fill (the book still moving) retries this soon,
# doubling while refusals repeat, up to 4s: a fast market can refuse several in a row.
REFUSED_RETRY_SECONDS = 1.0
REFUSED_RETRY_MAX_SECONDS = 4.0
# A pool refresh can outlast seconds (GLYDE-744: 41 s); its retries keep doubling to this.
POOL_REFRESH_RETRY_MAX_SECONDS = 30.0
# Each refused retry steps back a quote spread, doubling up to this many spreads.
REFUSED_STEP_MAX_SPREADS = 8
_WOULD_CROSS = re.compile(r"would (?:have immediately matched|cross)", re.IGNORECASE)
# An IOC that found nothing to match: Glyde's code and text, and the paper exchange's text.
_IOC_UNFILLED = re.compile(r"could not immediately match|no executable liquidity", re.IGNORECASE)
FLATTEN_RETRY_SECONDS = 30.0
# The flatten cap widens this many bp for each second the reference book has aged.
FLATTEN_BPS_PER_SECOND_OF_AGE = Decimal(1)
FLATTENS_PER_PAUSE = 2
# A quote lifted to Glyde's minimum order value clears it by this fraction.
MINIMUM_MARGIN = Decimal("0.01")


def would_cross(result: OrderResult) -> bool:
    """A post-only refusal because Glyde's book had moved through the price (#9832's text)."""
    return result.code == "POST_ONLY_WOULD_CROSS" or bool(_WOULD_CROSS.search(result.error or ""))


@dataclass(frozen=True)
class PureMarketMakingConfig:
    """Spread fractions: 0.01 means 1%; amounts and target inventory are base units."""

    bid_spread: Decimal = Decimal("0.001")
    ask_spread: Decimal = Decimal("0.001")
    order_amount: Decimal = Decimal("0.001")
    order_refresh_time: float = 30.0
    refresh_tolerance_pct: Decimal | None = None
    order_refresh_tolerance_pct: Decimal | None = None
    filled_order_delay: float = 0.0
    max_order_age: float = 300.0
    order_levels: int = 1
    order_level_spread: Decimal = Decimal("0.001")
    order_level_amount: Decimal = ZERO
    inventory_skew_enabled: bool = True
    inventory_target_position: Decimal = ZERO
    inventory_target_base_ratio: Decimal | None = None
    inventory_range_multiplier: Decimal = ONE
    inventory_price_skew_bps: Decimal = ZERO
    minimum_spread: Decimal = ZERO
    price_ceiling: Decimal | None = None
    price_floor: Decimal | None = None
    ping_pong_enabled: bool = False
    hanging_orders_enabled: bool = False
    reference_source: str = "glyde"
    reference_skew_bps: Decimal = ZERO
    max_reference_deviation_bps: Decimal = Decimal("50")
    reference_stale_seconds: Decimal = Decimal("3")
    # replace_all cancels and re-places every quote on refresh; changed_levels keeps quotes still
    # within the refresh tolerance (exact price when unset) and replaces only the rest.
    quote_refresh: str = "replace_all"
    # Cap on order entries placed plus cancelled per rolling minute by refreshes; None is no cap.
    # Live runs that leave it unset get DEFAULT_QUOTE_ACTIONS_PER_MINUTE (see runner).
    max_quote_actions_per_minute: int | None = None
    # Seconds before and after each UTC hour in which refreshes place and cancel nothing and the
    # resting quotes are held (2 Dec: an order straddling the funding cut latched Glyde; 10 Dec
    # GLYDE-916: a :59:59 requote did again). On by default, :59:50-:00:05; 0 turns a side off.
    quiet_before_hour_seconds: float = 10.0
    quiet_after_hour_seconds: float = 5.0
    # Pull every quote while the quote centre moves more than this many bp within the window, and
    # quote again once it stays under for the calm seconds (3 Dec: 189 fills into a 3.4% drop).
    fast_market_pause_bps: Decimal = ZERO
    fast_market_window_seconds: float = 60.0
    fast_market_calm_seconds: float = 120.0
    # When a pause starts with the position more than this (base units) from its target, send one
    # reduce-only IOC toward the target, priced at most this many bp beyond the top; 0 is off.
    fast_market_flatten_threshold: Decimal = ZERO
    fast_market_flatten_bps: Decimal = Decimal("10")

    def __post_init__(self) -> None:
        require_decimal(self.fast_market_pause_bps, "fast_market_pause_bps")
        if self.fast_market_pause_bps > 1000:
            raise ValueError("fast_market_pause_bps must be within 0..1000")
        require_decimal(self.fast_market_flatten_threshold, "fast_market_flatten_threshold")
        if self.fast_market_flatten_threshold and not self.fast_market_pause_bps:
            raise ValueError("fast_market_flatten_threshold requires fast_market_pause_bps")
        require_decimal(self.fast_market_flatten_bps, "fast_market_flatten_bps")
        if not 1 <= self.fast_market_flatten_bps <= 200:
            raise ValueError("fast_market_flatten_bps must be within 1..200")
        for name, low, high in (
            ("fast_market_window_seconds", 1, 600),
            ("fast_market_calm_seconds", 0, 3600),
        ):
            value = getattr(self, name)
            if (
                isinstance(value, bool)
                or not isinstance(value, int | float)
                or not low <= value <= high
            ):
                raise ValueError(f"{name} must be seconds in {low}..{high}")
        for name in ("quiet_before_hour_seconds", "quiet_after_hour_seconds"):
            value = getattr(self, name)
            if (
                isinstance(value, bool)
                or not isinstance(value, int | float)
                or not 0 <= value <= 600
            ):
                raise ValueError(f"{name} must be seconds in 0..600")
        validate_refresh_settings(self.refresh_tolerance_pct, self.max_order_age)
        validate_refresh_settings(self.order_refresh_tolerance_pct, self.max_order_age)
        if self.refresh_tolerance_pct is not None and self.order_refresh_tolerance_pct is not None:
            raise ValueError("configure only one refresh tolerance name")
        if (
            isinstance(self.filled_order_delay, bool)
            or not math.isfinite(self.filled_order_delay)
            or not 0 <= self.filled_order_delay <= 86400
        ):
            raise ValueError("filled_order_delay must be finite seconds in 0..86400")
        if self.inventory_target_base_ratio is not None:
            require_decimal(self.inventory_target_base_ratio, "inventory_target_base_ratio")
            if self.inventory_target_base_ratio > ONE or self.inventory_target_position != ZERO:
                raise ValueError(
                    "base ratio must be in 0..1 and cannot combine with position target"
                )
        if self.quote_refresh not in {"replace_all", "changed_levels"}:
            raise ValueError("quote_refresh must be replace_all or changed_levels")
        cap = self.max_quote_actions_per_minute
        if cap is not None and (type(cap) is not int or not 1 <= cap <= 6000):
            raise ValueError("max_quote_actions_per_minute must be an integer in 1..6000")
        if self.reference_source not in {"glyde", "hyperliquid"}:
            raise ValueError("reference_source must be glyde or hyperliquid")
        require_decimal(self.inventory_price_skew_bps, "inventory_price_skew_bps")
        if self.inventory_price_skew_bps > 1000:
            raise ValueError("inventory_price_skew_bps must be within 0..1000")
        require_decimal(self.reference_skew_bps, "reference_skew_bps", minimum=Decimal("-1000"))
        if self.reference_skew_bps > 1000:
            raise ValueError("reference_skew_bps must be within -1000..1000")
        for name, maximum in (
            ("max_reference_deviation_bps", 1000),
            ("reference_stale_seconds", 60),
        ):
            value = getattr(self, name)
            require_decimal(value, name)
            if not 0 < value <= maximum:
                raise ValueError(f"{name} outside supported range")
        if self.reference_source == "glyde" and self.reference_skew_bps != ZERO:
            raise ValueError("fixed reference skew requires the hyperliquid reference")
        for name in (
            "bid_spread",
            "ask_spread",
            "minimum_spread",
            "order_level_spread",
        ):
            value = getattr(self, name)
            require_decimal(value, name)
            if value >= ONE:
                raise ValueError(f"{name} must be a fraction below 1")
        for name in (
            "order_amount",
            "order_level_amount",
            "inventory_range_multiplier",
        ):
            require_decimal(getattr(self, name), name)
        if self.order_amount == ZERO or self.inventory_range_multiplier == ZERO:
            raise ValueError("order_amount and inventory_range_multiplier must be positive")
        if (
            type(self.order_levels) is not int
            or not 1 <= self.order_levels <= 50
            or not math.isfinite(self.order_refresh_time)
            or self.order_refresh_time <= 0
        ):
            raise ValueError("positive refresh interval and 1..50 levels required")
        if not isinstance(self.inventory_target_position, Decimal) or not (
            self.inventory_target_position.is_finite()
        ):
            raise ValueError("inventory_target_position must be a finite signed Decimal")
        if (
            type(self.inventory_skew_enabled) is not bool
            or type(self.ping_pong_enabled) is not bool
            or self.hanging_orders_enabled is not False
        ):
            raise ValueError(
                "inventory skew/ping-pong must be boolean; hanging orders are unsupported"
            )
        for name in ("price_floor", "price_ceiling"):
            value = getattr(self, name)
            if value is not None:
                require_decimal(value, name)
                if value == ZERO:
                    raise ValueError(f"{name} must be positive")
        if (
            self.price_floor is not None
            and self.price_ceiling is not None
            and self.price_floor >= self.price_ceiling
        ):
            raise ValueError("price_floor must be below price_ceiling")

    @property
    def price_refresh_tolerance(self) -> Decimal | None:
        return (
            self.order_refresh_tolerance_pct
            if self.order_refresh_tolerance_pct is not None
            else self.refresh_tolerance_pct
        )


def validate_refresh_settings(tolerance: Decimal | None, max_age: float) -> None:
    if tolerance is not None:
        require_decimal(tolerance, "refresh_tolerance_pct")
        if tolerance > 100:
            raise ValueError("refresh_tolerance_pct must be <= 100")
    if isinstance(max_age, bool) or not math.isfinite(max_age) or not 0 < max_age <= 86400:
        raise ValueError("max_order_age must be positive and at most 86400 seconds")


def valid_book(book: Book, symbol: str) -> bool:
    if book.symbol != symbol or not book.bids or not book.asks:
        return False
    bid, ask = book.bids[0], book.asks[0]
    return (
        all(
            isinstance(value, Decimal) and value.is_finite() and value > ZERO
            for value in (bid.price, ask.price, bid.quantity, ask.quantity)
        )
        and bid.price < ask.price
    )


def inventory_ratios(
    position: Decimal,
    config: PureMarketMakingConfig,
    *,
    equity: Decimal | None = None,
    mid: Decimal | None = None,
) -> tuple[Decimal, Decimal]:
    """Hummingbot's linear size skew, adapted to a signed perpetual position target."""
    if not config.inventory_skew_enabled:
        inventory_distance(position, config, equity=equity, mid=mid)  # Validates the position.
        return ONE, ONE
    distance = inventory_distance(position, config, equity=equity, mid=mid)
    if distance is None:
        return ZERO, ZERO
    bid = max(ZERO, min(TWO, ONE + distance))
    return bid, TWO - bid


def inventory_distance(
    position: Decimal,
    config: PureMarketMakingConfig,
    *,
    equity: Decimal | None = None,
    mid: Decimal | None = None,
) -> Decimal | None:
    """How far below target the position sits, in skew ranges (positive when short of it)."""
    if not isinstance(position, Decimal) or not position.is_finite():
        raise ValueError("position must be a finite signed Decimal")
    total_size = TWO * sum(
        (
            config.order_amount + config.order_level_amount * level
            for level in range(config.order_levels)
        ),
        ZERO,
    )
    target = config.inventory_target_position
    width = total_size * config.inventory_range_multiplier
    if config.inventory_target_base_ratio is not None:
        if equity is None or mid is None or not equity.is_finite() or equity <= ZERO or mid <= ZERO:
            return None
        # Perpetual inventory is signed position value / equity, not a spot balance ratio.
        target = equity * config.inventory_target_base_ratio / mid
        width = min(width, equity / (TWO * mid))
    return (target - position) / width


def quantized_order(
    context: StrategyContext, side: str, price: Decimal, quantity: Decimal
) -> OrderRequest | None:
    if not price.is_finite() or price <= ZERO or not quantity.is_finite() or quantity <= ZERO:
        return None
    rounding = ROUND_FLOOR if side == "buy" else ROUND_CEILING
    price = (price / context.price_tick).to_integral_value(rounding=rounding) * context.price_tick
    quantity = (quantity / context.quantity_step).to_integral_value(
        rounding=ROUND_FLOOR
    ) * context.quantity_step
    if price <= ZERO or quantity <= ZERO or price * quantity < context.min_notional:
        return None
    return OrderRequest(context.symbol, side, quantity, price)  # type: ignore[arg-type]


def plain(value: Decimal | None) -> str:
    """A Decimal as plain digits without trailing zeros, e.g. 0.00056 or 56120."""
    return "?" if value is None else format(value.normalize(), "f")


def lifted_to_minimum(
    context: StrategyContext, side: str, price: Decimal, quantity: Decimal, margin: Decimal = ZERO
) -> Decimal:
    """quantity, raised to Glyde's minimum notional (plus margin) at price as quantized_order
    rounds it."""
    rounding = ROUND_FLOOR if side == "buy" else ROUND_CEILING
    price = (price / context.price_tick).to_integral_value(rounding=rounding) * context.price_tick
    if price <= ZERO:
        return quantity
    floor = context.min_notional * (ONE + margin)
    minimum = (floor / price / context.quantity_step).to_integral_value(
        rounding=ROUND_CEILING
    ) * context.quantity_step
    return max(quantity, minimum)


def capped_to_order_notional(
    context: StrategyContext, side: str, price: Decimal, quantity: Decimal, book: Book
) -> Decimal:
    """quantity, cut to what fits under max_order_notional as the risk guard prices it: the
    higher of the rounded quote and Glyde's best ask (7 Dec: a price rise failed every restart)."""
    if context.max_order_notional is None:
        return quantity
    rounding = ROUND_FLOOR if side == "buy" else ROUND_CEILING
    price = (price / context.price_tick).to_integral_value(rounding=rounding) * context.price_tick
    reference = max(price, book.asks[0].price)
    if reference <= ZERO:
        return quantity
    return min(quantity, context.max_order_notional / reference)


class PureMarketMakingStrategy:
    def __init__(self, context: StrategyContext, config: PureMarketMakingConfig) -> None:
        self.context = context
        self.config = config
        self.book: Book | None = None
        self._book_cut: tuple[int, float] | None = None
        self.blocked = False
        self._active: dict[str, OrderRequest] = {}
        self._last_refresh: float | None = None
        self._active_since: float | None = None
        self._last_band: tuple[bool, bool] | None = None
        self._last_tick = -math.inf
        self._fill_generation = 0
        # Fill evidence per tracked order: its filled quantity and the trades counted toward it.
        self._filled: dict[str, Decimal] = {}
        self._filled_trades: set[tuple[str, str | None]] = set()
        self._ping_pong_side: str | None = None
        self._ping_fills: set[tuple[str, str]] = set()
        self._needs_refresh = False
        # Orders the venue reported terminal, applied under the lock on the next tick.
        self._venue_closed: dict[str, str] = {}
        self._retry_refused = False
        self._refused_streak = 0
        # Per side, a price a new quote must stay strictly behind: a fill or a refused quote
        # there shows the venue's other side may already reach it before our book shows it.
        self._fences: dict[str, Decimal] = {}
        self.unquoted: dict[str, str] = {}
        self._reported: dict[str, str] = {}
        self._quote_after = 0.0
        self._placed_at: dict[str, float] = {}
        self._action_times: list[float] = []
        # When the last order entry was sent; the runner checks a quiet strategy's orders.
        self._last_action_at = -math.inf
        self._throttled_until = 0.0
        self._rate_backoff = 0.0
        self._mids: deque[tuple[float, Decimal]] = deque()
        self._fast_market = False
        self._calm_since: float | None = None
        # This pause's start, flatten orders sent, and whether its flattening is finished.
        self._paused_at = 0.0
        self._flattens = 0
        self._flatten_done = False
        self._flatten_alerted = False  # This pause's unpriced flatten has been alerted once.
        self._lock = asyncio.Lock()

    def _quote_mid(self, book: Book) -> Decimal | None:
        if self.config.reference_source == "hyperliquid":
            if self.context.quote_center is None:
                raise RiskViolation("reference_unavailable")
            return self.context.quote_center(book)
        return book.mid

    def quotes(self, book: Book, account: Account) -> tuple[OrderRequest, ...]:
        if not valid_book(book, self.context.symbol):
            return ()
        mid = self._quote_mid(book)
        assert mid is not None
        position, market_mid = account.positions.get(book.symbol, ZERO), mid
        bid_ratio, ask_ratio = inventory_ratios(
            position, self.config, equity=account.equity, mid=mid
        )
        if self.config.inventory_price_skew_bps:
            # Size skew alone stops at Glyde's minimum order; moving both quotes away from the
            # side growing the position keeps a short's ask out of a rally's reach (1 Dec 2026).
            distance = inventory_distance(position, self.config, equity=account.equity, mid=mid)
            if distance is not None:
                shift = max(-ONE, min(ONE, distance)) * self.config.inventory_price_skew_bps
                mid = mid * (ONE + shift / Decimal(10000))
        orders: list[OrderRequest] = []
        reasons: dict[str, str] = {}
        for level in range(self.config.order_levels):
            amount = self.config.order_amount + self.config.order_level_amount * level
            for side, spread, ratio in (
                ("buy", self.config.bid_spread, bid_ratio),
                ("sell", self.config.ask_spread, ask_ratio),
            ):
                if self.config.ping_pong_enabled and self._ping_pong_side not in (None, side):
                    reasons.setdefault(side, "ping-pong waits for the other side")
                    continue
                if side == "buy" and self.config.price_ceiling is not None:
                    if mid >= self.config.price_ceiling:
                        reasons.setdefault(side, "price ceiling")
                        continue
                if side == "sell" and self.config.price_floor is not None:
                    if mid <= self.config.price_floor:
                        reasons.setdefault(side, "price floor")
                        continue
                distance = max(
                    spread + level * self.config.order_level_spread,
                    self.config.minimum_spread,
                )
                price = mid * (ONE - distance if side == "buy" else ONE + distance)
                # The price skew may not bring a quote inside minimum_spread of the real mid.
                if side == "buy":
                    price = min(price, market_mid * (ONE - self.config.minimum_spread))
                else:
                    price = max(price, market_mid * (ONE + self.config.minimum_spread))
                if self.config.reference_source == "hyperliquid":
                    # An external centre can sit through Glyde's book in a fast move; hold the
                    # quote a tick inside it instead of dropping the side (GLYDE-438).
                    tick = self.context.price_tick
                    if side == "buy":
                        price = min(price, book.asks[0].price - tick)
                    else:
                        price = max(price, book.bids[0].price + tick)
                quantity = amount * ratio
                if quantity <= ZERO:
                    reasons.setdefault(side, "size skew at its limit")
                    continue
                # Neither skew nor a price drop takes a level under Glyde's minimum (30 Nov 20:46,
                # 7 Dec 07:44); the cap below is the only limit on lifting it.
                quantity = lifted_to_minimum(
                    self.context, side, price, quantity, margin=MINIMUM_MARGIN
                )
                fitting = capped_to_order_notional(self.context, side, price, quantity, book)
                order = quantized_order(self.context, side, price, fitting)
                if order is None and quantized_order(self.context, side, price, quantity):
                    reasons.setdefault(
                        side, "max_order_notional is below Glyde's minimum order value"
                    )
                    continue
                if order is not None:
                    order = self._behind_fence(order)
                if order is None:
                    reasons.setdefault(side, "below Glyde's minimum order value")
                    continue
                orders.append(order)
        quoted = {order.side for order in orders}
        self.unquoted = {side: why for side, why in reasons.items() if side not in quoted}
        return tuple(orders)

    def _report_unquoted(self) -> None:
        """Say once per gap why a side of the book has no resting quote."""
        resting = {order.side for order in self._active.values()}
        for side, name in (("buy", "bid"), ("sell", "ask")):
            reason = None if side in resting else self.unquoted.get(side)
            if reason is None:
                self._reported.pop(side, None)
            elif self._reported.get(side) != reason:
                self._reported[side] = reason
                if self.context.report is not None:
                    self.context.report(f"{self.context.symbol}: no {name} quoted: {reason}")

    def _fence(self, side: str, price: Decimal) -> None:
        fence = self._fences.get(side)
        if fence is None or (price < fence if side == "buy" else price > fence):
            self._fences[side] = price

    def _behind_fence(self, order: OrderRequest) -> OrderRequest | None:
        """Keep a post-only quote a tick behind its side's fence.

        The book a quote is priced from can never show the cross: the fence is venue evidence.
        """
        fence = self._fences.get(order.side)
        if fence is None:
            return order
        tick = self.context.price_tick
        # Never further than this from the target: refusals that are not crosses (a price band)
        # would otherwise walk the quote away from the market for good (30 Nov 16:54).
        spread = self.config.bid_spread if order.side == "buy" else self.config.ask_spread
        reach = max(order.price * spread * REFUSED_STEP_MAX_SPREADS, tick)
        if order.side == "buy" and order.price >= fence:
            price = max(fence - tick, order.price - reach)
        elif order.side == "sell" and order.price <= fence:
            price = min(fence + tick, order.price + reach)
        else:
            return order
        # A lower bid can fall under the minimum its admitted size met at the target.
        quantity = lifted_to_minimum(self.context, order.side, price, order.quantity)
        return quantized_order(self.context, order.side, price, quantity)

    async def on_book(self, book: Book) -> None:
        if book.symbol != self.context.symbol:
            return
        if (
            type(book.timestamp_ms) is not int
            or book.timestamp_ms < 0
            or not math.isfinite(book.received_at)
        ):
            self.book = None
            return
        if self._book_cut is not None and (
            book.timestamp_ms < self._book_cut[0] or book.received_at < self._book_cut[1]
        ):
            return
        self._book_cut = book.timestamp_ms, book.received_at
        self.book = book if valid_book(book, self.context.symbol) else None

    async def on_fill(self, fill: Fill) -> None:
        if fill.symbol == self.context.symbol:
            if self.config.ping_pong_enabled or self.config.filled_order_delay > 0:
                order = self._active.get(fill.order_id)
                if order is None:
                    return
                if (
                    fill.side != order.side
                    or fill.client_order_id not in (None, order.client_order_id)
                    or not isinstance(fill.trade_id, str)
                    or not 1 <= len(fill.trade_id) <= 128
                    or not isinstance(fill.quantity, Decimal)
                    or not fill.quantity.is_finite()
                    or not ZERO < fill.quantity <= order.quantity
                    or not isinstance(fill.price, Decimal)
                    or not fill.price.is_finite()
                    or fill.price <= ZERO
                    or (fill.side == "buy" and fill.price > order.price)
                    or (fill.side == "sell" and fill.price < order.price)
                ):
                    self.blocked = True
                    raise RiskViolation(
                        "ping_pong_fill_evidence"
                        if self.config.ping_pong_enabled
                        else "delayed_fill_evidence"
                    )
                identity = fill.order_id, fill.trade_id
                if identity in self._ping_fills:
                    return
                if len(self._ping_fills) >= 4096:
                    self.blocked = True
                    raise RiskViolation("ping_pong_fill_budget")
                self._ping_fills.add(identity)
                if self.config.ping_pong_enabled:
                    self._ping_pong_side = "sell" if fill.side == "buy" else "buy"
                if self.config.filled_order_delay > 0:
                    self._quote_after = self.context.clock() + self.config.filled_order_delay
            # Fill callbacks trigger a fresh account read; they never release tracked orders.
            trade = fill.order_id, fill.trade_id
            if fill.order_id in self._active and trade not in self._filled_trades:
                self._filled_trades.add(trade)
                self._filled[fill.order_id] = self._filled.get(fill.order_id, ZERO) + fill.quantity
                if not self.config.ping_pong_enabled:
                    self._fence(fill.side, fill.price)
            self._fill_generation += 1
            self._needs_refresh = True

    def on_order_closed(self, order_id: str, status: str) -> None:
        """Glyde closed an order (cancelled, rejected or filled) the bot may still track."""
        # Applied on the tick: the bot's own cancel echoes here while it still awaits the receipt.
        if not self.blocked:
            self._venue_closed[order_id] = status

    def _apply_venue_closes(self) -> None:
        closed, self._venue_closed = self._venue_closed, {}
        for oid, status in closed.items():
            order = self._active.pop(oid, None)
            if order is None:
                continue
            applied = self._filled.get(oid, ZERO) >= order.quantity
            self._placed_at.pop(oid, None)
            self._forget_fills(oid)
            self._needs_refresh = True
            if not applied and self.context.report is not None:
                name = "bid" if order.side == "buy" else "ask"
                self.context.report(
                    f"{self.context.symbol}: {name} closed on Glyde ({status}); re-quoting"
                )
        self._active_since = min(self._placed_at.values(), default=None)

    def _must_replace(self, book: Book) -> bool:
        mid = self._quote_mid(book)
        if mid is None:
            return True
        return any(self._order_must_go(order, mid) for order in self._active.values())

    def _order_must_go(self, order: OrderRequest, mid: Decimal) -> bool:
        spread = (mid - order.price if order.side == "buy" else order.price - mid) / mid
        if spread < self.config.minimum_spread:
            return True
        if order.side == "buy" and self.config.price_ceiling is not None:
            if mid >= self.config.price_ceiling:
                return True
        if order.side == "sell" and self.config.price_floor is not None:
            if mid <= self.config.price_floor:
                return True
        return False

    def _age_expired(self, now: float) -> bool:
        return (
            self._active_since is not None and now - self._active_since >= self.config.max_order_age
        )

    def _within_tolerance(self, desired: tuple[OrderRequest, ...]) -> bool:
        tolerance = self.config.price_refresh_tolerance
        if tolerance is None or len(desired) != len(self._active):
            return False

        def key(order: OrderRequest) -> tuple[str, str, Decimal, Decimal]:
            return order.symbol, order.side, order.price, order.quantity

        for old, new in zip(
            sorted(self._active.values(), key=key), sorted(desired, key=key), strict=True
        ):
            if (old.symbol, old.side, old.quantity, old.reduce_only, old.time_in_force) != (
                new.symbol,
                new.side,
                new.quantity,
                new.reduce_only,
                new.time_in_force,
            ) or abs(new.price - old.price) * 100 > old.price * tolerance:
                return False
        return True

    async def _cancel_active(self) -> None:
        await self._cancel(list(self._active))
        self._ping_fills.clear()
        self._active_since = None

    async def _cancel(self, order_ids: list[str]) -> None:
        requests = [CancelRequest(self.context.symbol, order_id=oid) for oid in order_ids]
        if not requests:
            return
        self._record_actions(len(requests))
        results = await self.context.client.cancel_orders(requests)
        if len(results) != len(requests):
            raise RuntimeError("cancellation outcome unavailable")
        for request, result in zip(requests, results, strict=True):
            if result.status not in ("cancelled", "already_closed"):
                raise RuntimeError("cancellation not confirmed")
            if result.order_id not in (None, request.order_id):
                raise RuntimeError("cancellation identity mismatch")
            assert request.order_id is not None
            if result.client_order_id not in (
                None,
                self._active[request.order_id].client_order_id,
            ):
                raise RuntimeError("cancellation identity mismatch")
        for oid in order_ids:
            self._active.pop(oid, None)
            self._placed_at.pop(oid, None)
            self._forget_fills(oid)

    def _record_actions(self, count: int) -> None:
        self._action_times.extend([self.context.clock()] * count)
        self._last_action_at = self.context.clock()

    def quiet_orders(self, now: float, quiet_seconds: float) -> dict[str, float]:
        """Tracked orders and when each was placed, once nothing was sent for quiet_seconds."""
        if now - self._last_action_at < quiet_seconds:
            return {}
        return dict(self._placed_at)

    def _action_budget(self) -> float:
        """Order entries this refresh may still send under max_quote_actions_per_minute."""
        cap = self.config.max_quote_actions_per_minute
        now = self.context.clock()
        self._action_times = [t for t in self._action_times if now - t < 60]
        return math.inf if cap is None else cap - len(self._action_times)

    def _throttle(self, error: RateLimited) -> None:
        """Back off after a rate or budget refusal, keeping resting quotes as they are."""
        self._rate_backoff = min(max(self._rate_backoff * 2, RATE_BACKOFF_SECONDS), 300.0)
        self._throttled_until = self.context.clock() + max(self._rate_backoff, error.retry_after)

    async def on_tick(self, now: float | None = None) -> None:
        async with self._lock:
            if self.blocked:
                return
            now = self.context.clock() if now is None else now
            if not math.isfinite(now) or now < self._last_tick:
                raise ValueError("tick time must be finite and monotonic")
            self._apply_venue_closes()
            self._last_tick = now
            clock_start = self.context.clock()
            book = self.book
            if self._in_fast_market(book):
                try:
                    if (
                        self._active
                        and not self._in_hourly_quiet()
                        and self.context.clock() >= self._throttled_until
                    ):
                        await self._cancel_active()
                    await self._flatten(book)
                except RateLimited as error:
                    self._throttle(error)
                except BaseException:
                    self.blocked = True
                    raise
                return
            if book is not None and (
                self.config.price_floor is not None or self.config.price_ceiling is not None
            ):
                mid = self._quote_mid(book)
                assert mid is not None
                band = (
                    self.config.price_floor is not None and mid <= self.config.price_floor,
                    self.config.price_ceiling is not None and mid >= self.config.price_ceiling,
                )
                if self._last_band is not None and band != self._last_band:
                    self._needs_refresh = True
                self._last_band = band
            due = (
                self._last_refresh is None
                or now - self._last_refresh >= self.config.order_refresh_time
            )
            if (
                book is not None
                and not due
                and not self._needs_refresh
                and not self._age_expired(now)
                and not self._must_replace(book)
            ):
                return
            try:
                if self._in_hourly_quiet():
                    return
                if self.context.clock() < self._throttled_until:
                    return
                if self.context.clock() < self._quote_after:
                    await self._cancel_active()
                    return
                self._retry_refused = False
                if self.config.quote_refresh == "changed_levels":
                    await self._refresh_changed_levels(now)
                    return
                if (
                    book is not None
                    and self._active
                    and self.config.price_refresh_tolerance is not None
                    and not self._needs_refresh
                    and not self._age_expired(now)
                    and not self._must_replace(book)
                ):
                    account = await self.context.client.account()
                    if self.blocked:
                        return
                    elapsed = self.context.clock() - clock_start
                    if not math.isfinite(elapsed) or elapsed < 0:
                        raise ValueError("clock must be finite and monotonic")
                    book = self.book
                    if (
                        book is not None
                        and not self._needs_refresh
                        and not self._age_expired(now + elapsed)
                        and not self._must_replace(book)
                        and self._within_tolerance(self.quotes(book, account))
                    ):
                        self._last_refresh = now
                        return
                if self._action_budget() < 2 * len(self._active):
                    # Cancelling every quote would leave no budget to re-place them, emptying the
                    # book until the minute frees: replace them in pairs that fit instead.
                    await self._refresh_changed_levels(now)
                    return
                await self._cancel_active()
                if self.blocked:
                    return
                account = await self.context.client.account()
                if self.blocked:
                    return
                if self.context.clock() < self._quote_after:
                    return
                # Cancellation/account awaits may have received a newer book or fills.
                book = self.book
                if book is None:
                    return
                generation = self._fill_generation
                targets = list(self.quotes(book, account))
                budget = max(int(min(self._action_budget(), len(targets))), 0)
                await self._place(targets[:budget], now, generation)
            except RateLimited as error:
                self._throttle(error)
            except BaseException:
                self.blocked = True
                raise
            finally:
                if not self.blocked:
                    self._report_unquoted()

    def fast_market_threshold_bps(self) -> Decimal:
        """The pause threshold, never under the nearest quote's distance from the centre: a
        smaller move cannot reach the quotes (7 Dec: 25 bp against 40 bp quotes paused 60%)."""
        configured = self.config.fast_market_pause_bps
        if configured == ZERO:
            return ZERO
        nearest = max(
            self.config.minimum_spread, min(self.config.bid_spread, self.config.ask_spread)
        )
        return max(configured, nearest * 10000)

    def _in_fast_market(self, book: Book | None) -> bool:
        """Whether the quote centre moves too fast to quote; says so once on each change."""
        threshold = self.fast_market_threshold_bps()
        if threshold == ZERO or book is None:
            return self._fast_market
        try:
            mid = self._quote_mid(book)
        except RiskViolation:
            return self._fast_market  # An unusable reference is the refresh path's to report.
        assert mid is not None
        now = self.context.clock()
        self._mids.append((now, mid))
        while now - self._mids[0][0] > self.config.fast_market_window_seconds:
            self._mids.popleft()
        low = min(sample for _, sample in self._mids)
        move = (max(sample for _, sample in self._mids) - low) / low * 10000
        say = self.context.report or (lambda line: None)
        if move > threshold:
            self._calm_since = None
            if not self._fast_market:
                self._fast_market = True
                self._paused_at, self._flattens, self._flatten_done = now, 0, False
                self._flatten_alerted = False
                window = self.config.fast_market_window_seconds
                say(
                    f"{self.context.symbol}: fast market ({move:.0f} bp in {window:g} s);"
                    " quotes pulled"
                )
                # The pull line stands for both sides' "no quote" lines until quoting resumes.
                self.unquoted = {"buy": "fast market pause", "sell": "fast market pause"}
                self._reported = dict(self.unquoted)
        elif self._fast_market:
            self._calm_since = now if self._calm_since is None else self._calm_since
            calm = self.config.fast_market_calm_seconds
            if now - self._calm_since >= calm:
                self._fast_market, self._calm_since = False, None
                self._needs_refresh = True
                say(f"{self.context.symbol}: market calm for {calm:g} s; quoting resumed")
        return self._fast_market

    def inherit_pause(self, previous: object) -> None:
        """Take over a retired strategy's fast-market pause and its flatten count.

        3 Dec 08:39: a reconnect rebuilt the strategy mid-pause and it quoted into the move.
        """
        if not isinstance(previous, PureMarketMakingStrategy):
            return
        self._mids = deque(previous._mids)
        self._fast_market, self._calm_since = previous._fast_market, previous._calm_since
        self._paused_at, self._flattens = previous._paused_at, previous._flattens
        self._flatten_done = previous._flatten_done
        self._flatten_alerted = previous._flatten_alerted
        if self._fast_market:
            self.unquoted, self._reported = dict(previous.unquoted), dict(previous._reported)

    async def _flatten(self, book: Book | None) -> None:
        """Send this pause's next reduce-only IOC toward the inventory target, if one is due."""
        threshold = self.config.fast_market_flatten_threshold
        now = self.context.clock()
        if (
            threshold == ZERO
            or self._flatten_done
            or self._flattens >= FLATTENS_PER_PAUSE
            or (self._flattens and now - self._paused_at < FLATTEN_RETRY_SECONDS)
            or book is None
            or self._active  # Quotes go first: their cancel waits on quiet time or a throttle.
            or self._in_hourly_quiet()
            or now < self._throttled_until
            or self._action_budget() < 1
        ):
            return
        account = await self.context.client.account()
        if self.blocked:
            return
        position = account.positions.get(self.context.symbol, ZERO)
        target = self._inventory_target(account, book)
        excess = None if target is None else position - target
        if excess is None or abs(excess) <= threshold:
            self._flatten_done = excess is not None
            return
        self._flatten_done = True  # A skip ends this pause's flattening.
        side = "sell" if excess > ZERO else "buy"
        held = position if side == "sell" else -position
        top, unpriced = self._flatten_top(book)
        quantity = min(abs(excess), held)
        order = None
        cap_bps = self.config.fast_market_flatten_bps
        if top is not None and top[2] > ExternalReference.pause_after_seconds:
            cap_bps += (FLATTEN_BPS_PER_SECOND_OF_AGE * Decimal(str(top[2]))).quantize(ONE)
        cap = cap_bps / Decimal(10000)
        if held <= ZERO:
            state = "flat" if position == ZERO else "opposite"
            skip = f"a reduce-only {side} cannot move a {state} position toward its target"
        elif top is None:
            # Retried on the next tick: a fresher Hyperliquid book may arrive within the pause.
            self._flatten_done = False
            if not self._flatten_alerted:
                self._flatten_alerted = True
                self._say_flatten(
                    f"ALERT: cannot price a {side} of {plain(quantity)} ({unpriced});"
                    " the position is not being reduced"
                )
            return
        else:
            limit = top[0] * (ONE - cap) if side == "sell" else top[1] * (ONE + cap)
            if self.context.max_order_notional is not None:
                # Priced as the risk guard prices it: the higher of the limit and Glyde's ask.
                fits = self.context.max_order_notional / max(limit, book.asks[0].price)
                quantity = min(quantity, fits)
            order = quantized_order(self.context, side, limit, quantity)
            skip = f"{side} {plain(quantity)} is below Glyde's minimum order value"
        if order is None:
            self._say_flatten(f"skipped: {skip}")
            return
        order = replace(
            order, client_order_id=bot_client_order_id(), reduce_only=True, time_in_force="Ioc"
        )
        self._flatten_done = False
        self._record_actions(1)
        results = await self.context.client.place_orders([order])
        self._flattens += 1
        if len(results) != 1 or results[0].client_order_id not in (None, order.client_order_id):
            raise RuntimeError("order outcome unknown")
        result = results[0]
        if result.status == "filled":
            # Its fill reaches on_fill like any other; the position is read fresh each time.
            outcome = f"filled {plain(result.filled_quantity)} @ {plain(result.average_price)}"
        elif result.status == "rejected" and (
            result.code == "IOC_NO_MATCH" or _IOC_UNFILLED.search(result.error or "")
        ):
            outcome = "unfilled (IOC cancelled)"
        elif result.status == "rejected":
            outcome = f"refused: {result.error or 'no reason given'}"
        else:
            raise RuntimeError("order outcome unknown")  # An IOC never rests.
        aged = (
            f" (Hyperliquid book {top[2]:.1f} s old, cap {plain(cap_bps)} bp)"
            if top is not None and top[2] > ExternalReference.pause_after_seconds
            else ""
        )
        mark = "≥" if side == "sell" else "≤"  # A sell's limit is its floor, a buy's its ceiling.
        self._say_flatten(
            f"{self._flattens}/{FLATTENS_PER_PAUSE}: {side} {plain(order.quantity)}"
            f" @ {mark}{plain(order.price)} IOC reduce-only{aged}; {outcome}"
        )

    def _say_flatten(self, text: str) -> None:
        if self.context.report is not None:
            self.context.report(f"{self.context.symbol}: fast market flatten {text}")

    def _inventory_target(self, account: Account, book: Book) -> Decimal | None:
        if self.config.inventory_target_base_ratio is None:
            return self.config.inventory_target_position
        mid = book.mid
        if mid is None or account.equity is None or account.equity <= ZERO:
            return None
        return account.equity * self.config.inventory_target_base_ratio / mid

    def _flatten_top(self, book: Book) -> tuple[tuple[Decimal, Decimal, float] | None, str]:
        """The best bid, ask and age of the book the quote centre comes from, or why not."""
        if self.config.reference_source != "hyperliquid":
            return (book.bids[0].price, book.asks[0].price, 0.0), ""
        if self.context.quote_top is None:
            return None, "no Hyperliquid reference"
        try:
            return self.context.quote_top(book), ""
        except RiskViolation as error:
            return None, getattr(error, "detail", None) or str(error)

    def _in_hourly_quiet(self) -> bool:
        into_hour = wall_time() % 3600
        return (
            into_hour < self.config.quiet_after_hour_seconds
            or 3600 - into_hour <= self.config.quiet_before_hour_seconds
        )

    def _forget_fills(self, oid: str) -> None:
        self._filled.pop(oid, None)
        self._filled_trades = {row for row in self._filled_trades if row[0] != oid}

    def _release_filled(self) -> None:
        """A fully filled order rests no longer: release it without spending a cancel on it."""
        for oid, filled in list(self._filled.items()):
            order = self._active.get(oid)
            if order is not None and filled >= order.quantity:
                del self._active[oid]
                self._placed_at.pop(oid, None)
                self._forget_fills(oid)

    async def _refresh_changed_levels(self, now: float) -> None:
        """Keep quotes still close to their target level; cancel and place only the rest."""
        account = await self.context.client.account()
        if self.blocked:
            return
        book = self.book
        if book is None:
            return
        mid = self._quote_mid(book)
        assert mid is not None
        generation = self._fill_generation
        wanted = list(self.quotes(book, account))
        tolerance = self.config.price_refresh_tolerance
        cap = self.config.max_quote_actions_per_minute
        # Under a cap, re-prices use only its upper half; the rest refills levels fills empty.
        reserve = 0 if cap is None else cap // 2
        self._release_filled()
        stale, must_go = [], set()
        for oid, order in self._active.items():
            match = None
            age = now - self._placed_at.get(oid, now)
            if oid in self._filled or age >= self.config.max_order_age:
                must_go.add(oid)  # Partly filled or too old: it goes whatever the budget.
            elif self._order_must_go(order, mid):
                must_go.add(oid)
            else:
                match = next(
                    (
                        target
                        for target in wanted
                        if (target.side, target.quantity) == (order.side, order.quantity)
                        and (
                            target.price == order.price
                            if tolerance is None
                            else abs(target.price - order.price) * 100 <= order.price * tolerance
                        )
                    ),
                    None,
                )
            if match is None:
                stale.append(oid)
            else:
                wanted.remove(match)
        # An empty level (its quote filled or was pulled) is placed first: a side of the book
        # left empty costs more than a resting quote's stale price. Alo never self-crosses.
        replacing = Counter(self._active[oid].side for oid in stale)
        empty = []
        for target in wanted:
            if replacing[target.side] > 0:
                replacing[target.side] -= 1
            else:
                empty.append(target)
        if empty:
            first = empty[: max(int(min(self._action_budget(), len(empty))), 0)]
            await self._place(first, now, generation)
            if self.blocked:
                return
            for target in first:
                wanted.remove(target)
        budget = self._action_budget()
        if len(stale) + len(wanted) > budget - reserve:
            # Short of budget, quotes that must go are cancelled now; a quote that is only
            # re-priced is replaced only while its cancel and replacement fit beside the reserve.
            must = [oid for oid in stale if oid in must_go]
            repriced = [oid for oid in stale if oid not in must_go]
            fits = max(int((budget - reserve - 2 * len(must)) // 2), 0)
            keep = repriced[fits:]
            stale = must + repriced[:fits]
            if keep:
                kept = Counter(self._active[oid].side for oid in keep)
                remaining = []
                for target in reversed(wanted):
                    if kept[target.side] > 0:
                        kept[target.side] -= 1
                    else:
                        remaining.append(target)
                wanted = remaining[::-1]
        if len(stale) > budget:
            # Cancels come first; place nothing until every moved quote is gone.
            await self._cancel(stale[: max(int(budget), 0)])
            self._wait_for_action_budget()
            return
        await self._cancel(stale)
        if self.blocked:
            return
        placeable = max(int(min(self._action_budget(), len(wanted))), 0)
        for target in wanted[placeable:]:
            self.unquoted.setdefault(target.side, "quote action budget for this minute is spent")
        await self._place(wanted[:placeable], now, generation)

    def _wait_for_action_budget(self) -> None:
        if self._action_times:
            self._throttled_until = max(self._throttled_until, self._action_times[0] + 60)

    async def _place(self, targets: list[OrderRequest], now: float, generation: int) -> None:
        if targets and self._in_hourly_quiet():
            # A refresh's awaits ran into the quiet window: place once it ends.
            self._needs_refresh = True
            return
        orders = [
            OrderRequest(
                order.symbol,
                order.side,
                order.quantity,
                order.price,
                client_order_id=bot_client_order_id(),
                time_in_force="Alo",
            )
            for order in targets
        ]
        if orders:
            self._record_actions(len(orders))
            results = await self.context.client.place_orders(orders)
            if len(results) != len(orders):
                raise RuntimeError("order outcome unavailable")
        else:
            results = []
        immediate_fill = refused = crossed = transient = pool_refreshing = False
        for order, result in zip(orders, results, strict=True):
            if result.client_order_id not in (None, order.client_order_id):
                raise RuntimeError("order identity mismatch")
            if result.status == "resting" and result.order_id:
                if result.order_id in self._active:
                    raise RuntimeError("duplicate resting order identity")
                self._active[result.order_id] = order
                self._placed_at[result.order_id] = now
                self._fences.pop(order.side, None)
            elif result.status == "filled":
                if self.config.ping_pong_enabled:
                    raise RiskViolation("ping_pong_fill_evidence")
                immediate_fill = True
                if self.config.filled_order_delay > 0:
                    self._quote_after = self.context.clock() + self.config.filled_order_delay
            elif result.status == "rejected":
                if result.error == "max_position":
                    reason = "max_position risk cap"
                    self.unquoted[order.side] = (
                        f"{reason} ({result.detail})" if result.detail else reason
                    )
                # The venue refused it (not the risk guard). Only a cross means its book is
                # ahead of ours, often by more than a tick: each retry steps back a quote
                # spread, doubling. Re-pricing can't clear any other refusal; it backs off.
                if (result.error or "").startswith("order refused"):
                    self._retry_refused = refused = True
                    if not would_cross(result):
                        transient = transient or retry_shortly(result.code)
                        pool_refreshing = pool_refreshing or result.code == "POOL_REFRESHING"
                        continue
                    crossed = True
                    spread = (
                        self.config.bid_spread if order.side == "buy" else self.config.ask_spread
                    )
                    step = max(
                        order.price
                        * spread
                        * min(2**self._refused_streak, REFUSED_STEP_MAX_SPREADS),
                        self.context.price_tick,
                    )
                    self._fence(
                        order.side,
                        order.price - step if order.side == "buy" else order.price + step,
                    )
            else:
                raise RuntimeError("order outcome unknown")
        self._active_since = min(self._placed_at.values(), default=None)
        self._last_refresh = now
        self._needs_refresh = (
            self._retry_refused or immediate_fill or generation != self._fill_generation
        )
        if refused:
            self._refused_streak += 1
            if pool_refreshing:
                ceiling = POOL_REFRESH_RETRY_MAX_SECONDS
            elif crossed or transient:
                ceiling = REFUSED_RETRY_MAX_SECONDS
            else:
                ceiling = float(self.config.order_refresh_time)
            delay = min(
                REFUSED_RETRY_SECONDS * 2 ** (self._refused_streak - 1),
                ceiling,
                self.config.order_refresh_time,
            )
            self._throttled_until = max(self._throttled_until, self.context.clock() + delay)
        elif orders and not self._retry_refused:
            self._refused_streak = 0
        self._rate_backoff = 0.0

    async def stop(self) -> None:
        self.blocked = True
        async with self._lock:
            await self.context.client.cancel_all(self.context.symbol)
            self._active.clear()
            self._filled.clear()
            self._filled_trades.clear()
            self._fences.clear()
            self._placed_at.clear()
            self._ping_fills.clear()
            self._venue_closed.clear()
            self._active_since = None
