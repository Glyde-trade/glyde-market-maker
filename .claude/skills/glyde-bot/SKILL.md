---
name: glyde-bot
description: Run, check and stop a glyde-mm market-maker bot on Glyde's live BTC book. Use when someone asks to start or stop their bot, whether it is working, why it stopped, or why the Glyde book looks empty.
---

# Run, check and stop a bot

Bots live in `~/glyde-mm/<preset>/`. First-time setup is the `glyde-setup` skill. Explain in plain
words and do the checks yourself. End every reply with **Your actions** and **TL;DR** (see
`CLAUDE.md`).

## Hard rules

- **Never read or print the key.** `~/glyde-mm/<preset>/.agent-key` is only ever loaded inside
  `start.sh` and `stop.sh`. Never `cat` it.
- **Never automate the live confirmation.** `start.sh` asks the person to type `BTC`. They run
  it in their own terminal; don't pipe, `expect` or background it.
- **One bot per Glyde account.** Every bot cancels all `gmm1`-tagged orders on its account at
  startup and on reconnect, so two bots on one account cancel each other.

## Start and stop

| Do | Command |
|---|---|
| Start (person runs it, types `BTC`) | `~/glyde-mm/<preset>/start.sh` |
| Stop from another terminal (cancels the bot's own orders, keeps the position) | `~/glyde-mm/<preset>/stop.sh` |
| Paper session, no key | `~/glyde-mm/<preset>/paper.sh 10m` |
| Update to the latest version | `bash scripts/founder-setup.sh <preset>` (keeps the key) |

A preflight PASS lasts 5 minutes. If they missed the prompt or typed lowercase, they run `start.sh` again.

## Check on it

| What | Where |
|---|---|
| Is it running, and what is it quoting | `~/glyde-mm/<preset>/.glyde-mm/logs/run-<newest>/dashboard.json` (`status`, `quotes`, `risk_stop`) |
| What happened | `.../run-<newest>/events.jsonl` (`strategy_started`, `disconnected`, `reconnected`, `run_ended` + `outcome`) |
| The terminal output | `~/glyde-mm/<preset>/run.log` |
| Glyde health | `curl -s https://api.glyde.trade/v1/health` (`state` should be `READY`) |
| What Glyde actually has | `curl -s -X POST https://api.glyde.trade/v1/info -H 'content-type: application/json' -d '{"type":"openOrders","user":"<owner>"}'` (owner from `live.yaml`) |

`dashboard.json` is what the bot believes and `openOrders` is what Glyde has. When they disagree,
trust Glyde and report the mismatch.

## What it means

| You see | Meaning | Do |
|---|---|---|
| `stream disconnected ...` then `reconnected` | A normal drop that recovered | Nothing |
| health `PROJECTION_UNAVAILABLE` / `ENGINE_NOT_READY` / `NATIVE_READ_UNAVAILABLE` | Glyde outage; the bot pulls its quotes and waits | Wait; report it if it lasts over 10 minutes or the bot doesn't resume after `READY` |
| `quoting paused (stale BTC)` | No fresh prices for a moment | Nothing, unless it lasts while health is `READY` |
| `Unable to run: ...`, or `run_ended` with `risk_stop` / `transport_error` | The bot stopped | Report it with `glyde-report`, then restart with `start.sh` |
| One side thinner | Inventory skew shrank orders below $10, or post-only orders would have crossed | Usually fine; report it if it lasts |
| Order history `internalCancel` | Glyde cancelled it (venue failure or halt) | Report it |

Every stop or error that isn't a normal reconnect gets reported. `glyde-report` checks for an
existing issue first.
