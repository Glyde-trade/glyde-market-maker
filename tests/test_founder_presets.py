"""Founder presets stay loadable live configs with distinct logic and sane caps."""

import shutil
import subprocess
from pathlib import Path

import pytest

from glyde_mm.config import load_config
from glyde_mm.strategies.factory import validate_strategy_config

ROOT = Path(__file__).parents[1]
PRESETS = sorted((ROOT / "configs/founders").glob("*.yaml"))
OWNER = "0x" + "1" * 40
VAULT = "0x" + "2" * 40


def materialize(path: Path, tmp_path: Path) -> Path:
    text = (
        path.read_text()
        .replace("REPLACE_WITH_YOUR_PUBLIC_GLYDE_ACCOUNT_ADDRESS", OWNER)
        .replace("REPLACE_WITH_YOUR_ASSIGNED_PUBLIC_VAULT_ADDRESS", VAULT)
        .replace("REPLACE_LOWER_PRICE", "57000")
        .replace("REPLACE_UPPER_PRICE", "61000")
    )
    out = tmp_path / path.name
    out.write_text(text)
    return out


def test_six_presets_ship():
    assert [p.stem for p in PRESETS] == [
        "adaptive-vol",
        "deep-book",
        "grid-wall",
        "hl-anchored",
        "inventory-shy",
        "tight-ladder",
    ]


@pytest.mark.parametrize("path", PRESETS, ids=lambda p: p.stem)
def test_preset_is_a_bounded_live_btc_config(path, tmp_path):
    text = path.read_text()
    assert text.startswith(f"# Founder preset: {path.stem}\n")
    assert "private_key" not in text.replace("private_key_env", "")
    config = load_config(materialize(path, tmp_path))
    assert config.mode == "live" and config.symbol == "BTC"
    assert config.private_key_env == "GLYDE_API_PRIVATE_KEY"
    risk = config.risk
    assert risk.max_position > 0 and risk.max_order_notional > 0 and risk.max_daily_loss > 0
    validate_strategy_config(config.strategy, config.strategy_config)


@pytest.mark.parametrize("path", PRESETS, ids=lambda p: p.stem)
def test_a_preset_on_a_small_account_holds_at_most_three_times_its_equity(path, tmp_path):
    # gmm#261: hl-anchored's 0.02 BTC cap let a small account build a long ~10x its equity.
    from decimal import Decimal as D

    from glyde_mm.models import Account, Book, Level
    from glyde_mm.risk import RiskGuard, RiskLimits

    config = load_config(materialize(path, tmp_path))
    assert config.risk.max_leverage <= 3
    guard = RiskGuard(RiskLimits.from_config(config.risk), clock=lambda: 0.0)
    guard.update_book(Book("BTC", (Level(D(58999), D(1)),), (Level(D(59001), D(1)),), 0, 0.0))
    guard.update_account(Account(D(50), received_at=0.0))
    assert guard.position_cap("BTC") * 59000 <= 3 * 50


def test_presets_use_varied_logic():
    signatures = set()
    for path in PRESETS:
        text = path.read_text()
        strategy = next(line for line in text.splitlines() if line.startswith("strategy:"))
        reference = "reference_source: hyperliquid" in text
        signatures.add((strategy, reference))
    assert len(signatures) >= 5


@pytest.mark.parametrize("path", PRESETS, ids=lambda p: p.stem)
def test_setup_paper_copy_loads_without_account_details(path, tmp_path):
    # founder-setup.sh --paper only flips the mode and fills the grid band; no owner, vault or key.
    text = path.read_text().replace("mode: live", "mode: paper", 1)
    text = text.replace("REPLACE_LOWER_PRICE", "57000").replace("REPLACE_UPPER_PRICE", "61000")
    out = tmp_path / "paper.yaml"
    out.write_text(text)
    config = load_config(out)
    assert config.mode == "paper" and config.symbol == "BTC"
    validate_strategy_config(config.strategy, config.strategy_config)


def menu_line(path: Path) -> str:
    lines = [line for line in path.read_text().splitlines() if line.startswith("# Menu: ")]
    assert len(lines) == 1, f"{path.name} needs exactly one '# Menu: ' line"
    return lines[0].removeprefix("# Menu: ")


def percent(value) -> str:
    return f"{float(value) * 100:.2f}".rstrip("0").rstrip(".") + "%"


@pytest.mark.parametrize("path", PRESETS, ids=lambda p: p.stem)
def test_setup_menu_line_matches_the_preset(path):
    # gmm#193: the setup menu described old level counts and ranges for four presets.
    import yaml

    config = yaml.safe_load(path.read_text())
    strategy, menu = config["strategy_config"], menu_line(path)
    levels = strategy.get("order_levels", strategy.get("levels"))
    assert f"{levels} " in menu, (path.stem, menu)
    if config["strategy"] == "pure_market_making":
        first = float(strategy["bid_spread"])
        last = first + float(strategy["order_level_spread"]) * (levels - 1)
        span = f"{percent(first)}–{percent(last)}"
        assert span in menu, (path.stem, menu, span)
        docs = (ROOT / "docs/founders.md").read_text()
        row = next(line for line in docs.splitlines() if line.startswith(f"| `{path.stem}`"))
        assert span in row, (path.stem, row, span)


def test_setup_menu_reads_preset_menu_lines():
    script = (ROOT / "scripts/founder-setup.sh").read_text()
    assert "DESCRIPTIONS=(" not in script and "# Menu: " in script


SETUP = ROOT / "scripts/founder-setup.sh"


def stub(directory, name, body):
    path = directory / name
    path.write_text("#!/bin/sh\n" + body + "\n")
    path.chmod(0o755)


def setup_with(tmp_path, *args, tools):
    """Run founder-setup.sh with only the stub tools on PATH (no network, nothing installed)."""
    bin_dir = tmp_path / "bin"
    bin_dir.mkdir(exist_ok=True)
    for name, body in tools.items():
        stub(bin_dir, name, body)
    env = {"PATH": str(bin_dir), "HOME": str(tmp_path)}
    return subprocess.run(
        ["/bin/bash", str(SETUP), *args], env=env, capture_output=True, text=True, timeout=30
    )


OLD_PYTHON = "exit 1"  # Fails the >= 3.11 probe, like Ubuntu 22.04's 3.10.
NEW_PYTHON = "exit 0"
RECORD = 'echo "$0 $*" >> "$HOME/calls"'


def test_setup_stops_plainly_without_python_3_11(tmp_path):
    # gmm#208: pipx on Python 3.10 failed with "Cannot determine package name from spec".
    done = setup_with(
        tmp_path, "--paper", "deep-book", tools={"pipx": RECORD, "python3": OLD_PYTHON}
    )
    assert done.returncode != 0
    assert "Python 3.11 or newer" in done.stderr
    assert not (tmp_path / "calls").exists()


def test_setup_gives_pipx_a_python_3_11_or_newer(tmp_path):
    tools = {"pipx": RECORD, "python3": OLD_PYTHON, "python3.12": NEW_PYTHON, "glyde-mm": "exit 3"}
    setup_with(tmp_path, "--paper", "deep-book", tools=tools)
    install = [
        line for line in (tmp_path / "calls").read_text().splitlines() if " install " in line
    ]
    assert install and "--python python3.12" in install[0]


def test_setup_prefers_uv_which_brings_its_own_python(tmp_path):
    tools = {"uv": RECORD, "pipx": RECORD, "python3": OLD_PYTHON, "glyde-mm": "exit 3"}
    setup_with(tmp_path, "--paper", "deep-book", tools=tools)
    calls = (tmp_path / "calls").read_text()
    assert "uv tool install" in calls and "pipx install" not in calls


def test_new_key_replaces_a_saved_key_only_from_a_terminal(tmp_path):
    # gmm#209: re-running setup kept an expired key and no option replaced it.
    script = SETUP.read_text()
    assert "--new-key" in script.split("set -euo pipefail")[0]  # Documented in the header.
    preset = tmp_path / "glyde-mm/deep-book"
    preset.mkdir(parents=True)
    (preset / "live.yaml").write_text(f"owner: '0x{'1' * 40}'\nvault_address: '0x{'2' * 40}'\n")
    (preset / ".agent-key").write_text("0x" + "3" * 64)
    tools = {"uv": "exit 0", "glyde-mm": "exit 0", "python3": NEW_PYTHON}
    for name in ("mkdir", "chmod", "dirname", "sed", "grep", "cat"):
        tools[name] = f'exec {shutil.which(name)} "$@"'
    done = setup_with(tmp_path, "--new-key", "deep-book", tools=tools)
    # The saved addresses are reused; only the key is asked for, hidden, so a pipe is refused.
    assert done.returncode != 0 and "type the API key hidden" in done.stderr, done.stderr


def test_new_key_cannot_combine_with_paper(tmp_path):
    done = setup_with(tmp_path, "--paper", "--new-key", "deep-book", tools={"python3": NEW_PYTHON})
    assert done.returncode != 0 and "--new-key" in done.stderr


def test_signing_stop_names_the_real_way_to_replace_the_key():
    from glyde_mm import cli
    from glyde_mm.client import SigningRefused

    hint = cli.risk_stop_hint(
        SigningRefused("exchange refused the action (AGENT_EXPIRED)", "AGENT_EXPIRED")
    )
    assert "founder-setup.sh --new-key" in hint and "env file" not in hint
    docs = (ROOT / "docs/founders.md").read_text()
    assert "--new-key" in docs and "env file" not in docs


@pytest.mark.parametrize("command", ["paper", "run", "doctor", "preflight", "stop", "live-wizard"])
def test_every_first_run_command_explains_itself(command, capsys):
    # gmm#210: these subcommands had no description in glyde-mm --help.
    from glyde_mm import cli

    with pytest.raises(SystemExit):
        cli.main(["--help"])
    top = capsys.readouterr().out
    line = next(row for row in top.splitlines() if row.strip().startswith(command + " "))
    assert len(line.split(None, 1)[1]) > 10
    with pytest.raises(SystemExit):
        cli.main([command, "--help"])
    assert "YAML config" in capsys.readouterr().out
