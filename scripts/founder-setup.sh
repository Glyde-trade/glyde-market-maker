#!/usr/bin/env bash
# One-command setup for a founder-preset live bot on Glyde's BTC book.
#
#   bash scripts/founder-setup.sh --paper [preset]   # no account or key: simulated orders only
#   bash scripts/founder-setup.sh [preset]           # live: addresses + API key, run in YOUR terminal
#   bash scripts/founder-setup.sh --new-key [preset] # replace an expired or revoked API key
#
# Needs Python 3.11 or newer (uv brings its own).
# Installs glyde-mm and writes ~/glyde-mm/<preset>/ with paper.yaml and paper.sh. Live setup also
# asks for your public owner/vault addresses (or reads GLYDE_OWNER / GLYDE_VAULT) and your API key,
# typed hidden, and writes live.yaml, start.sh and stop.sh. The key is stored only in
# ~/glyde-mm/<preset>/.agent-key (chmod 600) and is never printed or written into YAML.
# Nothing trades until you run start.sh and type the symbol to confirm.
set -euo pipefail

REPO_URL="https://github.com/Glyde-trade/glyde-market-maker.git"
RAW_URL="https://raw.githubusercontent.com/Glyde-trade/glyde-market-maker/master/configs/founders"
API="https://api.glyde.trade/v1"
PRESETS=(tight-ladder hl-anchored adaptive-vol inventory-shy grid-wall deep-book)
# The menu shows each preset's "# Menu:" line, so it always describes what the config places.
menu_line() {
  local file
  file="$(cd "$(dirname "$0")/.." 2>/dev/null && pwd)/configs/founders/$1.yaml"
  if [[ -f "$file" ]]; then
    sed -n 's/^# Menu: //p' "$file"
  else
    curl -fsSL -m 5 "$RAW_URL/$1.yaml" 2>/dev/null | sed -n 's/^# Menu: //p' || true
  fi
}

say() { printf '\n\033[1m%s\033[0m\n' "$*"; }
die() { printf '\nERROR: %s\n' "$*" >&2; exit 1; }

paper_only=0
new_key=0
while [[ "${1:-}" == --* ]]; do
  case "$1" in
    --paper) paper_only=1 ;;
    --new-key) new_key=1 ;;
    *) die "unknown option $1 (use --paper or --new-key)" ;;
  esac
  shift
done
((paper_only && new_key)) && die "--new-key replaces a live bot's API key; it does not apply to --paper"
preset="${1:-}"

# --- 1. Pick a preset ---------------------------------------------------------------------------
if [[ -z "$preset" ]]; then
  say "Pick a preset. Each founder should run a different one so the book gets varied logic."
  for i in "${!PRESETS[@]}"; do printf '  %d) %-14s %s\n' $((i + 1)) "${PRESETS[$i]}" "$(menu_line "${PRESETS[$i]}")"; done
  [[ -t 0 ]] || die "pass a preset name, e.g. bash scripts/founder-setup.sh --paper tight-ladder"
  read -r -p "Number: " choice
  [[ "$choice" =~ ^[1-6]$ ]] || die "choose a number from 1 to ${#PRESETS[@]}"
  preset="${PRESETS[$((choice - 1))]}"
fi
[[ " ${PRESETS[*]} " == *" $preset "* ]] || die "unknown preset '$preset' (choose: ${PRESETS[*]})"
dir="$HOME/glyde-mm/$preset"
say "Setting up '$preset' in $dir"

# --- 2. Install glyde-mm ------------------------------------------------------------------------
export PATH="$HOME/.local/bin:$PATH"
say "Installing the latest glyde-mm"
# glyde-mm needs Python 3.11+; pipx otherwise uses its own, possibly older, Python (gmm#208).
python311() {
  local candidate
  for candidate in python3.13 python3.12 python3.11 python3; do
    if command -v "$candidate" >/dev/null 2>&1 \
      && "$candidate" -c 'import sys; sys.exit(sys.version_info < (3, 11))' 2>/dev/null; then
      printf '%s' "$candidate"
      return 0
    fi
  done
  return 1
}
if command -v uv >/dev/null 2>&1; then
  uv tool install --force --python 3.11 "git+$REPO_URL" >/dev/null
elif command -v pipx >/dev/null 2>&1; then
  python=$(python311) || die "glyde-mm needs Python 3.11 or newer, and none was found. Install it (Ubuntu: sudo apt install python3.11; macOS: brew install python) or install uv (https://docs.astral.sh/uv/), then re-run."
  pipx ensurepath >/dev/null 2>&1 || true
  pipx install --force --python "$python" "git+$REPO_URL" >/dev/null
elif command -v brew >/dev/null 2>&1; then
  brew install pipx
  pipx ensurepath >/dev/null 2>&1 || true
  pipx install --force "git+$REPO_URL" >/dev/null
else
  die "Install pipx (Linux: sudo apt install pipx; https://pipx.pypa.io/stable/installation/) and re-run."
fi
glyde-mm --version

mkdir -p "$dir"
chmod 700 "$dir"
template="$(cd "$(dirname "$0")/.." 2>/dev/null && pwd)/configs/founders/$preset.yaml"
[[ -f "$template" ]] || { template="$dir/preset.yaml"; curl -fsSL "$RAW_URL/$preset.yaml" -o "$template"; }

# Fills the grid band (grid-wall) around today's price; other presets have no band.
centre_grid() {
  grep -q REPLACE_LOWER_PRICE "$1" || return 0
  local mid lower upper
  mid=$(curl -fsS -m 10 -X POST "$API/info" -H 'content-type: application/json' \
    -d '{"type":"allMids"}' | python3 -c 'import json,sys; print(json.load(sys.stdin)["BTC"])')
  lower=$(python3 -c "print(int(float('$mid') * 0.975))")
  upper=$(python3 -c "print(int(float('$mid') * 1.025))")
  sed -i.bak -e "s/REPLACE_LOWER_PRICE/$lower/" -e "s/REPLACE_UPPER_PRICE/$upper/" "$1"
  rm -f "$1.bak"
  say "Grid band set to $lower - $upper around BTC $mid. Re-run this script to re-centre it."
}

# --- 3. Paper config: same preset, simulated orders and balance, no account or key -----------------
# Its own folder, so paper state and logs never mix with the live bot's .glyde-mm.
mkdir -p "$dir/paper"
sed -e 's/^mode: live/mode: paper/' "$template" >"$dir/paper/paper.yaml"
centre_grid "$dir/paper/paper.yaml"
cat >"$dir/paper.sh" <<EOF
#!/usr/bin/env bash
# Paper session: real Glyde prices, simulated orders. No key needed; nothing reaches Glyde.
#   paper.sh [duration]   e.g. 90s, 10m, 1h (default 10m). Ctrl-C stops early.
set -euo pipefail
export PATH="\$HOME/.local/bin:\$PATH"
cd "$dir/paper"
report="paper-\$(date -u +%Y%m%dT%H%M%SZ).json"
glyde-mm paper paper.yaml --duration "\${1:-10m}" --report "\$report" 2>&1 | tee -a paper.log
echo "Result saved to $dir/paper/\$report"
EOF
chmod 700 "$dir/paper.sh"
if [[ "$paper_only" == 1 ]]; then
  say "Paper setup ready in $dir. Run a 90-second session with:"
  printf '  %s/paper.sh 90s\n' "$dir"
  printf '\nFor live trading later, run in your own terminal: bash scripts/founder-setup.sh %s\n' "$preset"
  exit 0
fi

# --- 4. Account details (Glyde: Settings > API keys > Bot settings) --------------------------------
owner="${GLYDE_OWNER:-}" vault="${GLYDE_VAULT:-}"
if [[ -f "$dir/live.yaml" ]]; then  # A re-run (or --new-key) keeps the addresses already set up.
  [[ -n "$owner" ]] || owner=$(sed -n "s/^owner: '\(0x[0-9a-fA-F]\{40\}\)'$/\1/p" "$dir/live.yaml")
  [[ -n "$vault" ]] || vault=$(sed -n "s/^vault_address: '\(0x[0-9a-fA-F]\{40\}\)'$/\1/p" "$dir/live.yaml")
fi
if [[ -z "$owner" || -z "$vault" ]]; then
  [[ -t 0 ]] || die "set GLYDE_OWNER and GLYDE_VAULT, or run this in your own terminal"
  say "Your Glyde account (public addresses from Settings > API keys > Bot settings)"
  [[ -n "$owner" ]] || read -r -p "Account (user) address: " owner
  [[ -n "$vault" ]] || read -r -p "Vault address (vault_address): " vault
fi
[[ "$owner" =~ ^0x[0-9a-fA-F]{40}$ ]] || die "the account address must be 0x followed by 40 hex characters"
[[ "$vault" =~ ^0x[0-9a-fA-F]{40}$ ]] || die "the vault address must be 0x followed by 40 hex characters"

if [[ -s "$dir/.agent-key" ]] && ((!new_key)); then
  chmod 600 "$dir/.agent-key"
  say "Keeping the API key already saved in $dir/.agent-key (replace it with --new-key)"
else
  [[ -t 0 ]] || die "type the API key hidden: run this script in your own terminal."
  say "API key private key (shown once when you generated it). Typing is hidden; it is saved only to $dir/.agent-key"
  read -r -s -p "Agent private key: " key
  echo
  [[ "$key" =~ ^(0x)?[0-9a-fA-F]{64}$ ]] || die "the key must be 64 hex characters (optionally 0x-prefixed)"
  (umask 177 && printf '%s' "$key" >"$dir/.agent-key")
  unset key
fi

# --- 5. Live config -----------------------------------------------------------------------------
sed -e "s/REPLACE_WITH_YOUR_PUBLIC_GLYDE_ACCOUNT_ADDRESS/$owner/" \
    -e "s/REPLACE_WITH_YOUR_ASSIGNED_PUBLIC_VAULT_ADDRESS/$vault/" \
    "$template" >"$dir/live.yaml"
centre_grid "$dir/live.yaml"

# --- 6. Start/stop scripts ----------------------------------------------------------------------
cat >"$dir/start.sh" <<EOF
#!/usr/bin/env bash
# Preflight then start immediately (a preflight PASS expires after 5 minutes).
# When asked, type BTC in CAPITALS to confirm live trading. Ctrl-C stops and cancels the bot's orders.
# The terminal session is also recorded to run.log so scripts/report-bug.sh can attach the error.
set -euo pipefail
export PATH="\$HOME/.local/bin:\$PATH"
cd "$dir"
export GLYDE_API_PRIVATE_KEY="\$(cat .agent-key)"
printf '\n===== start %s =====\n' "\$(date -u +%Y-%m-%dT%H:%M:%SZ)" >>run.log
cmd='glyde-mm preflight live.yaml && glyde-mm run live.yaml --i-understand'
if [[ "\$(uname)" == Darwin ]]; then
  script -q -a run.log bash -c "\$cmd"
else
  script -q -a -c "\$cmd" run.log
fi
EOF
cat >"$dir/stop.sh" <<EOF
#!/usr/bin/env bash
# Stop the bot from another terminal; it cancels its own tagged orders.
set -euo pipefail
export PATH="\$HOME/.local/bin:\$PATH"
cd "$dir"
export GLYDE_API_PRIVATE_KEY="\$(cat .agent-key)"
glyde-mm stop live.yaml
EOF
chmod 700 "$dir/start.sh" "$dir/stop.sh"

# --- 7. Check -----------------------------------------------------------------------------------
say "Checking the config against Glyde (read-only)"
if (cd "$dir" && GLYDE_API_PRIVATE_KEY="$(cat .agent-key)" glyde-mm preflight live.yaml); then
  say "Ready. Start the bot with:"
  printf '  %s/start.sh\n' "$dir"
  printf '\nType BTC (capitals) when asked. Stop with Ctrl-C, or %s/stop.sh from another terminal.\n' "$dir"
else
  say "Preflight did not pass. Read the message above; docs/founders.md lists the usual causes."
  exit 1
fi
