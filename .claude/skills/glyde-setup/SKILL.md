---
name: glyde-setup
description: First-time setup of a Glyde market-maker bot from zero, including install, a paper session, the API key and going live small. Use when someone says "set me up", wants to start testing Glyde with a bot, or has just cloned this repo.
---

# Set someone up from zero

The person is usually not a developer. Do the commands yourself and explain in plain words. Go
one stage at a time and check each stage worked before moving on. End every reply with **Your
actions** and **TL;DR** (see `CLAUDE.md`).

## Never

- Ask for, read, print or paste the API private key. Only the person types it, into their own
  terminal. If they paste it into chat anyway, tell them to revoke that key in Glyde and make a
  new one.
- Type or automate the live confirmation (`BTC`). The person types it.

## 1. Pick a preset

Each person runs one preset on their own account, and teammates should pick different ones. Show
the table in `docs/founders.md` and ask which preset they want. If they don't know, or ask you to
choose, use `tight-ladder`. If GitHub is logged in (step 3), you can check open issues for presets
teammates already run. Don't let that block you.

## 2. Install and paper session (no account needed)

```bash
bash scripts/founder-setup.sh --paper <preset>
~/glyde-mm/<preset>/paper.sh 90s
```

This installs `glyde-mm` (pipx, else uv, else Homebrew) and runs on real Glyde prices with
simulated orders. If install fails, fix it or report it with `glyde-report`. On Linux without
pipx or uv, ask the person to run `sudo apt install pipx`.

**It passed** when the last lines say `PAPER RESULT | outcome=stopped |
termination=duration_elapsed` and `open_quotes=0` (the bot cancels everything at the end). Run it
once. `fills=0` is normal in 90 seconds, and so is a `stream disconnected ... reconnected` pair.

If something else looks wrong (for example `open_quotes` dropping to 0 long before the end), it
still passed setup. Don't re-run or debug it now: tell the person in one sentence, report it once
with `glyde-report` (`--kind bug` with the bot folder), and carry on to the next step.

## 3. GitHub login (so bugs can be filed)

Bugs go to this repo's GitHub issues, so the person's `gh` needs to be logged in. Check with
`gh auth status`. If `gh` is missing, install it (`brew install gh` on a Mac; on Linux ask them to
run `sudo apt install gh`). If it isn't logged in, run this yourself in the background:

```bash
gh auth login --web --hostname github.com --git-protocol https
```

It prints a one-time code and https://github.com/login/device. Give the person both: they open the
link, sign in, type the code and approve. The command then finishes by itself. The code is single
use and safe to show; the GitHub token never appears. If they don't want to log in, skip it:
`report-bug.sh` saves drafts and prints a link to paste them by hand.

## 4. API key (person does this in Glyde)

Tell them:

1. Open https://app.glyde.trade, sign in, open **Settings → API keys**.
2. **Generate API key**, give it a name like `market-maker`, and keep the 30-day expiry. Glyde
   shows the private key **once**. Leave that page open, or save the key in a password manager.
3. Under **Bot settings**, copy the **Account (user)** and **Vault address**. Both are public
   addresses, so they're fine to paste in chat.
4. Deposit a few hundred USDC more than the preset's resting size (`docs/founders.md`).

If they don't have a Glyde account or key yet, stop here: the paper bot is set up, and they say
"set me up" again when they have one. Setup picks up where it left off.

## 5. Live setup (the person runs one command)

The key prompt needs their own terminal, which you can't type into. Ask them to open Terminal in
this folder and run the command. You can fill in the addresses they gave you:

```bash
GLYDE_OWNER=0x... GLYDE_VAULT=0x... bash scripts/founder-setup.sh <preset>
```

They paste the private key at the hidden `Agent private key:` prompt. It goes only to
`~/glyde-mm/<preset>/.agent-key` (mode 600). The script writes `live.yaml`, `start.sh` and
`stop.sh`, then runs a read-only preflight. The setup is ready when it says `Ready`. If preflight
fails, read the table at the end of `docs/founders.md`.

## 6. Go live small

The presets are already small (a $15 daily-loss stop and a position cap). Ask the person to run
this in their own terminal:

```bash
~/glyde-mm/<preset>/start.sh
```

When it asks, they type `BTC` in capitals within 5 minutes. If they miss the window, they run it
again. Once it says `strategy started`, use the `glyde-bot` skill to check that orders show on the
Glyde book.

## Done when

Without an account yet, setup is done once the paper session passed and GitHub is logged in (or
skipped). With one, it's done when the paper session passed, the bot is running live and its orders show on the Glyde BTC book.
Then offer the `glyde-tester` skill for a test pass. Report anything that went wrong along the way
with `glyde-report`.
