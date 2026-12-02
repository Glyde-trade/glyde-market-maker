# One API quickstart

Use Glyde's One API for public market data, owner reads and signed trading.
Start with public reads or a paper bot; authorize trading separately.

Python examples target `hyperliquid-python-sdk==0.24.0`; the TypeScript public
example pins `@nktkas/hyperliquid@0.33.3`. Public Python calls below were
observed against an owned local Glyde paper stack on 2026-11-15; see the
[verification notes](#verification-and-compatibility-gaps)
for scope and limitations. Private examples are checked against the
installed SDK and request contracts offline. **They are not a completed native
private SDK acceptance run.** Deployment availability is separate from source
support; a 401/404 on public Info means that requested read is unavailable at
that endpoint, not permission to bypass authentication or switch to HL.

## 1. Install and choose the endpoint

```sh
python3 -m venv .venv
. .venv/bin/activate
python -m pip install 'hyperliquid-python-sdk==0.24.0'
```

| Purpose | Address |
| --- | --- |
| SDK base URL | `https://api.glyde.trade/v1` |
| Public/private Info | `POST https://api.glyde.trade/v1/info` |
| Signed actions | `POST https://api.glyde.trade/v1/exchange` |
| Public/private socket | `wss://api.glyde.trade/v1/ws` |

Use the `/v1` SDK base **without a trailing slash**. The SDK appends `/info`,
`/exchange` and `/ws`. For an explicitly owned test stack, obtain its approved SDK base from the
operator and pass it through `GLYDE_ONE_API_BASE`. No hosted sandbox is promised
by this guide. Custom servers must admit their exact API Origin for stock SDK
sockets; see the [verification notes](#verification-and-compatibility-gaps).

## 2. Read public markets without a key

```python
import os
from hyperliquid.info import Info

base = os.environ.get("GLYDE_ONE_API_BASE", "https://api.glyde.trade/v1")
info = Info(base, skip_ws=True, timeout=5)
try:
    print(info.meta())  # universe and size precision
    print(info.l2_snapshot("BTC"))  # complete current book
    print(info.all_mids())  # decimal-string midpoints
finally:
    info.session.close()
```

Prices/sizes are decimal strings; do exact calculations with `Decimal`. Read
the asset's size precision and engine limits before choosing an order size.
Empty spot metadata is SDK bootstrap compatibility, not spot trading support.
Requested candles/history can return 503 when complete coverage is unavailable.

Public subscriptions also need no wallet or read credential:

```python
import os
import time
from hyperliquid.info import Info

base = os.environ.get("GLYDE_ONE_API_BASE", "https://api.glyde.trade/v1")
info = Info(base, timeout=5)
try:
    info.subscribe({"type": "l2Book", "coin": "BTC"}, print)
    info.subscribe({"type": "trades", "coin": "BTC"}, print)
    info.subscribe({"type": "allMids"}, print)
    time.sleep(20)
finally:
    info.disconnect_websocket()
    info.session.close()
```

`l2Book` messages are full books. The stock SDK suppresses empty `trades` arrays;
zero callbacks can mean no executions, not a disconnected stream. Its callback
dispatcher also does not expose Glyde batch-end/ACK frames as market callbacks.

### TypeScript public-read alternative

Use Node.js 24 for the directly runnable TypeScript example below. Pin the
community-supported `@nktkas/hyperliquid` SDK to **0.33.3**, published
2026-08-02 (more than two weeks before this 2026-11-15 check):

```sh
mkdir glyde-public-read
cd glyde-public-read
yarn init -y
yarn add --exact @nktkas/hyperliquid@0.33.3
# Save the TypeScript below as public-one-api.mts, then:
node public-one-api.mts
```

`HttpTransport.apiUrl` takes the One API base including `/v1`;
`WebSocketTransport.url` takes the complete socket URL including `/v1/ws`.
Changing `isTestnet` alone selects HL endpoints, not Glyde. No wallet, signing
package or read credential is needed for these public calls.

```ts
import {
  HttpRequestError, HttpTransport, InfoClient, SubscriptionClient,
  WebSocketTransport, type ISubscription,
} from "@nktkas/hyperliquid";

const base = process.env.GLYDE_ONE_API_BASE ?? "https://api.glyde.trade/v1";
const info = new InfoClient({ transport: new HttpTransport({ apiUrl: base, timeout: 5000 }) });
console.log(await info.meta());
console.log(await info.l2Book({ coin: "BTC" }));
console.log(await info.allMids());
try {
  console.log(await info.candleSnapshot({
    coin: "BTC", interval: "1m", startTime: Date.now() - 60_000, endTime: Date.now(),
  }));
} catch (error) {
  if (!(error instanceof HttpRequestError)) throw error;
  console.error("Candle read refused:", error.response?.status, error.message);
}

const url = new URL(base);
url.protocol = url.protocol === "https:" ? "wss:" : "ws:";
url.pathname = url.pathname.replace(/\/$/, "") + "/ws";
const transport = new WebSocketTransport({
  url, timeout: 5000, resubscribe: false, reconnect: { maxRetries: 0 },
});
const subscriptions = new SubscriptionClient({ transport });
const handles: ISubscription[] = [];
try {
  await transport.ready(AbortSignal.timeout(5000));
  handles.push(await subscriptions.l2Book({ coin: "BTC" }, console.log));
  handles.push(await subscriptions.trades({ coin: "BTC" }, console.log));
  handles.push(await subscriptions.allMids(console.log));
  await new Promise((resolve) => setTimeout(resolve, 5000));
} finally {
  const results = await Promise.allSettled(handles.map((handle) => handle.unsubscribe()));
  transport.close();
  const failure = results.find((result) => result.status === "rejected");
  if (failure?.status === "rejected") throw failure.reason;
}
```

This exact module ran locally through the unchanged SDK against an owned
loopback **fake**, using retained public HTTP values and synthetic socket
ACKs/book/mid/trade frames. It did not contact production or exercise a native
engine. Meta, book, mids, three subscriptions, a nonempty synthetic trade and
unsubscribe ACKs passed; empty trade arrays produced no callback. Candle/context
503 responses were deliberately modeled unavailable cases, not new service
observations. The SDK returned `HttpRequestError` with status 503; no empty
history was substituted.

For this version, HTTP `/v1/` also normalizes to `/v1/info`, whereas a bare
origin still targets `/info` and fails the fixture's route. Keep the canonical
base for portability with Python. The SDK's book schema permits mantissa 2 or 5
only: `mantissa:1` throws `ValidationError` before any request, even though One
API accepts it with `nSigFigs:5`. Default WS book requests include explicit null
aggregation options; ACKs must preserve them. SDK response types are not a
runtime guarantee of complete native facts. This five-second public example sets zero transport retries and disables
resubscription. The SDK keep-alive can explicitly request a reconnect in a longer
session; these settings are not a private lifecycle fence. The example does not
implement private authentication, Glyde batch reduction or recovery after a gap.

## 3. Obtain two separate credentials

In your authenticated Glyde account, obtain the registered One API discovery
and authorize a dedicated **API/agent wallet** through Glyde's owner-signature
flow. Use a separate agent key with only the needed trade scope and expiry;
keep the master wallet in the account's signing flow. If that deployment has no
enabled registration/authorization flow, private trading is unavailable there.
The bot must not register a guessed owner or vault as a substitute.

The agent's private key signs orders. A **read credential** authorizes private
Info/WS data and cannot place an order. Neither one replaces the other.
Discovery supplies canonical `user`, assigned `vaultAddress`, decimal-string
`accountId`, `deployment` and `network`. The vault is a Glyde signing namespace,
not a custody/pool address; never derive it from a deposit address.

An application with an existing authenticated user session can mint a read
credential as follows. Supply its current access/refresh token and matching
device ID through your secret manager/environment; this is not a public
address-only token endpoint. Cookie-based applications also retain their CSRF
requirement. Do not log the request or returned credential.

```python
import os
import requests

base = os.environ.get("GLYDE_ONE_API_BASE", "https://api.glyde.trade/v1")
response = requests.post(
    base + "/one-api/session",
    headers={
        "Authorization": "Bearer " + os.environ["GLYDE_APP_ACCESS_TOKEN"],
        "Client-Device-Id": os.environ["GLYDE_APP_DEVICE_ID"],
    },
    json={"refresh_token": os.environ["GLYDE_APP_REFRESH_TOKEN"]},
    timeout=10,
)
response.raise_for_status()
session_data = response.json()["data"]
owner = session_data["user"]
vault = session_data["vaultAddress"]
read_credential = session_data["readCredential"]
```

Keep the following private-read blocks in that same Python process. Alternatively,
pass these values through a private credential provider; never put them in a URL,
public YAML, transcript or repository. Authenticated `GET /v1/one-api/discovery`
returns the mapping without minting a token. Verify the expected deployment and
network before signing; keep `accountId` as an exact string.

The session token has a consume deadline of at most 60 seconds (`expiresAt`, Unix
milliseconds). Initial HTTP reads do not consume it. A socket consumes it once;
its fixed lease is at most five minutes and bounded by the parent session.
Expiry/revocation closes private delivery. A reconnect needs a fresh mint, not
reuse of this credential. Logout/revocation of the parent also revokes its reads.

## 4. Read the authenticated owner

Use the registered owner address as `user`, not the agent or assigned vault:

```python
from hyperliquid.info import Info

info = Info(base, skip_ws=True, timeout=5)
info.session.headers["X-Glyde-API-Key"] = read_credential
try:
    account = info.user_state(owner)  # clearinghouseState
    orders = info.open_orders(owner)
    frontend = info.frontend_open_orders(owner)
    fills = info.user_fills(owner)
finally:
    info.session.close()
```

Which reads need the key:

- `clearinghouseState`, `openOrders`, `frontendOpenOrders`, `orderStatus`,
  `userFees` and `userRateLimit` answer by address without a key, as on HL.
- `userFills`, `userFillsByTime`, `userFunding`, `userNonFundingLedgerUpdates`
  and `historicalOrders` are owner-only: without the owner's
  `X-Glyde-API-Key` they return HTTP 401, for every request shape. HL serves
  these by address.

A body Glyde cannot read (unknown `type`, missing or malformed `user`, a missing
`startTime` where HL requires one) returns HTTP 422 with
`{"status":"err","response":"Glyde: malformed request: <field>","code":"INVALID_ACTION"}`,
before any key check, as HL returns 422. Fields HL does not know are ignored, and
a window that ends before it starts returns `[]`.

Numbers are HL-formatted decimal strings: `"57000.0"`, `"1.0"`, and `triggerPx`
`"0.0"` on an order with no trigger. Compare prices as numbers anyway.

`userRateLimit` reports Glyde's real limit, which is per IP, not HL's per-address
budget: `nRequestsCap` is 1,200 INFO requests per minute per IP and
`nRequestsUsed` is always 0. Back off on HTTP 429 and its `Retry-After` instead
of computing headroom from those fields.

`userFills` requires a qualified complete history source. A refusal means
unavailable coverage; do not turn it into an empty fill history. HTTP account
and order calls are independently captured reads, not one atomic trading cut.

## 5. Watch private orders, fills and account state

SDK 0.24 knows `orderUpdates` and `userFills`, but has no stock callback mapping
for the Glyde `clearinghouseState`/`openOrders` subscription extensions. For a
combined owner group, use `websocket-client` (installed with the SDK) to receive
raw Glyde frames. This example displays frame kinds only; it does not implement
a trading-state reducer. Run it promptly after minting an unused token.

```python
import json
import threading
from urllib.parse import urlsplit, urlunsplit
import websocket

url = urlsplit(base)
ws_url = urlunsplit(
    ("wss" if url.scheme == "https" else "ws", url.netloc, url.path + "/ws", "", "")
)
errors = []


def on_open(ws):
    for channel in ("clearinghouseState", "openOrders", "orderUpdates", "userFills"):
        ws.send(
            json.dumps(
                {
                    "method": "subscribe",
                    "subscription": {
                        "type": channel,
                        "user": owner,
                        "glyde": {"version": 1, "delivery": "sequenced", "group": "owner"},
                    },
                }
            )
        )


def on_message(ws, raw):
    frame = json.loads(raw)
    if frame.get("channel") in {"error", "resnapshot_required", "glydeSafety"}:
        errors.append("private stream unavailable or unsafe; stop and reconcile")
        ws.close()
        return
    print(frame.get("channel"))  # No credential or financial payload logging.


app = websocket.WebSocketApp(
    ws_url,
    header={"X-Glyde-API-Key": read_credential},
    on_open=on_open,
    on_message=on_message,
    on_error=lambda ws, error: errors.append(type(error).__name__),
)
timer = threading.Timer(20, app.close)
timer.start()
try:
    app.run_forever()
finally:
    timer.cancel()
    app.close()
if errors:
    raise RuntimeError("; ".join(errors))
```

For production trading consumers:

* Authenticate every new physical socket. The header is read authority, not
  signing authority. The example sends it in the header; never send it in
  the URL or reuse a consumed token on a replacement socket.
* Pin ACK-assigned subscription IDs, group, session, owner and epoch. Adding a
  member replaces group membership: discard superseded partial batches and
  wait for the complete selected baseline, not a collection of independent reads.
* Install declared parts together only at matching `glydeBatchEnd`; data indexes
  are integers, and the end has `index:null`. Require a full initial snapshot
  with `previous:null`; subsequent delivery sequences/predecessors must join.
  Reject mixed cuts, missing/reordered parts, regressions and overflow. Global
  engine cursor jumps are valid; cursors are not consecutive group sequences.
* Preserve native publication revisions separately from delivery sequences.
  Unsafe facts immediately stop new orders. Heartbeats, reconnects and a
  standalone ready flag cannot turn old financial data into a safe new cut.
* On disconnect, expiry, stale data or a gap: stop quoting, retain original
  order identities for cancellation/reconciliation, mint again, and wait for a
  fresh complete snapshot before considering a restart. Never replay a signed
  action just because its response was lost. No HTTP polling fallback repairs
  a broken stream's authority.

## 6. Sign orders with the SDK

Use `Exchange` with the Glyde base, the authorized agent wallet, canonical owner
and **exact assigned vault**. Ordinary L1 actions reuse HL MessagePack/EIP-712
signing; Glyde expects realm/source **`b`**, including Glyde production. The SDK
selects that realm for a custom Glyde base URL; do not force HL-mainnet signing.
Stock L1's domain chain ID remains 1337. Glyde master-signed agent grants use a
different `Glyde` domain, deployment/network and expiry binding (chain 42161 or
421614): stock `approve_agent` is not an authorization shortcut. Use the exact Glyde authorization request presented by the account flow,
including its assigned namespace, owner, agent, permissions, expiry and nonce.

The following defines example calls without automatically sending an order.
Provide a dedicated authorized agent key and reviewed quantity/prices. The
market's size/price precision, minimum notional, collateral and trigger bounds
still apply; a signing-compatible request may be refused by risk checks.

```python
import os
import uuid
from eth_account import Account
from hyperliquid.exchange import Exchange
from hyperliquid.utils.types import Cloid

exchange = Exchange(
    Account.from_key(os.environ["GLYDE_API_PRIVATE_KEY"]),
    base_url=base,
    account_address=owner,
    vault_address=vault,
    timeout=10,
)


def place_limit(tif, quantity, limit_price):
    cloid = Cloid.from_str("0x" + uuid.uuid4().hex)
    reply = exchange.order("BTC", True, quantity, limit_price, {"limit": {"tif": tif}}, cloid=cloid)
    return cloid, reply


def place_bracket(quantity, entry, tp_trigger, tp_limit, sl_trigger, sl_limit):
    return exchange.bulk_orders(
        [
            {
                "coin": "BTC",
                "is_buy": True,
                "sz": quantity,
                "limit_px": entry,
                "order_type": {"limit": {"tif": "Gtc"}},
                "reduce_only": False,
            },
            {
                "coin": "BTC",
                "is_buy": False,
                "sz": quantity,
                "limit_px": tp_limit,
                "order_type": {
                    "trigger": {"isMarket": False, "triggerPx": tp_trigger, "tpsl": "tp"}
                },
                "reduce_only": True,
            },
            {
                "coin": "BTC",
                "is_buy": False,
                "sz": quantity,
                "limit_px": sl_limit,
                "order_type": {
                    "trigger": {"isMarket": False, "triggerPx": sl_trigger, "tpsl": "sl"}
                },
                "reduce_only": True,
            },
        ],
        grouping="normalTpsl",
    )


# Choose ONE reviewed action in an owned test environment, then inspect its receipt:
# cloid, reply = place_limit("Alo", quantity, limit_price)  # also "Gtc" or "Ioc"
# exchange.cancel("BTC", oid)                  # actual resting receipt's integer oid
# exchange.cancel_by_cloid("BTC", cloid)       # preserve the original Cloid
# reply = place_bracket(quantity, entry, tp_trigger, tp_limit, sl_trigger, sl_limit)
# Close both sessions when finished:
# exchange.session.close()
# exchange.info.session.close()
```

`Gtc` may rest; `Alo` is post-only and can refuse crossing; `Ioc` cancels unfilled
remainder. Current v11 trigger-limit policy additionally supports reduce-only
TP/SL limits (`isMarket:false`) with `na`, `normalTpsl` and `positionTpsl` under
their native group rules. `normalTpsl` binds one entry and its TP/SL children;
`positionTpsl` contains only reduce-only triggers. Trigger-market orders are not
supported. Older incoming policies refuse these trigger/group requests. A
trigger crossing submits a limit: it does not guarantee a fill. Group acceptance
does not prove child execution, and cancellation/edit lifecycle remains native.

Check outer errors **and every per-order status** (`resting`, `filled`, or
`error`). Preserve signed bytes, original cloids/IDs and nonce for unknown-result
reconciliation; do not invent another order after a timeout. Batches are bounded
to 16 orders and are not a promise of all-or-nothing business success. Stock HL
funding/withdrawal/transfer helpers are not Glyde money authority.

### Refusal codes

Every refused status also carries a stable machine code in `response.data.codes`, one
entry per `statuses` entry in the same order, `null` where that entry did not fail. An
action refused whole (`{"status":"err",...}`) carries a top-level `code`. Stock HL SDKs
ignore both. Branch on the code; the `error` text is for people and may change. Codes
match `[A-Z][A-Z0-9_]{0,63}`, are never renamed, and new causes get new codes, so treat
an unknown code as "log it and back off".

```json
{"status":"ok","response":{"type":"order","data":{
  "statuses":[{"error":"Order must have minimum value of $10."},{"resting":{"oid":42}}],
  "codes":["MIN_NOTIONAL",null]
}}}
```

| Code | Cause | Typical bot response |
| --- | --- | --- |
| `POST_ONLY_WOULD_CROSS` | Post-only (ALO) order would match at once | Re-price behind the bbo in the text |
| `MIN_NOTIONAL` / `MAX_NOTIONAL` | Order value under $10 / over the asset maximum | Resize |
| `NOTIONAL_OUT_OF_BOUNDS`, `MAX_ORDER_SIZE` | Value or lot outside bounds | Resize or split |
| `TICK_SIZE`, `INVALID_AMOUNT` | Price off the tick grid; size/price invalid | Fix the order |
| `TOO_MANY_OPEN_ORDERS` | Account at its open-order maximum | Cancel first |
| `INSUFFICIENT_MARGIN` | Not enough margin | Reduce size |
| `REDUCE_ONLY_WOULD_INCREASE` | Reduce-only would grow the position | Drop or fix it |
| `SELF_TRADE` | Would match your own resting order | Cancel or re-price |
| `PRICE_OUT_OF_BAND` | Price outside the band around the market | Re-price |
| `POST_ONLY_UNSUPPORTED`, `AMEND_REQUIRES_POST_ONLY`, `ORDER_NOT_AMENDABLE`, `TPSL_REFUSED` | Unsupported order shape or edit | Change the request |
| `ORDER_NOT_FOUND` | Never placed, already canceled, or filled | Refresh open orders |
| `DUPLICATE_ORDER`, `ACTION_EXPIRED`, `UNKNOWN_ASSET`, `INVALID_ACTION` | Request problem | Fix the request |
| `IOC_NO_MATCH` | IOC found nothing to match | Re-price or retry |
| `MARKET_DATA_UNAVAILABLE`, `POOL_REFRESHING`, `ADMISSION_BUSY`, `ENGINE_NOT_READY` | Transient engine state | Retry shortly with backoff |
| `VENUE_REJECTED` | Hyperliquid rejected the order | Check; retry later |
| `TRADING_HALTED` | Halted until an operator resumes | Stop quoting; poll `/v1/status` |
| `TRADING_DISABLED_FUNDING` | Hourly funding settling for this account (closing orders still pass) | Retry after a few seconds |
| `TRADING_DISABLED_RESTART` / `_RECONCILING` / `_MARKET_DATA` / `_ACCOUNT_REFRESH` | Engine restarting, reconciling, stale HL data, account refresh | Retry shortly |
| `TRADING_DISABLED_OPERATOR` | Glyde operations paused trading | Retry later |
| `TRADING_DISABLED_LIQUIDATION` | Account being liquidated | Stop until it completes |
| `TRADING_DISABLED` | Unavailable for another cause | Retry shortly |
| `ENGINE_CONSTRAINT` | Any other engine refusal; the text names it | Log; back off |
| `ORDER_RATE_LIMITED` | Backend order rate limit (HTTP 429, with `retryAfter`) | Wait `retryAfter` seconds |

Every `TRADING_DISABLED*` code shares that prefix: match the prefix to pause quoting and
the full code to choose how long.

Refusals from Glyde's API edge, before or around the engine, carry a top-level `code`
too, with unchanged text. A WebSocket post error keeps its string payload and adds the
code beside it: `{"type":"error","payload":"<text>","code":"<CODE>"}`.

| Code | Cause | Typical bot response |
| --- | --- | --- |
| `CAPACITY_EXCEEDED` | No room for the request (HTTP 429), or body too large. Nothing was sent | Retry with backoff; shrink oversized actions |
| `RATE_LIMITED` | Connection request rate limit (HTTP 429). Nothing was sent | Retry with backoff |
| `PROJECTION_UNAVAILABLE` | Glyde cannot take actions right now (HTTP 503). Nothing was sent | Retry shortly; poll `/v1/status` |
| `OUTCOME_UNKNOWN` | Action reached the engine but no outcome came back (HTTP 500). It may have executed | Do not resend; reconcile by nonce, cloid or open orders |
| `INVALID_ACTION` | Malformed or unsupported request (HTTP 400) | Fix the request |
| `VAULT_ADDRESS_REQUIRED` | Signed action has no `vaultAddress` | Sign with your Glyde vault address |
| `SIGNED_ACTION_REFUSED` | Signed action refused whole; specific causes have their own codes (below) | See [signed-action refusals](#signed-action-refusals) |
| `AUTHENTICATION_REQUIRED` | `glydeAuthenticate` refused | Check the API key |

`OUTCOME_UNKNOWN` is the only code that does not mean "nothing happened".

### Signed-action refusals

Before running an action, Glyde checks the vault, the signature, the signer's approval, the
nonce and `expiresAfter`, in that order. A failure there refuses the whole action
(`{"status":"err",...}`), changes nothing, and carries the code of the first check that failed.
The `response` text is for people; branch on `code`.

```json
{"status":"err","response":"Glyde: request expired (expiresAfter has passed)","code":"ACTION_EXPIRED"}
```

| Code | Cause | Typical bot response |
| --- | --- | --- |
| `SIGNATURE_INVALID` | Malformed signature; no signer recovers | Fix the signing code |
| `VAULT_UNKNOWN` | `vaultAddress` is not a registered Glyde vault | Check the vault address |
| `AGENT_UNKNOWN` | Signer is neither the owner nor an approved agent. Signing the wrong bytes (chain, vault or encoding) recovers another address and lands here too | Check the key, its approval and what was signed |
| `AGENT_EXPIRED` | The agent's approval has expired | Approve a new API key |
| `AGENT_READ_ONLY` | The agent can read but not trade | Approve it with trade permission |
| `NONCE_REUSED` | This nonce was already used for a different action | Sign again with a fresh nonce |
| `NONCE_TOO_LOW` | Nonce at or below the lowest of the signer's last 100 | Sign again with a higher nonce |
| `NONCE_OUT_OF_WINDOW` | Nonce is not a millisecond timestamp from the last 2 days to the next day | Fix the clock |
| `ACTION_EXPIRED` | `expiresAfter` has passed | Sign a new action |
| `TRADING_DISABLED` | Glyde's signing authority is not loaded yet | Retry shortly |
| `SIGNED_ACTION_REFUSED` | Any other whole-action refusal; the text names why | Log it; fix the request |

For missing fields, unavailable histories, supported channel/action limits and
the distinction between source support and runtime qualification, consult the
[verification and compatibility gaps](#verification-and-compatibility-gaps). For a paper-first strategy and risk
boundary, use [Glyde Market Maker](https://github.com/Glyde-trade/glyde-market-maker).

## Verification and compatibility gaps

The earlier owned local paper stack accepted the unchanged SDK0.24 `Info`
constructor, meta, spot bootstrap, l2Book and allMids. The public socket received
three subscription ACKs; book/mids callbacks arrived, while empty trade arrays
produced no stock SDK callbacks. Requested candles returned an explicit 503
instead of an invented empty history. This is local observation, not a claim
that the production endpoint is enabled or that private trading was qualified.

All six Python blocks in this guide were additionally exercised offline with
SDK0.24 under a network-denied harness. It checked request shapes, three public
and four owner subscriptions, and recovered six sample L1 signatures in realm b.
Those HTTP/WS fixtures were synthetic; they do not certify native acceptance,
private fill history, reconnect recovery or venue settlement.

| Surface | Limit or required check |
| --- | --- |
| API URL / Origin | SDK base ends in `/v1`, without a trailing slash. A custom server must explicitly admit the SDK's API Origin; do not impersonate an app Origin. |
| Perpetual universe | Native supported assets only; no general HL/HIP-3 account or market proxy. |
| Spot | Empty catalogue is bootstrap compatibility, not spot execution. |
| Private account/orders | Matching registered owner and qualified same-cut native facts required. |
| Owner-only history | Fills, funding, ledger and `historicalOrders` need the owner's key (HTTP 401 without it); HL serves them by address. |
| Info validation | Malformed bodies are HTTP 422 `INVALID_ACTION` naming the field; unknown fields are ignored, as on HL. A non-empty `dex` is HTTP 400. |
| Number format | HL decimal strings (`"57000.0"`). An unpriced market IOC reports `limitPx` `"0.0"`: Glyde stores no IOC slippage limit. |
| `userRateLimit` | Per-IP 1,200 per minute; `nRequestsUsed` always 0. Not HL's per-address budget. |
| `recentTrades` / candles | Glyde executions; when Glyde has none for the request, Hyperliquid's own trades or candles are returned instead. |
| `l2Book` `mantissa:1` | Accepted by Glyde; HL refuses it (HTTP 500 `null`). |
| Fills/candles/funding history | Requires complete qualified coverage; unavailable does not mean empty. |
| Owner WS | Account/open-order channels need raw frames; SDK0.24's stock callback map does not implement those Glyde extensions. |
| Trigger groups | v11 policy required; trigger limits only, native risk/group/adapter rules still apply. No trigger-market or guaranteed fill. |
| Money actions | Stock HL transfer/withdrawal helpers do not acquire Glyde financial authority. |

Begin with `glyde-mm paper <config>` and review simulation results. Paper fills
are approximations; live sessions require independently authorized keys, read
credentials, current projections and small explicit risk limits.
