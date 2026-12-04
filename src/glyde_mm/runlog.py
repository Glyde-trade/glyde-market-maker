"""Private bounded JSONL diagnostics. Never capture messages, requests or credentials."""

from __future__ import annotations

import json
import os
import re
import stat
from datetime import UTC, datetime
from pathlib import Path
from typing import Any, TextIO
from uuid import uuid4

from .client import refusal_text
from .version import build_identity

_FIELDS = {
    "strategy_started": set(),
    "progress": {"book_messages", "pending_orders", "paper_fills"},
    "disconnected": set(),
    "reconnected": {"attempts", "downtime_ms"},
    # A planned read-credential rotation is not a disconnect fault.
    "read_rotation": set(),
    "read_rotated": {"downtime_ms"},
    "book_stale": {"market", "reason"},
    "book_fresh": {"market", "paused_ms"},
    # A Glyde order refusal: its stable code (None when Glyde gave none) and side.
    "order_refused": {"code", "side", "reason"},
    "run_ended": {"outcome"},
    # The first glydeLiveness frame on a connection (gmm#185): proof the channel is served.
    "owner_liveness": {"committed_lag"},
    "stream_fault": {
        "kind",
        "cause",
        "reason",
        "channel",
        "group",
        "expected",
        "received",
        "close_code",
    },
}
# A live stop that left a quoted market's position open names it (gmm#242): the market's
# config-order index and its side, never its size.
_OPTIONAL = {"run_ended": {"unmanaged_position"}}
_COUNTERS = {"progress", "reconnected", "read_rotated", "book_fresh", "owner_liveness"}
# Markets are config-order indexes, like metrics labels; reasons are a fixed set.
STALE_REASONS = frozenset({"stale_book", "stale_book_source", "stale_peer", "stale_reference"})
_OUTCOMES = {"completed", "stopped", "cancelled", "risk_stop", "transport_error", "error"}
_FAULT_KINDS = {"invalid", "gapped", "disconnected"}
# Stream faults log identifiers and the bot's own short error constants, never free text.
_FAULT_NAME = re.compile(r"[A-Za-z][A-Za-z0-9_-]{0,63}")
FAULT_REASON = re.compile(r"(?!.*0x)[A-Za-z][A-Za-z0-9 ,.:;'()/_-]{0,199}")
_STRATEGIES = {
    "pure_market_making",
    "avellaneda_market_making",
    "grid",
    "inventory_skewed",
    "plugin",
}


def fields_allowed(event: str, names: set[str]) -> bool:
    required = _FIELDS[event]
    return required <= names <= required | _OPTIONAL.get(event, set())


def valid_unmanaged(value: object) -> bool:
    return (
        isinstance(value, list)
        and len(value) <= 16
        and all(
            isinstance(row, dict)
            and set(row) == {"market", "side"}
            and type(row["market"]) is int
            and 0 <= row["market"] < 16
            and row["side"] in ("long", "short")
            for row in value
        )
    )


def _valid_fault(fields: dict[str, object]) -> bool:
    def optional(name: str, pattern: re.Pattern[str]) -> bool:
        value = fields[name]
        return value is None or (isinstance(value, str) and bool(pattern.fullmatch(value)))

    def counter(name: str) -> bool:
        value = fields[name]
        return value is None or (type(value) is int and 0 <= value <= 2**64 - 1)

    return (
        fields["kind"] in _FAULT_KINDS
        and isinstance(fields["cause"], str)
        and bool(_FAULT_NAME.fullmatch(fields["cause"]))
        and optional("reason", FAULT_REASON)
        and optional("channel", _FAULT_NAME)
        and optional("group", _FAULT_NAME)
        and all(counter(name) for name in ("expected", "received", "close_code"))
    )


class RunLog:
    def __init__(
        self,
        directory: Path,
        *,
        mode: str,
        strategy: str,
        max_bytes: int = 1024 * 1024,
        backups: int = 3,
    ) -> None:
        if max_bytes < 1024 or not 1 <= backups <= 16:
            raise ValueError("invalid run log limits")
        directory.mkdir(mode=0o700, parents=True, exist_ok=True)
        info = directory.lstat()
        if not stat.S_ISDIR(info.st_mode) or info.st_uid != os.getuid():
            raise OSError("run log directory must be an owned directory")
        directory.chmod(0o700)
        self.run_id = uuid4().hex
        self.directory = directory / f"run-{self.run_id}"
        self.directory.mkdir(mode=0o700)
        self.path = self.directory / "events.jsonl"
        self.max_bytes, self.backups = max_bytes, backups
        self.sequence = 0
        self.identity = build_identity()
        if strategy.startswith("plugin:"):
            strategy = "plugin"
        self.header = {
            "mode": mode if mode in {"paper", "live"} else "unknown",
            "strategy": strategy if strategy in _STRATEGIES else "unknown",
            **self.identity,
        }
        self._file = self._open()
        self._write("run_header", self.header)

    def _open(self) -> TextIO:
        descriptor = os.open(self.path, os.O_WRONLY | os.O_CREAT | os.O_EXCL | os.O_NOFOLLOW, 0o600)
        return os.fdopen(descriptor, "w", encoding="utf-8")

    def _write(self, event: str, fields: dict[str, Any]) -> None:
        self.sequence += 1
        row = {
            "schema": 1,
            "run_id": self.run_id,
            "sequence": self.sequence,
            "time": datetime.now(UTC).isoformat(),
            "event": event,
            **fields,
        }
        self._file.write(json.dumps(row, separators=(",", ":")) + "\n")
        self._file.flush()

    def emit(self, event: str, **fields: object) -> None:
        if event not in _FIELDS or not fields_allowed(event, set(fields)):
            raise ValueError("unsupported diagnostic fields")
        if event in _COUNTERS and any(
            type(value) is not int or not 0 <= value <= 2**63 - 1 for value in fields.values()
        ):
            raise ValueError("invalid diagnostic counts")
        if event == "run_ended" and fields["outcome"] not in _OUTCOMES:
            raise ValueError("invalid diagnostic outcome")
        if "unmanaged_position" in fields and not valid_unmanaged(fields["unmanaged_position"]):
            raise ValueError("invalid diagnostic position")
        if event == "book_stale" and (
            type(fields["market"]) is not int
            or not 0 <= fields["market"] < 16
            or fields["reason"] not in STALE_REASONS
        ):
            raise ValueError("invalid diagnostic pause")
        if event == "order_refused" and (
            fields["side"] not in ("buy", "sell")
            or not (
                fields["code"] is None
                or (isinstance(fields["code"], str) and _FAULT_NAME.fullmatch(fields["code"]))
            )
        ):
            raise ValueError("invalid diagnostic refusal")
        if event == "order_refused" and fields["reason"] is not None:
            reason = fields["reason"]
            if not isinstance(reason, str) or not refusal_text(reason):
                raise ValueError("invalid diagnostic refusal reason")
            # The reason names the refusal; its prices and sizes stay out of the run log.
            fields = {**fields, "reason": re.sub(r"[0-9]+(?:\.[0-9]+)?", "#", reason)}
        if event == "stream_fault" and not _valid_fault(fields):
            raise ValueError("invalid diagnostic stream fault")
        if self._file.tell() + 512 > self.max_bytes:
            self._file.close()
            for index in range(self.backups, 0, -1):
                source = self.path if index == 1 else self.directory / f"events.{index - 1}.jsonl"
                target = self.directory / f"events.{index}.jsonl"
                if source.exists():
                    source.replace(target)
            self._file = self._open()
            self._write("run_header", self.header)
        self._write(event, fields)

    def close(self) -> None:
        self._file.close()

    def __enter__(self) -> RunLog:
        return self

    def __exit__(self, *_: object) -> None:
        self.close()
