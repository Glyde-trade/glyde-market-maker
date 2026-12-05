"""An operator's one-shot close of the bot's positions with reduce-only IOCs, bot stopped."""

from __future__ import annotations

import asyncio
import time
from collections.abc import Callable
from contextlib import AbstractAsyncContextManager, AsyncExitStack
from dataclasses import replace
from decimal import ROUND_CEILING, ROUND_FLOOR, Decimal
from functools import partial
from pathlib import Path
from typing import Any

from .client import OneApiClient
from .config import Config
from .models import Account, OrderRequest, Side, TradingClient, bot_client_order_id
from .reference import HYPERLIQUID_PUBLIC_URL
from .risk import RiskViolation
from .runner import _price_tick
from .shutdown import STOP_CANCEL_SECONDS, _lock, _paths, _resend_rate_limited
from .strategies.pure_market_making import plain

ZERO = Decimal(0)
# Each attempt re-reads the position, so a partial fill or a notional-capped part is retried.
FLATTEN_ATTEMPTS = 4
# A refused or part-filled close waits for the book to move before the next attempt.
FLATTEN_RETRY_SECONDS = 2.0


def flatten_order(
    symbol: str,
    position: Decimal,
    bid: Decimal,
    ask: Decimal,
    *,
    cap_bps: Decimal,
    price_tick: Decimal,
    quantity_step: Decimal,
    max_order_notional: Decimal | None = None,
    glyde_ask: Decimal | None = None,
) -> OrderRequest | None:
    """The reduce-only IOC that moves position toward zero without crossing it, or None."""
    if position == ZERO or bid <= ZERO or ask <= ZERO:
        return None
    side: Side = "sell" if position > ZERO else "buy"
    cap = cap_bps / Decimal(10000)
    # As the pause flatten prices it: a sell's floor under the bid, a buy's ceiling over the ask.
    limit = bid * (1 - cap) if side == "sell" else ask * (1 + cap)
    rounding = ROUND_CEILING if side == "sell" else ROUND_FLOOR
    price = (limit / price_tick).to_integral_value(rounding=rounding) * price_tick
    held = abs(position)
    quantity = held
    if max_order_notional is not None:
        # Priced as the risk guard prices it: the higher of the limit and Glyde's ask.
        fits = max_order_notional / max(price, glyde_ask or price)
        if fits < held:
            quantity = (fits / quantity_step).to_integral_value(ROUND_FLOOR) * quantity_step
    if price <= ZERO or quantity <= ZERO:
        return None
    # The exact position (not a rounded part) is what Glyde exempts from its minimum notional.
    return OrderRequest(
        symbol,
        side,
        min(quantity, held),
        price,
        client_order_id=bot_client_order_id(),
        reduce_only=True,
        time_in_force="Ioc",
    )


async def flatten_positions(
    config: Config,
    directory: Path,
    *,
    client_factory: Callable[[Config], AbstractAsyncContextManager[Any]] = OneApiClient,
    report: Callable[[str], None] = print,
) -> dict[str, Decimal]:
    """Cancel the bot's orders and close each symbol's position; returns what remains held."""
    if config.mode != "live":
        raise RiskViolation("flatten_requires_live")
    # Every market's limits are checked before the first order is cancelled.
    limits = {market.symbol: _limits(market.strategy_config) for market in config.market_configs()}
    operation, session, _ = _paths(config, directory)
    remaining: dict[str, Decimal] = {}
    # Both locks: refused while a runner owns the session, and no runner starts mid-flatten.
    with _lock(operation), _lock(session):
        async with AsyncExitStack() as stack:
            client: TradingClient = await stack.enter_async_context(client_factory(config))
            meta = await client.meta()  # type: ignore[attr-defined]
            decimals = {row["name"]: int(row["szDecimals"]) for row in meta["universe"]}
            hyperliquid = None
            for market in config.market_configs():
                symbol = market.symbol
                settings = market.strategy_config
                if settings.get("reference_source") == "hyperliquid" and hyperliquid is None:
                    public = replace(
                        config,
                        mode="paper",
                        owner="",
                        vault_address=None,
                        base_url=HYPERLIQUID_PUBLIC_URL,
                    )
                    hyperliquid = await stack.enter_async_context(client_factory(public))
                cap_bps, deviation = limits[symbol]
                deadline = time.monotonic() + STOP_CANCEL_SECONDS
                await _resend_rate_limited(partial(client.cancel_all, symbol), deadline)
                remaining[symbol] = await _close(
                    client,
                    hyperliquid if settings.get("reference_source") == "hyperliquid" else None,
                    symbol,
                    decimals[symbol],
                    cap_bps,
                    deviation,
                    config.risk.max_order_notional,
                    report,
                    deadline,
                )
    return remaining


def _limits(settings: dict[str, Any]) -> tuple[Decimal, Decimal]:
    """The pause flatten's price cap and the reference gap limit, as the strategy bounds them."""
    cap_bps = Decimal(str(settings.get("fast_market_flatten_bps", "10")))
    if not 1 <= cap_bps <= 200:
        raise ValueError("fast_market_flatten_bps must be within 1..200")
    deviation = Decimal(str(settings.get("max_reference_deviation_bps", "50")))
    if not 0 < deviation <= 1000:
        raise ValueError("max_reference_deviation_bps must be within 0..1000")
    return cap_bps, deviation


async def _close(
    client: Any,
    hyperliquid: Any,
    symbol: str,
    size_decimals: int,
    cap_bps: Decimal,
    max_deviation_bps: Decimal,
    max_order_notional: Decimal | None,
    report: Callable[[str], None],
    deadline: float,
) -> Decimal:
    for attempt in range(1, FLATTEN_ATTEMPTS + 1):
        if attempt > 1:
            await asyncio.sleep(FLATTEN_RETRY_SECONDS)
        account: Account = await client.account()
        position = account.positions.get(symbol, ZERO)
        if position == ZERO:
            return ZERO
        glyde = await client.book(symbol)
        top = await hyperliquid.book(symbol) if hyperliquid is not None else glyde
        glyde_mid, top_mid = glyde.mid, top.mid
        if glyde_mid is None or top_mid is None or top_mid <= ZERO:
            report(f"FLATTEN {symbol}: no book to price against; position {plain(position)} held")
            return position
        # As the pause flatten's reference check: never sweep Glyde toward a mismatched book.
        gap = abs(glyde_mid - top_mid) / top_mid * 10000
        if gap > max_deviation_bps:
            report(
                f"FLATTEN {symbol}: Hyperliquid {gap:.0f} bp from Glyde (limit"
                f" {plain(max_deviation_bps)} bp); position {plain(position)} held"
            )
            return position
        order = flatten_order(
            symbol,
            position,
            top.bids[0].price,
            top.asks[0].price,
            cap_bps=cap_bps,
            price_tick=_price_tick(glyde, size_decimals),
            quantity_step=Decimal(1).scaleb(-size_decimals),
            max_order_notional=max_order_notional,
            glyde_ask=glyde.asks[0].price,
        )
        if order is None:
            report(f"FLATTEN {symbol}: cannot size a close; position {plain(position)} held")
            return position
        # A RateLimited refusal sent nothing, so the same order is resent.
        results = await _resend_rate_limited(partial(client.place_orders, [order]), deadline)
        if len(results) != 1 or results[0].client_order_id not in (None, order.client_order_id):
            raise RiskViolation("order_outcome_unknown")
        result = results[0]
        if result.status == "filled":
            outcome = f"filled {plain(result.filled_quantity)} @ {plain(result.average_price)}"
        elif result.status == "rejected":
            outcome = f"refused: {result.error or result.code or 'no reason given'}"
        else:
            raise RiskViolation("order_outcome_unknown")  # An IOC never rests.
        mark = "≥" if order.side == "sell" else "≤"
        report(
            f"FLATTEN {symbol} {attempt}/{FLATTEN_ATTEMPTS}: {order.side} {plain(order.quantity)}"
            f" @ {mark}{plain(order.price)} IOC reduce-only; {outcome}"
        )
    final: Account = await client.account()
    return final.positions.get(symbol, ZERO)
