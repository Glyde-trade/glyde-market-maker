"""Public fake-API checks and exact config-receipt live admission."""

import json
import socket
import time
from collections.abc import Mapping
from contextlib import asynccontextmanager
from dataclasses import replace
from decimal import Decimal as D

import httpx
import pytest
import yaml
from order_rules_fixture import native_rules

from glyde_mm import cli, market_preflight
from glyde_mm.client import OneApiClient
from glyde_mm.config import Config, MarketConfig, RiskConfig
from glyde_mm.market_preflight import MarketPreflightRequired, check, config_hash, require_preflight
from glyde_mm.models import bot_client_order_id
from glyde_mm.runner import run
from glyde_mm.testing import FakeOneApiServer


@pytest.fixture(autouse=True)
def offline(monkeypatch):
    def refused(*args, **kwargs):
        raise AssertionError("preflight cannot sign, read keys or connect to the network")

    monkeypatch.setattr(socket.socket, "connect", refused)
    monkeypatch.setattr(socket.socket, "connect_ex", refused)
    monkeypatch.setattr(Config, "secret", refused)
    monkeypatch.setenv("GLYDE_API_PRIVATE_KEY", "never-read-trading-value")
    monkeypatch.setenv("GLYDE_READ_API_KEY", "never-read-private-value")


def selected():
    return Config(
        mode="live",
        owner="0x" + "1" * 40,
        vault_address="0x" + "2" * 40,
        strategy_config={"order_amount": "0.2", "inventory_skew_enabled": False},
        risk=RiskConfig(max_position=D(1), max_order_notional=D(25)),
    )


class Public:
    def __init__(self, metadata=None):
        self.fake = FakeOneApiServer(timestamp_ms=time.time_ns() // 1_000_000)
        self.fake.set_book("BTC", bids=[("99", "10")], asks=[("101", "10")])
        self.metadata = metadata
        self.requests = []
        self.equity = "250.0"
        self.open_orders = []
        self.health = (200, {"state": "READY", "reason": None})
        self.health_reads = 0
        self.ready_after = None  # Health turns READY on this read (1-based), if set.

    def handle(self, request):
        if request.method == "GET" and request.url.path.endswith("/health"):
            self.health_reads += 1
            if self.ready_after is not None and self.health_reads >= self.ready_after:
                self.health = (200, {"state": "READY", "reason": None})
            status, health = self.health
            if health is None:
                raise httpx.ConnectError("health unreachable", request=request)
            return httpx.Response(status, json=health)
        body = json.loads(request.content)
        assert request.url.path.endswith("/info")
        assert "X-Glyde-API-Key" not in request.headers
        self.requests.append(body)
        if body["type"] == "clearinghouseState":
            # Glyde answers an address's equity publicly; the preflight sends no key for it.
            assert body["user"] == "0x" + "1" * 40
            return httpx.Response(200, json={"marginSummary": {"accountValue": self.equity}})
        if body["type"] == "openOrders":
            # Resting orders are public by address too; still no key.
            assert body["user"] == "0x" + "1" * 40
            return httpx.Response(200, json=self.open_orders)
        assert body["type"] in {"meta", "l2Book"} and "user" not in body
        result = self.fake.info(body)
        if body["type"] == "meta":
            if self.metadata is not None:
                result = self.metadata
            else:
                result["universe"][0]["glydeOrderRules"] = native_rules()
        return httpx.Response(200, json=result)

    @asynccontextmanager
    async def factory(self, config):
        async with httpx.AsyncClient(transport=httpx.MockTransport(self.handle)) as http:
            async with OneApiClient(config, http_client=http) as client:
                yield client


async def test_public_pass_records_exact_hash_without_private_or_signing(tmp_path):
    config = selected()
    public, lines = Public(), []
    assert await check(config, tmp_path, client_factory=public.factory, report=lines.append) == 0
    assert len(lines) == 1 and lines[0].startswith(f"PASS {config_hash(config)}")
    assert "GLYDE_API_PRIVATE_KEY=present" in lines[0] and "tick=" in lines[0]
    assert "never-read" not in lines[0]
    assert [r["type"] for r in public.requests] == [
        "meta",
        "l2Book",
        "clearinghouseState",
        "openOrders",
    ]
    require_preflight(config, tmp_path)
    receipt = next(tmp_path.glob("preflight-*.json"))
    assert receipt.stat().st_mode & 0o777 == 0o600
    assert "never-read" not in receipt.read_text()


@pytest.mark.parametrize(
    "changes,fix",
    [
        (
            {
                "strategy_config": {"order_amount": "0.0001"},
                "risk": RiskConfig(max_position=D(1), max_order_notional=D(10)),
            },
            "max_order_notional 10 is below minimumNotionalUsd",
        ),
        ({"strategy_config": {"order_amount": "0.001001"}}, "order_amount must be a multiple"),
        (
            {"risk": RiskConfig(max_position=D(1), max_order_notional=D(5))},
            "max_order_notional 5 is below minimumNotionalUsd",
        ),
        (
            {
                "strategy_config": {"order_amount": "0.1", "order_levels": 4},
                "risk": RiskConfig(max_position=D("0.3"), max_order_notional=D(25)),
            },
            "max_position",
        ),
    ],
)
async def test_exact_configuration_fixes_no_receipt(tmp_path, changes, fix):
    config, lines = replace(selected(), **changes), []
    assert await check(config, tmp_path, client_factory=Public().factory, report=lines.append) == 1
    assert any(fix in line for line in lines)
    assert not any(line.startswith("PASS") for line in lines)
    with pytest.raises(MarketPreflightRequired):
        require_preflight(config, tmp_path)


@pytest.mark.parametrize(
    "strategy_config,sized",
    [
        # 7 Dec 06:29: at BTC ~48.3k a skewed 2 x 0.00026 quote cost 25.12 over a 25 cap, and
        # every restart failed. Quotes shrink to fit the cap, so preflight passes and says so.
        ({"order_amount": "0.2"}, "level 1 sized to 0.24752 to fit max_order_notional 25"),
        ({"order_amount": "1", "inventory_skew_enabled": False}, "level 1 sized to 0.24752"),
        (
            {
                "order_amount": "0.11",
                "order_levels": 2,
                "order_level_amount": "0.2",
                "inventory_skew_enabled": False,
            },
            "level 2 sized to 0.24752",
        ),
    ],
)
async def test_a_quote_over_the_order_size_cap_is_sized_down_not_refused(
    tmp_path, strategy_config, sized
):
    config, lines = replace(selected(), strategy_config=strategy_config), []
    assert await check(config, tmp_path, client_factory=Public().factory, report=lines.append) == 0
    assert lines[0].startswith("PASS") and sized in lines[0]
    require_preflight(config, tmp_path)


async def test_a_small_account_caps_max_position_by_leverage_and_warns_on_the_loss_stop(
    tmp_path,
):
    # gmm#261: max_position 0.02 BTC on a small account was ~10x equity, and a 15 USDC daily
    # loss stop on it ended in a liquidation for ~4x that. Equity 10 at mid 100 and 3x caps 1
    # BTC to 0.3; a 6 USDC loss stop is over half the equity, so preflight warns loudly.
    config = replace(
        selected(),
        risk=RiskConfig(max_position=D(1), max_order_notional=D(25), max_daily_loss=D(6)),
    )
    public, lines = Public(), []
    public.equity = "10"
    assert await check(config, tmp_path, client_factory=public.factory, report=lines.append) == 0
    assert "max_position capped to 0.3 by max_leverage 3 at equity 10" in lines[-1]
    [warning] = [line for line in lines if line.startswith("WARNING:")]
    assert "max_daily_loss 6 is over half the account equity 10" in warning
    public.equity = "250"
    lines.clear()
    assert await check(config, tmp_path, client_factory=public.factory, report=lines.append) == 0
    assert len(lines) == 1 and "capped" not in lines[0]


@pytest.mark.parametrize(
    "market,fix",
    [
        ({"name": "BTC", "szDecimals": 5}, "glydeOrderRules unavailable"),
        ({"name": "BTC", "szDecimals": True}, "szDecimals"),
        ({"name": "BTC", "szDecimals": 5, "minOrderSize": "0.001"}, "unavailable"),
        ({"name": "BTC", "szDecimals": 5, "glydeOrderRules": {}}, "version 1 fields"),
    ],
)
async def test_unknown_or_invalid_venue_rules_never_guess_pass(tmp_path, market, fix):
    lines = []
    assert (
        await check(
            selected(),
            tmp_path,
            client_factory=Public({"universe": [market]}).factory,
            report=lines.append,
        )
        == 1
    )
    assert any(fix in line for line in lines)
    assert not list(tmp_path.glob("preflight-*.json"))


async def test_names_iteration_never_reads_credential_values(tmp_path, monkeypatch):
    public = Public()
    # Construct HTTP transport before replacing the environment with a names-only mapping.
    async with httpx.AsyncClient(transport=httpx.MockTransport(public.handle)) as http:

        @asynccontextmanager
        async def factory(config):
            yield OneApiClient(config, http_client=http)

        class NamesOnly(Mapping):
            def __iter__(self):
                return iter(("GLYDE_API_PRIVATE_KEY", "GLYDE_READ_API_KEY"))

            def __len__(self):
                return 2

            def __getitem__(self, key):
                raise AssertionError("credential value accessed")

        with monkeypatch.context() as scope:
            scope.setattr(market_preflight.os, "environ", NamesOnly())
            lines = []
            assert (
                await check(selected(), tmp_path, client_factory=factory, report=lines.append) == 0
            )
            assert "GLYDE_READ_API_KEY=present" in lines[0]


async def test_every_config_change_revokes_pass_and_failed_refresh_removes_old_pass(tmp_path):
    config = selected()
    assert (
        await check(config, tmp_path, client_factory=Public().factory, report=lambda _: None) == 0
    )
    for changed in (
        replace(config, owner="0x" + "3" * 40),
        replace(config, mode="paper"),
        replace(config, base_url="https://other.invalid/v1"),
        replace(config, strategy_config={"order_amount": "0.3"}),
        replace(config, risk=replace(config.risk, max_position=D(2))),
    ):
        with pytest.raises(MarketPreflightRequired):
            require_preflight(changed, tmp_path)
    bad = Public({"universe": [{"name": "BTC", "szDecimals": 5}]})
    assert await check(config, tmp_path, client_factory=bad.factory, report=lambda _: None) == 1
    with pytest.raises(MarketPreflightRequired):
        require_preflight(config, tmp_path)


async def test_expired_future_or_forged_receipts_refuse(tmp_path):
    config = selected()
    assert (
        await check(config, tmp_path, client_factory=Public().factory, report=lambda _: None) == 0
    )
    path = next(tmp_path.glob("preflight-*.json"))
    original = json.loads(path.read_text())
    for changed in (
        {"checked_at": time.time() - 301},
        {"checked_at": time.time() + 10},
        {"passed": False},
        {"config_hash": "wrong"},
    ):
        path.write_text(json.dumps({**original, **changed}))
        with pytest.raises(MarketPreflightRequired):
            require_preflight(config, tmp_path)


async def test_missing_pass_refuses_runner_before_any_client_cleanup_or_key_read(tmp_path):
    with pytest.raises(MarketPreflightRequired):
        await run(
            selected(),
            state_directory=tmp_path,
            client_factory=lambda _: pytest.fail("live client constructed without PASS"),
            report=lambda _: None,
        )


async def test_multimarket_totals_and_skew_are_not_per_symbol_loopholes(tmp_path):
    config = replace(
        selected(),
        markets=(MarketConfig("BTC", D("0.3"), {"order_levels": 2}),),
        risk=replace(selected().risk, max_total_notional=D(15)),
    )
    lines = []
    assert await check(config, tmp_path, client_factory=Public().factory, report=lines.append) == 1
    assert any("max_total_notional" in line for line in lines)
    lines = []
    config = replace(
        selected(),
        strategy_config={"order_amount": "0.1", "order_levels": 2, "inventory_skew_enabled": True},
        risk=replace(selected().risk, max_position=D("0.3")),
    )
    assert await check(config, tmp_path, client_factory=Public().factory, report=lines.append) == 1
    assert any("including possible size skew" in line for line in lines)


def test_actual_cli_pass_and_changed_config_refusal(tmp_path, monkeypatch, capsys):
    config = tmp_path / "bot.yaml"
    config.write_text(
        yaml.safe_dump(
            {
                "mode": "live",
                "owner": selected().owner,
                "vault_address": selected().vault_address,
                "strategy_config": {"order_amount": "0.2", "inventory_skew_enabled": False},
                "risk": {"max_position": "1", "max_order_notional": "25"},
            }
        )
    )
    public = Public()
    monkeypatch.setattr(market_preflight, "OneApiClient", public.factory)
    assert cli.main(["preflight", str(config)]) == 0
    assert capsys.readouterr().out.startswith("PASS ")
    seen = []

    async def allowed(selected, *args, **kwargs):
        seen.append(config_hash(selected))

    monkeypatch.setattr("builtins.input", lambda _: "BTC")
    monkeypatch.setattr(cli, "run_with_signals", allowed)
    assert cli.main(["run", str(config)]) == 0
    assert len(seen) == 1
    config.write_text(config.read_text().replace("max_position: '1'", "max_position: '0.2'"))
    monkeypatch.setattr("builtins.input", lambda _: "BTC")

    async def forbidden(*args, **kwargs):
        pytest.fail("changed config must not start the runner")

    monkeypatch.setattr(cli, "run_with_signals", forbidden)
    assert cli.main(["run", str(config)]) == 1
    assert "preflight" in capsys.readouterr().err


@pytest.mark.parametrize("mode", ["paper", "live"])
@pytest.mark.parametrize("name", ["GLYDE_READ_API_KEY", "GLYDE_API_PRIVATE_KEY"])
async def test_missing_environment_names_are_reported_without_values(
    tmp_path, monkeypatch, mode, name
):
    monkeypatch.delenv(name)
    lines = []
    result = await check(
        replace(selected(), mode=mode),
        tmp_path,
        client_factory=Public().factory,
        report=lines.append,
    )
    # Live reads are minted from the trading key, so only that key is required.
    required = mode == "live" and name == "GLYDE_API_PRIVATE_KEY"
    assert result == (1 if required else 0)
    assert any(f"{name}=absent" in line for line in lines)
    assert "never-read" not in "\n".join(lines)


async def test_stale_public_book_cannot_issue_a_pass(tmp_path):
    public, lines = Public(), []
    public.fake.now_ms -= 60000
    assert (
        await check(selected(), tmp_path, client_factory=public.factory, report=lines.append) == 1
    )
    assert any("fresh two-sided" in line for line in lines)
    assert not list(tmp_path.glob("preflight-*.json"))


@pytest.mark.parametrize(
    "changes",
    [
        {"version": 2},
        {"version": True},
        {"quantityStep": 0.00002},
        {"quantityStep": "0"},
        {"quantityStep": "NaN"},
        {"quantityStep": "0.000001"},
        {"quantityStep": "0.10000000000000000000000000001"},
        {"quantityStep": "not-a-decimal"},
        {"minimumNotionalUsd": "0"},
        {"minimumNotionalUsd": "11"},
        {"minimumNotionalUsd": 10},
        {"priceTick": "Infinity"},
        {"priceTick": "0"},
        {"maxPriceDecimals": True},
        {"maxPriceDecimals": 2},
        {"maxPriceDecimals": -1},
        {"maxPriceSignificantFigures": 0},
        {"maxPriceSignificantFigures": 6},
        {"maxPriceSignificantFigures": 5.0},
        {"integerPricesAllowed": 1},
        {"extra": "field"},
    ],
)
async def test_malformed_native_rules_refuse_without_receipt(tmp_path, changes):
    market = {"name": "BTC", "szDecimals": 5, "glydeOrderRules": native_rules(**changes)}
    assert (
        await check(
            selected(),
            tmp_path,
            client_factory=Public({"universe": [market]}).factory,
            report=lambda _: None,
        )
        == 1
    )
    assert not list(tmp_path.glob("preflight-*.json"))


async def test_a_level_under_the_minimum_at_the_current_book_is_sized_up_not_refused(tmp_path):
    # 7 Dec 07:44: a fixed order_amount fell under Glyde's minimum as BTC dipped. Quotes lift to
    # the minimum plus 1%, judged at the lower bid, so preflight passes and says so.
    config = replace(
        selected(),
        strategy_config={
            "order_amount": "0.1",
            "inventory_skew_enabled": True,
        },
    )
    public, lines = Public(), []
    assert await check(config, tmp_path, client_factory=public.factory, report=lines.append) == 0
    # 10 x 1.01 / 99.9 rounds up to 0.10112 on the 0.00002 step.
    assert "level 1 sized up to 0.10112 to meet minimumNotionalUsd 10" in lines[0]
    require_preflight(config, tmp_path)


@pytest.mark.parametrize("amount,expected", [("0.20001", 1), ("0.20002", 0)])
async def test_configured_native_lot_is_not_inferred_from_szdecimals(tmp_path, amount, expected):
    public, lines = Public(), []
    config = replace(
        selected(), strategy_config={"order_amount": amount, "inventory_skew_enabled": False}
    )
    assert (
        await check(config, tmp_path, client_factory=public.factory, report=lines.append)
        == expected
    )
    if expected:
        assert any("multiple of 0.00002" in line for line in lines)
    else:
        require_preflight(config, tmp_path)


@pytest.mark.parametrize(
    "changes",
    [{"priceTick": "1"}, {"maxPriceDecimals": 0}, {"maxPriceSignificantFigures": 2}],
)
async def test_tick_alone_does_not_satisfy_native_price_validity(tmp_path, changes):
    market = {"name": "BTC", "szDecimals": 5, "glydeOrderRules": native_rules(**changes)}
    lines = []
    assert (
        await check(
            selected(),
            tmp_path,
            client_factory=Public({"universe": [market]}).factory,
            report=lines.append,
        )
        == 1
    )
    assert any("price violates native" in line for line in lines)


async def test_grid_minimum_uses_lowest_bid_not_only_upper_budget(tmp_path):
    config = replace(
        selected(),
        strategy="grid",
        strategy_config={
            "order_amount": "0.1",
            "lower_price": "90",
            "upper_price": "110",
            "levels": 3,
        },
    )
    lines = []
    assert await check(config, tmp_path, client_factory=Public().factory, report=lines.append) == 1
    assert any("bid notional 9.0 is below" in line for line in lines)


async def test_receipt_from_previous_check_version_never_authorizes_new_checks(
    tmp_path, monkeypatch
):
    config = selected()
    with monkeypatch.context() as old:
        old.setattr(market_preflight, "CHECK_VERSION", 1)
        market_preflight._write_receipt(config, tmp_path)
        require_preflight(config, tmp_path)
    with pytest.raises(MarketPreflightRequired):
        require_preflight(config, tmp_path)


@pytest.mark.parametrize("increment,expected", [("0.00001", 1), ("0.00002", 0)])
async def test_skew_maximum_cannot_mask_off_lot_nominal_ladder(tmp_path, increment, expected):
    config = replace(
        selected(),
        strategy_config={
            "order_amount": "0.2",
            "order_levels": 2,
            "order_level_amount": increment,
            "inventory_skew_enabled": True,
        },
        risk=RiskConfig(max_position=D(1), max_order_notional=D(100)),
    )
    lines = []
    assert (
        await check(config, tmp_path, client_factory=Public().factory, report=lines.append)
        == expected
    )
    if expected:
        assert any("level 2 quantity must be a multiple of 0.00002" in line for line in lines)
        assert not list(tmp_path.glob("preflight-*.json"))
    else:
        require_preflight(config, tmp_path)


async def test_live_preflight_refuses_an_unfunded_account_in_plain_words(tmp_path):
    # gmm#194: a new account with no deposit passed preflight, then stopped on invalid_account.
    public, lines = Public(), []
    public.equity = "0.0"
    assert (
        await check(selected(), tmp_path, client_factory=public.factory, report=lines.append) == 1
    )
    assert any(
        line.startswith("FIX: ") and "no funds" in line and "at least 5 USDC" in line
        for line in lines
    ), lines
    assert not any(line.startswith("PASS") for line in lines)


async def test_live_preflight_refuses_to_start_while_glyde_is_not_ready(tmp_path):
    # gmm#205: preflight passed during the 1 Dec 17:30 ADAPTER_INTEGRITY_CONFLICT halt.
    public, lines = Public(), []
    public.health = (
        503,
        {"state": "PROJECTION_UNAVAILABLE", "reason": "ADAPTER_INTEGRITY_CONFLICT"},
    )
    assert (
        await check(
            selected(), tmp_path, client_factory=public.factory, report=lines.append, ready_wait=0
        )
        == 1
    )
    assert any(
        line.startswith("FIX: ")
        and "not ready for trading" in line
        and "PROJECTION_UNAVAILABLE (ADAPTER_INTEGRITY_CONFLICT)" in line
        for line in lines
    ), lines
    assert not list(tmp_path.glob("preflight-*.json"))


async def test_live_preflight_refuses_when_glyde_health_cannot_be_read(tmp_path):
    public, lines = Public(), []
    public.health = (200, None)
    assert (
        await check(
            selected(), tmp_path, client_factory=public.factory, report=lines.append, ready_wait=0
        )
        == 1
    )
    assert any(line.startswith("FIX: ") and "health could not be read" in line for line in lines)


async def test_paper_preflight_does_not_need_glyde_ready(tmp_path):
    public = Public()
    public.health = (503, {"state": "PROJECTION_UNAVAILABLE", "reason": "ENGINE_HALTED"})
    paper = replace(selected(), mode="paper")
    assert await check(paper, tmp_path, client_factory=public.factory, report=lambda _: None) == 0


async def test_paper_preflight_never_reads_an_account(tmp_path):
    public = Public()
    public.equity = "0.0"
    paper = replace(selected(), mode="paper")
    assert await check(paper, tmp_path, client_factory=public.factory, report=lambda _: None) == 0
    assert all(body["type"] != "clearinghouseState" for body in public.requests)


def test_a_live_start_on_an_unfunded_account_says_to_deposit():
    from glyde_mm.risk import RiskViolation

    message = cli.risk_stop_hint(RiskViolation("invalid_account"))
    assert "no funds" in message and "at least 5 USDC" in message


async def test_other_clients_resting_orders_are_shown_against_the_position_cap(tmp_path):
    # gmm#265: another client's resting bids on the shared account used up the bot's cap.
    def order(oid, side, size, cloid=None):
        return {
            "oid": oid,
            "coin": "BTC",
            "side": side,
            "sz": size,
            "limitPx": "90",
            "cloid": cloid,
        }

    public, lines = Public(), []
    public.open_orders = [
        order(1, "B", "0.0003"),
        order(2, "B", "0.0003"),
        order(3, "A", "0.0002"),
        order(4, "B", "0.5", bot_client_order_id()),
    ]
    assert (
        await check(selected(), tmp_path, client_factory=public.factory, report=lines.append) == 0
    )
    assert (
        "BTC: other clients' resting orders count toward the position cap: "
        "2 buys 0.0006, 1 sells 0.0002"
    ) in lines[0]
    public.open_orders = [order(4, "B", "0.5", bot_client_order_id())]
    lines.clear()
    assert (
        await check(selected(), tmp_path, client_factory=public.factory, report=lines.append) == 0
    )
    assert "other clients" not in lines[0]


async def test_live_preflight_waits_out_a_short_not_ready_spell(tmp_path):
    # 9 Dec 14:23: the engine went not-ready a second after the guard restarted the bot. Preflight
    # exited at once, five times in a row, and systemd gave up on the unit. It now waits for READY.
    public, lines = Public(), []
    public.health = (503, {"state": "PROJECTION_UNAVAILABLE", "reason": "ENGINE_NOT_READY"})
    public.ready_after = 3
    code = await check(
        selected(),
        tmp_path,
        client_factory=public.factory,
        report=lines.append,
        ready_wait=5,
        ready_poll=0,
    )
    assert code == 0 and any(line.startswith("PASS") for line in lines), lines
    assert any("waiting for Glyde to report READY" in line for line in lines), lines
    assert public.health_reads == 3


async def test_live_preflight_still_refuses_when_not_ready_outlasts_the_wait(tmp_path):
    public, lines = Public(), []
    public.health = (503, {"state": "PROJECTION_UNAVAILABLE", "reason": "ENGINE_HALTED"})
    code = await check(
        selected(),
        tmp_path,
        client_factory=public.factory,
        report=lines.append,
        ready_wait=0.05,
        ready_poll=0.01,
    )
    assert code == 1
    assert any(line.startswith("FIX: ") and "not ready for trading" in line for line in lines)
