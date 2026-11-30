---
name: glyde-tester
description: Guide a person through a manual test pass of the Glyde trading app on their own small account, record the results, and file an issue for every failure. Use when someone wants to test Glyde, do a QA or test pass, or try out order types, TP/SL, RFQ, deposits or withdrawals.
---

# Guided Glyde test pass

The person clicks in Glyde (https://app.glyde.trade) and you guide, watch and write it all down.
Use **their own small account** with tiny sizes. The minimum order is $10, so stay near that. Never
take over their browser or wallet, and never ask for keys or seed phrases. End every reply with
**Your actions** and **TL;DR** (see `CLAUDE.md`).

## What it needs

A Glyde account they can sign in to at https://app.glyde.trade with about $50 USDC in it. No API
key or bot is needed. Ask first whether they have that. If not, say the checklist needs it, and
offer what works without one:

- Record the Glyde build and health (below) and show whether Glyde is up.
- Look at the public BTC book together: `curl -s -X POST https://api.glyde.trade/v1/info -H
  'content-type: application/json' -d '{"type":"l2Book","coin":"BTC"}'`.
- A paper session of their bot (`~/glyde-mm/<preset>/paper.sh 90s`, from `glyde-setup`).

Then stop; they say "run a test pass" again once the account is funded.

## Before starting

- Record the Glyde build: `curl -s https://api.glyde.trade/api/version` (sha) and the health
  `curl -s https://api.glyde.trade/v1/health`.
- Ask: device and browser (or app version), account (just "mine"; no address in the notes).
- Keep a local log at `~/glyde-mm/test-runs/<UTC date>.md`, one line per step: time (UTC), step,
  result (pass / fail / odd), what they saw. It stays on this machine.

## Checklist

Go in order and skip what they can't do. For each step, tell them exactly what to click, then ask
what they saw.

| # | Flow | Pass looks like |
|---|---|---|
| 1 | Deposit a small amount | Balance updates; the deposit shows in history |
| 2 | Limit order far from the price (BTC, about $10–15) | Rests on the book and in Open orders at the right price and size |
| 3 | Amend that order (price, then size) | Same order moves; no duplicate, no ghost row |
| 4 | Cancel it | Gone from the book and from Open orders within seconds |
| 5 | Market order (smallest size) | Fills; position, fill price and fee look right |
| 6 | Post-only / ALO that would cross | Refused or rests per the option, with a clear message |
| 7 | Reduce-only that would flip the position | Refused or trimmed, never flips |
| 8 | TP/SL on the open position | Both attach and show on the position; edit one, then cancel one |
| 9 | Stop or trigger order | Rests as a trigger; cancels cleanly |
| 10 | Scale order if offered | The right number of orders at the right prices |
| 11 | Close the position | Flat; the PnL and history entry make sense |
| 12 | RFQ: create a request (and quote or accept if a teammate is around) | It appears for the other side; accept settles once; cancel and withdraw work |
| 13 | Reconnect: toggle wifi off for 20s, or sleep the laptop, then come back | The app recovers without a refresh; orders and positions still match the book |
| 14 | Refresh mid-order and use two tabs | Both tabs agree and no stale rows stay |
| 15 | Withdraw a small amount | Arrives; balance and history match |

While they test, you can check what Glyde reports independently:
`curl -s -X POST https://api.glyde.trade/v1/info -H 'content-type: application/json' -d '{"type":"openOrders","user":"<their address>"}'`.
Use their address only in the command, never in notes or issues.

## When to file an issue

Report **every** fail or odd result as you go, using the `glyde-report` skill, `--kind bug`, with
the flow as `--area` (e.g. `tp-sl`, `rfq`, `amend`, `withdraw`). This includes wrong numbers,
spinners that never end, confusing copy, a mismatch with `openOrders`, and anything they had to
refresh to fix. Use `--kind question` when it's unclear whether something is a bug. One issue per
distinct problem. Ask for a screenshot only if it shows no address or balance, or crop it first.

## Finish

Give the person the pass/fail counts and the issue links, then tidy up: cancel leftover orders,
close the position and withdraw if they want.
