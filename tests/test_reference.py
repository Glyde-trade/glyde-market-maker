from __future__ import annotations

import asyncio
import re
import time
from dataclasses import replace
from decimal import Decimal as D

import pytest

from glyde_mm.config import Config, RiskConfig
from glyde_mm.models import Account, Book, Level, OrderRequest
from glyde_mm.paper import PaperExchange
from glyde_mm.presets import strategy_preset
from glyde_mm.reference import HYPERLIQUID_PUBLIC_URL, ExternalReference
from glyde_mm.risk import RiskGuard, RiskLimits, RiskManagedClient, RiskViolation, StaleMarket
from glyde_mm.runner import run
from glyde_mm.strategies import PureMarketMakingConfig, PureMarketMakingStrategy, StrategyContext


def book(mid="100", *, timestamp=2000, received=2):
    mid = D(mid)
    return Book(
        "BTC", (Level(mid - D("0.01"), D(2)),), (Level(mid + D("0.01"), D(2)),), timestamp, received
    )


def reference(*, skew="0", limit="50", clock=lambda: 2):
    return ExternalReference(
        "BTC",
        max_deviation_bps=D(limit),
        skew_bps=D(skew),
        stale_seconds=D(3),
        clock=clock,
        wall_clock=clock,
    )


def test_exact_deviation_boundary_and_signed_fixed_skew():
    ref = reference(skew="5")
    ref.update(book())
    assert ref.center(book("100.5")) == D("100.05")
    with pytest.raises(RiskViolation, match="reference_deviation"):
        ref.center(book("100.5001"))
    ref.skew_bps = D(-5)
    assert ref.center(book()) == D("99.95")


def test_a_deviation_stop_logs_both_mids_and_their_ages(caplog):
    # 3 Dec 09:39:37: the stop named no prices, so which venue lagged could not be told.
    ref = reference(clock=lambda: 4)
    ref.update(book(timestamp=2500, received=3.5))
    with pytest.raises(RiskViolation, match="reference_deviation"):
        ref.center(book("101", timestamp=3500, received=3))
    assert caplog.messages == [
        "reference_deviation 100.0 bp > 50 bp: Glyde mid 101.00 (source 0.5 s old, held 1.0 s),"
        " Hyperliquid mid 100.00 (source 1.5 s old, held 0.5 s)"
    ]


def test_a_deviation_against_a_stale_reference_pauses_instead_of_stopping():
    # 4 Dec 13:30: Hyperliquid's book went 7 s silent while BTC moved 1%; the run ended.
    now = 8
    ref = reference(limit="100", clock=lambda: now)
    ref.stale_seconds = 30
    ref.update(book("52108.5", timestamp=5000, received=4))
    with pytest.raises(StaleMarket, match="stale_reference") as paused:
        ref.center(book("52687", timestamp=8000, received=8))
    assert paused.value.symbol == "BTC"
    assert paused.value.detail == "Hyperliquid reference 4.0 s stale and 111 bp from Glyde"
    now = 5  # Within the pause threshold both sides count as fresh: the hard stop stays.
    with pytest.raises(RiskViolation, match="reference_deviation") as stopped:
        ref.center(book("52687", timestamp=5000, received=5))
    assert not isinstance(stopped.value, StaleMarket)


def test_a_deviation_against_a_lagging_reference_pauses_instead_of_stopping():
    # 4 Dec 23:08: BTC fell 7% in an hour; a book held 2.5 s (3.0 s at source) ended the run.
    now = 10
    ref = reference(limit="100", clock=lambda: now)
    ref.stale_seconds = 30
    ref.update(book("43596", timestamp=7000, received=7.5))
    with pytest.raises(StaleMarket, match="stale_reference") as paused:
        ref.center(book("43159.5", timestamp=9500, received=10))
    assert paused.value.detail == "Hyperliquid reference 2.5 s stale and 100 bp from Glyde"
    with pytest.raises(StaleMarket):
        ref.check_recent(ExternalReference.deviation_lag_seconds)
    now = 7.5  # The same gap against a book that just arrived is a real disagreement.
    with pytest.raises(RiskViolation, match="reference_deviation") as stopped:
        ref.center(book("43159.5", timestamp=7000, received=7.5))
    assert not isinstance(stopped.value, StaleMarket)


def test_duplicate_source_does_not_reanchor_arrival_freshness():
    now = 2
    ref = reference(clock=lambda: now)
    ref.update(book())
    now = 6
    ref.update(book(received=6))
    with pytest.raises(StaleMarket, match="stale_reference"):
        ref.center(book())
    with pytest.raises(RiskViolation, match="reference_regressed"):
        ref.update(book(timestamp=1000, received=6))


def test_top_is_hyperliquids_unskewed_best_bid_and_ask_under_the_same_checks():
    now = 2
    ref = reference(skew="5", clock=lambda: now)
    ref.update(book())
    assert ref.top(book("100.4")) == (D("99.99"), D("100.01"), 0.0)
    with pytest.raises(RiskViolation, match="reference_deviation"):
        ref.top(book("101"))
    now = 6
    with pytest.raises(StaleMarket, match="stale_reference") as stale:
        ref.top(book())
    assert stale.value.detail == "Hyperliquid reference 4.0 s stale"


def test_top_refuses_a_reference_older_than_the_pause_threshold_within_its_limits():
    # A flatten is never priced off a Hyperliquid book 3-30 s old.
    now = 2
    ref = reference(clock=lambda: now)
    ref.stale_seconds = 30
    ref.update(book())
    now = 5.5
    assert ref.center(book()) == D("100")
    with pytest.raises(StaleMarket, match="stale_reference") as stale:
        ref.top(book())
    assert stale.value.detail == "Hyperliquid reference 3.5 s stale"


def test_a_flatten_prices_off_a_10_s_old_reference_and_says_how_old():
    # 4 Dec 15:30: Hyperliquid sent a BTC book only every 6-12 s, so a 3 s bound skipped flattens.
    now = 2
    ref = reference(clock=lambda: now)
    ref.stale_seconds = 30
    ref.update(book())
    now = 12
    assert ref.flatten_top(book()) == (D("99.99"), D("100.01"), 10.0)
    now = 2 + ExternalReference.flatten_max_age_seconds + 0.5
    with pytest.raises(StaleMarket, match="stale_reference"):
        ref.flatten_top(book())


def test_clock_skew_alone_does_not_turn_a_live_divergence_into_a_pause():
    # Only local arrival decides the pause; a skewed source clock is not a silent stream.
    now = 2
    ref = ExternalReference(
        "BTC",
        max_deviation_bps=D(50),
        skew_bps=D(0),
        stale_seconds=D(30),
        clock=lambda: now,
        wall_clock=lambda: now + 10,
    )
    ref.update(book())
    with pytest.raises(RiskViolation, match="reference_deviation") as stopped:
        ref.center(book("101"))
    assert not isinstance(stopped.value, StaleMarket)


def test_external_center_and_postonly_filter_use_actual_glyde_bbo():
    ref = reference()
    ref.update(book("100.2"))
    selected = PureMarketMakingStrategy(
        StrategyContext(None, "BTC", D("0.01"), D("0.001"), quote_center=ref.center),
        PureMarketMakingConfig(
            reference_source="hyperliquid", bid_spread=D("0.001"), ask_spread=D("0.001")
        ),
    )
    quotes = selected.quotes(book(), Account(D(1000)))
    # GLYDE-438: the bid the external centre puts through Glyde's 100.01 ask rests a tick inside.
    assert [(row.side, row.price) for row in quotes] == [
        ("buy", D("100.00")),
        ("sell", D("100.31")),
    ]
    assert all(row.time_in_force == "Alo" for row in quotes)
    selected.context = replace(selected.context, quote_center=None)
    with pytest.raises(RiskViolation, match="reference_unavailable"):
        selected.quotes(book(), Account(D(1000)))


async def test_deviation_during_private_snapshot_await_is_rechecked_before_placement():
    ref = reference()
    ref.update(book())
    guard = RiskGuard(
        RiskLimits(), clock=lambda: 2, wall_clock=lambda: 2, reference_check=ref.center
    )
    guard.update_book(book())

    class DelayedClient:
        placed = False

        async def account(self):
            await asyncio.sleep(0)
            ref.update(book("102", timestamp=2001, received=2.001))
            return Account(D(1000), received_at=2)

        async def open_orders(self):
            return []

        async def place_orders(self, orders):
            self.placed = True
            pytest.fail("reference guard must run after private awaits")

        async def cancel_all(self, symbol=None):
            pass

    raw = DelayedClient()
    # Keep reference arrival and check on the same advancing monotonic cut.
    ref.clock = lambda: 2.001
    with pytest.raises(RiskViolation, match="reference_deviation"):
        await RiskManagedClient(raw, guard).place_orders(
            [OrderRequest("BTC", "buy", D("0.001"), D(99))]
        )
    assert not raw.placed and not guard.pending


@pytest.mark.parametrize(
    "mode,reason",
    [
        ("healthy", None),
        ("deviate", "reference_deviation"),
        ("disconnect", "reference_disconnected"),
        ("stale", "stale_reference"),
        ("missing", "reference_disconnected"),
    ],
)
async def test_two_public_stream_runner_pulls_paper_quotes_and_never_leaks_authority(
    tmp_path, mode, reason, monkeypatch
):
    import socket

    def forbidden(*args, **kwargs):
        pytest.fail("fake stream runner must not connect")

    monkeypatch.setattr(socket.socket, "connect", forbidden)
    stop, placed = asyncio.Event(), asyncio.Event()
    selected = Config(
        owner="private-owner",
        vault_address="private-namespace",
        strategy_config={
            "order_amount": "0.01",
            "reference_source": "hyperliquid",
            "reference_stale_seconds": "0.1" if mode == "stale" else "3",
        },
        # A stale reference pauses; only the stale-pause bound ends the run.
        risk=RiskConfig(
            max_position=D("0.1"),
            max_order_notional=D(25),
            max_stale_pause_seconds=D("0.3") if mode == "stale" else D(300),
        ),
    )

    def frame(mid):
        now = time.time_ns() // 1_000_000
        return {
            "channel": "l2Book",
            "data": {
                "coin": "BTC",
                "time": now,
                "levels": [
                    [{"px": str(D(mid) - D("0.01")), "sz": "2"}],
                    [{"px": str(D(mid) + D("0.01")), "sz": "2"}],
                ],
            },
        }

    class Source:
        async def __aenter__(self):
            return self

        async def __aexit__(self, *_):
            pass

        async def meta(self):
            return {"universe": [{"name": "BTC", "szDecimals": 2}]}

        async def stream(self, subscriptions):
            yield frame("100")
            while True:
                await asyncio.sleep(0.02)
                yield frame("100")

    class Ref:
        closed = False

        async def close(self):
            self.closed = True

        async def stream(self, subscriptions):
            assert subscriptions == [{"type": "l2Book", "coin": "BTC"}]
            if mode == "missing":
                return
            yield frame("100.2")
            await placed.wait()
            if mode == "deviate":
                yield frame("102")
            if mode == "disconnect":
                return
            await asyncio.Event().wait()

    class Paper(PaperExchange):
        submitted = []

        async def place_orders(self, orders):
            self.submitted.extend(orders)
            result = await super().place_orders(orders)
            placed.set()
            if mode == "healthy":
                stop.set()
            return result

    paper, external = Paper(selected.paper_balance), Ref()

    def ref_factory(public):
        assert public.base_url == HYPERLIQUID_PUBLIC_URL and public.mode == "paper"
        assert public.owner == "" and public.vault_address is None
        return external

    operation = run(
        selected,
        client_factory=lambda _: Source(),
        reference_factory=ref_factory,
        paper_factory=lambda _: paper,
        stop_event=stop,
        state_directory=tmp_path,
        report=lambda _: None,
    )
    if reason is None:
        await asyncio.wait_for(operation, 2)
    else:
        with pytest.raises(RiskViolation, match=reason):
            await asyncio.wait_for(operation, 2)
    assert external.closed and not await paper.open_orders()
    assert bool(paper.submitted) == (mode != "missing")
    # Crossing buys rest a tick inside Glyde's 100.01 ask (GLYDE-438), never through it.
    assert all(order.side == "sell" or order.price < D("100.01") for order in paper.submitted)


@pytest.mark.parametrize(
    "preset,limit", [("conservative", "25"), ("balanced", "50"), ("active", "100")]
)
def test_external_beginner_presets_are_bounded_and_decimal(preset, limit):
    values = strategy_preset(
        "pure_market_making", preset, D(100000), D(25), D("0.001"), reference_source="hyperliquid"
    )
    assert values["max_reference_deviation_bps"] == limit
    assert values["reference_skew_bps"] == "0"
    with pytest.raises(ValueError):
        strategy_preset(
            "grid", preset, D(100000), D(25), D("0.001"), reference_source="hyperliquid"
        )


@pytest.mark.parametrize(
    "values",
    [
        {"reference_source": "other"},
        {"reference_skew_bps": D(1001)},
        {"max_reference_deviation_bps": D(0)},
        {"reference_stale_seconds": D("NaN")},
    ],
)
def test_invalid_reference_settings_refuse(values):
    with pytest.raises(ValueError):
        PureMarketMakingConfig(**values)


async def test_real_public_transport_has_no_credentials_or_private_frames(monkeypatch):
    import json
    from contextlib import asynccontextmanager

    from glyde_mm.client import OneApiClient

    sent = []

    class Socket:
        async def send(self, raw):
            sent.append(json.loads(raw))

        def __aiter__(self):
            return self.frames()

        async def frames(self):
            yield '{"channel":"subscriptionResponse","data":{}}'

    @asynccontextmanager
    async def connect(url, **kwargs):
        assert url == "wss://api.hyperliquid.xyz/ws"
        assert kwargs["additional_headers"] == {}
        yield Socket()

    monkeypatch.setenv("GLYDE_API_PRIVATE_KEY", "DO-NOT-SEND")
    monkeypatch.setenv("GLYDE_READ_API_KEY", "DO-NOT-SEND")
    async with OneApiClient(Config(base_url=HYPERLIQUID_PUBLIC_URL), connect_ws=connect) as client:
        frames = [row async for row in client.stream([{"type": "l2Book", "coin": "BTC"}])]
    assert len(frames) == 1
    assert sent == [{"method": "subscribe", "subscription": {"type": "l2Book", "coin": "BTC"}}]


async def test_single_source_replay_never_falls_back_to_glyde_mid(tmp_path):
    import json

    from glyde_mm.replay import replay

    path = tmp_path / "books.jsonl"
    header = {"format": "glyde.public-book", "version": 1, "symbol": "BTC", "size_decimals": 2}
    rows = [header]
    for second in (0, 60):
        stamp = 1700000000000 + second * 1000
        rows.append(
            {
                "received_at_ms": stamp,
                "book": {
                    "coin": "BTC",
                    "time": stamp,
                    "levels": [[{"px": "99", "sz": "2"}], [{"px": "101", "sz": "2"}]],
                },
            }
        )
    path.write_text("".join(json.dumps(row) + "\n" for row in rows))
    result = await replay(Config(strategy_config={"reference_source": "hyperliquid"}), path, 1)
    assert result.risk_stop == "reference_unavailable"
    assert result.fills == 0 and result.pnl == 0


def _hyperliquid_run(
    tmp_path,
    monkeypatch,
    ref_stream,
    glyde_mid,
    lines,
    placed,
    stop,
    max_pause="300",
    pause_after=0.2,
    stale_seconds="30",
    silence=None,
):
    import socket

    from glyde_mm import runner

    def forbidden(*args, **kwargs):
        pytest.fail("fake stream runner must not connect")

    monkeypatch.setattr(socket.socket, "connect", forbidden)
    if pause_after is not None:
        monkeypatch.setattr(ExternalReference, "pause_after_seconds", pause_after)
        monkeypatch.setattr(ExternalReference, "deviation_lag_seconds", pause_after / 3)
        monkeypatch.setattr(runner, "REFERENCE_OPEN_SECONDS", pause_after, raising=False)
        monkeypatch.setattr(
            runner, "REFERENCE_SILENCE_SECONDS", silence or pause_after, raising=False
        )
    strategy_config = {"order_amount": "0.01", "reference_source": "hyperliquid"}
    if stale_seconds is not None:
        strategy_config["reference_stale_seconds"] = stale_seconds
    selected = Config(
        strategy_config=strategy_config,
        risk=RiskConfig(
            max_position=D("0.1"),
            max_order_notional=D(25),
            max_stale_pause_seconds=D(max_pause),
        ),
    )

    class Source:
        async def __aenter__(self):
            return self

        async def __aexit__(self, *_):
            pass

        async def meta(self):
            return {"universe": [{"name": "BTC", "szDecimals": 2}]}

        async def stream(self, subscriptions):
            while (value := glyde_mid()) is not None:  # None drops the Glyde stream.
                yield wire_frame(value)
                await asyncio.sleep(0.02)

    class Ref:
        async def close(self):
            pass

        def stream(self, subscriptions):
            return ref_stream()

    class Paper(PaperExchange):
        async def place_orders(self, orders):
            result = await super().place_orders(orders)
            placed.append(len(orders))
            return result

    return run(
        selected,
        client_factory=lambda _: Source(),
        reference_factory=lambda _: Ref(),
        paper_factory=lambda _: Paper(selected.paper_balance),
        stop_event=stop,
        state_directory=tmp_path,
        report=lines.append,
    )


def wire_frame(mid):
    return {
        "channel": "l2Book",
        "data": {
            "coin": "BTC",
            "time": time.time_ns() // 1_000_000,
            "levels": [
                [{"px": str(D(mid) - D("0.01")), "sz": "2"}],
                [{"px": str(D(mid) + D("0.01")), "sz": "2"}],
            ],
        },
    }


async def _wait(task, predicate, seconds=3):
    async with asyncio.timeout(seconds):
        while not predicate():
            if task.done():
                await task
                raise AssertionError("run ended early")
            await asyncio.sleep(0.02)


async def test_a_silent_reference_stream_is_reconnected(tmp_path, monkeypatch):
    opened, closed, lines, placed, stop = [], [], [], [], asyncio.Event()

    async def ref_stream():
        opened.append(len(opened))
        try:
            yield wire_frame("100")
            if len(opened) == 1:
                await asyncio.Event().wait()  # The 4 Dec stall: the socket stays open, silent.
            while True:
                await asyncio.sleep(0.05)
                yield wire_frame("100")
        finally:
            closed.append(len(closed))

    task = asyncio.create_task(
        _hyperliquid_run(tmp_path, monkeypatch, ref_stream, lambda: "100", lines, placed, stop)
    )
    await _wait(task, lambda: len(opened) == 2)
    await asyncio.sleep(0.5)  # The fresh stream keeps flowing, so no further reconnect.
    stop.set()
    await asyncio.wait_for(task, 2)
    assert len(opened) == 2 and len(closed) == 2
    silent = [line for line in lines if "reconnecting the reference stream" in line]
    assert len(silent) == 1
    assert re.fullmatch(
        r"PAPER BTC: no Hyperliquid book for 0\.\d s; reconnecting the reference stream", silent[0]
    )


async def test_a_stale_diverging_reference_pauses_quotes_until_refreshed(tmp_path, monkeypatch):
    lines, placed, stop = [], [], asyncio.Event()
    mid, release = ["100"], asyncio.Event()

    async def ref_stream():
        if placed:
            await release.wait()  # Each reconnect stays silent until the test releases it.
            while True:
                yield wire_frame(mid[0])
                await asyncio.sleep(0.05)
        yield wire_frame("100")
        await asyncio.Event().wait()

    task = asyncio.create_task(
        _hyperliquid_run(tmp_path, monkeypatch, ref_stream, lambda: mid[0], lines, placed, stop)
    )
    await _wait(task, lambda: placed)
    await asyncio.sleep(0.3)  # The reference is now older than the pause threshold.
    mid[0] = "102"
    await _wait(task, lambda: any("quotes paused" in line for line in lines))
    pause = next(line for line in lines if "quotes paused" in line)
    assert re.fullmatch(
        r"PAPER BTC: Hyperliquid reference \d+\.\d s stale and 200 bp from Glyde; "
        r"quotes paused, refreshing the reference",
        pause,
    )
    quoted = len(placed)
    mid[0] = "100"  # Glyde back within the limit is no proof the reference is fresh.
    await asyncio.sleep(0.5)
    assert not any("quoting resumed" in line for line in lines) and len(placed) == quoted
    release.set()
    await _wait(task, lambda: "PAPER BTC: Hyperliquid reference fresh; quoting resumed" in lines)
    await _wait(task, lambda: len(placed) > quoted)
    stop.set()
    await asyncio.wait_for(task, 2)


async def test_a_reference_stale_past_the_pause_bound_still_ends_the_run(tmp_path, monkeypatch):
    lines, placed, stop = [], [], asyncio.Event()
    mid = ["100"]

    async def ref_stream():
        if not placed:
            yield wire_frame("100")
        await asyncio.Event().wait()

    task = asyncio.create_task(
        _hyperliquid_run(
            tmp_path, monkeypatch, ref_stream, lambda: mid[0], lines, placed, stop, max_pause="0.5"
        )
    )
    await _wait(task, lambda: placed)
    await asyncio.sleep(0.3)
    mid[0] = "102"
    with pytest.raises(StaleMarket, match="stale_reference"):
        await asyncio.wait_for(task, 3)
    assert any("quotes paused, refreshing the reference" in line for line in lines)


async def test_a_stale_reference_at_the_default_limit_pauses_instead_of_stopping(
    tmp_path, monkeypatch
):
    lines, placed, stop, release = [], [], asyncio.Event(), asyncio.Event()
    opened = []

    async def ref_stream():
        # One book, then silent past the default 3 s limit, then flowing again on the same socket.
        opened.append(len(opened))
        yield wire_frame("100")
        await release.wait()
        while True:
            yield wire_frame("100")
            await asyncio.sleep(0.05)

    task = asyncio.create_task(
        _hyperliquid_run(
            tmp_path,
            monkeypatch,
            ref_stream,
            lambda: "100",
            lines,
            placed,
            stop,
            pause_after=None,
            stale_seconds=None,
        )
    )
    await _wait(task, lambda: any("quotes paused" in line for line in lines), seconds=6)
    pause = next(line for line in lines if "quotes paused" in line)
    assert re.fullmatch(
        r"PAPER BTC: Hyperliquid reference 3\.\d s stale; quotes paused, refreshing the reference",
        pause,
    )
    release.set()
    await _wait(task, lambda: "PAPER BTC: Hyperliquid reference fresh; quoting resumed" in lines)
    stop.set()
    await asyncio.wait_for(task, 2)


async def test_a_failed_reference_reconnect_is_retried_not_fatal(tmp_path, monkeypatch):
    lines, placed, stop, opened = [], [], asyncio.Event(), []

    async def ref_stream():
        opened.append(len(opened))
        if len(opened) == 2:
            raise ConnectionRefusedError("refused")
        yield wire_frame("100")
        if len(opened) == 1:
            await asyncio.Event().wait()
        while True:
            await asyncio.sleep(0.05)
            yield wire_frame("100")

    task = asyncio.create_task(
        _hyperliquid_run(tmp_path, monkeypatch, ref_stream, lambda: "100", lines, placed, stop)
    )
    await _wait(task, lambda: len(opened) == 3)
    await asyncio.sleep(0.3)
    stop.set()
    await asyncio.wait_for(task, 2)
    assert len(opened) == 3
    assert (
        "PAPER BTC: Hyperliquid reference reconnect failed (ConnectionRefusedError); "
        "retrying in 0.2 s"
    ) in lines


async def test_reference_reconnects_without_a_book_back_off(tmp_path, monkeypatch):
    lines, placed, stop, opened = [], [], asyncio.Event(), []

    async def ref_stream():
        opened.append(time.monotonic())
        if len(opened) == 1:
            yield wire_frame("100")
        await asyncio.Event().wait()

    def retries():
        return [
            float(match[1])
            for line in lines
            if (match := re.search(r"retrying in ([\d.]+) s$", line))
        ]

    task = asyncio.create_task(
        _hyperliquid_run(
            tmp_path, monkeypatch, ref_stream, lambda: "100", lines, placed, stop, pause_after=0.05
        )
    )
    await _wait(task, lambda: len(retries()) >= 6, seconds=6)
    stop.set()
    await asyncio.wait_for(task, 2)
    # Doubling from the silence threshold, capped at ten times it (3 s: 3, 6, 12, 24, 30).
    assert retries()[:6] == [0.05, 0.1, 0.2, 0.4, 0.5, 0.5]
    assert all(
        "no Hyperliquid book after reconnecting" in line for line in lines if "retrying" in line
    )
    gaps = [later - earlier for earlier, later in zip(opened[1:-1], opened[2:], strict=True)]
    assert gaps[4] >= 0.5


async def test_a_frozen_reference_resending_one_snapshot_backs_off(tmp_path, monkeypatch):
    lines, placed, stop = [], [], asyncio.Event()
    frozen = wire_frame("100")

    async def ref_stream():
        while True:  # Hyperliquid frozen: the same snapshot, resent.
            yield frozen
            await asyncio.sleep(0.02)

    def retries():
        return [
            float(match[1])
            for line in lines
            if (match := re.search(r"retrying in ([\d.]+) s$", line))
        ]

    task = asyncio.create_task(
        _hyperliquid_run(
            tmp_path, monkeypatch, ref_stream, lambda: "100", lines, placed, stop, pause_after=0.05
        )
    )
    await _wait(task, lambda: len(retries()) >= 4, seconds=6)
    stop.set()
    await asyncio.wait_for(task, 2)
    assert retries()[:4] == [0.05, 0.1, 0.2, 0.4]


async def test_a_stale_reference_pause_reason_does_not_survive_a_session_drop(
    tmp_path, monkeypatch
):
    lines, placed, stop = [], [], asyncio.Event()
    mid, drop, dropped, served = ["100"], [], [], []

    async def ref_stream():
        # One book per session; every watchdog reconnect stays silent.
        if not placed or (dropped and not served):
            served.extend(dropped)
            yield wire_frame("100")
        await asyncio.Event().wait()

    def glyde_mid():
        return drop.pop() if drop else mid[0]

    task = asyncio.create_task(
        _hyperliquid_run(tmp_path, monkeypatch, ref_stream, glyde_mid, lines, placed, stop)
    )
    await _wait(task, lambda: placed)
    await asyncio.sleep(0.3)
    mid[0] = "102"
    await _wait(task, lambda: any("quotes paused" in line for line in lines))
    mid[0] = "100"
    dropped.append(True)
    drop.append(None)
    await _wait(task, lambda: any("stream disconnected" in line for line in lines))
    reconnected = len(lines)
    quoted = len(placed)
    await _wait(task, lambda: len(placed) > quoted)
    # The new session quotes on a reference within its limits; no stale reason carries over.
    await asyncio.sleep(0.6)
    assert not any("quotes paused" in line for line in lines[reconnected:])
    stop.set()
    await asyncio.wait_for(task, 2)


async def test_a_slow_but_live_reference_is_not_reconnected(tmp_path, monkeypatch):
    # 4 Dec 15:30: Hyperliquid sent a BTC book only every 6-12 s and a 3 s watchdog reconnected
    # every 3 s. Silence is judged on its own, longer threshold, not the 3 s freshness one.
    lines, placed, stop, opened = [], [], asyncio.Event(), []

    async def ref_stream():
        opened.append(len(opened))
        while True:
            yield wire_frame("100")
            await asyncio.sleep(0.2)  # Slower than the freshness threshold, well within silence.

    task = asyncio.create_task(
        _hyperliquid_run(
            tmp_path,
            monkeypatch,
            ref_stream,
            lambda: "100",
            lines,
            placed,
            stop,
            pause_after=0.05,
            silence=1.0,
        )
    )
    await asyncio.sleep(1.5)
    stop.set()
    await asyncio.wait_for(task, 2)
    assert len(opened) == 1
    assert not [line for line in lines if "reconnecting the reference stream" in line]
