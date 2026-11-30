#!/usr/bin/env bash
# File a bug, bot stop or question as a GitHub issue on the public glyde-market-maker repo.
#
#   bash scripts/report-bug.sh [options] [bot-dir]
#
#   --kind bot-stop|bug|question  bot-stop (default when the bot dir's run stopped with an error)
#                      builds its title from the error; a bug with a bot dir still attaches its logs
#   --title TEXT       short summary (required for bug and question)
#   --area TEXT        what part of Glyde, e.g. orders, tp-sl, rfq, deposits (bug/question titles)
#   --what TEXT        what happened          --expected TEXT   what should have happened
#   --when TEXT        when it happened (UTC); default: now
#   --attach FILE      add a redacted log or file (repeatable; last 200 lines)
#   --dry-run          print the redacted issue and the duplicate search, post nothing
#   --yes              post without asking (only after the person saw the --dry-run preview)
#                      (no labels if the account lacks access; a prefilled browser link if gh fails)
#   --comment N        add the report to existing issue #N instead of opening a new one
#   --redact           filter stdin to stdout through the redaction and exit
#
# Everything posted goes through redact(): keys, signatures, tokens, addresses, balances and
# home paths are replaced before anything is shown or sent. This repo is public.
set -euo pipefail

REPO="Glyde-trade/glyde-market-maker"
API="${GLYDE_API:-https://api.glyde.trade}"
export PATH="$HOME/.local/bin:$PATH"

redact() {
  HOME_DIR="$HOME" perl -pe '
    s/\e\[[0-9;]*[A-Za-z]//g; s/\r//g;
    s/0x[0-9a-fA-F]{64,}/0x<redacted-secret>/g;
    s/(?<![0-9A-Za-z])[0-9a-fA-F]{64,}(?![0-9A-Za-z])/<redacted-secret>/g;
    s/0x[0-9a-fA-F]{40}(?![0-9a-fA-F])/0x<redacted-address>/g;
    s/eyJ[\w-]{8,}\.[\w-]{8,}(\.[\w-]+)?/<redacted-token>/g;
    s/\b(bearer|basic)\s+[\w.~+\/=-]{8,}/$1 <redacted>/gi;
    s/(["\x27]?\b\w*(?:private_?key|secret|password|passphrase|token|api_?key|signature|authorization|webhook\w*)\b["\x27]?\s*[:=]\s*)("[^"]*"|\x27[^\x27]*\x27|\{[^}]*\}|[^\s,}]+)/$1"<redacted>"/gi;
    s/("(?:r|s|v)"\s*:\s*)("[^"]*"|\d+)/$1"<redacted>"/g;
    s/(["\x27]?\b(?:account_?value|equity|balance|withdrawable|margin_?used|total_?raw_?usd|collateral|available|free_?collateral|total_?ntl_?pos|paper_balance)\b["\x27]?\s*[:=]\s*["\x27]?)[-+]?\d[\d.,eE+-]*/$1<redacted-amount>/gi;
    s/https:\/\/(hooks\.slack\.com|discord(app)?\.com\/api\/webhooks)\/\S+/<redacted-webhook>/g;
    my $h = $ENV{HOME_DIR}; s/\Q$h\E/~/g if $h; s#/(?:home|Users)/[\w.-]+#~#g;
  '
}

kind="" title="" area="" what="" expected="" when="" dry_run=0 yes=0 comment="" dir=""
attachments=()
while [[ $# -gt 0 ]]; do
  case "$1" in
    --redact) redact; exit 0 ;;
    --kind) kind="$2"; shift 2 ;;
    --title) title="$2"; shift 2 ;;
    --area) area="$2"; shift 2 ;;
    --what) what="$2"; shift 2 ;;
    --expected) expected="$2"; shift 2 ;;
    --when) when="$2"; shift 2 ;;
    --attach) attachments+=("$2"); shift 2 ;;
    --dry-run) dry_run=1; shift ;;
    --yes) yes=1; shift ;;
    --comment) comment="$2"; shift 2 ;;
    -h|--help) sed -n '2,20p' "$0"; exit 0 ;;
    -*) echo "unknown option $1 (see --help)" >&2; exit 2 ;;
    *) dir="$(cd "$1" && pwd)"; shift ;;
  esac
done
if [[ -z "$dir" && -f ./live.yaml ]]; then dir="$PWD"; fi
case "$kind" in ""|bot-stop|bug|question) ;; *) echo "--kind must be bot-stop, bug or question" >&2; exit 2 ;; esac
if [[ -n "$dir" && ! -f "$dir/live.yaml" && ! -f "$dir/paper/paper.yaml" ]]; then
  echo "$dir isn't a bot folder; use one like ~/glyde-mm/tight-ladder" >&2; exit 2
fi
if [[ "$kind" == bot-stop && -z "$dir" ]]; then
  echo "A bot-stop report needs your bot folder, e.g. ~/glyde-mm/tight-ladder" >&2; exit 2
fi

version="$(glyde-mm --version 2>/dev/null || echo 'not installed')"
build="$(curl -fsS -m 10 "$API/api/version" 2>/dev/null | cut -c1-200 || echo unreachable)"
health="$(curl -fsS -m 10 "$API/v1/health" 2>/dev/null | cut -c1-400 || echo unreachable)"
now="$(date -u +%Y-%m-%dT%H:%M:%SZ)"

preset="" outcome="" events="" last_progress="" error_line="" log_tail="" settings="" summary=""
if [[ -n "$dir" ]]; then
  config="$dir/live.yaml"; [[ -f "$config" ]] || config="$dir/paper/paper.yaml"
  preset="$(sed -n 's/^# Founder preset: //p' "$config" | head -1 || true)"
  preset="${preset:-$(basename "$dir")}"
  run_dir="$(ls -td "$dir"/.glyde-mm/logs/run-* "$dir"/paper/.glyde-mm/logs/run-* 2>/dev/null | head -1 || true)"
  outcome="unknown"
  if [[ -n "$run_dir" && -f "$run_dir/events.jsonl" ]]; then
    outcome="$(grep '"run_ended"' "$run_dir/events.jsonl" | tail -1 | sed -n 's/.*"outcome":"\([^"]*\)".*/\1/p' || true)"
    outcome="${outcome:-still running or incomplete}"
    events="$(grep -v '"progress"' "$run_dir/events.jsonl" | tail -25 | cut -c1-400 || true)"
    last_progress="$(grep '"progress"' "$run_dir/events.jsonl" | tail -1 | cut -c1-300 || true)"
    summary="$(glyde-mm report "$run_dir" 2>&1 | head -60 || true)"
  fi
  for log in "$dir/run.log" "$dir/paper/paper.log"; do
    [[ -f "$log" ]] || continue
    error_line="$(grep -a -E 'Unable to run|RiskViolation|OneApiError|Error' "$log" | tail -1 || true)"
    log_tail="$(tail -n 40 "$log")"
    break
  done
  settings="$(sed -n '/^strategy:/,$p' "$config" || true)"
fi

# With a bot folder and no --kind, only a real stop is a bot-stop; a run that ended normally
# but misbehaved is a bug about that bot, which needs its own title.
if [[ -z "$kind" ]]; then
  if [[ -z "$dir" ]]; then
    kind=bug
  elif [[ -n "$error_line" || ! "$outcome" =~ ^(stopped|still running or incomplete)$ ]]; then
    kind=bot-stop
  else
    kind=bug
    [[ -n "$title" ]] || { echo "This bot didn't stop with an error (outcome: $outcome). Describe what looked wrong with --kind bug --area <part> --title \"<short summary>\"." >&2; exit 2; }
  fi
fi
if [[ "$kind" != bot-stop && -z "$title" ]]; then echo "--title is required for $kind" >&2; exit 2; fi

if [[ "$kind" == bot-stop ]]; then
  signature="$(printf '%s' "${error_line:-$outcome}" | redact | sed -E 's/.*(Unable to run: |Error: )//' | cut -c1-90)"
  title="[bot-stop] ${preset}: ${signature:-$outcome}"
  search_key="$(printf '%s' "$signature" | cut -c1-60)"
else
  title="[$kind] ${area:+$area: }$title"
  search_key="$(printf '%s' "${title#*] }" | cut -c1-60)"
fi
title="$(printf '%s' "$title" | redact)"

if [[ -z "$what" && "$dry_run" == 0 && "$yes" == 0 && -t 0 ]]; then
  echo "In one or two sentences, what did you see? End with Enter:"
  read -r what
fi

fence() { echo "<details><summary>$1</summary>"; echo; echo '```'"${3:-}"; printf '%s\n' "$2"; echo '```'; echo "</details>"; }
# Drafts live next to the bots, where a non-developer can find them again.
mkdir -p "$HOME/glyde-mm/reports"
body_file="$(mktemp "$HOME/glyde-mm/reports/issue-$(date -u +%Y%m%dT%H%M%SZ)-XXXXXX")"
{
  echo "| | |"; echo "|---|---|"
  echo "| Kind | $kind |"
  echo "| Glyde build | \`$build\` |"
  echo "| glyde-mm | \`$version\` |"
  echo "| Preset | \`${preset:-none}\` |"
  [[ -n "$outcome" ]] && echo "| Run outcome | \`$outcome\` |"
  echo "| When (UTC) | ${when:-$now} |"
  echo "| OS | $(uname -sr) |"
  echo
  echo "**What happened**"; echo; echo "${what:-not given}"; echo
  echo "**Expected**"; echo; echo "${expected:-not given}"; echo
  if [[ -n "$dir" ]]; then echo "**Last error line**"; echo '```'; echo "${error_line:-none recorded}"; echo '```'; fi
  echo "**Glyde health at report time**"; echo '```json'; echo "$health"; echo '```'
  [[ -n "$events" ]] && fence "Recent run events" "$events
$last_progress"
  [[ -n "$log_tail" ]] && fence "Terminal tail" "$log_tail"
  [[ -n "$settings" ]] && fence "Strategy and risk settings" "$settings" yaml
  [[ -n "$summary" ]] && fence "glyde-mm report" "$summary"
  for file in "${attachments[@]+"${attachments[@]}"}"; do
    fence "Attached: $(basename "$file")" "$(tail -n 200 "$file")"
  done
  echo
  echo "_Filed with scripts/report-bug.sh (redacted)_"
} | redact >"$body_file"

echo "================ ISSUE PREVIEW (this repo is PUBLIC) ================"
echo "Title: $title"
echo
cat "$body_file"
echo "======================================================================"
echo "Saved at: $body_file"

label=bug; [[ "$kind" == question ]] && label=question

# A new-issue link with the title and redacted body filled in, for anyone who can't post with gh.
# GitHub rejects very long URLs, so a long body is replaced by a note to paste the saved file.
new_issue_url() {
  python3 - "$REPO" "$title" "$body_file" "$label" <<'PY'
import sys, urllib.parse
repo, title, path, label = sys.argv[1:]
body = open(path, encoding="utf-8").read()
base = f"https://github.com/{repo}/issues/new?"
url = base + urllib.parse.urlencode({"title": title, "labels": label, "body": body})
if len(url) > 7500:
    note = "_The report is too long for a link. Paste the saved report file here, replacing this line._"
    url = base + urllib.parse.urlencode({"title": title, "labels": label, "body": note})
print(url)
PY
}
browser_fallback() {
  echo "$1, so nothing was posted. Anyone can file it in a browser instead:"
  echo "  1. Open this link (title and report are filled in):"
  echo "     $(new_issue_url)"
  echo "  2. Check the text, paste the saved file over it if it asks, then click Submit new issue."
  echo "Saved at: $body_file"
}

if ! command -v gh >/dev/null 2>&1 || ! gh auth status >/dev/null 2>&1; then
  browser_fallback "GitHub CLI isn't logged in"
  exit 0
fi
if [[ -z "$comment" ]]; then
  existing="$(gh issue list --repo "$REPO" --state open --search "\"$search_key\" in:title" --limit 5 \
    --json number,title,url --jq '.[] | "#\(.number) \(.title) \(.url)"' 2>/dev/null || true)"
  if [[ -n "$existing" ]]; then
    echo; echo "Open issues that look like the same problem:"; echo "$existing"
  else
    echo; echo "No open issue matches \"$search_key\"."
  fi
fi
[[ "$dry_run" == 1 ]] && exit 0

if [[ -z "$comment" && -n "${existing:-}" ]]; then
  if [[ "$yes" == 1 ]]; then
    echo "Possible duplicate found. Re-run with --comment N to add to it, or confirm it differs and re-run with --comment new." >&2
    exit 3
  fi
  read -r -p "Add this as a comment on one of them instead? Enter its number, or press Enter for a new issue: " comment
fi
[[ "$comment" == new ]] && comment=""

if [[ "$yes" != 1 ]]; then
  target="a new public issue"; [[ -n "$comment" ]] && target="a public comment on #$comment"
  read -r -p "Post this as $target on $REPO? [y/N] " ok
  [[ "$ok" =~ ^[yY]$ ]] || { echo "Not posted. Saved at $body_file"; exit 0; }
fi
if [[ -n "$comment" ]]; then
  if ! gh issue comment "$comment" --repo "$REPO" --body-file "$body_file"; then
    echo "Couldn't comment on #$comment. Paste the saved file as a comment at https://github.com/$REPO/issues/$comment"
    echo "Saved at: $body_file"
  fi
  exit 0
fi
# Setting a label needs triage access, which outside reporters don't have. Glyde labels it later.
if gh issue create --repo "$REPO" --title "$title" --label "$label" --body-file "$body_file" 2>/dev/null; then
  exit 0
fi
echo "Couldn't add the '$label' label (that needs repo access); filing without it."
if gh issue create --repo "$REPO" --title "$title" --body-file "$body_file"; then
  exit 0
fi
browser_fallback "GitHub refused the issue"
