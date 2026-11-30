"""scripts/report-bug.sh redacts everything it shows or posts to the public repo."""

import json
import os
import subprocess
from pathlib import Path

import pytest

SCRIPT = Path(__file__).parents[1] / "scripts/report-bug.sh"
KEY = "4c0883a69102937d6231471b5dbb6204fe5129617082792ae468d01a3f362318"
OWNER = "0x" + "1" * 40
VAULT = "0x" + "2" * 40
SECRETS = [
    KEY,
    OWNER[2:],
    VAULT[2:],
    "abcdefghijklmnopqrstuvwxyz123456",
    "gk_live_9f8e7d6c5b4a",
    "rk-123456789",
    "eyJhbGciOiJIUzI1NiJ9",
    "1234.56",
    "10432.11",
    "hooks.slack.com",
    "0xabc",
]
LEAKY = f"""\
key 0x{KEY} bare {KEY} signature 0x{KEY}{KEY}1b
owner {OWNER} vault={VAULT}
{{"action":{{"type":"order"}},"signature":{{"r":"0xabc","s":"0xdef","v":27}}}}
Authorization: Bearer abcdefghijklmnopqrstuvwxyz123456
GLYDE_READ_API_KEY=gk_live_9f8e7d6c5b4a
"read_api_key": "rk-123456789"
token eyJhbGciOiJIUzI1NiJ9.eyJzdWIiOiIxMjM0NTY3ODkwIn0.abcdefghijk
{{"accountValue":"1234.56","withdrawable": "99.1"}} equity=10432.11 balance: 500
webhook https://hooks.slack.com/services/T000/B000/XXXX
"""


def run(*args, stdin="", env=None, cwd=None):
    return subprocess.run(
        ["bash", str(SCRIPT), *args],
        input=stdin,
        capture_output=True,
        text=True,
        timeout=60,
        env={**os.environ, **(env or {})},
        cwd=cwd,
    )


def assert_clean(text):
    for secret in SECRETS:
        assert secret not in text, secret


def test_redact_filter_removes_keys_addresses_tokens_and_balances():
    result = run("--redact", stdin=LEAKY)
    assert result.returncode == 0, result.stderr
    assert_clean(result.stdout)
    assert "0x<redacted-address>" in result.stdout
    assert "<redacted-amount>" in result.stdout


def test_redact_keeps_what_the_lead_needs_to_debug():
    line = "oid 123456 cloid 0x676d6d3100000000000000000000abcd px 60123.5 sz 0.0003 RateLimited"
    assert run("--redact", stdin=line).stdout.strip() == line


@pytest.fixture
def bot_dir(tmp_path):
    bot = tmp_path / "home/glyde-mm/tight-ladder"
    run_dir = bot / ".glyde-mm/logs/run-1"
    run_dir.mkdir(parents=True)
    (bot / "live.yaml").write_text(
        f"# Founder preset: tight-ladder\nmode: live\nowner: '{OWNER}'\n"
        f"vault_address: '{VAULT}'\nstrategy: pure_market_making\nrisk:\n  max_daily_loss: '15'\n"
    )
    (bot / "run.log").write_text(LEAKY + "Unable to run: RiskViolation: cancel_outcome_unknown\n")
    events = [
        {"event": "strategy_started", "owner": OWNER},
        {"event": "run_ended", "outcome": "risk_stop", "equity": "10432.11"},
    ]
    (run_dir / "events.jsonl").write_text("".join(json.dumps(e) + "\n" for e in events))
    return bot


def test_bot_stop_dry_run_is_redacted_and_titled(bot_dir, tmp_path):
    env = {"GLYDE_API": "http://127.0.0.1:9", "HOME": str(tmp_path / "home"), "GH_TOKEN": ""}
    env["PATH"] = "/usr/bin:/bin"
    result = run("--dry-run", "--what", f"stopped, key {KEY}", str(bot_dir), env=env)
    assert result.returncode == 0, result.stderr
    out = result.stdout
    assert "Title: [bot-stop] tight-ladder: RiskViolation: cancel_outcome_unknown" in out
    assert "| Glyde build | `unreachable` |" in out
    assert_clean(out)
    body = Path(out.split("Saved at: ", 1)[1].split()[0]).read_text()
    assert_clean(body)
    assert str(tmp_path) not in body


def test_bug_needs_a_title_and_redacts_attachments(tmp_path):
    env = {"GLYDE_API": "http://127.0.0.1:9", "PATH": "/usr/bin:/bin", "HOME": str(tmp_path)}
    assert run("--kind", "bug", "--dry-run", env=env, cwd=tmp_path).returncode == 2
    log = tmp_path / "console.log"
    log.write_text(LEAKY)
    result = run(
        "--kind", "bug", "--area", "tp-sl", "--title", "TP not attached",
        "--attach", str(log), "--dry-run", env=env, cwd=tmp_path,
    )  # fmt: skip
    assert result.returncode == 0, result.stderr
    assert "Title: [bug] tp-sl: TP not attached" in result.stdout
    assert_clean(result.stdout)
    saved = Path(result.stdout.split("Saved at: ", 1)[1].split()[0])
    assert saved.parent == tmp_path / "glyde-mm/reports"


@pytest.fixture
def clean_paper_dir(tmp_path):
    bot = tmp_path / "home/glyde-mm/tight-ladder"
    run_dir = bot / "paper/.glyde-mm/logs/run-1"
    run_dir.mkdir(parents=True)
    (bot / "paper/paper.yaml").write_text("# Founder preset: tight-ladder\nmode: paper\n")
    (bot / "paper/paper.log").write_text("PAPER RESULT | outcome=stopped | quotes=20\n")
    # The bot writes compact JSON lines.
    (run_dir / "events.jsonl").write_text(
        '{"event":"strategy_started"}\n{"event":"run_ended","outcome":"stopped"}\n'
    )
    return bot


def test_a_run_that_ended_normally_is_not_a_bot_stop(clean_paper_dir, tmp_path):
    env = {"GLYDE_API": "http://127.0.0.1:9", "HOME": str(tmp_path / "home")}
    env["PATH"] = "/usr/bin:/bin"
    untitled = run("--dry-run", "--what", "quotes vanished", str(clean_paper_dir), env=env)
    assert untitled.returncode == 2
    assert "--kind bug" in untitled.stderr
    titled = run(
        "--dry-run", "--area", "quote-refresh", "--title", "quotes vanished for 50s",
        str(clean_paper_dir), env=env,
    )  # fmt: skip
    assert titled.returncode == 0, titled.stderr
    assert "Title: [bug] quote-refresh: quotes vanished for 50s" in titled.stdout
    assert "| Preset | `tight-ladder` |" in titled.stdout
    assert "| Run outcome | `stopped` |" in titled.stdout


def test_bot_stop_needs_a_bot_folder(tmp_path):
    env = {"GLYDE_API": "http://127.0.0.1:9", "PATH": "/usr/bin:/bin", "HOME": str(tmp_path)}
    assert run("--kind", "bot-stop", "--dry-run", env=env, cwd=tmp_path).returncode == 2
    assert run("--dry-run", "--title", "x", str(tmp_path), env=env).returncode == 2


FAKE_GH = """#!/usr/bin/env bash
echo "$*" >> "$GH_CALLS"
case "$1 $2" in
  "auth status") exit "${GH_AUTH_EXIT:-0}" ;;
  "issue list") exit 0 ;;
  "issue create")
    if [[ "$*" == *--label* ]]; then echo "could not add label: permission denied" >&2; exit 1; fi
    if [[ -n "${GH_REFUSE:-}" ]]; then echo "GraphQL: Resource not accessible" >&2; exit 1; fi
    echo "https://github.com/Glyde-trade/glyde-market-maker/issues/999" ;;
esac
"""


def post_as_outsider(tmp_path, **gh_env):
    bin_dir = tmp_path / "bin"
    bin_dir.mkdir()
    (bin_dir / "gh").write_text(FAKE_GH)
    (bin_dir / "gh").chmod(0o755)
    calls = tmp_path / "gh-calls"
    env = {"GLYDE_API": "http://127.0.0.1:9", "HOME": str(tmp_path), "GH_CALLS": str(calls)}
    env["PATH"] = f"{bin_dir}:/usr/bin:/bin"
    result = run(
        "--kind", "bug", "--area", "deposits", "--title", "Deposit stuck", "--what",
        "awaiting credit", "--yes", env={**env, **gh_env}, cwd=tmp_path,
    )  # fmt: skip
    return result, calls.read_text().splitlines()


def test_an_outsider_without_label_access_still_files_the_issue(tmp_path):
    result, calls = post_as_outsider(tmp_path)
    assert result.returncode == 0, result.stderr
    creates = [c for c in calls if c.startswith("issue create")]
    assert len(creates) == 2
    assert "--label bug" in creates[0]
    assert "--label" not in creates[1]
    assert "issues/999" in result.stdout


def prefilled_link(stdout):
    from urllib.parse import parse_qs, urlparse

    url = next(w for w in stdout.split() if w.startswith("https://github.com/") and "?" in w)
    assert url.startswith("https://github.com/Glyde-trade/glyde-market-maker/issues/new?")
    return parse_qs(urlparse(url).query)


def test_a_refused_issue_falls_back_to_a_prefilled_browser_link(tmp_path):
    result, _ = post_as_outsider(tmp_path, GH_REFUSE="1")
    assert result.returncode == 0, result.stderr
    assert "nothing was posted" in result.stdout
    query = prefilled_link(result.stdout)
    assert query["title"] == ["[bug] deposits: Deposit stuck"]
    assert "awaiting credit" in query["body"][0]


def test_no_gh_login_gets_the_same_prefilled_link(tmp_path):
    result, calls = post_as_outsider(tmp_path, GH_AUTH_EXIT="1")
    assert result.returncode == 0, result.stderr
    assert not [c for c in calls if c.startswith("issue create")]
    assert "awaiting credit" in prefilled_link(result.stdout)["body"][0]
