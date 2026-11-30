---
name: glyde-report
description: File a bug, bot stop, Glyde quirk or question as a GitHub issue on Glyde-trade/glyde-market-maker, redacted and de-duplicated. Use whenever something breaks or looks wrong in Glyde or a bot, or someone has a question for Glyde's engineers.
---

# Report it as an issue on this repo

Every bug, Glyde quirk and question goes to **GitHub issues on Glyde-trade/glyde-market-maker**,
never Slack or DMs. Glyde's lead agent polls these issues and acts on them. File directly; don't
wait to be asked. **This repo is public.** End every reply with **Your actions** and **TL;DR**
(see `CLAUDE.md`).

Check the problem is real before reporting it: look at the logs first. If they don't show what the
person describes (say, a fill that never happened), tell them what the logs say instead of filing.

## Steps

1. **Preview, which also searches for duplicates.** Always start with `--dry-run`:

   ```bash
   # a bot stopped with an error (live or paper)
   bash scripts/report-bug.sh --dry-run --what "<what happened>" --expected "<what should have>" ~/glyde-mm/<preset>
   # a bot misbehaved but didn't stop (the folder still attaches its preset, events and logs)
   bash scripts/report-bug.sh --dry-run --kind bug --area <part> --title "<short summary>" \
     --what "..." --expected "..." ~/glyde-mm/<preset>
   # a Glyde app or API bug (e.g. from a test pass)
   bash scripts/report-bug.sh --dry-run --kind bug --area <flow> --title "<short summary>" \
     --what "..." --expected "..." --when "<UTC time>" [--attach <log file>]
   # a question for Glyde's engineers
   bash scripts/report-bug.sh --dry-run --kind question --area <topic> --title "<question>" --what "<context>"
   ```

2. **Read the preview yourself.** The script redacts keys, signatures, tokens, addresses,
   balances and home paths. Still check it for anything personal: names, emails, screenshots with
   balances, wallet addresses written oddly. If anything is left, remove it from your inputs
   and preview again.
3. **Duplicates.** If the preview lists a matching open issue, add to it with `--comment <N>`.
   Open a new issue only for a different problem (`--comment new`).
4. **Post:** run the same command with `--yes` instead of `--dry-run`. Give the person the issue link.

Anyone with a GitHub account can file here; no repo access is needed. If the account can't set
labels, the script files the issue without them and Glyde labels it later. If `gh` isn't logged
in, or GitHub refuses the issue, nothing is posted and the script prints a new-issue link with the
title and report already filled in. Give the person that link: they open it, check the text
(paste the saved file if the link says the report was too long) and click **Submit new issue**.
To log in instead, follow step 3 of `glyde-setup` (you run `gh auth login --web`, they approve the
code in their browser) and post again.

## Titles

The script builds them: `[bot-stop] <preset>: <error>`, `[bug] <area>: <summary>`,
`[question] <area>: <question>`. Keep summaries short and factual: what broke, not a guess at why.

## What the lead needs

Glyde build (auto), preset (auto, for bots), time in UTC, what happened, what was expected, and
the logs (auto for bots, `--attach` for others). An issue missing these gets `needs-info`.
Answer follow-up questions on the issue itself.

## Never post

Private keys, API keys, read tokens, signed payloads or signatures, wallet, account or vault
addresses, balances, seed phrases, or anything from Glyde's private source. To redact other text
yourself, run `bash scripts/report-bug.sh --redact < file`.
