# Changelog

GitHub version tags/releases are the publication record; Unreleased changes require current source.

## [Unreleased]

## [0.7.75]

- The bot now runs on an account with many open orders. Glyde splits the order statuses it sends
  at the start into several parts once there are roughly 600, or roughly 200 orders that each
  carry a take profit and a stop loss. The bot refused those parts and could not start.
- The bot now accepts WebSocket messages of up to 4 MiB instead of 512 KiB, and no longer drops
  its own connection on a longer one. Glyde sends an account's open orders whole in one message,
  which may be up to 2 MiB.

## [0.7.74]

- An unknown venue cancel-all after a host wake no longer ends the run once order history proves
  every original closed (gmm#426). The sweep's cancel-all and the read checking it both failed in
  transport while the network came back, and that unknown outcome reached the risk stop. That
  happened even though the bot had just logged the originals closed and the latch resolved. It
  left an unmanaged position. Now that case defers the sweep: the bot reconnects, repeats the
  sweep before quoting, and requotes. A read that shows a bot quote still resting still stops,
  and so does an original history cannot prove closed. A property test covers every entry
  point: an `OutcomeUnknown` whose originals are proven closed can never end the run.

## [0.7.73]

- The funding-cut guard is now on by default: `quiet_before_hour_seconds` defaults to 10 and
  `quiet_after_hour_seconds` to 5. From :59:50 to :00:05 a quoting strategy places, modifies
  and cancels nothing; its quotes rest through the cut and refresh once the window ends. A routine
  requote at 10:59:59 on 10 Dec straddled the funding cut, and Glyde's adapter recovery then
  crash-looped for hours (GLYDE-916). Set either value to 0 to turn that side off.

## [0.7.72]

- A drop caused by Glyde going not-ready mid-run no longer ends the run (gmm#269). Retiring the
  quotes after the drop could defer the venue sweep, for example with `SubscriptionDeferred
  (ENGINE_NOT_READY)`. That deferral escaped the reconnect loop and ended the run with
  `transport_error`, leaving the position unmanaged well inside the `engine_halt` budget. Now the
  bot waits for READY within `max_engine_halt_seconds`, reconciles (repeating the deferred
  sweep) and requotes. It stops only once that budget runs out.

## [0.7.71]

- A live preflight now waits up to 60 s for Glyde to report READY before refusing. Before, a start
  that landed in a short outage exited at once. On 9 Dec at 14:23 the engine went not-ready a
  second after the jumpbox guard restarted the bot. Five quick refusals exhausted systemd's start
  limit, and the bot stayed down after Glyde recovered.
- The jumpbox guard (`deploy/guard`) now restarts a live unit that should run but doesn't. That
  means enabled, with no trip pending, and failed or stopped. It waits for the same READY window
  as a trip and counts against the same hourly cap. Deliberate stops disable the unit, and a
  daily-loss stop waits for a person, so the guard leaves both alone.

## [0.7.70]

- A side left unquoted by the position cap now says why: the cap, the bot's own position and
  orders, and the count and total size of other clients' resting orders on that side (gmm#265).
  Other clients' orders on a shared account still count toward the cap, since they become
  position when they fill. Before, four bids from another client used up the cap on a small
  account, and the log said only `no bid quoted: max_position risk cap`. Preflight now lists
  other clients' resting orders too.

## [0.7.69]

- When Glyde reports a bot order terminal (cancelled, rejected or filled), the risk guard now
  releases that order's reservation (gmm#219). Before, an order Glyde closed by itself before any
  open-orders read showed it resting stayed reserved until a reconnect. It still counted toward
  the position cap, so the next order on that side could be refused as over the cap. 0.7.40
  (#220) had already fixed the strategy side of #219: such a quote is dropped and re-quoted.

## [0.7.68]

- A `POOL_REFRESHING` refusal now backs off exponentially, up to 30 s between retries. Before,
  it retried every 4 s like other transient refusals (GLYDE-744). After the 19:00 UTC funding cut
  on 7 Dec, Glyde refused placements this way for 41 s. Retrying both sides every 4 s spent 24
  orders and ran into the bot's own rate limit.
- 0.7.67 was tagged, but no release was built: its workflow failed to start during a GitHub
  Actions outage. 0.7.68 includes its `max_leverage` change.

## [0.7.67]

- New `risk.max_leverage`, default 3 (gmm#261). Each market's position is also capped at that
  many times account equity at the current mid, whatever `max_position` allows. An order over
  the cap is dropped like any other `max_position` refusal, and reducing a position always fits.
  On 3 Dec a small account's absolute `max_position` of 0.02 BTC let the bot build a long about
  10x its equity. The run stopped on `daily_loss` holding it, and Glyde liquidated it for about
  four times the 15 USDC limit.
- Live preflight reports `max_position capped to Q by max_leverage L at equity E` when the cap
  applies. It also prints a `WARNING:` line when `max_daily_loss` is over half the account
  equity, where the daily-loss stop may come too late to prevent a liquidation.
- Tests pin the existing `STOPPED HOLDING` line on a `daily_loss` stop, and check that every
  founder preset holds at most three times equity on a small account.

## [0.7.66]

- The fast-market pause threshold is never below the nearest quote's distance from the centre:
  the smaller of `bid_spread` and `ask_spread`, and at least `minimum_spread`. A smaller move
  cannot reach the quotes, so a lower `fast_market_pause_bps` is raised to it. A wider setting
  is kept, and 0 still turns the pause off. On 7 Dec, from 15:25 to 17:26 UTC, a 25 bp pause
  against quotes 40 bp out paused 16 times on moves that could not reach them, and the bot
  quoted about 40% of those two hours.

## [0.7.65]

- A deferred venue sweep no longer ends the run once order history proves the latched originals
  closed (gmm#257). On 7 Dec at 11:12 UTC an order action's transport failed. Its cancels came
  back confirmed closed, and the venue sweep deferred while the stream was down. The latch
  re-check ran only after a sweep that landed, so the placement latch stayed set and the run
  stopped holding a position on `OutcomeUnknown (cause: VenueSweepDeferred)`. The re-check now
  runs before every deferral as well. Every path that defers a sweep then hands it to the
  reconnect loop, which waits for a fresh snapshot and repeats the sweep within the reconnect
  window. This was the same shape as #242, #244 and #253. An unproven latch still stops the run.

## [0.7.64]

- Pure market making lifts each quote to Glyde's minimum order value plus 1% whenever its size
  falls short at the current price. Before, it lifted only when `order_amount` itself already met
  the minimum. This mirrors 0.7.63's `max_order_notional` cap, which still applies on top. A side
  whose minimum the cap cannot fund goes unquoted and says so. Preflight reports `level N sized up
  to Q to meet minimumNotionalUsd` instead of refusing. On 7 Dec at 07:44 UTC, at a 40 bp spread,
  0.00021 BTC fell under the $10 minimum whenever BTC dipped below about 47.8k, and the bid went
  unquoted. A fixed `order_amount` no longer needs retuning as the price moves. Grid sizing is
  unchanged.

## [0.7.63]

- Pure market making shrinks each quote to fit `max_order_notional` at the live book, priced as
  the risk guard prices it (the higher of the quote and Glyde's best ask). It is never shrunk
  below Glyde's minimum order value. A side whose cap cannot fund a minimum order goes unquoted
  and says so. Preflight sizes the same way: it reports `level N sized to Q to fit
  max_order_notional`, and refuses only when the cap is below the minimum at the current book. On
  7 Dec at 06:29 UTC, BTC rose until a skewed quote (twice `order_amount`) cost 25.12 against a
  25 cap. Every restart then failed preflight and the bot stayed down with a position open. Grid
  sizing is unchanged.

## [0.7.62]

- A cleanup cancel the venue does not confirm no longer stops the bot once order history proves
  every original it names closed. On 7 Dec at 01:52 UTC, after repeated host suspends and a
  reconnect that failed twice, the live client's cleanup cancel was unconfirmed for an order the
  venue had already closed. The read stream could not answer the fresh read that would have
  cleared it, so the run stopped on `cancel_outcome_unknown` holding a position. The cleanup error
  now names the unconfirmed orders. When history proves them closed, the cleanup is retried once
  and the run continues. If history cannot prove them closed, or the retry fails, it still stops
  as before (gmm#253).

## [0.7.61]

- New `glyde-mm flatten <config>`: with the bot stopped, it cancels the bot's tagged orders and
  closes each configured symbol's position with reduce-only IOCs tagged as the bot's, then
  exits 0 only if every position is zero. It is priced like the fast-market pause flatten
  (Hyperliquid's best bid or ask moved by `fast_market_flatten_bps`) and capped by
  `max_order_notional`. It re-reads the position before each of up to 4 attempts, and an exact
  close is exempt from Glyde's minimum order value. It refuses to run while the bot holds its
  session, and sends nothing when Hyperliquid's mid is more than `max_reference_deviation_bps`
  from Glyde's. Untagged orders are never touched.

## [0.7.60]

- A Hyperliquid reference more than `max_reference_deviation_bps` from Glyde now pauses quoting,
  instead of ending the run, when its book has been held over 1 s. On 4 Dec at 23:08 UTC, as BTC
  fell 7% in an hour, a 100.1 bp gap against a book held 2.5 s (3.0 s old at the source) stopped
  the bot. The bot resumes only on a book under 1 s old, so a reference that still disagrees
  when fresh ends the run as before. Pausing was chosen over widening the limit with age because
  it stops quoting off a lagging price instead of quoting further from it; the
  `max_stale_pause_seconds` bound still applies.

## [0.7.59]

- A fast-market flatten prices off a Hyperliquid book up to 15 s old (capped by
  `reference_stale_seconds`), not 3 s. On 4 Dec
  Hyperliquid sent a BTC book only every 6-12 s, so the 0.7.57 bound would have skipped most
  flattens exactly when the reference was weakest. Past 3 s the flatten's price cap widens by
  1 bp per second of age, and the log line names the book's age and the cap used. Quoting and
  resuming keep the 3 s bound. A flatten that still cannot be priced now logs an `ALERT` line
  once per pause saying the position is not being reduced, and retries on the next book instead
  of giving up for the pause.

## [0.7.58]

- The Hyperliquid reference watchdog waits 20 s of silence before reconnecting, not 3 s. Right
  after 0.7.57 went live on 4 Dec at 15:30 UTC, Hyperliquid was sending a BTC book only every
  6-12 s, and the bot reconnected the stream every 3 s. The 3 s freshness rule for pausing,
  flatten prices and resuming is unchanged; reconnect backoff still starts at 3 s.

## [0.7.57]

- A stale Hyperliquid reference now pauses quoting instead of ending the run. On 4 Dec at
  13:30 UTC Hyperliquid's BTC book went 7 s without an update while BTC moved about 1%; the 111 bp
  gap to Glyde's fresh book ended the run with `reference_deviation`. Now a reference older than
  `reference_stale_seconds`, or one that arrived more than 3 s ago and diverges beyond
  `max_reference_deviation_bps`, pauses that market (`stale_reference`), logged as
  `BTC: Hyperliquid reference 7.1 s stale and 111 bp from Glyde; quotes paused, refreshing the
  reference`. Quoting resumes once a Hyperliquid book has arrived within 3 s and is within the
  limit; a pause longer than `max_stale_pause_seconds` ends the run with `stale_reference`
  (previously `reference_stale`, which `glyde-mm compare` now also reports). Two fresh books that
  diverge still stop with `reference_deviation`. Flatten prices never come from a Hyperliquid
  book older than 3 s.
- The Hyperliquid stream had no read deadline, so a socket that stayed open but sent nothing went
  unnoticed until a keepalive ping failed. A reference market with no book for 3 s now reconnects
  that stream, with one log line; reconnects that bring no book, or fail to connect, are retried
  after 3, 6, 12, 24 and then 30 s.

## [0.7.56]

- A planned read rotation whose reconnect fails no longer ends the run when the kept quotes'
  venue sweep has to wait for a fresh snapshot (gmm#244). On 4 Dec at 04:31 UTC, during a Glyde
  deploy, a rotation's reconnect timed out; stopping the kept ladder proved every quote closed,
  but the follow-up venue sweep hit an incomplete live stream batch and the run ended with
  `VenueSweepDeferred: venue sweep awaits a fresh snapshot`, leaving a short unmanaged. The
  reconnect now carries on with backoff and the next connection repeats the sweep before
  quoting; the existing reconnect window still ends a run that never recovers. A run that does
  end on a transport error while holding a position prints the 0.7.55 `LIVE: STOPPED HOLDING`
  line.

## [0.7.55]

- A cancel sweep whose order-history proof resolves `cancel_outcome_unknown` no longer stops the
  run when its follow-up venue cancel-all comes back outcome-unknown with none of the bot's
  orders still resting (gmm#242). On 3 Dec at 08:44 UTC a tight-ladder run logged
  `cancel_outcome_unknown resolved; order history shows every original closed`, then stopped on
  `cancel_outcome_unknown (cause: OutcomeUnknown)`: the strategy's cancel had lost its receipt,
  the halt sweep proved every original closed, and the sweep's cancel-all then failed the same
  way with nothing left to cancel. A fresh open-orders read now answers that cancel-all. If a bot
  order still rests, the run still stops, and the guard now stays halted instead of being
  cleared by the earlier proof (a reconnect sweep could otherwise carry on past it).
- A live run that stops (a risk stop, a transport error or any other failure) while holding a
  position in a quoted market now ends with `LIVE: STOPPED HOLDING +0.00086 BTC (long); this
  position is not managed — flatten it yourself or restart the bot`, from the last account read
  (no new request). The run log's `run_ended` records each such market's index and side as
  `unmanaged_position`, and `glyde-mm report` shows it; the size stays out of the log.

## [0.7.54]

- Cleanup after a dropped stream no longer tries to cancel an order whose own placement receipt
  said it filled. On 3 Dec at 17:19 UTC a fast-market flatten filled, the stream dropped a second
  later before Glyde's owner update marked the order terminal, and cleanup's cancel of the filled
  order was refused: the run ended with `cancel_outcome_unknown (live cleanup cancellation
  unconfirmed)`. A filled order never rests, so it is now treated as already closed.

## [0.7.53]

- The fast-market flatten log marks its limit the right way round: a sell's limit is the lowest
  price it accepts (`sell 0.00047 @ ≥52691`), a buy's the highest (`buy 0.00047 @ ≤53127`).
  0.7.48–0.7.52 printed them reversed.

## [0.7.52]

- A `reference_deviation` stop now logs both mids, the gap and how old each book was, at source
  and since it arrived. On 3 Dec at 09:39:37 UTC, during a 265 bp Hyperliquid minute, the bot
  stopped with only the reason, so whether Glyde's book or the Hyperliquid reference lagged could
  not be told.

## [0.7.51]

- The live-host quote watchdog no longer restarts a bot in a long fast-market pause. It looked for
  the pause line only in the last 30 minutes of the journal; on 3 Dec from 09:40 to 10:15 UTC every
  Hyperliquid minute moved over 25 bp, the line aged out and it restarted a correctly paused bot.
  It now reads the bot's whole current run.

## [0.7.50]

- A filled fast-market flatten no longer drops the stream. On 3 Dec at 09:04 and 09:06 UTC each
  filled flatten was followed at once by `stream disconnected (StaleAccount)` and a full reconnect:
  the fill cleared the account so it would be re-read, and the watchdog's next freshness check
  called it stale first. The account is now re-read right after the fill; nothing is placed on it
  until that read succeeds.
- A reconnect during a fast-market pause keeps the pause and its flatten count. On 3 Dec at 08:39
  UTC a reconnect mid-pause rebuilt the strategy, which quoted again with no "market calm" line and
  could flatten a third time in the same move.

## [0.7.49]

- One failed read no longer ends a live run with `transport_error: One API transport failed`
  (gmm#233). On 3 Dec at 08:10 UTC a tight-ladder run lost the connection on one of its periodic
  open-order checks and stopped. A read that loses its connection, or that Glyde answers with a 5xx
  or 429, is now treated as a stream drop: the bot reconnects with backoff, reconciles its orders
  from a fresh snapshot and order history, and resumes quoting. It still stops if the reconnect
  window passes. An order or cancel whose connection fails is still an unknown outcome to reconcile,
  never resent.

## [0.7.48]

- The live-host quote watchdog (`deploy/watchdog/`) now ships with the bot. It restarts a bot that
  is running but has had no resting quotes for 5 minutes, and it no longer counts a fast-market
  pause as a stall: on 3 Dec it restarted the team's bot four minutes into a pause.
- New `fast_market_flatten_threshold` and `fast_market_flatten_bps` strategy settings, off by
  default. A fast-market pause pulls the quotes but used to leave the position riding the move: on
  3 Dec from 07:13 to 08:13 UTC a 0.0006 BTC long lost through an 86 bp fall. With a threshold set,
  a pause that starts with the position further than that from its target sends one
  immediate-or-cancel, reduce-only order to close the excess, priced at most the set basis points
  past the best bid (to sell) or ask (to buy). If the position is still over the threshold 30 s
  later it tries once more. Each try is logged with its price and fill. Each try stays within
  `max_order_notional`; a larger excess is closed over the two tries.

## [0.7.47]

- New `fast_market_pause_bps`, `fast_market_window_seconds` and `fast_market_calm_seconds`
  strategy settings, off by default. When the price the bot quotes around moves more than the
  threshold within the window, the bot pulls its quotes and places nothing until the move has
  stayed under it for the calm period. On 3 Dec, from 05:00 to 06:10 UTC, BTC fell 3.4%; the bot
  kept re-quoting into the drop and took 189 fills and a loss of 1.08 in an hour. A 25 bp threshold
  over 60 s with 120 s of calm would have paused it through most of the 05:20–06:10 drop. Calm
  hours that day peaked at 28 bp in a minute, so it can also pause briefly on a rare calm spike.

## [0.7.46]

- A read-credential rotation that lands while the bot is placing quotes no longer stops the run
  with `ReadRotation (cause: RiskViolation: cancel_outcome_unknown)` (gmm#229). The placement was
  refused before anything was sent, but the bot treated that refusal like any other and ran its
  cancel-everything halt. Those cancels could not be confirmed while the stream was rotating, so
  the run latched and stopped. A placement refused because the stream dropped now leaves the drop
  to the reconnect, which keeps or reconciles the quotes, as it already did for `stale_account`.

## [0.7.45]

- New `quiet_before_hour_seconds` and `quiet_after_hour_seconds` strategy settings. Around each UTC
  hour the bot holds its resting quotes and places or cancels nothing. On 2 Dec a batch signed just
  before 13:00 and submitted after it latched Glyde's engine; until Glyde's fix is live, 10 and 5
  keep the bot clear of the funding cut.
## [0.7.44]

- A live run no longer drops with `live stream baseline or predecessor missing` at the hourly
  funding cut. While funding settles, Glyde skips the account (`clearinghouseState`) in a live
  owner update and keeps sending orders and fills. The bot now keeps its last account for that
  update and takes the settled one when it arrives. On 2 Dec this restarted the team's bot at
  08:00, 09:00, 10:00 and 11:00 (GLYDE-477, GLYDE-513).

## [0.7.43]

- Closing the terminal window the bot runs in now stops it the way Ctrl-C does: it cancels its own
  orders, then exits. Before, the window's SIGHUP killed the bot at once and left its orders resting
  on Glyde (gmm#223). SIGQUIT stops it the same way.
## [0.7.42]

- A reconnect with a large ladder now cancels its quotes in batches instead of one at a
  time. A tester with 24 to 29 quotes saw each reconnect take 35 to 42 s, about 1.3 s per quote;
  the bot now sends at most 16 cancels per signed request, so a 29-quote ladder clears in two
  (gmm#217).

## [0.7.41]

- A live run no longer drops with `stream disconnected (StaleAccount: stale_account)` while its
  account is quiet. Glyde's `glydeLiveness` frames kept the stream's account current, but the
  risk guard kept its own copy, refreshed only by an owner cut or an order placement, so a quiet
  account tripped `account_age` after 10 s. A liveness frame that proves the account current now
  refreshes the guard too. On 2 Dec this caused three of the four `stale_account` drops on the
  team's bot (GLYDE-477).
- A live run no longer stops with `OutcomeUnknown: exchange transport failed; reconcile the
  original request (cause: VenueSweepDeferred: venue sweep awaits a fresh snapshot)` after the log
  says `order_outcome_unknown resolved`. When order history proves an unknown placement closed,
  the bot reconnects and sweeps again from a fresh snapshot instead of stopping (gmm#217).
- When the host sleeps (a laptop lid closed, an idle Mac), the bot notices on wake, logs
  `LIVE: host was suspended for N min; pulling quotes and reconciling`, cancels its quotes and
  reconciles from a fresh snapshot. Before, quotes kept resting unattended and the wake could end
  the run (gmm#217).

## [0.7.40]

- When Glyde closes a bot quote the bot didn't cancel itself (another client's cancel, a
  rejection, or a fill the bot missed), the bot now drops it, logs
  `BTC: bid closed on Glyde (canceled); re-quoting`, and quotes that side again on its next tick.
  Before, it kept treating the order as resting: on prod, 2 Dec, this left the book without a bid
  for 31 s and without an ask for 52 s, with nothing in the log (GLYDE-438).
## [0.7.39]

- A live run no longer stops with `cancel_outcome_unknown` after the log says
  `cancel_outcome_unknown resolved; order history shows every original closed`. When a cancel-all
  sweep (on reconnect or for a stale market) gets an unknown outcome, the bot sweeps once more and
  keeps running if order history proves every original closed (gmm#217). It still stops when the
  venue cannot prove that.
- The live-host guard compares order prices with glydeBook levels as numbers. Since 2 Dec 01:26,
  openOrders spells prices like `59688.0` while glydeBook says `59688`, so the guard stopped
  recording placement-to-book latency without any error.

## [0.7.38]

- With `reference_source: hyperliquid`, a quote the external centre puts through Glyde's book
  now rests one tick inside it. Before, that side was dropped without a word: on prod, 1 Dec
  22:39 to 22:41, a falling Hyperliquid price left the bot with no bid for two minutes
  (GLYDE-438).
- Whenever a side of the book has no resting quote, the run log says why, once per gap: price
  ceiling or floor, size skew at its limit, below Glyde's minimum order value, ping-pong, the
  quote action budget, or the max_position risk cap.

## [0.7.37]

Founder onboarding fixes from a fresh-clone test of 0.7.36:

- `founder-setup.sh` installs with uv when present (it brings its own Python), gives pipx a
  Python 3.11 or newer found on PATH, and otherwise stops with a plain message naming the
  requirement. README and docs/founders.md state it (gmm#208).
- `founder-setup.sh --new-key <preset>` replaces an expired or revoked API key, typed hidden, and
  keeps the saved addresses. The `SigningRefused` stop and docs/founders.md now point to it
  instead of an "env file" (gmm#209).
- `glyde-mm --help` describes paper, run, doctor, preflight, stop and live-wizard, and each one's
  config argument (gmm#210).
- `doctor` reports Glyde's minimum order value from the same order rules preflight uses, and the
  PRE-FLIGHT banner prints `max_total_notional=not configured` without a unit (gmm#211).

## [0.7.36]

- Glyde's per-cause signed-action refusal codes (GLYDE-341, live 1 Dec 17:30):
  - `NONCE_REUSED`, `NONCE_TOO_LOW` and `ACTION_EXPIRED` back off briefly and sign again,
    instead of ending the run.
  - `SIGNATURE_INVALID`, `AGENT_UNKNOWN`, `AGENT_EXPIRED`, `AGENT_READ_ONLY`, `VAULT_UNKNOWN`
    and `NONCE_OUT_OF_WINDOW` stop the run as before. The message names the code and says what
    to fix: approve a new API wallet, or check the clock.
  - Any other whole-action refusal names its code in the message.

## [0.7.35]

- A live `glyde-mm preflight` fails unless Glyde's health reports READY, naming the state and
  reason it saw, or saying health could not be read (gmm#205). It passed during the 1 Dec 17:30
  ADAPTER_INTEGRITY_CONFLICT halt, so a founder could start a bot into an outage. Paper
  preflight does not need Glyde ready.

## [0.7.34]

- `inventory_price_skew_bps` (pure market making, default 0) moves both quotes away from the
  side growing the position, linearly to that many basis points at a full-range position, and
  never inside `minimum_spread` of the real mid. Size skew alone stops at Glyde's minimum order,
  so a short's ask stayed in reach of every rally (prod, 1 Dec).

## [0.7.33]

- An order the venue shows resting leaves the in-flight list (GLYDE-369). Before, an order that
  rested and later filled stayed in flight until a reconnect and counted as exposure on its side
  (13 phantom orders on prod, 1 Dec 10:50). The dashboard's quotes add the bot's resting
  orders, never anyone else's.

## [0.7.32]

- A planned read rotation that interrupts a quote refresh no longer wedges the market
  (GLYDE-367, prod 1 Dec 11:08): the interrupted strategy is blocked, so the rotation now
  takes the full reconcile and starts a fresh one instead of adopting it. Before, the market
  sat unquoted with no error until a restart.

## [0.7.31]

- Glyde's backend refusal codes (GLYDE-335, live 1 Dec 10:19) decide whether a signed action
  may have committed:
  - An HTTP 503 whose body carries an engine-pause code (`PROJECTION_UNAVAILABLE` and the
    rest) is a definite refusal: nothing was sent, so the bot pauses instead of latching the
    orders as outcome unknown. Any other 5xx, and an uncoded 503, still reconciles.
  - `OUTCOME_UNKNOWN` in a receipt reconciles the original request; it is never a plain refusal.
  - Read refusals take their code from the backend's `code` field as well as `reasonCode`.

## [0.7.30]

- The bot branches on Glyde's refusal codes (GLYDE-324, live 1 Dec 09:43):
  - An action refused whole with an engine-pause code (`ENGINE_*`, `TRADING_HALTED`, any
    `TRADING_DISABLED*`) is treated as the engine being unavailable, like the "Trading is
    unavailable" text.
  - A per-order refusal that clears by itself (`TRADING_DISABLED*` except `_OPERATOR` and
    `_LIQUIDATION`, `ENGINE_NOT_READY`, `MARKET_DATA_UNAVAILABLE`, `POOL_REFRESHING`,
    `ADMISSION_BUSY`) retries on the short 1/2/4 s schedule at the same price, instead of
    backing off toward `order_refresh_time`.
- Startup latch messages name the actual latch (`order_outcome_unknown` or
  `cancel_outcome_unknown`).

## [0.7.29]

- Live preflight reads the owner's account value from Glyde's public clearinghouseState (no key
  sent) and fails an unfunded account with "Your Glyde account has no funds. Deposit at least
  5 USDC (native USDC on Arbitrum, the app's minimum)…". A new account used to pass preflight and
  then stop on `RiskViolation: invalid_account` (gmm#194). That stop now prints the same advice,
  and docs/founders.md lists both.

## [0.7.28]

- `scripts/founder-setup.sh` builds its preset menu from each preset's `# Menu:` line, so it
  describes what the config places. Its hard-coded list had drifted for tight-ladder,
  hl-anchored, grid-wall and deep-book (gmm#193). A test checks each menu line's level count
  and, for pure market making, its spread range against the config and docs/founders.md.

## [0.7.27]

- A cancel whose outcome was unknown no longer ends the run once the halt sweep proves every
  original closed. On 1 Dec 04:28 (gmm#191), across a Prime roll, the cancel's proof timed out,
  the sweep's history check logged "cancel_outcome_unknown resolved", and the original
  OutcomeUnknown still stopped the bot. An unproven cancel, or a cancel answering for the wrong
  order, still stops it.

## [0.7.26]

- The run log records `owner_liveness` on the first `glydeLiveness` frame each connection
  receives, with how many commands the engine had committed past this owner's evaluation:
  proof in prod that the channel is served (gmm#185).

## [0.7.25]

- The owner stream subscribes to Glyde's `glydeLiveness` (gmm#185) and resyncs at once when:
  neither an owner frame nor a liveness frame arrived for 6 s; `owner` is ahead of `evaluated`
  on two frames in a row; or `published` is ahead of the last owner cursor received. A
  liveness frame that shows Glyde evaluated the owner at or after the applied cut, with no
  newer change, keeps a quiet account current instead of waiting out the 10 s account age.

## [0.7.24]

- A live stop while Glyde's health is not READY sends no cancels. Every owned resting or
  in-flight order is latched as cancel_outcome_unknown, and the next start proves each closed
  from order history, or cancels it, once Glyde is READY. On 30 Nov 21:00 the stop sequence
  sent 10 cancels into an ADAPTER_INTEGRITY_CONFLICT pause and held up Glyde's auto-resume.
  Unreachable health keeps the old behavior (cancel on stop).

## [0.7.23]

- Live strategies get Glyde's minimum order value: the runner never passed it, so the strategy's
  minimum check compared against 0. On 30 Nov 20:46 a short shrank the ask to about $9.9 and
  Glyde refused it "Order must have minimum value of $10." for about two minutes.
- Inventory skew (and a refusal fence's lower bid) shrinks a level Glyde accepts no further
  than its minimum: the level rests at the minimum size. A side the skew empties stays empty,
  and a configured size under the minimum is still refused.

## [0.7.22]

- Glyde's refusal reasons (#9832, live 30 Nov 20:29) are kept: "would have immediately matched,
  bbo was 58099@58100" and "minimum value of $10" were dropped for their "@" and "$". The run
  log's order_refused event records the reason with its numbers masked.
- Only a post-only cross re-prices a refused retry. Any other refusal (minimum value, margin,
  engine constraints) keeps its price and backs off 1s, 2s, 4s... up to order_refresh_time.

## [0.7.21]

- A prior run's order_outcome_unknown latch (a placement in flight when the run stopped) now
  resolves on the same venue proof as a cancel latch, including 0.7.20's never-placed check.
  Only cancel latches could resolve before, so on 30 Nov 17:32 every start still exited.

## [0.7.20]

- A prior run's cancel latch no longer blocks every start when it names a placement Glyde never
  saw: a cloid-only original absent from openOrders and historicalOrders counts as closed once
  orderStatus answers unknownOid twice, 5s apart. On 30 Nov 17:32 a placement refused during
  ADAPTER_INACTIVE left such a latch and the bot exited on each start until systemd gave up.

## [0.7.19]

- A refused side's retries stay within 8 quote spreads of the live target: refusals that are not
  crosses (a price band) walked a bid to 22% under the market on 30 Nov 16:54.
- Transfers are measured per owner cut: cash beyond what that cut's fills explain (closedPnl less
  fees, any coin) moves the daily-loss baseline, even when a fill lands in the same cut. Each
  move is logged. Replaces 0.7.18's position-unchanged heuristic, which missed a 12.99613 USDC
  return that arrived with a fill.

## [0.7.18]

- The daily-loss baseline moves with deposits, withdrawals and transfers: a cash change between
  two account cuts with no position change (no fill) shifts it instead of counting as P&L. On
  30 Nov 30 USDC sent out of the shared test account counted as a 30 USD daily loss.

## [0.7.17]

- Live: when a strategy has sent nothing for 60s, its tracked orders are checked against Glyde's
  open orders every 30s. An order missing from the venue in two checks running means the owner
  stream missed its close, so the bot rebuilds the streams instead of holding the filled order
  as resting until `max_order_age` (30 Nov 10:09: one side empty for 405s).

## [0.7.16]

- Every order Glyde refuses is logged: a `LIVE` line with side, price, Glyde's code (from
  `response.data.codes`, Glyde #9766, once live) and reason, and an `order_refused` run-log event
  (code and side only). Retry handling is unchanged.

## [0.7.15]

- `replace_all` under `max_quote_actions_per_minute` no longer empties the book: when cancelling
  every quote would leave no budget to re-place them, the refresh replaces them in pairs that fit
  (as `changed_levels` does). The founder `tight-ladder` config (12 levels, cap 20) sat with no
  quotes for 30-50s after each refresh.

## [0.7.14]

- Refused re-quotes back off 1s, 2s, then every 4s (was doubling to `order_refresh_time`), and
  their step back is capped at 8 quote spreads. On 30 Nov 05:30 a fast fall refused retry
  after retry until the backoff summed to 62s with the bid side empty.

## [0.7.13]

- Same strategy as 0.7.12; the v0.7.12 release run failed on a workflow error and published
  nothing, fixed in #158.

## [0.7.12]

- A refused re-quote retries a quote spread behind its refused price, doubling per refusal,
  not one tick: Glyde refused refills one tick apart ("Order rejected by current engine
  constraints") until the action cap ran out, its book several dollars ahead of the bot's.

## [0.7.11]

- After a fill, that side's refill rests one tick behind the trade price, and a quote the venue
  refuses retries one tick behind its refused price: the bot's book can lag a taker that
  traded through. Repeated refusals back off 1s, 2s, 4s up to `order_refresh_time`, so they
  no longer spend the quote action cap and leave the other side waiting a minute (two 60s+
  gaps on 0.7.10). Venue refusal reasons are kept in the order result.

## [0.7.10]

- A quote the venue refuses (a post-only re-quote just after a fill, the book still moving) is
  retried after 1s instead of at the next `order_refresh_time`. On 0.7.9 in prod, half the fills
  left their side empty ~61s this way. Risk-guard refusals still wait for the next refresh.

## [0.7.9]

- Under `max_quote_actions_per_minute`, re-prices use only the upper half of the cap; the rest
  refills levels that fills empty. On 0.7.8 in prod, fills every 10-60s each also re-priced the
  other side, spent the cap, and left the next fill's side empty ~61s. Re-prices now go one
  quote at a time while they fit beside that reserve; quotes that must go still go at once.

## [0.7.8]

- Fills no longer use up the quote action cap. On 0.7.7 in prod, most fills still waited ~61s
  for their re-quote: inventory skew moved both quotes after each fill, so a fill cost four
  entries, and two quick fills spent `max_quote_actions_per_minute` 10. Now a fully filled
  order is released without a cancel, an empty level is placed before any re-price, and a quote
  that is only re-priced keeps resting until its cancel and replacement both fit the budget. A
  quote that must go (inside the minimum spread, past its age, or partly filled) still goes at
  once.

## [0.7.7]

- A quote that fills is replaced on the next tick. With `quote_refresh: changed_levels`, a filled
  bid or ask still matched its target level and was kept as if it rested, so that side of the book
  stayed empty until the order aged out or the price moved. A filled or partly filled quote now
  counts as moved: the remainder is cancelled (a closed order answers `already_closed`) and a
  full-size quote is placed.
- Tests model Glyde's outcome-unknown action answer as HTTP 500, which it is from Glyde's
  2026-11-29 backend release on (it was 502, which Cloudflare replaced with its own page).
  The SDK already treats any 5xx on an action as `OutcomeUnknown`, so no upgrade is needed.

## [0.7.6]

- After a halt of 30s or less, the guard restarts the bot after 20s of READY even when the stop
  left a `cancel_outcome_unknown` latch. Roll trips always leave one, and bot startup resolves it
  on order history before the first quote, or stays stopped without quoting. Long or unseen halts
  keep 120s, and the 6-per-hour cap is unchanged.

## [0.7.5]

- The live-host guard (`deploy/guard/`) now ships with the bot. After a trip, it restarts the bot
  once READY has held for 20s when the halt behind the trip lasted 30s or less, as in a Prime
  roll. A longer halt, one the guard didn't see, or a bot cancel latch still needs 120s of READY.
  The 6-per-hour restart cap is unchanged. The watched account comes from `GLYDE_MM_GUARD_OWNER`.

## [0.7.4]

- At startup, a `cancel_outcome_unknown` original that `openOrders` still lists goes straight
  to the startup sweep instead of waiting out the stale-pause window. The sweep cancels it and
  the shared resolver clears the latch. An original whose outcome is still unknown keeps the
  window.

## [0.7.3]

- A stop whose cancel lost its receipt reports success once the final sweep's venue proof
  shows it closed. It still fails on `cancel_outcome_unknown` while the cancel is unproven.

## [0.7.2]

- A `cancel_outcome_unknown` latch from a prior run clears on the same venue proof the
  late-receipt path uses. Startup and the startup sweep share one resolver, the startup retry
  makes its last check at the end of the window, and the sweep re-checks the latch once after
  closing what it names, so a run no longer exits after proving the original closed.
- A `subscription capacity exceeded` refusal is a deferred subscription: the run reconnects
  with jittered backoff inside the stale-pause window instead of exiting.

## [0.7.1]

- Order-entry pacing follows the limits Glyde reports. The client reads
  `glydeOrderRateLimits` once and paces to the place and cancel buckets the server admits;
  against a server that does not report them it defaults to Glyde's current limits (place
  120/min burst 60, cancel 240/min burst 80) instead of v0.7.0's place 30/15 and cancel 20/10.
  Actions carry up to 16 entries, so a 40-level ladder re-places in one burst. Retry-After is
  always honoured. Live `max_quote_actions_per_minute` defaults to 360.

## [0.7.0]

- Glyde rate-limit refusals are definitive. Glyde admits order entries per account per
  minute, counted per entry: place 30 (burst 15), cancel 20 (burst 10). The client now paces
  every action to those buckets, sends at most 15 places or 10 cancels per action, and waits
  out a refusal's Retry-After before the next one. A rate-refused cancel in the sweep (mid-run,
  on reconnect and at shutdown) is resent for up to 300s instead of latching
  `cancel_outcome_unknown`. Live `pure_market_making` runs default
  `max_quote_actions_per_minute` to 50 (#120).
- `glyde-mm stop` reads `openOrders` and `historicalOrders` first and cancels only the
  persisted originals still resting, at most 10 per action, waiting out Retry-After. The stop
  report and `STOP` line name the failure class (`rate_limited`, `timeout` or
  `stop_unconfirmed`), still with no exception text or addresses (#121).
- A planned read-credential rotation (about every 4.5 minutes) keeps the resting quotes and
  is not a fault. On the new socket the strategies adopt their quotes when the fresh snapshot
  shows exactly those quotes; anything else takes the full reconcile. Events log
  `read_rotation` / `read_rotated` and metrics count `read_rotations_total`, so real drops
  stay visible (#122).
- A stale account read is a drop that resnapshots, not a risk stop: quotes are pulled, the
  stream reconnects, and the run ends only past the 300s reconnect window.
- A timed-out first connect, and an unresolved startup cancel latch, retry inside the same
  300s window instead of exiting for a supervisor restart.
- An untagged open order the bot cannot parse (for example a pending Market IOC or a trigger
  order listed with `limitPx` "0") is skipped and logged once, instead of failing the owner
  snapshot.

- A fill landing while the strategy is busy requoting no longer ends a live run with
  `live stream consumer overflow` (shown as `live stream invalid, gapped or disconnected`
  before the stream-fault diagnostics below). Books arrive at ~20/s, so a requote that held
  the consumer for more than ~1.5 s filled the 32-event queue, and the next owner cut carrying
  a fill was fatal, typically a few minutes into a run. Owner cuts now coalesce into one
  queued event that carries every undelivered fill, and evict the oldest queued book when the
  queue is full. Fills are never dropped; a backlog beyond 4096 undelivered fills still fails
  closed.
- A live stream failure now says why it stopped instead of the bare
  `live stream invalid, gapped or disconnected`. The message names the fault (`invalid`,
  `gapped` or `disconnected`), the raw validation error, the frame's channel and group, the
  expected versus received sequence, and the WebSocket close code and reason. A refused
  subscription names Glyde's `reasonCode` and refusal text. The run log gains a bounded
  `stream_fault` event, and `glyde-mm report` shows the run's last one.
- A routine account check no longer ends a run with `order_outcome_unknown` or
  `cancel_outcome_unknown` while an order or cancel is still being written. The check now
  waits for the in-flight action to finish instead of mistaking its durable intent record
  for an unresolved outcome. This intermittently stopped paper runs after a few seconds.
- A peer market's book expiring between pretrade validation and dispatch no longer ends a
  multi-market run with `cancel_outcome_unknown`. Nothing was sent to Glyde, so the orders are
  released and refused exactly as a pretrade refusal is, and the stale market is retired alone.
- Shutdown no longer reports a clean stop when the final venue sweep could not read Glyde.
  The reconnect-time deferral of a transient sweep failure does not apply at close, where no
  next connection repeats the sweep; it stops with `cancel_outcome_unknown` instead.
- More than 8 levels per side now runs on Glyde. Glyde refuses an order, cancel or modify
  action with more than 16 entries, so 10+ levels (20+ quotes) ended ~30s after start with
  `RiskViolation: cancel_outcome_unknown` and no quote placed. Batches are now split into
  signed actions of at most 16. A whole-action refusal (`status: err`) is a known outcome:
  nothing was placed, so the bot no longer hunts order history for cloids that never existed;
  it stops with `order_refused` and prints Glyde's refusal text as the cause. The offline
  venue enforces the same 16-entry cap.
- A Glyde stream gap or resnapshot no longer ends a live run. A sequence gap, a new
  session/epoch (an engine restart), a resnapshot request, an unsafe publication, an
  engine-halt refusal code without `retryAfter`, or an order refused with "trading is
  unavailable" now retires quotes and reconnects from a fresh snapshot like a socket drop.
  Starting while Glyde reports its engine halted (HTTP 503) waits, within
  `max_engine_halt_seconds`, instead of exiting.
- A Glyde engine halt no longer ends a live run. While Glyde reports its engine unavailable
  (`GET /v1/health` 503, `glydeSafety`, or an engine/projection refusal code), cancel proof and
  reconnects keep waiting with bounded backoff; that time does not count against
  `max_stale_pause_seconds` and is bounded by the new `risk.max_engine_halt_seconds`
  (default 1800). Once health is READY the bot re-sends the cancels the halt refused, proves
  them from `openOrders`/`historicalOrders`, reconciles its tagged orders and resumes quoting
  with any fill made on resume counted as inventory against `max_position`.
- Cleanup only touches the bot's own orders. Every order carries a client order id tagged
  `0x676d6d31` ("gmm1"); startup, reconnect, stale-pause, risk-halt, shutdown and `stop`
  sweeps cancel only tagged or self-recorded orders, so manual orders in the same account stay
  open (they still count toward risk limits).
- A short Glyde outage no longer ends a live run. A reconnect reconcile whose owner snapshot
  does not arrive (or any transient read failure after every known original is confirmed
  closed) retries with backoff for up to `max_stale_pause_seconds`, instead of becoming
  `cancel_outcome_unknown`. A cancel latch listing no original is never written, and one
  found on disk is ignored. At live startup a `cancel_outcome_unknown` latch clears itself
  when `openOrders` and `historicalOrders` prove every listed original terminal.
- A late cancel receipt no longer ends a live run. A cancel with no or a failed receipt pauses
  trading and retries the venue proof (`openOrders` plus `historicalOrders`) with backoff for up
  to `max_stale_pause_seconds`; proof resumes quoting with no latch, and only missing proof
  latches. A lagging or stalled owner stream (the 2s post-cancel cut deadline, a stale account
  or an incomplete batch) now reconnects instead of becoming `cancel_outcome_unknown`.

## [0.6.1]

- Fix cancellation after uncertain order outcomes and restarts: cleanup retains
  durable originals alongside pending and previously observed IDs, even when
  discovery lags. Successful cancellation never clears an earlier unknown halt
  or replaces its reason. Generated offline histories cover three strategies. (#70)
- Live mode now consumes sequenced account/order/fill snapshots through the WS
  cache instead of periodic private HTTP reads. Gaps, stale inputs and unsafe
  publications latch the session; a restart requires a complete fresh snapshot
  and does not bypass persisted uncertainty. (#64)
- Doctor checks public HTTP Date bounds without another endpoint, reports key
  presence by environment-variable name only, and validates risk freshness limits.
  Strategy/configuration and operations references cover restart/stop semantics. (#67)
- Add an external SDK quickstart and accurately scoped stock Hummingbot probe.
  Offline compatibility is not native/private/deployment qualification. (#63, #66)
- Update live CLI and wizard offline fixtures for sequenced owner baselines.
  Public GHCR pulls still require an org-owner visibility change; build locally
  until that is completed. (#68, #69)

## [0.6.0]

- Tag releases publish version/full-SHA GHCR images for amd64 and arm64, using
  only the repository GITHUB_TOKEN. A real non-root container paper CLI runs
  against a loopback fake One API for 20 seconds and must show quotes, fills and
  confirmed cleanup before image publishing; no credentials are supplied.
- Avellaneda gains opt-in streaming-paper book-plus-trade volatility, using
  complete consecutive source-time intervals. Missing inputs retire quotes;
  default book-only behavior and shared risk admission remain unchanged. (#62)
- PMM adds signed-perpetual equity-ratio inventory targets, an explicit refresh
  tolerance alias, and conservative identified-fill delays in streaming paper.
  These options do not relax risk limits; live refuses nonzero fill delay. (#61)
- Typed Python strategy plugins reuse host-owned risk, placement/cancellation
  identity and lifecycle handling; plugin import explicitly executes local code. (#59)
- CLI paper coverage verifies both quote sides fill through public prints and
  position/notional refusals place no simulated or live orders. (#60)

## [0.5.0]

- Optional chat webhooks send bounded, best-effort risk-stop, unknown-outcome,
  daily-loss and session-end notifications after cleanup. URLs come only from an
  environment variable and are suppressed from transport logs. Alerts are off by
  default and never establish trading or cleanup success. (#53)
- An interrupted wizard preview remains interrupted even if its countdown expires
  during cleanup; live confirmation cannot proceed after that interruption. (#56)
- Offline `reconcile` compares complete captured maker-order receipts and private
  fills against the paper tape model, reporting quantities, slippage and available
  fees. Diagnostic logs alone are insufficient, and discrepancies are not profit
  forecasts or proof of missed venue fills. (#54)
- PMM gains opt-in streaming-paper ping-pong, switching sides only on identified
  fills of tracked orders. Bands and scaled ladder controls retain shared risk
  limits. Live and book-only replay refuse ping-pong before trading. (#55)
- Every source module is checked with strict mypy in CI, typed transport boundaries
  are explicit, and wheels publish the PEP 561 typing marker. (#52)
- The loopback read-only dashboard introduced in v0.4 remains available; chat alerts
  complement local snapshots and reports without adding remote trading controls.

## [0.4.0]

- Guided `live-wizard` runs doctor and a two-minute paper preview of a frozen Conservative
  config before typed live confirmation. A 30-minute raw-stop timer ends new quoting and
  attempts cleanup, with retained account risk state and a private final report. Single-symbol
  only; cleanup can fail and positions are not flattened. (#48)
- `record-tape` captures bounded public books/trades and optional HL reference books;
  `compare` evaluates four paper configurations on the same recorded timeline with fill,
  inventory, marked-PnL, drawdown, quote-uptime and risk-stop metrics. Missing HL data is
  unavailable, never invented. No compare network/signing or persistent risk writes. (#47)
- Public One API compatibility tests replay a frozen synthetic transcript through the actual
  HTTP/WS client. They detect parser/wire drift without claiming production deployment
  compatibility or live trading authorization. (#46)
- An optional loopback read-only dashboard displays private local runner snapshots without
  new exchange reads or trading controls. (#44)

## [0.3.0]

- Paper streaming consumes public trade prints with approximate queue-ahead and partial
  fills. Synthetic tape controls cover allocation and closing fills; fees, funding,
  liquidation and actual venue queue priority remain outside the simulation. (#39)
- Quote refresh tolerance can retain sufficiently close orders until their maximum age;
  a shared rolling order-attempt limit bounds placement bursts. The tolerance is optional
  and does not relax risk or freshness checks. (#38)
- Live CLI startup prints limits, requires the exact symbol to be typed, and refuses
  existing symbol exposure unless explicitly accepted with `--i-understand`. That override
  does not bypass confirmation, risk limits or unresolved-outcome state. (#37)
- `glyde-mm stop <config>` coordinates local runner exit, cancels and verifies the configured
  symbol and saves a private stop report. Positions are not closed; failed confirmation
  returns nonzero. It requires the same state directory and an updated local runner. (#40)
- Retail VPS recipes provide persistent-state Compose and a systemd paper service, private
  `0600` env files, bounded console logs and deliberate interactive live startup. (#41)
- An optional public Hyperliquid reference can guide Glyde quote prices with deviation/freshness
  bounds. Stale or unavailable reference data stops quoting; book-only replay does not invent
  external reference history. A synthetic offline paper-session walkthrough is provided. (#35, #36)
- Repository contribution forms, a five-config paper gallery and tokenless PyPI publishing
  preparation are included. PyPI publishing remains an explicit maintainer opt-in. (#33, #34)

- Multi-symbol sessions run independent instances of one strategy type through one account,
  dispatcher, paper ledger, daily-loss/unknown-outcome state and order-attempt budget. Explicit
  per-market position caps and a required gross `max_total_notional` avoid cross-asset netting.
  Doctor, typed confirmation and stop cover the configured set; record/replay remain single-market. (#43)

## [0.2.0]

- Shared paper/live strategy runner, exact-decimal risk limits and persisted ambiguous
  execution identities; a successful paper session does not qualify a live account.
- Pure market making, fixed grid, Avellaneda and inventory-skewed strategies with presets.
- Public doctor checks and an explicit optional private-read check; no signing permission claim.
- Public-book recording/replay, private rotated run diagnostics and an offline support report.
- Retail tutorial, risk FAQ and versioned GitHub wheel/source archives with embedded commit identity.

## [0.1.0]

- Initial Python One API client, offline fake server, paper simulator and strategy foundation.

[Unreleased]: https://github.com/Glyde-trade/glyde-market-maker/compare/v0.6.0...master
[0.6.0]: https://github.com/Glyde-trade/glyde-market-maker/releases/tag/v0.6.0
[0.5.0]: https://github.com/Glyde-trade/glyde-market-maker/releases/tag/v0.5.0
[0.4.0]: https://github.com/Glyde-trade/glyde-market-maker/releases/tag/v0.4.0
[0.3.0]: https://github.com/Glyde-trade/glyde-market-maker/releases/tag/v0.3.0
[0.2.0]: https://github.com/Glyde-trade/glyde-market-maker/releases/tag/v0.2.0
[0.1.0]: https://github.com/Glyde-trade/glyde-market-maker/releases/tag/v0.1.0
