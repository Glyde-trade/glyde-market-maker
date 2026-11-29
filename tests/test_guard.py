"""The jumpbox guard's auto-restart clock (deploy/guard/glyde_mm_guard.py)."""

import importlib.util
import json
from pathlib import Path

import pytest

GUARD = Path(__file__).parents[1] / "deploy" / "guard" / "glyde_mm_guard.py"
_spec = importlib.util.spec_from_file_location("glyde_mm_guard", GUARD)
assert _spec and _spec.loader
guard = importlib.util.module_from_spec(_spec)
_spec.loader.exec_module(guard)


def first_restart(clock, outage_seconds, *, latched=False):
    """Trip during an outage, then report how long READY held before a restart was due."""
    clock.observe(0.0, False)
    clock.tripped()
    clock.observe(outage_seconds - 1, False)
    ready_at = float(outage_seconds)
    for tick in range(0, 300):
        now = ready_at + tick
        clock.observe(now, True)
        if clock.restart_due(now, latched):
            return tick
    raise AssertionError("no restart within 300s of READY")


def test_a_short_halt_restarts_after_twenty_seconds_of_ready():
    # 29 Nov: Prime rolls halt the engine 8-18s; a fixed 120s of READY cost ~2.5 min each.
    assert first_restart(guard.TripClock(), 15) == 20


def test_a_long_halt_still_waits_the_full_ready_window():
    assert first_restart(guard.TripClock(), 300) == 120


def test_a_latched_bot_waits_the_full_ready_window_after_a_short_halt():
    assert first_restart(guard.TripClock(), 15, latched=True) == 120


def test_a_trip_whose_outage_the_guard_never_saw_waits_the_full_window():
    clock = guard.TripClock()  # e.g. the guard restarted while the bot was tripped
    for tick in range(0, 200):
        clock.observe(float(tick), True)
        if clock.restart_due(float(tick), False):
            break
    assert tick == 120


def test_a_second_outage_before_restart_resets_ready_and_keeps_the_longest():
    clock = guard.TripClock()
    clock.observe(0.0, False)
    clock.tripped()
    clock.observe(10.0, True)  # 10s outage
    clock.observe(15.0, False)  # a second outage, 60s long
    clock.observe(75.0, True)
    assert not clock.restart_due(95.0, False)
    assert clock.restart_due(195.0, False)


@pytest.mark.parametrize(
    ("rows", "latched"),
    [([{"execution": None}], False), ([{"execution": {"reason": "x"}}], True), (["{"], True)],
)
def test_bot_latch_reads_the_persisted_execution(tmp_path, monkeypatch, rows, latched):
    monkeypatch.setattr(guard, "BOT_STATE", tmp_path)
    for i, row in enumerate(rows):
        text = row if isinstance(row, str) else json.dumps(row)
        (tmp_path / f"live-{i}.json").write_text(text)
    assert guard.bot_latched() is latched
