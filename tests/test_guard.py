"""The jumpbox guard's auto-restart clock (deploy/guard/glyde_mm_guard.py)."""

import importlib.util
from pathlib import Path

GUARD = Path(__file__).parents[1] / "deploy" / "guard" / "glyde_mm_guard.py"
_spec = importlib.util.spec_from_file_location("glyde_mm_guard", GUARD)
assert _spec and _spec.loader
guard = importlib.util.module_from_spec(_spec)
_spec.loader.exec_module(guard)


def first_restart(clock, outage_seconds):
    """Trip during an outage, then report how long READY held before a restart was due."""
    clock.observe(0.0, False)
    clock.tripped()
    clock.observe(outage_seconds - 1, False)
    ready_at = float(outage_seconds)
    for tick in range(0, 300):
        now = ready_at + tick
        clock.observe(now, True)
        if clock.restart_due(now):
            return tick
    raise AssertionError("no restart within 300s of READY")


def test_a_short_halt_restarts_after_twenty_seconds_of_ready():
    # 29 Nov: Prime rolls halt the engine 8-18s; a fixed 120s of READY cost ~2.5 min each.
    assert first_restart(guard.TripClock(), 15) == 20


def test_a_long_halt_still_waits_the_full_ready_window():
    assert first_restart(guard.TripClock(), 300) == 120


def test_a_short_halt_restarts_at_twenty_seconds_whatever_the_bot_latched():
    # 29 Nov 11:28: a roll trip leaves a cancel latch, which kept the 120s wait. Startup resolves
    # the latch in 1-2s, or stays stopped without quoting, so the guard no longer reads it.
    assert not hasattr(guard, "bot_latched")
    assert first_restart(guard.TripClock(), 15) == 20


def test_a_trip_whose_outage_the_guard_never_saw_waits_the_full_window():
    clock = guard.TripClock()  # e.g. the guard restarted while the bot was tripped
    for tick in range(0, 200):
        clock.observe(float(tick), True)
        if clock.restart_due(float(tick)):
            break
    assert tick == 120


def test_a_second_outage_before_restart_resets_ready_and_keeps_the_longest():
    clock = guard.TripClock()
    clock.observe(0.0, False)
    clock.tripped()
    clock.observe(10.0, True)  # 10s outage
    clock.observe(15.0, False)  # a second outage, 60s long
    clock.observe(75.0, True)
    assert not clock.restart_due(95.0)
    assert clock.restart_due(195.0)


def test_a_placement_is_seen_in_the_book_whatever_the_price_spelling():
    # 2 Dec 01:26: openOrders began spelling limitPx "59688.0" while glydeBook kept "59688", so
    # string matching never saw a placement and latency.jsonl went silent.
    book = {"bids": [{"px": "59688", "sz": "0.00017"}], "asks": [{"px": "59749.5", "sz": "0.0002"}]}
    assert guard.in_book({"side": "B", "px": "59688.0"}, book)
    assert guard.in_book({"side": "A", "px": "59749.50"}, book)
    assert not guard.in_book({"side": "A", "px": "59688.0"}, book)


def test_a_live_unit_that_should_run_but_does_not_is_stalled():
    # 9 Dec 14:25: the guard's restart hit a second outage, preflight failed five times and
    # systemd marked the unit failed. No trip was pending, so nothing ever started it again.
    assert guard.stalled("failed", "enabled", trip_pending=False)
    assert guard.stalled("inactive", "enabled", trip_pending=False)
    assert not guard.stalled("active", "enabled", trip_pending=False)
    assert not guard.stalled("activating", "enabled", trip_pending=False)
    # A trip has its own restart path; a deliberate stop disables the unit.
    assert not guard.stalled("failed", "enabled", trip_pending=True)
    assert not guard.stalled("inactive", "disabled", trip_pending=False)
    # A daily-loss stop exits non-zero too, but waits for a person.
    assert not guard.stalled("failed", "enabled", trip_pending=False, halted=True)


def test_the_daily_loss_flag_is_read_from_the_bots_persisted_state(tmp_path, monkeypatch):
    monkeypatch.setattr(guard, "BOT_STATE", tmp_path)
    assert not guard.loss_halted()
    (tmp_path / "live-abc.json").write_text('{"day": "2026-12-09", "loss_halted": false}')
    assert not guard.loss_halted()
    (tmp_path / "live-abc.json").write_text('{"day": "2026-12-09", "loss_halted": true}')
    assert guard.loss_halted()


def test_a_stalled_unit_restarts_after_the_ready_window_and_not_again_before_the_next():
    clock = guard.TripClock()
    clock.observe(0.0, False)
    clock.tripped()
    clock.observe(300.0, True)  # a 300 s outage: the full window applies
    assert not guard.recovery_due(clock, 419.0, None)
    assert guard.recovery_due(clock, 420.0, None)
    # A start that fails again waits another full window rather than retrying every poll.
    assert not guard.recovery_due(clock, 421.0, last_attempt=420.0)
    assert guard.recovery_due(clock, 540.0, last_attempt=420.0)
