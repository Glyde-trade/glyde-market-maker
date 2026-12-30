"""Sequenced live snapshots replace recurring HTTP reads; gaps latch until restart."""

from __future__ import annotations

import asyncio
import json
import re
import time
from collections.abc import AsyncGenerator, Callable, Sequence
from dataclasses import replace
from decimal import Decimal
from typing import TYPE_CHECKING

if TYPE_CHECKING:
    from .metrics import Metrics

from .client import (
    CleanupUnconfirmed,
    OneApiError,
    StreamDisconnected,
    SubscriptionDeferred,
    account_from_wire,
    book_from_wire,
    orders_from_wire,
    reconnectable,
    subscription_refusal,
)
from .config import Config, decimal
from .models import (
    Account,
    CancelRequest,
    CancelResult,
    Fill,
    OpenOrder,
    OrderRequest,
    OrderResult,
    is_bot_order,
)
from .runlog import FAULT_REASON
from .transport import JsonObject, MarketClient

OWNER_CHANNELS = ("clearinghouseState", "openOrders", "orderUpdates", "userFills")
MAX_BATCH_PARTS = 64  # Glyde's own ceiling
# gmm#185: Glyde sends glydeLiveness about every 2 s while the owner stream is quiet, so an
# owner stream with neither its frames nor liveness for this long has stalled.
LIVENESS_SILENCE_SECONDS = 6.0
# HL reports many terminal statuses (marginCanceled, reduceOnlyRejected, ...) plus Glyde's
# internalCancel; anything outside these families still fails closed.
LIVE_ORDER_STATUSES = frozenset({"open", "triggered", "pending"})
ENGINE_HALT_RETRY_SECONDS = 5.0
# Fills a stalled consumer may owe the strategy before the run fails closed.
MAX_UNDELIVERED_FILLS = 4096
TERMINAL_ORDER_STATUSES = frozenset({"filled", "canceled", "rejected", "expired"})


def terminal_order_status(status: object) -> bool:
    return isinstance(status, str) and (
        status in TERMINAL_ORDER_STATUSES or status.endswith(("Canceled", "Cancel", "Rejected"))
    )


def counter(value: object) -> int:
    if (
        not isinstance(value, str)
        or not value.isascii()
        or not value.isdigit()
        or str(int(value)) != value
        or len(value) > 20
        or int(value) > 2**64 - 1
    ):
        raise OneApiError("invalid stream counter")
    return int(value)


# A frame naming another owner, group or symbol is never resnapshotted into trust: fatal.
FATAL_FAULTS = frozenset(
    {
        "unexpected stream group",
        "stream binding mismatch",
        "private stream owner mismatch",
        "conflicting streamed fill identity",
        "book stream symbol mismatch",
    }
)
# Stream sequencing faults that a fresh snapshot repairs.
RESNAPSHOT_FAULTS = frozenset(
    {
        "live stream requires resnapshot",
        "live stream continuity gap",
        "live stream baseline or predecessor missing",
    }
)


_FAULT_KINDS = frozenset({"invalid", "gapped", "disconnected"})
_IDENTIFIER = re.compile(r"[A-Za-z][A-Za-z0-9_-]{0,63}")


def _identifier(value: object) -> str | None:
    return value if isinstance(value, str) and _IDENTIFIER.fullmatch(value) else None


def _count(value: object) -> int | None:
    return value if type(value) is int else None


class StreamFault(OneApiError):
    """Why the live stream stopped: which fault, on which frame, and the raw validation error.

    Fields are protocol names, counters and the bot's own error text; never frame payloads.
    """

    def __init__(self, kind: str, cause: BaseException, **frame: object) -> None:
        if kind not in _FAULT_KINDS:
            raise ValueError("unknown stream fault kind")
        self.kind, self.cause = kind, cause
        self.channel, self.group = (
            _identifier(frame.get("channel")),
            _identifier(frame.get("group")),
        )
        self.expected, self.received = _count(frame.get("expected")), _count(frame.get("received"))
        closed = cause if isinstance(cause, StreamDisconnected) else None
        self.close_code = closed.close_code if closed else None
        self.close_reason = closed.close_reason if closed else None
        text = " ".join(str(cause).split())[:200]
        detail = [f"{type(cause).__name__}: {text}" if text else type(cause).__name__]
        if self.channel:
            detail.append(f"channel {self.channel}")
        if self.group:
            detail.append(f"group {self.group}")
        if self.expected is not None or self.received is not None:
            detail.append(f"expected sequence {self.expected}, received {self.received}")
        super().__init__(f"live stream {kind} ({'; '.join(detail)})")

    def fields(self) -> dict[str, object]:
        """Bounded run-log fields: a fault kind, an exception class and protocol identifiers."""
        text = str(self.cause) if type(self.cause) is OneApiError else ""
        reason = text if FAULT_REASON.fullmatch(text) else None
        return {
            "kind": self.kind,
            "cause": type(self.cause).__name__,
            "reason": reason,
            "channel": self.channel,
            "group": self.group,
            "expected": self.expected,
            "received": self.received,
            "close_code": self.close_code,
        }


class ResnapshotFault(StreamFault, StreamDisconnected):
    """A sequencing break or transport drop that a fresh snapshot repairs."""


def stream_fault(kind: str, error: BaseException, **frame: object) -> StreamFault:
    """Classify a live stream failure: only identity faults and final refusals are fatal."""
    if type(error) is OneApiError and (
        str(error) in FATAL_FAULTS
        # A refusal without a retry hint is final.
        or str(error).startswith("WebSocket subscription refused")
    ):
        return StreamFault(kind, error, **frame)
    if type(error) is OneApiError and str(error) in RESNAPSHOT_FAULTS:
        # Sequencing breaks (an engine restart opens a new epoch) cost no evidence a
        # fresh snapshot lacks: retire quotes and resubscribe, as on a socket drop.
        return ResnapshotFault("gapped", error, **frame)
    # A degraded engine can emit malformed or partial frames; the next snapshot is authoritative.
    return ResnapshotFault(kind, error, **frame)


def one_part_each(declarations: list[JsonObject]) -> bool:
    """Each subscription has one part; Glyde splits only a long orderUpdates list into several."""
    owned = {(d["subscriptionId"], d["channel"]) for d in declarations}
    whole = [d["channel"] for d in declarations if d["channel"] != "orderUpdates"]
    return (
        len({d["subscriptionId"] for d in declarations}) == len(owned)
        and len({d["channel"] for d in declarations}) == len(owned)
        and len(set(whole)) == len(whole)
    )


class LiveStateClient:
    def __init__(
        self,
        source: MarketClient,
        config: Config,
        *,
        metrics: Metrics | None = None,
        on_liveness: Callable[[int], object] | None = None,
    ) -> None:
        self.source, self.config = source, config
        self.metrics = metrics
        # Told once per connection, with the engine's lead over this owner's evaluation.
        self.on_liveness = on_liveness
        self._account: Account | None = None
        self._account_time = 0
        self._orders: list[OpenOrder] = []
        self._groups: dict[str, JsonObject] = {}
        self._pending: dict[str, tuple[JsonObject, list[JsonObject], float]] = {}
        self._failure: OneApiError | None = None
        self._events: asyncio.Queue[JsonObject | None] = asyncio.Queue(32)
        # Owner cuts coalesce into one queued event carrying every fill not yet delivered.
        self._fills: list[Fill] = []
        # Transfers detected by owner cuts not yet delivered, summed like the queued fills.
        self._transfer = Decimal(0)
        # Bot orders Glyde reported terminal, as (symbol, oid, status), queued like the fills.
        self._closed: list[tuple[str, str, str]] = []
        self._owner_queued = False
        self._changed = asyncio.Event()
        self._task: asyncio.Task[None] | None = None
        self._seen_fills: dict[tuple[str, str], JsonObject] = {}
        # Cash (equity less unrealised P&L) at this stream's last owner cut.
        self._cash: Decimal | None = None
        # Trading cash of owner cuts that arrived without their account (GLYDE-477).
        self._held_traded: Decimal | None = Decimal(0)
        self._terminal: set[str] = set()
        self._cancelled: dict[str, str] = {}
        self._awaiting: dict[str, OrderResult] = {}
        self._known: dict[str, OrderRequest] = {}
        # Orders whose own placement receipt said filled: they never rested, so never cancel them.
        self._filled_at_receipt: set[str] = set()
        # The frame being validated, so a rejection can name its channel and sequence.
        self._frame: dict[str, object] = {}
        self._skipped_orders: set[str] = set()
        # Last owner frame or glydeLiveness frame, the latest owner cursor received, and
        # whether the last liveness frame showed an owner change Glyde had not yet evaluated.
        self._heard_at: float | None = None
        self._owner_seen: tuple[int, int] | None = None
        self._owner_behind = False

    def _skip_foreign_order(self, row: object) -> None:
        key = repr(row.get("oid")) if isinstance(row, dict) else repr(row)
        if key not in self._skipped_orders and len(self._skipped_orders) < 8192:
            self._skipped_orders.add(key)
            raw = json.dumps(row, default=str)[:500]
            print(f"LIVE: skipped unparseable untagged open order {raw}", flush=True)

    def subscriptions(self) -> list[JsonObject]:
        subscriptions = [
            {
                "type": "l2Book",
                "coin": symbol,
                "glyde": {
                    "version": 1,
                    "delivery": "sequenced",
                    "group": f"mm-book-{i}",
                },
            }
            for i, symbol in enumerate(self.config.symbols)
        ]
        subscriptions.extend(
            {
                "type": channel,
                "user": self.config.owner,
                "glyde": {
                    "version": 1,
                    "delivery": "sequenced",
                    "group": "mm-owner",
                },
            }
            for channel in OWNER_CHANNELS
        )
        subscriptions.append({"type": "glydeLiveness"})
        return subscriptions

    def invalidate(self, reason: str | OneApiError, *, disconnected: bool = False) -> None:
        if isinstance(reason, OneApiError):
            failure = reason
        else:
            failure = StreamDisconnected(reason) if disconnected else OneApiError(reason)
        self._failure = self._failure or failure
        self._changed.set()
        if not self._events.full():
            self._events.put_nowait(None)

    def _emit(self, frame: JsonObject) -> None:
        if frame.get("channel") == "mmOwner":
            # Account state is already applied; the consumer needs only the undelivered fills.
            self._fills.extend(frame["fills"])
            self._closed.extend(frame.get("closed", ()))
            if frame.get("transfer") is not None:
                self._transfer += frame["transfer"]
            if max(len(self._fills), len(self._closed)) > MAX_UNDELIVERED_FILLS:
                raise OneApiError("live fill backlog exceeded")
            if self._owner_queued:
                return
            self._owner_queued = True
        if self._events.full():
            # Books are full snapshots, so a busy consumer may skip them. An owner cut evicts
            # the oldest queued book instead: a requote stalling the consumer must not end the
            # run when a fill lands (27 Nov 2026).
            if frame.get("channel") == "l2Book":
                return
            self._events.get_nowait()
        self._events.put_nowait(frame)

    def check(self) -> None:
        if self._failure:
            raise self._failure
        now = time.monotonic()
        # A stalled or lagging stream is a transport fault: reconnect from a fresh snapshot.
        if any(now - started > 2 for _, _, started in self._pending.values()):
            self.invalidate("incomplete live stream batch", disconnected=True)
            raise StreamDisconnected("incomplete live stream batch")
        if self._account is not None and (
            not 0 <= now - self._account.received_at <= float(self.config.risk.account_age_seconds)
            or not -1
            <= time.time() - self._account_time / 1000
            <= float(self.config.risk.account_age_seconds)
        ):
            self.invalidate("stale live account stream", disconnected=True)
            raise StreamDisconnected("stale live account stream")
        if (
            self._account is not None
            and self._heard_at is not None
            and now - self._heard_at > LIVENESS_SILENCE_SECONDS
        ):
            self.invalidate("silent owner stream", disconnected=True)
            raise StreamDisconnected("silent owner stream")

    async def _current(self) -> None:
        async with asyncio.timeout(2):
            while True:
                self.check()
                if (
                    self._account is not None
                    and "mm-owner" not in self._pending
                    and not any(order.order_id in self._cancelled for order in self._orders)
                ):
                    if all(
                        oid in self._terminal
                        or oid in self._cancelled
                        or (
                            result.status == "resting"
                            and any(
                                order.order_id == oid
                                and order.client_order_id == self._known[oid].client_order_id
                                for order in self._orders
                            )
                        )
                        for oid, result in self._awaiting.items()
                    ):
                        self._awaiting.clear()
                        return
                self._changed.clear()
                await self._changed.wait()

    async def account(self) -> Account:
        await self._current()
        assert self._account is not None
        return replace(self._account, positions=dict(self._account.positions))

    async def open_orders(self) -> list[OpenOrder]:
        await self._current()
        return list(self._orders)

    async def place_orders(self, orders: Sequence[OrderRequest]) -> list[OrderResult]:
        await self._current()
        results = await self.source.place_orders(orders)
        if len(results) != len(orders):
            self.invalidate("live action receipt mismatch")
            raise OneApiError("live action receipt mismatch")
        for order, result in zip(orders, results, strict=True):
            if result.status in {"resting", "filled"} and result.order_id:
                self._known[result.order_id] = order
                self._awaiting[result.order_id] = result
                if result.status == "filled":
                    self._filled_at_receipt.add(result.order_id)
                if len(self._known) > 8192:
                    self.invalidate("live order evidence budget exceeded")
                    raise OneApiError("live order evidence budget exceeded")
        return results

    async def cancel_orders(self, requests: Sequence[CancelRequest]) -> list[CancelResult]:
        results: list[CancelResult | None] = []
        sent: list[tuple[int, str | None, CancelRequest]] = []
        for request in requests:
            oid = request.order_id or next(
                (
                    oid
                    for oid, order in self._known.items()
                    if order.client_order_id == request.client_order_id
                    and order.symbol == request.symbol
                ),
                None,
            )
            if oid in self._cancelled:
                if self._cancelled[oid] != request.symbol:
                    raise OneApiError("cancel symbol mismatch")
                results.append(
                    CancelResult("already_closed", request.order_id, request.client_order_id)
                )
            elif (oid in self._terminal or oid in self._filled_at_receipt) and oid in self._known:
                if self._known[oid].symbol != request.symbol:
                    raise OneApiError("cancel symbol mismatch")
                results.append(
                    CancelResult("already_closed", request.order_id, request.client_order_id)
                )
            else:
                sent.append((len(results), oid, request))
                results.append(None)
        if sent:
            # gmm#217: every cancel the venue must answer goes in one batched request.
            reply = await self.source.cancel_orders([request for _, _, request in sent])
            if len(reply) != len(sent):
                raise OneApiError("live cancel receipt mismatch")
            for (index, oid, request), result in zip(sent, reply, strict=True):
                if result.order_id not in (
                    None,
                    request.order_id,
                ) or result.client_order_id not in (None, request.client_order_id):
                    raise OneApiError("live cancel receipt identity mismatch")
                if oid is not None and result.status in {"cancelled", "already_closed"}:
                    self._cancelled[oid] = request.symbol
                results[index] = result
        return [result for result in results if result is not None]

    def mark_closed(self, requests: Sequence[CancelRequest]) -> None:
        """Record venue-proven terminal orders as if their cancel receipts had arrived."""
        for request in requests:
            oid = request.order_id or next(
                (
                    oid
                    for oid, order in self._known.items()
                    if order.client_order_id == request.client_order_id
                ),
                None,
            )
            if oid is not None:
                self._cancelled[oid] = request.symbol

    def _owned(self, row: OpenOrder) -> bool:
        return is_bot_order(row.client_order_id) or row.order_id in self._known

    async def cancel_all(self, symbol: str | None = None) -> None:
        # Retain original IDs for cleanup even after read authority or continuity is lost.
        known = {row.order_id: row.symbol for row in self._orders if self._owned(row)}
        known.update({oid: order.symbol for oid, order in self._known.items()})
        requests = [
            CancelRequest(coin, oid)
            for oid, coin in known.items()
            if (symbol is None or coin == symbol) and oid not in self._terminal
        ]
        results = await self.cancel_orders(requests)
        unconfirmed = [
            request
            for request, row in zip(requests, results, strict=True)
            if row.status not in {"cancelled", "already_closed"}
        ]
        if unconfirmed:
            raise CleanupUnconfirmed(unconfirmed)
        if self._failure is not None:
            # Every retained ID has a confirmed terminal/cancel receipt. A dead read stream
            # cannot confirm a new snapshot, and remains latched against reads or new orders.
            return
        await self._current()
        async with asyncio.timeout(2):
            while any(symbol in (None, row.symbol) and self._owned(row) for row in self._orders):
                self.check()
                self._changed.clear()
                await self._changed.wait()

    async def stream(self) -> AsyncGenerator[JsonObject, None]:
        if self._task is not None:
            raise OneApiError("live stream cannot resume without a new snapshot")
        self._task = asyncio.create_task(self._receive())
        while True:
            frame = await self._events.get()
            self.check()
            if frame is None:
                raise OneApiError("live stream disconnected")
            yield self._deliver(frame)

    def _deliver(self, frame: JsonObject) -> JsonObject:
        """A dequeued owner cut hands over every fill queued since the last one."""
        if frame.get("channel") != "mmOwner":
            return frame
        fills, self._fills, self._owner_queued = self._fills, [], False
        closed, self._closed = self._closed, []
        transfer, self._transfer = self._transfer, Decimal(0)
        return {
            "channel": "mmOwner",
            "fills": fills,
            "closed": closed,
            "transfer": transfer or None,
        }

    async def close(self) -> None:
        self.invalidate("live stream closed")
        if self._task:
            self._task.cancel()
            await asyncio.gather(self._task, return_exceptions=True)

    async def _receive(self) -> None:
        stream = self.source.stream(self.subscriptions())
        try:
            async for frame in stream:
                self.consume(frame)
            self.invalidate(
                ResnapshotFault("disconnected", StreamDisconnected("server ended the stream"))
            )
        except asyncio.CancelledError:
            raise
        except Exception as error:
            # consume() latches protocol failures first; only a transport drop may reconnect.
            if isinstance(error, SubscriptionDeferred):
                self.invalidate(error)  # Keep its retryAfter for the runner's backoff.
            elif reconnectable(error):
                self.invalidate(ResnapshotFault("disconnected", error))
            else:
                self.invalidate(stream_fault("disconnected", error))
        finally:
            await stream.aclose()

    def consume(self, frame: JsonObject) -> None:
        try:
            self._consume(frame)
        except SubscriptionDeferred as error:
            self.invalidate(error)
            raise
        except Exception as error:
            if (
                self.metrics
                and self._failure is None
                and str(error) == "live stream continuity gap"
            ):
                self.metrics.count("gaps")
            self.invalidate(stream_fault("invalid", error, **self._frame))
            raise

    def _consume(self, frame: JsonObject) -> None:
        self.check()
        channel = frame.get("channel")
        self._frame = {"channel": channel}
        if channel in {"pong", "subscriptionResponse"}:
            return
        if channel == "error":
            refusal = subscription_refusal(frame)
            if isinstance(refusal, SubscriptionDeferred):
                raise refusal
        if channel == "glydeLiveness":
            self._liveness(frame.get("data"))
            return
        if channel == "glydeSafety":
            # An engine halt or unsafe source: pull quotes and resubscribe until a safe snapshot.
            raise SubscriptionDeferred("ENGINE_NOT_READY", ENGINE_HALT_RETRY_SECONDS)
        if channel in {"error", "resnapshot_required"}:
            raise OneApiError("live stream requires resnapshot")
        meta = frame["glyde"]
        group = meta["group"]
        self._frame["group"] = group
        owner_group = group == "mm-owner"
        expected = set(OWNER_CHANNELS) if owner_group else {"l2Book"}
        if not owner_group and group not in {
            f"mm-book-{i}" for i in range(len(self.config.symbols))
        }:
            raise OneApiError("unexpected stream group")
        if (
            type(meta["version"]) is not int
            or meta["version"] != 1
            or meta["source"] != ("engine" if owner_group else "market")
            or not all(
                isinstance(meta[k], str) and 0 < len(meta[k]) <= 128 for k in ("session", "epoch")
            )
            or (owner_group and meta.get("owner", "").lower() != self.config.owner.lower())
        ):
            raise OneApiError("stream binding mismatch")
        publication = meta.get("nativePublication")
        if publication is not None and (
            not isinstance(publication, dict)
            or publication.get("unsafeState") is not False
            or publication.get("authorityAvailable") is not True
        ):
            # Glyde flags its own publication unsafe while the engine is halted or degraded.
            raise SubscriptionDeferred("ENGINE_NOT_READY", ENGINE_HALT_RETRY_SECONDS)
        batch = meta["batch"]
        declarations = batch["parts"]
        if (
            not isinstance(declarations, list)
            or not 1 <= len(declarations) <= MAX_BATCH_PARTS
            or batch["kind"] not in {"snapshot", "delta"}
            or not isinstance(batch["id"], str)
            or not 0 < len(batch["id"]) <= 256
            or any(
                type(d["index"]) is not int
                or d["index"] != i
                or not isinstance(d["subscriptionId"], str)
                for i, d in enumerate(declarations)
            )
            or not one_part_each(declarations)
            or not {d["channel"] for d in declarations} <= expected
        ):
            raise OneApiError("invalid live batch membership")
        seq = counter(meta["sequence"])
        self._frame["received"] = seq
        if seq == 0:
            raise OneApiError("invalid initial stream sequence")
        cursor = meta["cursor"]
        if set(cursor) != {"command", "transaction"}:
            raise OneApiError("mixed stream cursor domain")
        cut = (counter(cursor["command"]), counter(cursor["transaction"]))
        if owner_group:
            self._heard_at = time.monotonic()
            self._owner_seen = max(self._owner_seen or cut, cut)
        previous = self._groups.get(group)
        installed = self._account is not None if owner_group else previous is not None
        if previous is not None and installed:
            self._frame["expected"] = counter(previous["sequence"]) + 1
            if (
                meta["session"] != previous["session"]
                or meta["epoch"] != previous["epoch"]
                or seq != counter(previous["sequence"]) + 1
                or any(
                    cut[i] < counter(previous["cursor"][k])
                    for i, k in enumerate(("command", "transaction"))
                )
            ):
                raise OneApiError("live stream continuity gap")
        channels = {d["channel"] for d in declarations}
        # While funding settles Glyde skips a live clearinghouseState update (GLYDE-477).
        account_held = (
            owner_group
            and installed
            and batch["kind"] == "delta"
            and channels == expected - {"clearinghouseState"}
        )
        if (
            (owner_group and not installed and channels == expected and batch["kind"] != "snapshot")
            or (batch["kind"] == "snapshot" and meta["previous"] is not None)
            or (
                batch["kind"] == "delta"
                and (previous is None or counter(meta["previous"]) != counter(previous["sequence"]))
            )
            or (previous is None and batch["kind"] != "snapshot")
            or (installed and channels != expected and not account_held)
        ):
            raise OneApiError("live stream baseline or predecessor missing")
        comparable = {**meta, "batch": {k: v for k, v in batch.items() if k != "index"}}
        pending = self._pending.get(group)
        if pending is None:
            if channel == "glydeBatchEnd" or batch.get("index") != 0:
                raise OneApiError("orphan live batch part")
            pending = (comparable, [], time.monotonic())
            self._pending[group] = pending
        if comparable != pending[0]:
            raise OneApiError("mixed live batch cut")
        parts = pending[1]
        if channel == "glydeBatchEnd":
            if batch.get("index", -1) is not None or len(parts) != len(declarations):
                raise OneApiError("incomplete live batch")
            if owner_group and (channels == expected or account_held):
                self._commit_owner(parts, initial=self._account is None)
            elif not owner_group:
                data = parts[0]["data"]
                i = int(group.rsplit("-", 1)[1])
                if book_from_wire(data).symbol != self.config.symbols[i]:
                    raise OneApiError("book stream symbol mismatch")
                self._emit(parts[0])
            self._groups[group] = meta
            del self._pending[group]
            self._changed.set()
        else:
            if (
                type(batch["index"]) is not int
                or batch["index"] != len(parts)
                or channel != declarations[len(parts)]["channel"]
            ):
                raise OneApiError("duplicate or reordered live batch part")
            parts.append(frame)

    def _liveness(self, data: object) -> None:
        """Apply gmm#185's resync rules; a covered quiet stream counts as a fresh account."""

        def cut(value: object) -> tuple[int, int]:
            if not isinstance(value, dict) or set(value) != {"command", "transaction"}:
                raise OneApiError("invalid liveness frame")
            return counter(value["command"]), counter(value["transaction"])

        if not isinstance(data, dict) or not {
            "committed",
            "evaluated",
            "owner",
            "published",
        } <= set(data):
            raise OneApiError("invalid liveness frame")
        try:
            committed = cut(data["committed"])
            evaluated = cut(data["evaluated"])
            owner = None if data["owner"] is None else cut(data["owner"])
            published = None if data["published"] is None else cut(data["published"])
        except ValueError:
            raise OneApiError("invalid liveness frame") from None
        now = time.monotonic()
        if self.on_liveness is not None:
            self.on_liveness(max(0, committed[0] - evaluated[0]))
            self.on_liveness = None
        self._heard_at = now
        installed = self._groups.get("mm-owner")
        if self._account is None or installed is None or "mm-owner" in self._pending:
            self._owner_behind = False
            return
        applied = (
            counter(installed["cursor"]["command"]),
            counter(installed["cursor"]["transaction"]),
        )
        if published is not None and published > (self._owner_seen or applied):
            raise StreamDisconnected("owner publication lost")
        behind = owner is not None and owner > evaluated
        if behind and self._owner_behind:
            raise StreamDisconnected("owner stream behind its engine")
        self._owner_behind = behind
        if not behind and evaluated >= applied and (owner is None or owner <= applied):
            # Glyde evaluated this owner at or after the applied cut and found nothing newer.
            self._account = replace(self._account, received_at=now)
            self._account_time = time.time_ns() // 1_000_000
            # The runner refreshes its risk guard's account copy on an owner cut (GLYDE-477).
            self._emit({"channel": "mmOwner", "fills": [], "closed": [], "transfer": None})

    def _commit_owner(self, frames: list[JsonObject], *, initial: bool) -> None:
        roots = {frame["channel"]: frame["data"] for frame in frames}
        held = "clearinghouseState" not in roots
        for name in ("clearinghouseState", "openOrders", "userFills"):
            if name in roots and roots[name]["user"].lower() != self.config.owner.lower():
                raise OneApiError("private stream owner mismatch")
        if held:
            # The last confirmed account stands until the settled cut replaces it.
            assert self._account is not None
            account, stamp = self._account, self._account_time
        else:
            account_data = roots["clearinghouseState"]["clearinghouseState"]
            stamp = account_data["time"]
            if type(stamp) is not int or not 0 <= stamp <= 2**63 - 1:
                raise OneApiError("invalid account source timestamp")
            account = account_from_wire(account_data)
        orders = []
        for row in roots["openOrders"]["orders"]:
            try:
                order = orders_from_wire([row])[0]
                if counter(order.order_id) == 0 or order.quantity <= 0 or order.price <= 0:
                    raise OneApiError("invalid streamed open order")
            except (OneApiError, ValueError, KeyError, TypeError):
                if is_bot_order(row.get("cloid") if isinstance(row, dict) else None):
                    raise OneApiError("invalid streamed open order") from None
                # Another trader's order the bot cannot price, e.g. a pending Market IOC the
                # backend lists with limitPx "0" (fixed in glyde #9372): skip it, log once.
                self._skip_foreign_order(row)
                continue
            orders.append(order)
        if len({o.order_id for o in orders}) != len(orders):
            raise OneApiError("duplicate streamed order")
        updates = []
        for frame in frames:
            if frame["channel"] == "orderUpdates":
                if not isinstance(frame["data"], list):
                    raise OneApiError("invalid order updates")
                updates += frame["data"]
        if len(updates) > 4096:
            raise OneApiError("invalid order updates")
        terminal = set(self._terminal)
        closed = []
        for row in updates:
            oid = str(row["order"]["oid"])
            counter(oid)
            if terminal_order_status(row["status"]):
                terminal.add(oid)
                coin, cloid = row["order"].get("coin"), row["order"].get("cloid")
                if not initial and coin in self.config.symbols and is_bot_order(cloid):
                    closed.append((coin, oid, row["status"]))
            elif row["status"] not in LIVE_ORDER_STATUSES:
                raise OneApiError("unknown streamed order status")
        fill_rows = roots["userFills"]["fills"]
        if not isinstance(fill_rows, list) or len(fill_rows) > 4096:
            raise OneApiError("invalid streamed fills")
        fills = []
        seen = dict(self._seen_fills)
        # Cash this cut's new fills moved, any coin: realised P&L less fees; None if unknown.
        traded: Decimal | None = Decimal(0)
        for row in fill_rows:
            oid = str(row["oid"])
            tid = str(row["tid"])
            counter(oid)
            counter(tid)
            identity = oid, tid
            if identity in seen:
                if seen[identity] != row:
                    raise OneApiError("conflicting streamed fill identity")
                continue
            if row["side"] not in {"B", "A"}:
                raise OneApiError("invalid streamed fill side")
            quantity, price = decimal(row["sz"]), decimal(row["px"])
            if quantity <= 0 or price <= 0:
                raise OneApiError("invalid streamed fill economics")
            fill = Fill(
                row["coin"],
                "buy" if row["side"] == "B" else "sell",
                quantity,
                price,
                oid,
                decimal(row["fee"]),
                row.get("cloid"),
                tid,
                decimal(row["closedPnl"]) if row.get("closedPnl") is not None else None,
            )
            seen[identity] = row
            if traded is not None:
                traded = None if fill.closed_pnl is None else traded + fill.closed_pnl - fill.fee
            if not initial and fill.symbol in self.config.symbols:
                fills.append(fill)
            if not any(order.order_id == oid for order in orders):
                terminal.add(oid)
        if len(seen) > 8192 or len(terminal) > 8192 or len(self._cancelled) > 8192:
            raise OneApiError("live private evidence budget exceeded")
        if any(order.order_id in terminal for order in orders):
            raise OneApiError("terminal order still present in live snapshot")
        self._account, self._account_time, self._orders = account, stamp, orders
        self._terminal, self._seen_fills = terminal, seen
        self.check()
        if held:
            # Cash is unknown until the account returns; that cut explains these fills too.
            self._held_traded = (
                None if traded is None or self._held_traded is None else self._held_traded + traded
            )
            self._emit({"channel": "mmOwner", "fills": fills, "closed": closed, "transfer": None})
            return
        if self.metrics:
            self.metrics.account_cut(account.received_at, stamp / 1000)
        if traded is not None and self._held_traded is not None:
            traded += self._held_traded
        else:
            traded = None
        self._held_traded = Decimal(0)
        cash = None if account.unrealized_pnl is None else account.equity - account.unrealized_pnl
        transfer = None
        if not initial and cash is not None and self._cash is not None and traded is not None:
            # Cash that moved beyond what this cut's fills explain: a deposit, withdrawal or
            # transfer (or funding), never trading P&L.
            transfer = cash - self._cash - traded
        self._cash = cash
        self._emit({"channel": "mmOwner", "fills": fills, "closed": closed, "transfer": transfer})
