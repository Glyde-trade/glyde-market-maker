#!/usr/bin/env python3
"""Watch the live MM bot from outside: log its order actions and placement-to-glydeBook latency,
and stop it (trip) when Glyde health turns bad:
- ADAPTER_INTEGRITY_CONFLICT or ENGINE_HALTED within TRIP_WINDOW seconds of a bot action;
- any other non-READY (e.g. a NATIVE_READ_UNAVAILABLE blip) lasting OUTAGE_TRIP_SECONDS. A shorter
  one only holds: the bot is left running and pulls its quotes itself when its stream drops.

Health cannot name the intent behind a not-ready and Prime's logs are not readable from here, so
a trip may be other traders' doing: once READY has held long enough (TripClock) the guard clears
it and restarts the bot, at most MAX_AUTO_RESTARTS_PER_HOUR times an hour; past that the bot waits
out the hour. A short halt such as a Prime roll needs SHORT_HALT_READY of READY; a long halt, an
unseen one or a bot cancel latch needs AUTO_CLEAR_READY.

GLYDE_MM_GUARD_OWNER names the Glyde account to watch. Bot orders carry the gmm1 cloid prefix.
A new oid is a placement, a vanished oid a cancel or fill. Logs go to /var/lib/glyde-mm-guard:
actions.jsonl, latency.jsonl, health.jsonl, trip.json, auto_restarts.jsonl.
"""

import json
import os
import subprocess
import time
import urllib.error
import urllib.request
from pathlib import Path

API = "https://api.glyde.trade/v1"
BOT_PREFIX = "0x676d6d31"
TRIP_WINDOW = 60
INTEGRITY_REASONS = {"ADAPTER_INTEGRITY_CONFLICT", "ENGINE_HALTED"}
OUTAGE_TRIP_SECONDS = 20
POLL = 1.0
AUTO_CLEAR_READY = 120
SHORT_HALT_SECONDS = 30
SHORT_HALT_READY = 20
MAX_AUTO_RESTARTS_PER_HOUR = 6
LIVE = "/usr/local/bin/glyde-mm-live"
STATE = Path("/var/lib/glyde-mm-guard")
BOT_STATE = Path("/var/lib/glyde-mm/.glyde-mm")
# Cloudflare refuses Python's default user agent (error 1010).
HEADERS = {"content-type": "application/json", "user-agent": "glyde-mm-guard/1"}


def fetch(path, body):
    request = urllib.request.Request(API + path, data=json.dumps(body).encode(), headers=HEADERS)
    try:
        with urllib.request.urlopen(request, timeout=5) as response:
            return json.loads(response.read())
    except Exception:  # A degraded Glyde answers 503; treat as no observation.
        return None


def health_state():
    try:
        request = urllib.request.Request(API + "/health", headers=HEADERS)
        with urllib.request.urlopen(request, timeout=5) as response:
            body = json.loads(response.read())
    except urllib.error.HTTPError as error:
        try:
            body = json.loads(error.read())
        except Exception:
            body = {}
    except Exception:
        body = {}
    return body.get("state") or "UNREACHABLE", body.get("reason")


class TripClock:
    """When a tripped bot may restart: READY must hold for a time set by the halt behind it."""

    def __init__(self):
        self.ready_since = None
        self.outage_since = None
        self.longest_outage = None  # Longest outage seen since the trip; None if none was seen.

    def observe(self, now, ready):
        if ready:
            if self.outage_since is not None:
                outage = now - self.outage_since
                self.longest_outage = max(self.longest_outage or 0.0, outage)
                self.outage_since = None
            if self.ready_since is None:
                self.ready_since = now
        else:
            self.ready_since = None
            if self.outage_since is None:
                self.outage_since = now

    def tripped(self):
        self.longest_outage = None

    def ready_needed(self, latched):
        short = self.longest_outage is not None and self.longest_outage <= SHORT_HALT_SECONDS
        return SHORT_HALT_READY if short and not latched else AUTO_CLEAR_READY

    def restart_due(self, now, latched):
        return self.ready_since is not None and now - self.ready_since >= self.ready_needed(latched)


def bot_latched():
    """The bot persisted an unresolved order or cancel outcome; unreadable counts as latched."""
    try:
        return any(
            json.loads(path.read_text()).get("execution") is not None
            for path in BOT_STATE.glob("live-*.json")
        )
    except (OSError, ValueError):
        return True


def append(name, row):
    with open(STATE / name, "a") as out:
        out.write(json.dumps(row) + "\n")


def bot_active():
    result = subprocess.run(["systemctl", "is-active", "--quiet", "glyde-mm-live.service"])
    return result.returncode == 0


def trip(state, reason, recent, why):
    (STATE / "trip.json").write_text(
        json.dumps(
            {"at": time.time(), "health": state, "reason": reason, "last_actions": recent},
            indent=1,
        )
    )
    subprocess.run(
        ["systemctl", "disable", "--now", "glyde-mm-watchdog.timer", "glyde-mm-live.service"]
    )
    print(f"TRIP: health {state} {reason}: {why}; bot stopped")


def auto_restart(ready_seconds, recent_restarts):
    trip_at = json.loads((STATE / "trip.json").read_text()).get("at")
    reason = f"auto: guard, health READY {ready_seconds:.0f}s after the trip"
    cleared = subprocess.run([LIVE, "clear-trip", reason], capture_output=True, text=True)
    started = (
        cleared.returncode == 0 and subprocess.run([LIVE], capture_output=True).returncode == 0
    )
    row = {
        "at": time.time(),
        "trip_at": trip_at,
        "restarted": started,
        "error": cleared.stderr[-300:],
    }
    append("auto_restarts.jsonl", row)
    recent_restarts.append(row["at"])
    print(
        f"AUTO-RESTART: trip at {trip_at} cleared after {ready_seconds:.0f}s READY;"
        f" started={started}"
    )


def main():
    owner = os.environ["GLYDE_MM_GUARD_OWNER"]
    STATE.mkdir(parents=True, exist_ok=True)
    clock = TripClock()
    known = {}  # oid -> open bot order row
    pending = {}  # oid -> placement awaiting glydeBook
    actions = []
    last_health = None
    outage_since, outage_tripped = None, False
    recent_restarts = []
    capped = False
    first = True  # Orders already open at guard start are baseline, not fresh placements.
    while True:
        now = time.time()
        state, reason = health_state()
        if (state, reason) != last_health:
            append("health.jsonl", {"at": now, "state": state, "reason": reason})
            last_health = (state, reason)
        clock.observe(now, state == "READY")
        if state == "READY":
            if outage_since is not None and not outage_tripped:
                print(f"HOLD over: READY after {now - outage_since:.0f}s non-READY; no trip")
            outage_since, outage_tripped = None, False
        else:
            if outage_since is None:
                outage_since = now
                print(f"HOLD: health {state} {reason}; tripping at {OUTAGE_TRIP_SECONDS}s")
            near_action = bool(actions) and actions[-1]["at"] >= outage_since - TRIP_WINDOW
            why = None
            if reason in INTEGRITY_REASONS and near_action:
                why = f"{reason} within {TRIP_WINDOW}s of a bot action"
            elif now - outage_since >= OUTAGE_TRIP_SECONDS:
                why = f"non-READY for {now - outage_since:.0f}s"
            if why and not outage_tripped and bot_active():
                trip(state, reason, actions[-20:], why)
                clock.tripped()
                outage_tripped = True
        recent_restarts = [at for at in recent_restarts if now - at < 3600]
        if (STATE / "trip.json").exists() and clock.restart_due(now, bot_latched()):
            if len(recent_restarts) < MAX_AUTO_RESTARTS_PER_HOUR:
                auto_restart(now - clock.ready_since, recent_restarts)
                capped = False
            elif not capped:
                capped = True
                print(
                    f"AUTO-RESTART capped: {MAX_AUTO_RESTARTS_PER_HOUR} in the last hour;"
                    " bot stays off"
                )
        orders = fetch("/info", {"type": "openOrders", "user": owner})
        book = fetch("/info", {"type": "glydeBook", "coin": "BTC"})
        if isinstance(orders, list) and isinstance(book, dict) and "bids" in book:
            bot = {
                str(o["oid"]): o for o in orders if str(o.get("cloid") or "").startswith(BOT_PREFIX)
            }
            if first:
                known, first = bot, False
            for oid, o in bot.items():
                if oid not in known:
                    row = {
                        "at": now,
                        "kind": "place",
                        "oid": oid,
                        "cloid": o.get("cloid"),
                        "side": o["side"],
                        "px": o["limitPx"],
                        "sz": o["sz"],
                        "ts": o["timestamp"],
                    }
                    actions.append(row)
                    append("actions.jsonl", row)
                    pending[oid] = row
            for oid in set(known) - set(bot):
                o = known[oid]
                row = {
                    "at": now,
                    "kind": "gone",
                    "oid": oid,
                    "cloid": o.get("cloid"),
                    "side": o["side"],
                    "px": o["limitPx"],
                    "sz": o["sz"],
                }
                actions.append(row)
                append("actions.jsonl", row)
                pending.pop(oid, None)
            known = bot
            levels = {"B" + lv["px"] for lv in book["bids"]} | {
                "A" + lv["px"] for lv in book["asks"]
            }
            for oid, row in list(pending.items()):
                if row["side"] + row["px"] in levels:
                    # ms: Glyde's order timestamp to seen in glydeBook (both clocks NTP-synced).
                    # seen_ms starts at first openOrders sighting, so it omits up to one poll.
                    append(
                        "latency.jsonl",
                        {
                            "at": now,
                            "oid": oid,
                            "ms": round(now * 1000) - row["ts"],
                            "seen_ms": round((now - row["at"]) * 1000),
                            "ready": state == "READY",
                        },
                    )
                    del pending[oid]
            del actions[:-200]
        time.sleep(POLL)


if __name__ == "__main__":
    main()
