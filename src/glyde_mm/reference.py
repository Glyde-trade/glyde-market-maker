"""Public Hyperliquid data is a quote reference, never an account or order authority."""

from __future__ import annotations

import logging
import math
import time
from collections.abc import Callable
from dataclasses import replace
from decimal import Decimal

from .models import Book
from .risk import RiskViolation, StaleMarket

HYPERLIQUID_PUBLIC_URL = "https://api.hyperliquid.xyz"
_LOG = logging.getLogger("glyde_mm")


class ExternalReference:
    # Hyperliquid's book normally updates several times a second; one silent this long is stale.
    pause_after_seconds = 3.0
    # A book held this long can trail a fast market past the deviation limit (4 Dec 23:08: 100 bp
    # on a book held 2.5 s), so that divergence pauses; only a fresher reference stops the run.
    deviation_lag_seconds = 1.0
    # A flatten reduces risk, so it may price off an older book (Hyperliquid sent BTC books only
    # every 6-12 s on 4 Dec 15:30) with its cap widened as the book ages.
    flatten_max_age_seconds = 15.0

    def __init__(
        self,
        symbol: str,
        *,
        max_deviation_bps: Decimal,
        skew_bps: Decimal,
        stale_seconds: Decimal,
        clock: Callable[[], float] = time.monotonic,
        wall_clock: Callable[[], float] = time.time,
    ):
        self.symbol = symbol
        self.max_deviation_bps, self.skew_bps = max_deviation_bps, skew_bps
        self.stale_seconds = float(stale_seconds)
        self.clock, self.wall_clock = clock, wall_clock
        self.book: Book | None = None

    def update(self, book: Book) -> None:
        if (
            book.symbol != self.symbol
            or type(book.timestamp_ms) is not int
            or book.timestamp_ms < 0
            or not math.isfinite(book.received_at)
        ):
            raise RiskViolation("reference_invalid")
        if self.book is not None:
            if (
                book.timestamp_ms < self.book.timestamp_ms
                or book.received_at < self.book.received_at
            ):
                raise RiskViolation("reference_regressed")
            if book.timestamp_ms == self.book.timestamp_ms:
                book = replace(book, received_at=min(book.received_at, self.book.received_at))
        self.book = book

    def center(self, glyde_book: Book) -> Decimal:
        book = self.book
        if book is None:
            raise RiskViolation("reference_unavailable")
        held = self.clock() - book.received_at
        source = self.wall_clock() - book.timestamp_ms / 1000
        if not 0 <= held <= self.stale_seconds or not -1 <= source <= self.stale_seconds:
            # A stale reference pauses quoting; max_stale_pause_seconds bounds the pause.
            raise self._stale(max(held, source))
        if (
            glyde_book.symbol != self.symbol
            or not book.bids
            or not book.asks
            or book.bids[0].price >= book.asks[0].price
        ):
            raise RiskViolation("reference_invalid")
        mid, glyde_mid = book.mid, glyde_book.mid
        if (
            mid is None
            or glyde_mid is None
            or not mid.is_finite()
            or not glyde_mid.is_finite()
            or mid <= 0
            or glyde_mid <= 0
        ):
            raise RiskViolation("reference_invalid")
        deviation = abs(glyde_mid - mid) / mid * 10000
        if deviation > self.max_deviation_bps:
            # A diverging reference that is lagging is a stale one (4 Dec 13:30, 23:08).
            # Local arrival decides it, so a skewed source clock cannot.
            if held > min(self.deviation_lag_seconds, self.stale_seconds):
                raise self._stale(held, f" and {deviation:.0f} bp from Glyde")
            # Both sides with their ages, so the log shows which venue lagged (3 Dec 09:39).
            _LOG.warning(
                "reference_deviation %.1f bp > %s bp: Glyde mid %s (%s), Hyperliquid mid %s (%s)",
                deviation,
                self.max_deviation_bps,
                glyde_mid,
                self._ages(glyde_book),
                mid,
                self._ages(book),
            )
            raise RiskViolation("reference_deviation")
        return mid * (1 + self.skew_bps / 10000)

    def _stale(self, age: float, gap: str = "") -> StaleMarket:
        return StaleMarket(
            self.symbol, "stale_reference", f"Hyperliquid reference {age:.1f} s stale{gap}"
        )

    def check_recent(self, max_age: float | None = None) -> float:
        """Refuse a reference that arrived longer ago than max_age (the pause threshold)."""
        held = self.clock() - self.book.received_at if self.book is not None else math.inf
        if not 0 <= held <= (self.pause_after_seconds if max_age is None else max_age):
            raise self._stale(held)
        return held

    def _ages(self, book: Book) -> str:
        source = self.wall_clock() - book.timestamp_ms / 1000
        return f"source {source:.1f} s old, held {self.clock() - book.received_at:.1f} s"

    def top(self, glyde_book: Book, max_age: float | None = None) -> tuple[Decimal, Decimal, float]:
        """Hyperliquid's best bid and ask, unskewed, and the book's age, under center's checks."""
        self.center(glyde_book)
        held = self.check_recent(max_age)
        assert self.book is not None
        return self.book.bids[0].price, self.book.asks[0].price, held

    def flatten_top(self, glyde_book: Book) -> tuple[Decimal, Decimal, float]:
        """top for a flatten: a book up to flatten_max_age_seconds old is accepted."""
        return self.top(glyde_book, self.flatten_max_age_seconds)
