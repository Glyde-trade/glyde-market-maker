# Operating a market maker

Use a dedicated account and one runner per account. The bot cancels only its own
tagged orders, but other orders in the account still count toward its risk limits. Paper results, doctor success
and a local dashboard do not authorize live trading. Start with a copied paper
config and review [all strategy/risk keys](strategies.md).

## One-shot public doctor

```sh
glyde-mm doctor path/to/paper.yaml
```

The ordinary command validates YAML/strategy settings, reports configured key
**environment-variable names and presence only**, and makes one `meta` request and
one `l2Book` public request for each market. No private header, signing wallet, exchange
action, WebSocket or retry/polling loop is used by this default check. Paper keys
are optional; missing required live keys return failure without sending them.

Clock diagnostics use the existing public response's HTTP `Date`, not an extra
request. They bound server-minus-local time using request start/end and Date's
one-second rounding. Detectable offset beyond ±1 second, or a backward local clock
jump during a request, returns failure. This is not NTP or an assertion that a
proxy's clock equals the engine clock. Missing/malformed Date prints **unavailable**;
it does not fail an otherwise valid public check. Book source freshness is still
checked, but an old book cannot distinguish feed lag from clock skew. Fix system
time or connectivity deliberately; doctor never changes the clock or risk limits.

Existing explicit `doctor live.yaml --private` additionally checks account/orders
read permission. It is opt-in and never signs or places orders. It remains separate
from the public-only default and cannot prove trading authorization.

## State location and ownership

For `path/to/bot.yaml`, ordinary CLI commands use `path/to/.glyde-mm/`:

| Path | Purpose |
| --- | --- |
| `preflight-<hash>.json` | Five-minute public-check PASS bound to the complete effective config; never private/trading authority. |
| `paper-<hash>.json` / `live-<hash>.json` | Daily equity baseline/loss latch, rolling placement budget and unresolved original execution intent. Hash binds mode, endpoint, owner and vault. |
| `control-<hash>.operation` / `.run` / `.stop` | Local lock/stop coordination; control identity also includes configured symbols. |
| `logs/run-<id>/events*.jsonl` | Bounded, private diagnostic segments with version/commit, event sequence and outcome. |
| `logs/run-<id>/dashboard.json` | Atomic cached display snapshot, not venue authority. |
| `stops/stop-<id>.json` | Explicit stop result; inspect `outcome`, `failure` and remaining-order status. |
| `live-wizard/session-<id>/` | Frozen wizard config, isolated preview/live log paths and final session report; account risk state remains shared. |

The runner derives the hashed path above; `risk_state_path` is not a supported YAML
field. Keep config location stable.
Moving the config without state or renaming a Docker volume creates a different
local history; it is not a safe reset. Preserve the entire directory privately.
Do not publish state, account IDs, keys, env files or webhook URLs. The runner uses
private files/directories; root and Docker administrators can still inspect them.

## Risk-state durability and slow disks

State snapshots are immutable and written by one background worker, with at most
one active write and one coalesced successor. File `fsync`, atomic replacement and
directory `fsync` run off the asyncio loop, so disk latency cannot stall incoming
books or manufacture stale-feed quote churn. Checkpoints must include execution
intent and order-rate history; incomplete old files refuse startup without being
rewritten. No migration or automatic reset is provided.

An external order or cancellation still awaits its write-ahead intent barrier;
nonblocking does not mean dispatching before durability. Orders recheck the latest
account, orders, books and stop request after that wait. The placement budget stays
reserved through disk/network waits and is retained for 60 seconds after a reply.

Confirmed-reply clears are write-behind. A crash before their barrier completes
can retain a conservative original-intent quarantine even for a completed action;
reconcile the original IDs rather than clearing it blindly. A write error refuses
further placements. Orderly shutdown drains the writer; direct `RiskGuard` users
must await `flush_state()` before depending on a checkpoint and `close_state()`
on exit. Slow or failed storage can delay a durability barrier or shutdown, but
never authorizes an unjournaled order or resets the loss/rate limits.

## Stop, kill switch and cancel-all

Ctrl-C/SIGTERM requests orderly runner cleanup. From another local terminal:

```sh
glyde-mm stop path/to/bot.yaml
```

Use the same config location, endpoint, mode, owner/vault and symbol set. Keep
`mode: paper` in paper configs: `paper` forces simulation even for live YAML, while
`stop` addresses the mode actually written in YAML. Never use a live config to stop
a paper session. The local mechanism does not control another host or old runners.

Stop blocks concurrent startup, asks the local runner to exit and waits up to 15
seconds for its session lock. In live mode it attempts persisted original IDs
**before** private order discovery, then symbol-scoped cancel-all and an
authoritative empty open-order check. That sweep may cancel manual/other-bot orders
on those symbols; it excludes other configured-out symbols. A read/cancel/identity
failure returns a failed stop report, not proof that orders are gone.

Paper stop coordinates the local simulator; it makes no live exchange call and
cannot establish anything about venue orders. Neither stop nor daily-loss refusal
closes positions. SIGKILL, crashes and power loss cannot perform cleanup. Inspect
the venue and remaining exposure separately before any restart. Never interpret a
timeout, missing read or HTTP error as an empty order set.

## Restart deliberately

1. Keep the original config and state; stop the old process and inspect its result.
2. Resolve unknown orders/cancels by their original order/client IDs at the venue.
   Do not resend with new IDs or delete a persisted intent to bypass refusal.
3. Preserve UTC-day loss state and rolling order budget. Restart does not clear
   them; a new UTC-day baseline does not restart a stopped process.
4. Run public doctor, then paper if the strategy/config changed. Start live only
   with reviewed registration, private permissions, limits and typed confirmation.

`--i-understand` accepts existing selected-symbol exposure at live startup; it does
not bypass confirmation, freshness, unknown-outcome or risk checks. The systemd
unit in `deploy/` deliberately avoids automatic restarts.

## Read logs without inventing execution proof

```sh
glyde-mm report path/to/.glyde-mm/logs
glyde-mm dashboard --state path/to/.glyde-mm/logs/run-<id>/dashboard.json
```

Reports show retained build identity, outcome, counters and truncation status.
`incomplete` means no retained end event; `history_truncated` means rotation removed
earlier history. Neither proves that the venue is empty. Preserve original state
and useful diagnostic segments before rotating whole run directories. A clean
local exit still does not close inventory or qualify the next session.

Dashboard is loopback/read-only and uses cached local observations. Choose the new
run's exact snapshot after restart; do not expose it through a public tunnel.
Chat alerts are best effort, not a kill switch or cancellation receipt. Check [troubleshooting](#troubleshooting) for refusal categories.

## Optional local Prometheus metrics

Metrics are **off by default**. Add these keys to the exact bot YAML:

```yaml
metrics_enabled: true
metrics_port: 9464
```

The running bot serves `http://127.0.0.1:9464/metrics` in Prometheus text format.
Only loopback binding is supported; it has no authentication and must not be
forwarded to the Internet. Choose different ports for simultaneous runners.
The endpoint starts/stops with the bot, has no write API and makes no exchange
request on a scrape. An occupied port fails startup before trading.

Configure a local Prometheus scrape target:

```yaml
scrape_configs:
  - job_name: glyde-mm
    static_configs:
      - targets: ['127.0.0.1:9464']
```

Import [the sample Grafana dashboard](grafana-market-maker.json), selecting your
Prometheus datasource. Its scrape cadence is monitoring only, not HTTP polling
of account/order/market state. Counters reset with each runner session (including wizard preview/live); use Prometheus
`rate()`/`increase()` for time-window counts. Market labels are zero-based indexes
in the config's market order, never symbols, owner addresses, keys or URLs.
Refusal labels come from a fixed allowlist; arbitrary venue error text is omitted.

| Metric prefix `glyde_mm_` | Meaning |
| --- | --- |
| `quotes_placed_total` | Accepted resting/filled order receipts at the risk boundary; excludes unknown outcomes. |
| `quotes_cancelled_total` | Confirmed per-ID cancellation receipts observed by that boundary; excludes already-closed results. Extra venue orders discovered only inside raw cancel-all are not counted. |
| `quotes_refused_total{reason}` | Definite venue rejections or pre-dispatch risk refusals, by fixed category; unknown writes are not counted as refusals. |
| `fills_total{market}` | Delivered, identified fill events; partial fills count as events, not whole completed orders. Live history snapshots are not new fills. |
| `inventory{market}` | Signed base quantity from the latest account observation. |
| `realized_pnl`, `unrealized_pnl` | USDC. Paper uses simulator cash/PnL, with its zero-fee model. Live unrealized PnL requires complete supplied position facts; live realized PnL is unavailable because equity/cash changes cannot distinguish trading from transfers/funding. |
| `daily_loss_headroom` | Maximum daily loss minus loss from the retained UTC-day equity baseline; can be negative or exceed the limit after gains. It is not margin/withdrawable balance. |
| `book_arrival_age_seconds{market}`, `book_source_age_seconds{market}` | Age of the last committed book by local receipt and source clock; scrapes never restamp it. |
| `account_arrival_age_seconds`, `account_source_age_seconds` | Same for the complete sequenced owner cut. Paper has no owner stream. |
| `gaps_total` | First detected sequence/session/epoch/cursor continuity failure per failed cache. |
| `stale_pauses_total` | Markets paused for a stale book (or a stale exposed peer) while connected; `book_stale`/`book_fresh` run-log events carry the market index and pause length. |
| `reconnects_total` | Subsequent stream baselines within the same process/collector. Each automatic reconnect after a socket drop adds one; a new runner session resets it. |

`NaN` means unavailable or not yet observed, **not zero**. PnL is observational,
not accounting/settlement proof. Inventory/headroom are cached and refreshed with
the runner's progress publication (normally every two seconds); consult stream
age before interpreting them. A failed or stopped process is an absent endpoint,
not a healthy zero balance. Metrics never alter raw risk or stream admission.

## A bounded first paper run

```sh
glyde-mm paper examples/paper.yaml --duration 10m --report paper-result.json
```

Duration accepts seconds (`20s` or `20`), minutes (`10m`) or hours (`1h`), up to
24 hours for paper. The deadline requests orderly stop; it does not skip cleanup.
Ctrl-C also stops cleanly and labels the result as interrupted. The example
uses public book/trade data only: no read credential or signing wallet is needed,
and all orders/collateral/fills are simulated. Keep one session active per shared
config/state identity; use separate config directories for parallel runs. There is no live trading or automatic funding.

The report path must be new, with an existing parent directory. It is created
privately (0600) before startup and never overwrites an existing file or symlink.
After cleanup the JSON records actual uptime, accepted/cancelled quote receipts,
refusals by fixed reason, partial-fill event count, inventory changes, realized
and unrealized simulated USDC PnL, and maximum observed peak-to-trough equity
loss. Sampling follows actual book/fill/quote events, not a scrape timer. The
inventory path retains at most 10,000 points and flags truncation; drawdown still
uses every observation. The maximum drawdown is sampled, not an intra-event or
live loss guarantee; the paper model excludes fees/funding and approximates queues.

Read `outcome`, `termination`, `cleanup_confirmed` and `open_quotes_at_end`
first. `stopped` with `duration_elapsed` and confirmed zero quotes means the
requested local session finished normally; it is not a live execution claim.
A source gap stops this runner rather than silently resuming. A socket drop retires
quotes and reconnects. A subscription the server defers (an error frame carrying
`retryAfter`, or reason `PROJECTION_UNAVAILABLE`) is handled the same way, waiting at
least `retryAfter` seconds, and is retried even before the first quote; any other
subscription refusal still ends the run. A stale book retires that market's quotes and resumes on the next
fresh book, stopping only after `risk.max_stale_pause_seconds`. `pause_counts` records
each such episode, not durations.
Transport/setup failures return nonzero and the result remains failed or
unobserved. A signal is distinct from completing the requested duration. Disk
write failure also returns nonzero; do not treat a missing/partial JSON as success.

## Troubleshooting

Start with the terminal's refusal reason and the exact config you ran. Keep the
config and `.glyde-mm` state directory together. Do not delete risk state or raise
limits just to make a refusal disappear.

### Before trying live

```sh
glyde-mm --version
glyde-mm doctor glyde-mm.yaml
```

Doctor checks configuration, key environment-variable presence, public metadata
and a fresh book. It never prints key values. For an explicit live config,
`glyde-mm doctor live.yaml --private` additionally tests account/open-order reads.
Neither check proves signing permission or guarantees that a live order will work.

| Symptom | What to check |
| --- | --- |
| Missing key or private-read refusal | Set the configured environment variable in the shell or private env file used by this process. Check account and namespace permissions. Never paste keys into YAML or a support issue. |
| Symbol, precision or size refusal | Check the exact metadata symbol and quantity step. `order_amount` is base units, not USDC. Rounding can produce zero; a cap can also be below a venue minimum. Do not automatically increase caps. |
| Stale book, reference or account | A stale book pauses that market and resumes on fresh data; it stops the run only after `risk.max_stale_pause_seconds`. A stale account is a stream drop: quotes are pulled and the bot resnapshots and reconnects. A stale reference stops quoting: restore that connection. Receiving an old snapshot again does not make it fresh. Increasing freshness limits does not repair the source. |
| `stream disconnected (PROJECTION_UNAVAILABLE, retry after Ns)` or `connect N attempt failed (...)` | The server deferred a subscription. The bot retires quotes, waits at least the server's `retryAfter`, resubscribes and reconciles before quoting again; no action is needed unless it repeats for minutes. A refusal without `retryAfter` still stops the run: check the read key and subscription permissions. |
| Existing orders or position at live startup | Inspect the selected symbols at the venue. Prefer a dedicated account. `--i-understand` accepts existing exposure (the bot never cancels orders it did not place); it does not bypass risk checks or typed confirmation. |
| No paper fills | Passive orders need qualifying later public trade prints. Paper queue priority is approximate; no fills can be a valid result. |
| Grid or adaptive strategy stays quiet | A grid retires quotes outside its band; adaptive strategies need source-time warmup. Inspect configured bands and the terminal's risk reason before changing anything. |
| Paper ping-pong refuses live or replay | Ping-pong currently needs identified streaming paper fills. Live and book-only replay deliberately refuse it. See [strategy capabilities](strategies.md). |
| Chat alerts are absent | Alerts are optional and best effort, with bounded retries. Check the configured env-variable name privately. Local reports and authoritative venue state remain necessary; a missing alert is not proof of safety. |

### Unknown order or cancellation outcome

Stop issuing new orders. A timeout can mean the venue accepted the original action
but its response was lost. Preserve the original order/client IDs and persisted
execution intent, then check those exact identities at the venue. Do not resend
with a new ID, clear the state file or treat an empty/incomplete read as proof that
nothing happened.

To request local shutdown and cancellation for the configured symbols:

```sh
glyde-mm stop path/to/live.yaml
```

Use the same config location and state directory as the runner. Stop coordinates
an updated local runner and verifies cancellation, but it can fail if reads or
receipts are unavailable. It cancels only the bot's own tagged orders, never manual
orders on those symbols. It never
closes positions; inspect remaining exposure separately at the venue.

### Read the right report

```sh
glyde-mm report path/to/.glyde-mm/logs
```

The diagnostic report identifies the build, run outcome and retained counters.
`incomplete` means a retained end record is missing; it does not establish whether
orders remain. `history_truncated` means rotation removed earlier history. Neither
is a clean-exit claim. A dashboard is a local snapshot, not current venue proof.
Wizard sessions keep their logs and final report in their printed session path.

For an offline execution comparison, use:

```sh
glyde-mm reconcile --session-file /private/path/session.jsonl
```

This requires a complete execution capture with original acknowledged orders,
public tape and private fills. Ordinary diagnostic logs are insufficient. Missing
fees are unavailable, not zero; paper-only fills are model discrepancies, not proof
of missed venue fills.

### When to stop and ask for help

Stop after an unknown outcome, daily-loss breach, repeated stale/private-read
refusal, failed cleanup or unexplained live exposure. Verify the venue before
restarting. Daily-loss controls do not flatten inventory or guarantee a maximum
loss. Keep the original state directory, version/commit, config with sensitive
fields removed, refusal text and relevant report status.

Never publish private keys, read keys, webhook URLs, env files, signatures or
authentication headers. Review logs and redact account/order identifiers before
sharing. For more context, see the [risk-limit FAQ](#risk-limit-faq).

## Risk-limit FAQ

These are software guardrails, not a guaranteed maximum loss or a substitute for venue margin rules.
All strategies use the same risk boundary in paper and live mode.

### Is order amount a USDC amount?

No. `strategy_config.order_amount` is in base units. For example, `0.0002 BTC` at about
60,000 USDC/BTC is about 12 USDC of notional, above the 10 USDC venue minimum. The runtime uses a conservative current price
reference for its per-order check, so the wizard's earlier reference price is not lasting authority.
Prices, precision and minimum order requirements still have to fit your config.

### Why does `max_position` refuse a new quote when my position is small?

The bound includes outstanding and pending orders, not just filled inventory. It checks the
possible long and short positions if each side fills. More levels consume more of that budget;
inventory skew may also change sizes. Cancelling a quote does not release its reservation until
its outcome is established. Reduce configured size or levels while respecting the venue minimum.

### Does `max_order_notional` cap every order or the whole account?

Each order. It is not an account-wide exposure cap. The position limit separately bounds directional
base exposure including outstanding orders. Neither setting configures leverage or liquidation
protection at the venue. A refusal does not authorize automatically increasing either cap.

### Is `max_daily_loss` realized trading PnL?

It measures the fall in account equity from the first accepted account observation of the UTC day.
Unrealized changes and transfers can affect it. Once breached, quoting stops and cancellation is
attempted. Existing positions are not automatically flattened; slippage, fees and connectivity can
produce losses beyond the configured number.

The baseline and loss latch persist across restarts in `.glyde-mm`. An account observation on a new
UTC day establishes a new daily baseline; it does not restart a stopped process. An unresolved
execution intent remains blocked across restart and day rollover. Deleting state is not a repair.

### Why are there no quotes despite a healthy public connection?

Check the terminal's risk reason, public market precision, current price and available account
permissions. Sizes may round to zero, breach a cap or miss a venue minimum. A grid retires quotes
outside its configured band. Avellaneda and inventory-skewed pricing need consecutive source-time
samples with nonzero movement; gaps restart warmup. A current public book does not establish that
private reads or live trading are available.

### Can I increase freshness timeouts to make an outage disappear?

`stale_book_seconds` and `account_age_seconds` bound the observations used to admit orders. Stale
source timestamps, repeated old books and unavailable private reads are not fresh authority.
Restore the feed or account access instead of treating larger timeouts as proof of safety.
A stale book pauses that market rather than ending the run: its quotes are cancelled, nothing new is
placed, and a fresh book reconciles open orders before quoting resumes. `max_stale_pause_seconds`
(default 300) bounds a pause; longer staleness ends the run with the `stale_book`/`stale_book_source`
risk stop. A stale Hyperliquid reference pauses the same way and ends with `stale_reference`:
one older than `reference_stale_seconds`, or one that arrived more than 3 s ago and diverges beyond
`max_reference_deviation_bps`. Two fresh books that diverge still stop the run with
`reference_deviation`. A stale account is not paused; it stops the run.

### What should I do after an unknown order or cancel outcome?

Stop and reconcile the original order/client IDs against authoritative venue state. The bot persists
the original execution intent and refuses new risk; it does not replace an ambiguous order with a
new ID or nonce. A report helps identify the run and exit category but is not execution proof.
Keep the state directory and resolve the original outcome before attempting further trading.
A live restart clears a `cancel_outcome_unknown` latch by itself when the venue's open orders omit,
and its order history shows a terminal status for, every listed original; without that proof the
latch stays and the run stops.

### Why does live startup refuse my existing orders or position?

The retail CLI requires explicit typed-symbol confirmation, then reads account/open-order state
before managed cleanup exists. An occupied selected symbol is refused without placing or cancelling
orders. `--i-understand` accepts that startup exposure after review; it does not waive confirmation,
position/notional/loss caps, freshness or unresolved-intent checks. Other symbols do not trigger this
startup refusal. Accepted orders are never cancelled by the bot but still count toward its
caps. This snapshot is not a lock against another process; a dedicated account is recommended.

### Does Ctrl-C guarantee there are no live orders?

It requests cancellation and cleanup. Successful cleanup depends on transport and authoritative
receipts; verify venue state after any failure. Known order IDs are cancelled before discovery,
but a read or cancel failure still prevents a clean-success claim. Cleanup cancels only orders
whose client order id carries the bot's `0x676d6d31` ("gmm1") tag, plus ones it recorded itself;
orders placed outside this bot stay open. A dedicated account is still recommended.

### Does doctor or paper mode prove live trading will work?

No. Ordinary doctor checks config, key presence, public metadata and a fresh public book. Explicit
`doctor live.yaml --private` also checks account/open-order read permissions; it still does
not sign or establish trading authority. Paper simulates
fills and account state locally; it omits fees, funding, liquidation and real queue priority. Live
requires supported One API capabilities and correct owner, namespace and key permissions. The bot
never falls back to another venue when those are unavailable.
