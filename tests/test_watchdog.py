"""The jumpbox quote watchdog (deploy/watchdog/glyde-mm-watchdog), run against stub commands."""

import os
import shutil
import subprocess
from pathlib import Path

import pytest

WATCHDOG = Path(__file__).parents[1] / "deploy" / "watchdog" / "glyde-mm-watchdog"
pytestmark = pytest.mark.skipif(shutil.which("jq") is None, reason="needs jq")


def run(tmp_path, journal):
    bin_dir = tmp_path / "bin"
    bin_dir.mkdir()
    stubs = {
        "systemctl": 'case "$1" in is-active) exit 0;; show) echo 0;; *) echo "$1" >&2;; esac',
        # Only the current run's whole journal (its invocation, no time window) holds the pause.
        "journalctl": (
            'case "$*" in *--since*) ;; *_SYSTEMD_INVOCATION_ID=0*) '
            f"printf '%s\\n' {journal!r};; *) ;; esac"
        ),
        "curl": 'case "$*" in *health*) echo \'{"state":"READY"}\';; *) echo "[]";; esac',
    }
    for name, body in stubs.items():
        (bin_dir / name).write_text(f"#!/bin/bash\n{body}\n")
        (bin_dir / name).chmod(0o755)
    config = tmp_path / "bot.yaml"
    config.write_text("owner: '0xowner'\n")
    state = tmp_path / "misses"
    variables = dict(os.environ)
    variables.update(
        PATH=f"{bin_dir}:{os.environ['PATH']}",
        GLYDE_MM_CONFIG=str(config),
        GLYDE_MM_WATCHDOG_STATE=str(state),
    )
    result = subprocess.run(["bash", str(WATCHDOG)], env=variables, capture_output=True, text=True)
    return result, state


def test_a_fast_market_pause_is_not_a_missed_quote(tmp_path):
    # 3 Dec 07:07: the watchdog restarted the bot four minutes into a fast-market pause.
    result, state = run(tmp_path, "LIVE BTC: fast market (34 bp in 60 s); quotes pulled")
    assert result.returncode == 0
    assert "fast-market pause" in result.stderr and not state.exists()


def test_no_quotes_after_the_market_calmed_counts_a_miss(tmp_path):
    result, state = run(tmp_path, "LIVE BTC: market calm for 120 s; quoting resumed")
    assert result.returncode == 0
    assert "miss 1/5" in result.stderr and state.read_text().strip() == "1"


def test_a_pause_longer_than_half_an_hour_is_still_a_pause(tmp_path):
    # 3 Dec 10:15: a 35-minute fast market (every HL minute over 25 bp) aged the pause line out of
    # a 30-minute lookback and the watchdog restarted a correctly paused bot.
    result, state = run(tmp_path, "LIVE BTC: fast market (27 bp in 60 s); quotes pulled")
    assert "fast-market pause" in result.stderr and not state.exists()
