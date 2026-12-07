# Founder guide: run a market-maker bot on Glyde

This is the short path for Glyde team members. You need a Mac or Linux machine, a funded Glyde
account, and about 15 minutes. You don't need to know Python, but the machine needs Python 3.11
or newer (or `uv`, which brings its own); the setup script checks and says what to install.

## Why everyone runs something different

The goal is a Glyde BTC book that looks full and alive at every depth, and real traffic that
exercises Glyde. Six presets each use different logic on a different part of the book. **Pick one
nobody else on the team is running**, so the book gets variety instead of six copies of one bot.
Open issues on this repo name the presets teammates run. If you're unsure, take `tight-ladder`.

| Preset | Logic | Book area | Resting size (approx.) |
|---|---|---|---|
| `tight-ladder` | Pure market making: fixed spreads, 12 small levels, gentle inventory skew | Inner, ~0.03%–0.12% from mid, ~$5 apart | ~$500 |
| `hl-anchored` | Pure market making centred on **Hyperliquid's** live mid; stops if Glyde and HL disagree by over 1% | Near, 0.08%–0.22% | ~$350 |
| `adaptive-vol` | Avellaneda–Stoikov: spread and centre follow measured volatility and inventory | Mid, from 0.15%, wider in fast markets | ~$215 |
| `inventory-shy` | Avellaneda pricing that shrinks orders on the side that would grow its position | Mid, from 0.3% | ~$285 |
| `grid-wall` | Static grid that doesn't chase the price | Wide, 16 levels across ±2.5% of the price at setup | ~$285 |
| `deep-book` | Pure market making, larger size, slow refresh, rarely fills | Outer, 0.8%–1.64% | ~$440 |

Sizes are at BTC ≈ $59k and include both sides. Glyde allows each account 30 order placements and
20 cancels per minute, so each preset keeps 12–24 orders that live for minutes, not seconds; the
book fills up because each founder adds their own account's budget. Glyde needs margin for resting orders, so keep a
few hundred dollars more than the resting size in the account. Losses are expected to be small;
each preset has a $15 daily-loss stop and a position cap. The bot also caps each position at
three times your account equity (`max_leverage`), so a small account holds less than the preset's
cap, and preflight warns when the daily-loss stop is over half your equity.

## 1. Try it in paper mode (no account needed)

```sh
git clone https://github.com/Glyde-trade/glyde-market-maker.git
cd glyde-market-maker
bash scripts/founder-setup.sh --paper <preset>
~/glyde-mm/<preset>/paper.sh 90s
```

This installs `glyde-mm` (with pipx, uv or Homebrew) and runs the preset on real Glyde prices with
simulated orders. It ends with `PAPER RESULT | outcome=stopped | termination=duration_elapsed`.

## 2. Get an API key and go live

In Glyde (https://app.glyde.trade) open **Settings → API keys**:

1. **Generate API key** (name it `market-maker`, keep the 30-day expiry). Glyde shows its private
   key once; save it in a password manager, tick that you've stored it, then press **Approve**.
   Only an approved key can trade. It can't withdraw.
2. Under **Bot settings**, copy the **Account (user)** and **Vault address** (public addresses).
3. Deposit funds into the account.

The key stops working when it expires (30 days by default, up to 180) and when you revoke your
other sign-in sessions, which revokes every API key. To replace it, generate and approve a new
one, then run `bash scripts/founder-setup.sh --new-key <preset>` in your own terminal: it keeps
your addresses and asks only for the new key, typed hidden. Do it before the old key lapses to
avoid a stop.

Then, in your own terminal (not in a chat):

```sh
bash scripts/founder-setup.sh <preset>
```

It asks for the two addresses (or reads `GLYDE_OWNER` and `GLYDE_VAULT`) and for the private key
with typing hidden. It saves the key only to `~/glyde-mm/<preset>/.agent-key` (readable only by
you), writes `live.yaml`, `start.sh` and `stop.sh`, and runs a read-only preflight against Glyde.

For `grid-wall` it centres the grid on the current price. Re-run the script any time to re-centre
the grid, change preset, or pick up the latest version; it keeps the saved key.


## 3. Start, check, stop

```sh
~/glyde-mm/<preset>/start.sh
```

When it says `Type BTC to confirm LIVE trading:`, type **BTC in capitals** and press Enter within
5 minutes. If you miss the window or type lowercase, run `start.sh` again.

Leave that terminal open; the bot runs in it. To stop: **Ctrl-C** there, run
`~/glyde-mm/<preset>/stop.sh` from another terminal, or close the terminal window. Each way it
cancels its own orders. It does not close your position. A hard kill (`kill -9`, a crash, losing
power) can't cancel anything, so check Glyde for resting orders after one.

Open Glyde, go to BTC and choose the **Glyde** order book tab. Your levels should appear within a
minute (`adaptive-vol` and `inventory-shy` warm up for about a minute first).

## 4. What the bot's messages mean

| Message | Meaning |
|---|---|
| `strategy started with shared account risk limits` | Running |
| `stream disconnected (...); quotes retired, reconnecting` then `reconnected` | A normal drop; it recovered by itself |
| `quoting paused (stale BTC)` | No fresh prices for a moment; it resumes on its own |
| `ENGINE_NOT_READY`, `PROJECTION_UNAVAILABLE`, `NATIVE_READ_UNAVAILABLE` | Glyde itself is unavailable. The bot pulls its orders and waits (up to 30 minutes) |
| `order history proves N late-receipt cancel(s) closed` | Startup tidy-up of earlier orders |
| `Unable to run: RiskViolation: invalid_account` | Your Glyde account has no funds (or its balance couldn't be read). Deposit at least 5 USDC (native USDC on Arbitrum) in the app, then run `start.sh` again |
| `Unable to run: ...` and your shell prompt returns | The bot stopped. Run `start.sh` again, then report it if it's new (below) |

If your book side looks thinner than expected, the usual reasons are: Glyde was briefly
unavailable, the market moved fast and fills made the bot re-place its levels, or inventory skew
shrank some orders below Glyde's $10 minimum.

## 5. Report a bug

Every bug, stop or question goes in an issue on this repo, never in Slack or DMs:

```sh
bash scripts/report-bug.sh ~/glyde-mm/<preset>
```

The script redacts keys, addresses and balances, shows you exactly what it will post, checks for
an open issue with the same error, and asks before posting. Add to an existing issue rather than
opening a duplicate. With Claude Code, just ask it to report the bug (the `glyde-report` skill).

## When preflight doesn't pass

| Preflight says | Fix |
|---|---|
| `FIX ... one_side` or `max_position` | The ladder is bigger than the position cap. Lower `order_amount` or raise `risk.max_position` in `live.yaml` |
| `FIX ... max_order_notional` | The biggest level is over the per-order cap at today's price. Raise `risk.max_order_notional` |
| `FIX: Your Glyde account has no funds` | Deposit at least 5 USDC (native USDC on Arbitrum, the app's minimum); the preset table at the top shows each preset's resting size |
| `FIX: Glyde is not ready for trading` | Glyde's engine is halted or recovering. Wait until https://api.glyde.trade/v1/health reports `READY`, then run `start.sh` again; the bot sweeps any orders it left resting |
| `FIX: Glyde's health could not be read` | The bot couldn't reach https://api.glyde.trade/v1/health. Check your connection, then run `start.sh` again once it reports `READY` |
| `Unable to run: SigningRefused: exchange refused the action (AGENT_EXPIRED)` (or `AGENT_UNKNOWN`, `AGENT_READ_ONLY`, `SIGNATURE_INVALID`, `VAULT_UNKNOWN`) | Glyde no longer accepts your API key (expired, revoked or never approved). Generate and approve a new one in the app, run `bash scripts/founder-setup.sh --new-key <preset>` to enter it, then `start.sh`. `NONCE_OUT_OF_WINDOW` means this machine's clock is off: turn on network time. `NONCE_REUSED`, `NONCE_TOO_LOW` and `ACTION_EXPIRED` don't stop the bot; it signs again by itself |
| Key or account errors | Check the owner and vault addresses, and that the API wallet is approved and not expired |
| `PROJECTION_UNAVAILABLE` / `ENGINE_NOT_READY` | Glyde is down for the moment. Try again in a few minutes |

More detail: [operations, troubleshooting and risk limits](operations.md) and the
[strategy and config reference](strategies.md).
