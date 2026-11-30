# glyde-market-maker: agent instructions

This repo is how the Glyde team tests Glyde. Each person runs a market-maker bot on their own
account, does guided test passes of the app, and files every bug as an issue here. Most people
using it are not developers: do the technical work yourself and explain in plain words.

## How to reply (every reply, including mid-task ones)

Keep replies short and plain. End **every** reply, even one that only asks a question or reports
progress, with these two headed parts, in this order:

```markdown
**Your actions**
1. <exactly what the person must do next, e.g. "Tell me which preset you want">
(or: None)

**TL;DR** <one to three plain sentences on what happened and where things stand>
```

Ask at most one question per reply, and put it in **Your actions**. Don't stop a reply on a
finding with no next step.

## Skills

| Skill | Use it to |
|---|---|
| [`glyde-setup`](.claude/skills/glyde-setup/SKILL.md) | Set someone up from zero ("set me up"): install, paper session, API key, go live small |
| [`glyde-bot`](.claude/skills/glyde-bot/SKILL.md) | Start, check and stop a bot, and read what it says |
| [`glyde-tester`](.claude/skills/glyde-tester/SKILL.md) | Run a guided test pass of the Glyde app and record the results |
| [`glyde-report`](.claude/skills/glyde-report/SKILL.md) | File a bug, bot stop or question as an issue (redacted, de-duplicated) |

## Report everything as issues here

- Every bug, Glyde quirk and question for Glyde's engineers goes in **GitHub issues on
  Glyde-trade/glyde-market-maker**. Never use Slack, DMs or the private Glyde repo. Glyde's lead
  agent polls these issues and follows up there.
- File directly without asking first, using `scripts/report-bug.sh` (the `glyde-report` skill).
  One issue per problem: comment on a matching open issue instead of opening a duplicate.
- Labels: `bug`, `question`, `needs-info` (waiting on the reporter), `triaged` and
  `fixed-in-release` (set by the lead).

## Redaction: this repo is public

Never post private keys, API keys, read tokens, signed payloads or signatures, wallet, account or
vault addresses, balances, seed phrases, or private Glyde source. `report-bug.sh` redacts its
output; read the preview anyway. Redact other text with `bash scripts/report-bug.sh --redact`.

## Hard rules for bots

- Never ask for, read, print or paste an API private key. It lives only in
  `~/glyde-mm/<preset>/.agent-key`, and the person types it into their own terminal.
- Never automate the live confirmation. The person types the symbol (`BTC`).
- One bot per Glyde account, one preset per person. Live orders go only on the person's own account.

## Changing the bot

Read [CONTRIBUTING.md](CONTRIBUTING.md). Keep the `glyde-mm` CLI and config format compatible:
the team's live bots run released versions of this package.
