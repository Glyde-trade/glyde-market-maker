# Glyde Market Maker

[![CI](https://github.com/Glyde-trade/glyde-market-maker/actions/workflows/ci.yml/badge.svg?branch=master)](https://github.com/Glyde-trade/glyde-market-maker/actions/workflows/ci.yml)

How the Glyde team tests Glyde. Each person runs a **market-maker bot** on their own account,
which fills the BTC book with a different strategy at a different depth. People also do
**guided test passes** of the app. Every bug goes in an **issue on this repo**, where Glyde's lead
agent picks it up.

## Start in three steps

You need macOS or Linux with Python 3.11 or newer (or `uv`, which brings its own Python).

1. `git clone https://github.com/Glyde-trade/glyde-market-maker.git && cd glyde-market-maker`
2. Open [Claude Code](https://claude.com/claude-code) in that folder: `claude`
3. Say **"set me up"**.

Your agent installs the bot and runs a paper session (simulated orders, no account needed). Then
it walks you through making an API key in Glyde and going live with a small preset. You type your
key and the `BTC` confirmation yourself; the agent never sees them.

## Skills

| Say | Skill |
|---|---|
| "set me up" | [`glyde-setup`](.claude/skills/glyde-setup/SKILL.md): install, paper, API key, live small |
| "is my bot OK?", "stop my bot" | [`glyde-bot`](.claude/skills/glyde-bot/SKILL.md): run, check and stop a bot |
| "let's test Glyde" | [`glyde-tester`](.claude/skills/glyde-tester/SKILL.md): guided test pass of orders, TP/SL, RFQ, deposits and more |
| "report this" | [`glyde-report`](.claude/skills/glyde-report/SKILL.md): a redacted, de-duplicated issue |

## Without an agent

```sh
bash scripts/founder-setup.sh --paper tight-ladder && ~/glyde-mm/tight-ladder/paper.sh 90s
bash scripts/founder-setup.sh tight-ladder        # live: asks for addresses and your key (hidden)
~/glyde-mm/tight-ladder/start.sh                   # type BTC; stop with Ctrl-C or stop.sh
bash scripts/report-bug.sh ~/glyde-mm/tight-ladder # file a bug
```

Presets, rules and what the bot's messages mean: [docs/founders.md](docs/founders.md). Operations
and troubleshooting: [docs/operations.md](docs/operations.md). Config keys:
[docs/strategies.md](docs/strategies.md). One API for your own code:
[docs/one-api-quickstart.md](docs/one-api-quickstart.md). Changing the bot:
[CONTRIBUTING.md](CONTRIBUTING.md).

**This repo is public.** Never post keys, addresses or balances. `report-bug.sh` redacts for you.
Strategy designs are adapted from [Hummingbot](https://github.com/hummingbot/hummingbot)
(Apache-2.0); see [NOTICE](NOTICE).
