"""Exact-decimal exchange models shared by strategies, safety and transports."""

from __future__ import annotations

import re
import secrets
from collections.abc import Sequence
from dataclasses import dataclass, field
from decimal import Decimal
from time import monotonic
from typing import Literal, Protocol

Side = Literal["buy", "sell"]

# Every bot order's cloid starts with "gmm1"; cleanup never touches an order without it.
BOT_CLOID_PREFIX = "0x676d6d31"
_BOT_CLOID = re.compile(BOT_CLOID_PREFIX + "[0-9a-f]{24}")


def bot_client_order_id() -> str:
    """A fresh 16-byte venue cloid carrying the bot tag."""
    return BOT_CLOID_PREFIX + secrets.token_hex(12)


def is_bot_order(client_order_id: str | None) -> bool:
    return client_order_id is not None and _BOT_CLOID.fullmatch(client_order_id.lower()) is not None


@dataclass(frozen=True)
class Level:
    price: Decimal
    quantity: Decimal


@dataclass(frozen=True)
class Book:
    symbol: str
    bids: tuple[Level, ...]
    asks: tuple[Level, ...]
    timestamp_ms: int
    received_at: float = field(default_factory=monotonic)

    @property
    def mid(self) -> Decimal | None:
        if not self.bids or not self.asks:
            return None
        return (self.bids[0].price + self.asks[0].price) / 2


@dataclass(frozen=True)
class Trade:
    """Public aggressor print; side names the taker, not the resting paper order."""

    symbol: str
    side: Side
    quantity: Decimal
    price: Decimal
    timestamp_ms: int
    trade_id: str

    def __post_init__(self) -> None:
        if (
            not isinstance(self.symbol, str)
            or not 1 <= len(self.symbol) <= 64
            or self.side not in {"buy", "sell"}
            or type(self.timestamp_ms) is not int
            or self.timestamp_ms < 0
            or not isinstance(self.trade_id, str)
            or not self.trade_id
            or len(self.trade_id) > 64
            or any(not value.is_finite() or value <= 0 for value in (self.quantity, self.price))
        ):
            raise ValueError("invalid public trade")


@dataclass(frozen=True)
class Account:
    equity: Decimal
    positions: dict[str, Decimal] = field(default_factory=dict)
    available_balance: Decimal = Decimal("0")
    received_at: float = field(default_factory=monotonic)
    unrealized_pnl: Decimal | None = field(default=None, compare=False)


@dataclass(frozen=True)
class OrderRequest:
    symbol: str
    side: Side
    quantity: Decimal
    price: Decimal
    client_order_id: str | None = None
    reduce_only: bool = False
    time_in_force: Literal["Alo", "Gtc", "Ioc"] = "Alo"


@dataclass(frozen=True)
class CancelRequest:
    symbol: str
    order_id: str | None = None
    client_order_id: str | None = None


@dataclass(frozen=True)
class ModifyRequest:
    order_id: str
    order: OrderRequest


@dataclass(frozen=True)
class OrderResult:
    status: Literal["resting", "filled", "rejected", "unknown"]
    order_id: str | None = None
    client_order_id: str | None = None
    error: str | None = None
    # Glyde's stable refusal code (response.data.codes), e.g. POST_ONLY_WOULD_CROSS.
    code: str | None = None
    # A filled receipt's size (totalSz, at most the order's) and average price (avgPx).
    filled_quantity: Decimal | None = None
    average_price: Decimal | None = None
    # Why a risk refusal fired, e.g. the max_position breakdown (gmm#265).
    detail: str | None = None


@dataclass(frozen=True)
class CancelResult:
    status: Literal["cancelled", "rejected", "unknown", "already_closed"]
    order_id: str | None = None
    client_order_id: str | None = None
    error: str | None = None


@dataclass(frozen=True)
class Fill:
    symbol: str
    side: Side
    quantity: Decimal
    price: Decimal
    order_id: str
    fee: Decimal = Decimal("0")
    client_order_id: str | None = None
    trade_id: str | None = None
    # Glyde's realised P&L for this fill (userFills closedPnl), before fees.
    closed_pnl: Decimal | None = None


class TradingClient(Protocol):
    async def place_orders(self, orders: Sequence[OrderRequest]) -> list[OrderResult]: ...
    async def cancel_orders(self, orders: Sequence[CancelRequest]) -> list[CancelResult]: ...
    # Cancels only the bot's own orders: tagged cloids or ones this client placed.
    async def cancel_all(self, symbol: str | None = None) -> None: ...
    async def account(self) -> Account: ...
    async def open_orders(self) -> list[OpenOrder]: ...


@dataclass(frozen=True)
class OpenOrder:
    order_id: str
    symbol: str
    side: Side
    quantity: Decimal
    price: Decimal
    client_order_id: str | None = None
    reduce_only: bool = False


@dataclass(frozen=True)
class HistoricalOrder:
    """One venue historicalOrders row: an order and its latest status."""

    order_id: str
    symbol: str
    status: str
    client_order_id: str | None = None
