"""Public market checks and a short-lived receipt bound to the effective configuration."""

from __future__ import annotations

import asyncio
import hashlib
import json
import os
import re
import tempfile
import time
from collections.abc import Awaitable, Callable
from dataclasses import asdict
from decimal import ROUND_CEILING, ROUND_FLOOR, Decimal, DecimalException
from pathlib import Path

from .client import OneApiClient, OneApiError
from .config import Config
from .models import Book, OpenOrder, is_bot_order
from .order_rules import order_rules
from .risk import RiskLimits
from .strategies.factory import validate_strategy_config
from .strategies.grid import GridConfig
from .strategies.plugin import PluginDefinition
from .strategies.pure_market_making import MINIMUM_MARGIN, PureMarketMakingConfig
from .transport import ClientFactory, JsonObject

RECEIPT_SECONDS = 300
CHECK_VERSION = 2


class MarketPreflightRequired(ValueError):
    """No recent successful public check exists for this exact effective configuration."""


def config_hash(config: Config) -> str:
    def encode(value: object) -> str:
        if isinstance(value, Decimal):
            return str(value)
        raise TypeError("configuration is not serializable")

    data = json.dumps(
        {"checks": CHECK_VERSION, "config": asdict(config)},
        default=encode,
        sort_keys=True,
        separators=(",", ":"),
        allow_nan=False,
    )
    return hashlib.sha256(data.encode()).hexdigest()


def _receipt_path(config: Config, directory: Path) -> Path:
    return directory / f"preflight-{config_hash(config)}.json"


def require_preflight(config: Config, directory: Path) -> None:
    try:
        path = _receipt_path(config, directory)
        if path.stat().st_size > 4096:
            raise ValueError
        record = json.loads(path.read_text())
        checked = record["checked_at"]
        if (
            record["config_hash"] != config_hash(config)
            or record["passed"] is not True
            or type(checked) not in (float, int)
            or not 0 <= time.time() - checked <= RECEIPT_SECONDS
        ):
            raise ValueError
    except (OSError, ValueError, TypeError, KeyError):
        raise MarketPreflightRequired(
            "Run glyde-mm preflight with this exact config; PASS expires after 5 minutes."
        ) from None


def _write_receipt(config: Config, directory: Path) -> None:
    directory.mkdir(mode=0o700, parents=True, exist_ok=True)
    temporary = None
    try:
        with tempfile.NamedTemporaryFile(mode="w", dir=directory, delete=False) as target:
            temporary = Path(target.name)
            json.dump(
                {"config_hash": config_hash(config), "passed": True, "checked_at": time.time()},
                target,
            )
            target.flush()
            os.fsync(target.fileno())
        os.replace(temporary, _receipt_path(config, directory))
    finally:
        if temporary is not None:
            temporary.unlink(missing_ok=True)


def _market_fixes(config: Config, market: JsonObject, book: Book) -> tuple[list[str], str, Decimal]:
    from .runner import _price_tick

    fixes = []
    symbol = config.symbol
    size = market.get("szDecimals")
    if type(size) is not int or not 0 <= size <= 6 or market.get("isDelisted", False):
        return (
            [f"{symbol}: public meta needs an active market and szDecimals in 0..6."],
            "",
            Decimal(0),
        )
    if (
        book.symbol != symbol
        or not book.bids
        or not book.asks
        or book.mid is None
        or not -1 <= time.time() - book.timestamp_ms / 1000 <= float(config.risk.stale_book_seconds)
    ):
        return [f"{symbol}: obtain a fresh two-sided public l2Book."], "", Decimal(0)
    try:
        rules = order_rules(market)
    except (ValueError, DecimalException) as error:
        return [f"{symbol}: {error}"], "", Decimal(0)
    step, tick = rules.quantity_step, _price_tick(book, size)
    policy = validate_strategy_config(config.strategy, config.strategy_config)
    if isinstance(policy, PluginDefinition):
        raise ValueError("built-in strategy required")
    if isinstance(policy, GridConfig):
        quantities = [policy.order_amount] * policy.levels
        spacing = (policy.upper_price - policy.lower_price) / (policy.levels - 1)
        bids = [policy.lower_price + spacing * i for i in range(policy.levels)]
        asks = list(bids)
        prices = [policy.upper_price] * policy.levels
    else:
        quantities = [
            policy.order_amount + policy.order_level_amount * i for i in range(policy.order_levels)
        ]
        # Public preflight checks nominal unskewed prices, not a future private/model state.
        bids = [
            book.mid
            * (
                1
                - max(
                    policy.minimum_spread,
                    getattr(policy, "bid_spread", policy.minimum_spread)
                    + policy.order_level_spread * i,
                )
            )
            for i in range(len(quantities))
        ]
        asks = [
            book.mid
            * (
                1
                + max(
                    policy.minimum_spread,
                    getattr(policy, "ask_spread", policy.minimum_spread)
                    + policy.order_level_spread * i,
                )
            )
            for i in range(len(quantities))
        ]
        prices = [max(book.asks[0].price, price) for price in asks]
        if isinstance(policy, PureMarketMakingConfig) and policy.inventory_skew_enabled:
            quantities = [q * 2 for q in quantities]
    nominal_quantities = [
        policy.order_amount
        + (0 if isinstance(policy, GridConfig) else policy.order_level_amount) * i
        for i in range(len(quantities))
    ]
    sized = []
    cap = config.risk.max_order_notional
    lifts = isinstance(policy, PureMarketMakingConfig)
    for i, (quantity, bid, ask) in enumerate(zip(nominal_quantities, bids, asks, strict=True), 1):
        if quantity % step != 0:
            fixes.append(f"{symbol}: level {i} quantity must be a multiple of {step:f} base.")
        for side, price, rounding in (("bid", bid, ROUND_FLOOR), ("ask", ask, ROUND_CEILING)):
            rounded = (price / tick).to_integral_value(rounding=rounding) * tick
            if not rules.valid_price(rounded):
                fixes.append(
                    f"{symbol}: level {i} {side} price violates native priceTick/decimal/"
                    "significant-figure rules; adjust quote settings."
                )
            if quantity * rounded < rules.minimum_notional and not lifts:
                fixes.append(
                    f"{symbol}: level {i} {side} notional {quantity * rounded:f} is below "
                    f"minimumNotionalUsd {rules.minimum_notional:f}; increase order_amount "
                    "within your risk caps."
                )
        lowest = (bid / tick).to_integral_value(rounding=ROUND_FLOOR) * tick
        if lifts and lowest > 0 and quantity * lowest < rules.minimum_notional:
            # Quotes lift to the minimum plus a margin at the live book, judged at the lower bid.
            floor = rules.minimum_notional * (1 + MINIMUM_MARGIN)
            lifted = (floor / lowest / step).to_integral_value(rounding=ROUND_CEILING) * step
            top = max(book.asks[0].price, (ask / tick).to_integral_value(ROUND_CEILING) * tick)
            if lifted * top > cap:
                fixes.append(
                    f"{symbol}: max_order_notional {cap:f} is below minimumNotionalUsd "
                    f"{rules.minimum_notional:f} at the current book; raise it within your risk "
                    "limits."
                )
            sized.append(
                f"level {i} sized up to {lifted:f} to meet minimumNotionalUsd "
                f"{rules.minimum_notional:f}"
            )
    base = policy.order_amount
    if base % step != 0:
        fixes.append(f"{symbol}: order_amount must be a multiple of {step:f} base.")
    total = Decimal(0)
    notional = Decimal(0)
    for i, (quantity, price, bid) in enumerate(zip(quantities, prices, bids, strict=True), 1):
        reference = max(
            book.asks[0].price, (price / tick).to_integral_value(rounding=ROUND_CEILING) * tick
        )
        cost = quantity * reference
        if cost > cap and isinstance(policy, PureMarketMakingConfig):
            # Quotes shrink to fit the cap at the live book, so a price rise is not a refusal.
            quantity = (cap / reference / step).to_integral_value(rounding=ROUND_FLOOR) * step
            cost = quantity * reference
            lowest = (bid / tick).to_integral_value(rounding=ROUND_FLOOR) * tick
            if quantity * lowest < rules.minimum_notional:
                fixes.append(
                    f"{symbol}: max_order_notional {cap:f} is below minimumNotionalUsd "
                    f"{rules.minimum_notional:f} at the current book; raise it within your risk "
                    "limits."
                )
            sized.append(f"level {i} sized to {quantity:f} to fit max_order_notional {cap:f}")
        elif cost > cap:
            fixes.append(
                f"{symbol}: reduce level {i} quantity; {cost:f} exceeds max_order_notional "
                f"{cap:f} at the current book."
            )
        total += quantity
        notional += cost
    if total > config.risk.max_position:
        fixes.append(
            f"{symbol}: reduce order_amount/levels; one-sided quantity {total:f} exceeds "
            f"max_position {config.risk.max_position:f} (including possible size skew)."
        )
    details = (
        f"{symbol}: quantity_step={step:f}, minimum_notional_usd={rules.minimum_notional:f}, "
        f"tick={rules.price_tick:f}, one_side={total:f} (nominal current-book check)"
    )
    if sized:
        details += "; " + "; ".join(sized)
    return fixes, details, notional


# The app's minimum deposit (native USDC on Arbitrum), read from Glyde's deposit routes, 1 Dec.
UNFUNDED = (
    "Your Glyde account has no funds. Deposit at least 5 USDC (native USDC on Arbitrum, the "
    "app's minimum) before going live; docs/founders.md shows each preset's resting size."
)


# A live start waits this long for READY before refusing: a start that lands in a short outage
# would otherwise exit at once, and repeated exits exhaust systemd's start limit (9 Dec 14:25).
# It stays under systemd's default 90 s start timeout.
READY_WAIT_SECONDS = 60.0
READY_POLL_SECONDS = 2.0


async def _ready_within(
    health: Callable[[], Awaitable[tuple[str, str | None] | None]],
    wait: float,
    poll: float,
    report: Callable[[str], object],
) -> list[str]:
    """not_ready's fix, after waiting up to `wait` seconds for Glyde to report READY."""
    deadline = time.monotonic() + wait
    fix = not_ready(await health())
    if fix and wait > 0:
        report(f"Glyde is not ready; waiting for Glyde to report READY (up to {wait:g} s)")
    while fix and time.monotonic() < deadline:
        await asyncio.sleep(poll)
        fix = not_ready(await health())
    return fix


def not_ready(health: tuple[str, str | None] | None) -> list[str]:
    """The fix for a live start while Glyde's engine is not ready, if it is not."""
    if health is None:
        return [
            "Glyde's health could not be read, so trading readiness is unknown. Check "
            "api.glyde.trade/v1/health and start again once it reports READY."
        ]
    state, reason = health
    if state == "READY":
        return []
    shown = f"{state} ({reason})" if reason else state
    return [
        f"Glyde is not ready for trading: health reports {shown}. Start again once "
        "api.glyde.trade/v1/health reports READY; the bot sweeps its resting orders at startup."
    ]


def leverage_caps(markets: list[tuple[Config, Book]], equity: Decimal) -> list[str]:
    """Each market whose max_position max_leverage x equity cuts at the current mid (gmm#261)."""
    lines = []
    for selected, book in markets:
        if book.mid is None or book.mid <= 0:
            continue
        cap = selected.risk.max_leverage * equity / book.mid
        if cap < selected.risk.max_position:
            shown = cap.quantize(Decimal("0.00000001"), rounding=ROUND_FLOOR).normalize()
            lines.append(
                f"{selected.symbol}: max_position capped to {shown:f} by max_leverage "
                f"{selected.risk.max_leverage.normalize():f} at equity {equity.normalize():f}"
            )
    return lines


def foreign_orders(markets: list[tuple[Config, Book]], orders: list[OpenOrder]) -> list[str]:
    """Other clients' resting orders on the account, which count toward the cap (gmm#265)."""
    lines = []
    for selected, _ in markets:
        count = {"buy": 0, "sell": 0}
        size = {"buy": Decimal(0), "sell": Decimal(0)}
        for order in orders:
            if order.symbol == selected.symbol and not is_bot_order(order.client_order_id):
                count[order.side] += 1
                size[order.side] += order.quantity
        if count["buy"] or count["sell"]:
            lines.append(
                f"{selected.symbol}: other clients' resting orders count toward the position "
                f"cap: {count['buy']} buys {size['buy'].normalize():f}, "
                f"{count['sell']} sells {size['sell'].normalize():f}"
            )
    return lines


def loss_stop_warnings(config: Config, equity: Decimal) -> list[str]:
    """A daily-loss stop too large for the account to reach before a liquidation (gmm#261)."""
    loss = config.risk.max_daily_loss
    if 2 * loss <= equity:
        return []
    return [
        f"max_daily_loss {loss.normalize():f} is over half the account equity "
        f"{equity.normalize():f}: the daily-loss stop may come too late to prevent a liquidation, "
        "and the position it leaves is unmanaged. Lower max_daily_loss or add funds."
    ]


async def check(
    config: Config,
    directory: Path,
    *,
    report: Callable[[str], object] = print,
    client_factory: ClientFactory | None = None,
    ready_wait: float = READY_WAIT_SECONDS,
    ready_poll: float = READY_POLL_SECONDS,
) -> int:
    fixes = []
    details = []
    warnings: list[str] = []
    path = _receipt_path(config, directory)
    path.unlink(missing_ok=True)
    try:
        RiskLimits.from_config(config.risk)
    except ValueError:
        report("FIX: use positive risk caps and freshness limits within supported ranges.")
        return 1
    # Iteration reads names only, unlike getenv or mapping membership on os.environ.
    present = set(iter(os.environ))
    for name in (config.private_key_env, config.read_api_key_env):
        if not isinstance(name, str) or not re.fullmatch(r"[A-Z_][A-Z_0-9]{0,127}", name):
            fixes.append("Use uppercase credential environment-variable names in the config.")
            continue
        details.append(f"{name}={'present' if name in present else 'absent'}")
        if config.mode == "live" and name not in present and name != config.read_api_key_env:
            fixes.append(
                f"Set environment variable {name} before a live run (value is never inspected)."
            )
    if config.strategy.startswith("plugin:"):
        fixes.append(
            "Select a built-in strategy; arbitrary plugin sizing cannot be preflighted publicly."
        )
    else:
        try:
            total = Decimal(0)
            books: list[tuple[Config, Book]] = []
            factory = client_factory or OneApiClient
            async with factory(config) as client:
                meta = await client.meta()
                for selected in config.market_configs():
                    matches = [row for row in meta["universe"] if row["name"] == selected.symbol]
                    if len(matches) != 1:
                        fixes.append(
                            f"{selected.symbol}: select one active market advertised in meta."
                        )
                        continue
                    book = await client.book(selected.symbol)
                    books.append((selected, book))
                    errors, summary, notional = _market_fixes(selected, matches[0], book)
                    fixes.extend(errors)
                    if summary:
                        details.append(summary)
                    total += notional
                health = getattr(client, "health", None)
                # gmm#205: preflight passed during an ADAPTER_INTEGRITY_CONFLICT halt.
                if config.mode == "live" and health is not None:
                    fixes.extend(await _ready_within(health, ready_wait, ready_poll, report))
                equity = getattr(client, "public_equity", None)
                # gmm#194: an unfunded account passed here, then stopped on invalid_account.
                if config.mode == "live" and equity is not None:
                    value = await equity(config.owner)
                    if not value > 0:
                        fixes.append(UNFUNDED)
                    else:
                        details.extend(leverage_caps(books, value))
                        warnings.extend(loss_stop_warnings(config, value))
                resting = getattr(client, "public_open_orders", None)
                if config.mode == "live" and resting is not None:
                    details.extend(foreign_orders(books, await resting(config.owner)))
            if (
                config.risk.max_total_notional is not None
                and total > config.risk.max_total_notional
            ):
                fixes.append(
                    f"Reduce levels across markets; one-sided total {total:f} exceeds "
                    f"max_total_notional {config.risk.max_total_notional:f} at the current book."
                )
        except (OneApiError, ValueError, TypeError, KeyError, AttributeError, DecimalException):
            fixes.append(
                "Fix invalid strategy/market metadata or restore public meta "
                "and fresh l2Book access."
            )
    for warning in warnings:
        report(f"WARNING: {warning}")
    if fixes:
        for line in details:
            report(line)
        for fix in dict.fromkeys(fixes):
            report(f"FIX: {fix}")
        return 1
    _write_receipt(config, directory)
    report(f"PASS {config_hash(config)} | " + " | ".join(details))
    return 0
