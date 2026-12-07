from __future__ import annotations

import asyncio
import json
import time
from contextlib import suppress
from dataclasses import replace
from decimal import Decimal as D

import pytest
from market_receipt import approved_market

from glyde_mm.config import Config, RiskConfig, load_config
from glyde_mm.models import Account, CancelResult, OrderResult
from glyde_mm.paper import PaperExchange
from glyde_mm.risk import RiskGuard, RiskLimits, RiskViolation
from glyde_mm.runner import risk_state_path, run, unmanaged_positions


class Source:
    def __init__(self, config, *, stop, placed):
        self.config, self.stop, self.placed = config, stop, placed
        self.disconnected = False
        self.wire_time = time.time_ns() // 1_000_000
        self.live_orders = []
        self.cancellations = 0
        self.owner_queue = asyncio.Queue()
        self.owner_sequence = 1

    async def __aenter__(self):
        return self

    async def __aexit__(self, *_):
        pass

    async def meta(self):
        return {"universe": [{"name": "BTC", "szDecimals": 2}]}

    async def stream(self, subscriptions):
        expected = [{"type": "l2Book", "coin": "BTC"}]
        if self.config.mode == "paper":
            expected.append({"type": "trades", "coin": "BTC"})
        frame = {
            "channel": "l2Book",
            "data": {
                "coin": "BTC",
                "time": self.wire_time,
                "levels": [[{"px": "99", "sz": "2"}], [{"px": "101", "sz": "2"}]],
            },
        }
        if self.config.mode == "live":
            from live_wire import batch, owner_roots

            assert {row["type"] for row in subscriptions} == {
                "l2Book",
                "clearinghouseState",
                "openOrders",
                "orderUpdates",
                "userFills",
                "glydeLiveness",
            }
            for row in batch("mm-book-0", {"l2Book": frame["data"]}):
                yield row
            for row in batch("mm-owner", owner_roots(self.config.owner), owner=self.config.owner):
                yield row
            while True:
                for row in await self.owner_queue.get():
                    yield row
        else:
            assert subscriptions == expected
            yield {"channel": "subscriptionResponse", "data": {}}
            yield frame
        await self.placed.wait()
        if self.disconnected:
            raise ConnectionError("synthetic disconnect")
        await self.stop.wait()
        await asyncio.Event().wait()

    async def account(self):
        assert self.config.mode == "live", "paper must not read a private account"
        return Account(D("1000"))

    async def open_orders(self):
        assert self.config.mode == "live"
        return []

    async def place_orders(self, orders):
        assert self.config.mode == "live", "paper must never reach the signing transport"
        self.live_orders.extend(orders)
        from live_wire import batch, owner_roots

        self.owner_sequence += 1
        self.owner_queue.put_nowait(
            batch(
                "mm-owner",
                owner_roots(
                    self.config.owner,
                    orders=[
                        {
                            "oid": i + 1,
                            "coin": row.symbol,
                            "side": "B" if row.side == "buy" else "A",
                            "sz": str(row.quantity),
                            "limitPx": str(row.price),
                            "cloid": row.client_order_id,
                        }
                        for i, row in enumerate(orders)
                    ],
                ),
                owner=self.config.owner,
                sequence=self.owner_sequence,
                previous=self.owner_sequence - 1,
            )
        )
        self.placed.set()
        self.stop.set()
        return [
            OrderResult("resting", str(i + 1), row.client_order_id) for i, row in enumerate(orders)
        ]

    async def cancel_orders(self, orders):
        from live_wire import batch, owner_roots

        self.owner_sequence += 1
        self.owner_queue.put_nowait(
            batch(
                "mm-owner",
                owner_roots(self.config.owner),
                owner=self.config.owner,
                sequence=self.owner_sequence,
                previous=self.owner_sequence - 1,
            )
        )
        self.cancellations += 1
        return [CancelResult("cancelled", row.order_id, row.client_order_id) for row in orders]

    async def cancel_all(self, symbol=None):
        self.cancellations += 1


class Paper(PaperExchange):
    def __init__(self, balance, *, placed, stop, stop_on_place=True):
        super().__init__(balance)
        self.placed, self.stop, self.stop_on_place = placed, stop, stop_on_place
        self.submissions = []
        self.cancellations = 0

    async def place_orders(self, orders):
        self.submissions.extend(orders)
        result = await super().place_orders(orders)
        self.placed.set()
        if self.stop_on_place:
            self.stop.set()
        return result

    async def cancel_all(self, symbol=None):
        self.cancellations += 1
        await super().cancel_all(symbol)


def config(mode="paper", stale="5", max_pause="300"):
    return Config(
        mode=mode,
        symbol="BTC",
        owner="0x" + "11" * 20,
        vault_address="0x" + "22" * 20,
        strategy_config={"order_amount": "0.01", "bid_spread": "0.02", "ask_spread": "0.02"},
        risk=RiskConfig(
            max_position=D("0.1"),
            max_order_notional=D("25"),
            stale_book_seconds=D(stale),
            max_stale_pause_seconds=D(max_pause),
        ),
    )


async def scenario(
    tmp_path,
    *,
    mode="paper",
    disconnected=False,
    stale="5",
    max_pause="300",
    old_book=False,
    report=lambda _: None,
):
    stop, placed = asyncio.Event(), asyncio.Event()
    selected = config(mode, stale, max_pause)
    source = Source(selected, stop=stop, placed=placed)
    source.disconnected = disconnected
    if old_book:
        source.wire_time -= 60000
    paper = Paper(
        selected.paper_balance,
        placed=placed,
        stop=stop,
        stop_on_place=not disconnected and stale == "5",
    )
    approved_market(selected, tmp_path)
    task = run(
        selected,
        state_directory=tmp_path,
        client_factory=lambda _: source,
        paper_factory=lambda _: paper,
        stop_event=stop,
        report=report,
    )
    return task, source, paper


async def test_paper_places_real_strategy_quotes_through_risk_without_private_reads(tmp_path):
    task, source, paper = await scenario(tmp_path)
    await asyncio.wait_for(task, 2)
    assert len(paper.submissions) == 2
    assert all(order.client_order_id.startswith("0x") for order in paper.submissions)
    assert source.live_orders == []
    assert await paper.open_orders() == []
    assert paper.cancellations >= 1
    assert list(tmp_path.glob("paper-*.json"))
    from glyde_mm.dashboard import read_snapshot

    displayed = read_snapshot(next(tmp_path.glob("logs/run-*/dashboard.json")))
    assert displayed["snapshot"]["status"] == "stopped" and displayed["stale"]
    assert displayed["snapshot"]["quotes"] == []
    assert displayed["snapshot"]["inventory"] == {}
    events = [
        json.loads(line)
        for line in next(tmp_path.glob("logs/run-*/events.jsonl")).read_text().splitlines()
    ]
    assert events[0]["event"] == "run_header"
    assert {"version", "commit"} <= events[0].keys()
    assert events[-1]["event"] == "run_ended" and events[-1]["outcome"] == "stopped"
    assert "strategy_started" in {row["event"] for row in events}


async def test_explicit_live_routes_only_through_managed_transport_and_cancels_on_stop(
    tmp_path, monkeypatch
):
    monkeypatch.setenv("GLYDE_API_PRIVATE_KEY", "synthetic-not-a-signing-key")
    monkeypatch.setenv("GLYDE_READ_API_KEY", "synthetic-read")
    task, source, paper = await scenario(tmp_path, mode="live")
    await asyncio.wait_for(task, 2)
    assert len(source.live_orders) == 2 and paper.submissions == []
    assert source.cancellations >= 1


async def test_unclassified_source_error_cancels_quotes_without_reconnect_or_resend(
    tmp_path,
):
    task, source, paper = await scenario(tmp_path, disconnected=True)
    with pytest.raises(ConnectionError, match="synthetic"):
        await asyncio.wait_for(task, 2)
    assert len(paper.submissions) == 2 and source.live_orders == []
    assert await paper.open_orders() == []


async def test_silent_stale_stream_triggers_watchdog_cancel(tmp_path):
    # A stale book pauses first; a tiny pause bound turns it into the terminal stop.
    task, _, paper = await scenario(tmp_path, stale="0.1", max_pause="0.1")
    with pytest.raises(RiskViolation, match="stale"):
        await asyncio.wait_for(task, 2)
    assert len(paper.submissions) == 2
    assert await paper.open_orders() == []


async def test_stale_initial_source_cut_never_dispatches(tmp_path):
    task, source, paper = await scenario(tmp_path, old_book=True)
    with pytest.raises(RiskViolation, match="stale_book_source"):
        await asyncio.wait_for(task, 2)
    assert paper.submissions == source.live_orders == []


def test_loss_state_isolated_by_mode_and_registered_authority(tmp_path):
    assert risk_state_path(config("paper"), tmp_path) != risk_state_path(config("live"), tmp_path)


def test_cli_paper_forces_simulation_and_run_uses_explicit_config(tmp_path, monkeypatch):
    from glyde_mm import cli

    seen = []

    async def fake_run(config, **kwargs):
        seen.append((config.mode, kwargs["state_directory"]))

    monkeypatch.setattr(cli, "run_strategy", fake_run)
    monkeypatch.setattr("builtins.input", lambda _: "BTC")
    path = tmp_path / "bot.yaml"
    path.write_text("mode: live\n")
    assert cli.main(["paper", str(path)]) == 0
    approved_market(load_config(path), tmp_path / ".glyde-mm")
    assert cli.main(["run", str(path)]) == 0
    assert seen == [("paper", tmp_path / ".glyde-mm"), ("live", tmp_path / ".glyde-mm")]


async def test_grid_config_is_selectable_by_the_same_safe_runner(tmp_path):
    stop, placed = asyncio.Event(), asyncio.Event()
    selected = replace(
        config(),
        strategy="grid",
        strategy_config={
            "lower_price": "90",
            "upper_price": "110",
            "order_amount": "0.01",
            "levels": 5,
        },
    )
    source = Source(selected, stop=stop, placed=placed)
    paper = Paper(selected.paper_balance, stop=stop, placed=placed)
    await asyncio.wait_for(
        run(
            selected,
            state_directory=tmp_path,
            client_factory=lambda _: source,
            paper_factory=lambda _: paper,
            stop_event=stop,
            report=lambda _: None,
        ),
        2,
    )
    assert len(paper.submissions) == 4
    assert all(D("90") <= order.price <= D("110") for order in paper.submissions)
    assert await paper.open_orders() == []


async def test_cli_installs_signal_driven_shutdown_without_sending_real_signals(
    tmp_path, monkeypatch
):
    import signal

    from glyde_mm import cli

    installed, restored = {}, []

    def set_handler(kind, callback):
        if callable(callback):
            installed[kind] = callback
        else:
            restored.append(kind)
        return None

    monkeypatch.setattr(signal, "signal", set_handler)

    async def fake_run(config, *, state_directory, stop_event, allow_existing_exposure=False):
        assert allow_existing_exposure is False
        installed[signal.SIGTERM](signal.SIGTERM, None)
        await asyncio.wait_for(stop_event.wait(), 1)

    monkeypatch.setattr(cli, "run_strategy", fake_run)
    await cli.run_with_signals(config(), tmp_path)
    assert set(restored) == {signal.SIGTERM, signal.SIGINT, signal.SIGHUP, signal.SIGQUIT}


@pytest.mark.parametrize("stage", ["preset", "initial_book", "account"])
async def test_stop_fences_bootstrap_before_any_quote_but_preserves_cleanup(tmp_path, stage):
    stop, placed = asyncio.Event(), asyncio.Event()
    if stage == "preset":
        stop.set()
    selected = config()

    class StopSource(Source):
        async def stream(self, subscriptions):
            async for frame in super().stream(subscriptions):
                if stage == "initial_book" and frame.get("channel") == "l2Book":
                    stop.set()
                yield frame

    class StopPaper(Paper):
        async def account(self):
            result = await super().account()
            if stage == "account":
                stop.set()
            return result

    source = StopSource(selected, stop=stop, placed=placed)
    paper = StopPaper(selected.paper_balance, stop=stop, placed=placed)
    await asyncio.wait_for(
        run(
            selected,
            state_directory=tmp_path,
            client_factory=lambda _: source,
            paper_factory=lambda _: paper,
            stop_event=stop,
            report=lambda _: None,
        ),
        2,
    )
    assert paper.submissions == source.live_orders == []
    assert paper.cancellations == 1


async def test_paper_status_shows_active_quotes_and_final_cleanup(tmp_path):
    messages = []
    task, source, _ = await scenario(tmp_path, report=messages.append)
    await asyncio.wait_for(task, 2)
    status = next(row for row in messages if row.startswith("PAPER BTC |"))
    assert "inventory=0" in status and "simulated_pnl=+0 USDC" in status
    assert "fills=0 | open_quotes=2 | risk_stop=none" in status
    assert messages[-1].startswith("PAPER SUMMARY BTC |")
    assert "open_quotes=0 | risk_stop=none" in messages[-1]
    assert source.live_orders == []


async def test_paper_risk_stop_is_visible_after_quotes_are_cancelled(tmp_path):
    messages = []
    task, _, _ = await scenario(tmp_path, stale="0.1", max_pause="0.1", report=messages.append)
    with pytest.raises(RiskViolation, match="stale"):
        await asyncio.wait_for(task, 2)
    summary = messages[-1]
    assert summary.startswith("PAPER SUMMARY BTC |")
    assert "open_quotes=0" in summary and "risk_stop=stale" in summary


async def test_paper_status_uses_simulated_equity_and_fill_ledger():
    from glyde_mm.models import Book, Level, OrderRequest
    from glyde_mm.runner import report_paper_status

    selected = config()
    paper = PaperExchange(selected.paper_balance)
    await paper.on_book(Book("BTC", (Level(D(99), D(2)),), (Level(D(101), D(2)),), 1))
    await paper.place_orders([OrderRequest("BTC", "buy", D("0.5"), D(101), time_in_force="Ioc")])
    messages = []
    await report_paper_status(paper, selected, messages.append)
    assert messages == [
        "PAPER BTC | inventory=0.5 | simulated_pnl=-0.5 USDC"
        " | fills=1 | open_quotes=0 | risk_stop=none"
    ]
    assert (await paper.account()).equity == selected.paper_balance - D("0.5")


@pytest.mark.parametrize(
    "data",
    [
        [{"coin": "ETH", "side": "A", "px": "99", "sz": "1", "time": 1, "tid": 1}],
        [{"coin": "BTC", "side": "invalid", "px": "99", "sz": "1", "time": 1, "tid": 1}],
    ],
)
async def test_invalid_public_tape_stops_and_cancels_paper_quotes(tmp_path, data):
    from glyde_mm.client import OneApiError

    stop, placed = asyncio.Event(), asyncio.Event()
    selected = config()

    class TradeSource(Source):
        async def stream(self, subscriptions):
            assert {row["type"] for row in subscriptions} == {"l2Book", "trades"}
            yield {
                "channel": "l2Book",
                "data": {
                    "coin": "BTC",
                    "time": self.wire_time,
                    "levels": [[{"px": "99", "sz": "2"}], [{"px": "101", "sz": "2"}]],
                },
            }
            await placed.wait()
            yield {"channel": "trades", "data": data}
            await asyncio.Event().wait()

    source = TradeSource(selected, stop=stop, placed=placed)
    paper = Paper(selected.paper_balance, stop=stop, placed=placed, stop_on_place=False)
    with pytest.raises(OneApiError, match="trade"):
        await asyncio.wait_for(
            run(
                selected,
                state_directory=tmp_path,
                client_factory=lambda _: source,
                paper_factory=lambda _: paper,
                stop_event=stop,
                report=lambda _: None,
            ),
            2,
        )
    assert len(paper.submissions) == 2 and source.live_orders == []
    assert not paper.fills and not await paper.open_orders()


async def test_live_ping_pong_refuses_before_client_or_cleanup_authority(tmp_path):
    selected = config("live")
    selected = replace(
        selected, strategy_config={**selected.strategy_config, "ping_pong_enabled": True}
    )
    with pytest.raises(ValueError, match="requires paper tape"):
        await run(
            selected,
            state_directory=tmp_path,
            client_factory=lambda _: pytest.fail("no live client for unqualified fill mode"),
            report=lambda _: None,
        )


async def test_strategies_get_glyde_minimum_notional(tmp_path, monkeypatch):
    # 30 Nov 20:46: a skewed ask of $9.9 was refused "Order must have minimum value of $10."
    # because the live strategy context carried no minimum.
    from order_rules_fixture import native_rules

    from glyde_mm import runner

    contexts = []

    class Recorded(runner.StrategyContext):
        def __init__(self, *args, **kwargs):
            super().__init__(*args, **kwargs)
            contexts.append(self)

    monkeypatch.setattr(runner, "StrategyContext", Recorded)
    task, source, _ = await scenario(tmp_path)

    async def meta():
        return {
            "universe": [
                {
                    "name": "BTC",
                    "szDecimals": 2,
                    "glydeOrderRules": native_rules(
                        quantityStep="0.01",
                        minimumNotionalUsd="10",
                        priceTick="0.01",
                        maxPriceDecimals=2,
                    ),
                }
            ]
        }

    source.meta = meta
    # Its $1 quotes now lift to the minimum (7 Dec) and may end the run; either way is fine here.
    with suppress(TimeoutError):
        await asyncio.wait_for(task, 1)
    assert contexts and {context.min_notional for context in contexts} == {D("10")}


async def test_live_stop_while_glyde_is_not_ready_latches_quotes_without_cancelling(
    tmp_path, monkeypatch
):
    # 30 Nov 21:00: the guard stopped the bot on ADAPTER_INTEGRITY_CONFLICT and its stop sent
    # cancels into the paused venue, which held up Glyde's auto-resume. The next start proves
    # or cancels the latched quotes once Glyde is READY.
    monkeypatch.setenv("GLYDE_API_PRIVATE_KEY", "synthetic-not-a-signing-key")
    monkeypatch.setenv("GLYDE_READ_API_KEY", "synthetic-read")
    reports = []
    task, source, _ = await scenario(tmp_path, mode="live", report=reports.append)

    async def engine_ready():
        return not source.live_orders  # READY until quotes rest, then paused.

    source.engine_ready = engine_ready
    await asyncio.wait_for(task, 2)
    assert len(source.live_orders) == 2 and source.cancellations == 0
    state = json.loads(risk_state_path(config("live"), tmp_path).read_text())
    assert state["execution"]["reason"] == "cancel_outcome_unknown"
    assert len(state["execution"]["originals"]) == 2
    assert any("not READY" in line and "2 quote(s) latched" in line for line in reports)


class SleepingClocks:
    """time.time and time.monotonic for a host that sleeps: macOS stops monotonic, Windows not."""

    def __init__(self):
        self.wall, self.monotonic = 1_700_000_000.0, 100.0

    def tick(self, seconds=0.25):
        self.wall += seconds
        self.monotonic += seconds

    def suspend(self, seconds, *, monotonic_counts_sleep=False):
        self.wall += seconds
        if monotonic_counts_sleep:
            self.monotonic += seconds


@pytest.mark.parametrize("monotonic_counts_sleep", [False, True])
def test_a_host_suspend_between_ticks_is_detected_once(monotonic_counts_sleep):
    from glyde_mm.runner import HostSuspended, SuspendDetector

    clocks = SleepingClocks()
    detector = SuspendDetector(wall=lambda: clocks.wall, monotonic=lambda: clocks.monotonic)
    for _ in range(8):
        clocks.tick()
        detector.check()
    clocks.suspend(31 * 60 + 26, monotonic_counts_sleep=monotonic_counts_sleep)
    with pytest.raises(HostSuspended) as suspended:
        detector.check()
    assert 31 * 60 <= suspended.value.seconds <= 32 * 60
    clocks.tick()
    detector.check()  # The wake is reported once; ticking resumes normally.


def test_a_slow_tick_or_small_clock_step_is_not_a_suspend():
    from glyde_mm.runner import SUSPEND_GAP_SECONDS, SuspendDetector

    clocks = SleepingClocks()
    detector = SuspendDetector(wall=lambda: clocks.wall, monotonic=lambda: clocks.monotonic)
    clocks.tick(SUSPEND_GAP_SECONDS / 2)
    detector.check()
    clocks.suspend(SUSPEND_GAP_SECONDS / 2)  # An NTP step, not a sleep.
    detector.check()
    clocks.wall -= 3600  # A backwards wall step is never a suspend.
    detector.check()


@pytest.mark.parametrize("kind", ["SIGHUP", "SIGQUIT"])
async def test_closing_the_terminal_stops_gracefully_like_ctrl_c(tmp_path, monkeypatch, kind):
    # gmm#223: SIGHUP (terminal window closed) killed the bot with its orders left resting.
    import signal

    from glyde_mm import cli

    received = getattr(signal, kind)
    installed, redirected = {}, []
    monkeypatch.setattr(
        signal,
        "signal",
        lambda k, callback: installed.__setitem__(k, callback) if callable(callback) else None,
    )
    monkeypatch.setattr(cli.os, "dup2", lambda source, target: redirected.append(target))

    async def fake_run(config, *, state_directory, stop_event, allow_existing_exposure=False):
        installed[received](received, None)
        await asyncio.wait_for(stop_event.wait(), 1)

    monkeypatch.setattr(cli, "run_strategy", fake_run)
    await cli.run_with_signals(config(), tmp_path)
    # With the terminal gone, output goes to /dev/null so cleanup can't fail on a write.
    assert sorted(redirected) == ([1, 2] if kind == "SIGHUP" else [])


def test_a_stop_before_a_fill_is_re_read_says_the_position_may_have_moved():
    # gmm#242: a fill clears the account until it is re-read; the stop names the last read
    # position and says a fill since is not in it.
    guard = RiskGuard(RiskLimits(max_position=D("0.1")))
    guard.update_account(Account(D(1000), positions={"BTC": D("-0.00086")}))
    guard.account_state = None  # As place_orders leaves it after a fill.
    lines, held = unmanaged_positions(config("live"), guard, "risk_stop")
    assert lines == [
        "LIVE: STOPPED before re-reading the account after a fill; check its position",
        "LIVE: STOPPED HOLDING -0.00086 BTC (short); this position is not managed — "
        "flatten it yourself or restart the bot",
    ]
    assert held == [{"market": 0, "side": "short"}]
    assert unmanaged_positions(config("live"), guard, "stopped") == ([], [])
    assert unmanaged_positions(config("paper"), guard, "risk_stop") == ([], [])


def test_a_daily_loss_stop_names_the_position_it_leaves_unmanaged():
    # gmm#261: the run stopped on daily_loss holding a long that Glyde liquidated 16 min later.
    guard = RiskGuard(RiskLimits(max_position=D("0.1"), max_daily_loss=D(15)))
    guard.update_account(Account(D(100), positions={"BTC": D("0.01738")}))
    with pytest.raises(RiskViolation, match="daily_loss"):
        guard.update_account(Account(D(85), positions={"BTC": D("0.01738")}))
    lines, held = unmanaged_positions(config("live"), guard, "risk_stop")
    assert lines == [
        "LIVE: STOPPED HOLDING +0.01738 BTC (long); this position is not managed — "
        "flatten it yourself or restart the bot",
    ]
    assert held == [{"market": 0, "side": "long"}]
