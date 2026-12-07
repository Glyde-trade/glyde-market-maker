from __future__ import annotations

import asyncio
import socket
import time
from copy import deepcopy
from dataclasses import replace
from decimal import Decimal as D

import httpx
import pytest
from live_fake import SequencedFake
from live_wire import batch, owner_roots
from market_receipt import approved_market

from glyde_mm.client import CleanupUnconfirmed, OneApiClient, OneApiError
from glyde_mm.config import Config, RiskConfig
from glyde_mm.live_state import LiveStateClient
from glyde_mm.models import (
    BOT_CLOID_PREFIX,
    CancelRequest,
    CancelResult,
    OrderRequest,
    OrderResult,
)

OWNER = "0x" + "1" * 40
KEY = "0x" + "3" * 64


@pytest.fixture(autouse=True)
def no_network(monkeypatch):
    def refuse(*args, **kwargs):
        raise AssertionError("network forbidden")

    monkeypatch.setattr(socket.socket, "connect", refuse)
    monkeypatch.setattr(socket.socket, "connect_ex", refuse)


def config():
    return Config(
        mode="live",
        owner=OWNER,
        vault_address="0x" + "4" * 40,
        risk=RiskConfig(max_position=D(1), max_order_notional=D(100)),
    )


def fill(oid=3, tid=1, size="0.1"):
    return {
        "oid": oid,
        "tid": tid,
        "coin": "BTC",
        "side": "B",
        "sz": size,
        "px": "99",
        "fee": "0",
        "cloid": "0x" + "a" * 32,
    }


def seed(state, roots=None):
    for frame in batch("mm-owner", roots or owner_roots(OWNER), owner=OWNER):
        state.consume(frame)


async def started(monkeypatch):
    monkeypatch.setenv("GLYDE_API_PRIVATE_KEY", KEY)
    monkeypatch.setenv("GLYDE_READ_API_KEY", "read-fixture")
    fake = SequencedFake()
    http = httpx.AsyncClient(transport=httpx.MockTransport(fake.http))
    source = OneApiClient(config(), http_client=http, connect_ws=fake.connect)
    await source.meta()
    state = LiveStateClient(source, config())
    stream = state.stream()
    await anext(stream)  # Complete public book.
    assert (await state.account()).equity == D(10000)
    return fake, http, source, state, stream


async def finish(http, state, stream):
    await stream.aclose()
    await state.close()
    await http.aclose()


async def test_real_client_fake_ws_account_reads_never_poll_and_do_not_restamp(monkeypatch):
    fake, http, _, state, stream = await started(monkeypatch)
    try:
        first = await state.account()
        for _ in range(100):
            assert await state.account() == first
            assert await state.open_orders() == []
        assert [row["type"] for row in fake.requests] == ["meta"]
        assert {row["type"] for row in fake.socket.subscriptions} == {
            "l2Book",
            "orderUpdates",
            "userFills",
            "openOrders",
            "clearinghouseState",
            "glydeLiveness",
        }
    finally:
        await finish(http, state, stream)


async def test_actual_signed_place_fill_account_and_cancel_are_push_only(monkeypatch):
    fake, http, _, state, stream = await started(monkeypatch)
    try:
        cloid = "0x" + "a" * 32
        result = await state.place_orders([OrderRequest("BTC", "buy", D("0.1"), D(100), cloid)])
        oid = result[0].order_id
        assert [o.order_id for o in await state.open_orders()] == [oid]
        fake.ledger.market_order("BTC", buy=False, size="0.1")
        fake.emit_owner()
        await asyncio.sleep(0)
        assert (await state.account()).positions["BTC"] == D("0.1")
        assert await state.open_orders() == []
        requests = len(fake.requests)
        terminal = await state.cancel_orders([CancelRequest("BTC", oid)])
        assert terminal[0].status == "already_closed" and len(fake.requests) == requests
        assert [r.get("type") for r in fake.requests if "type" in r] == ["meta"]
        events = []
        while not state._events.empty():
            events.extend((await anext(stream)).get("fills", []))
        assert len(events) == 1 and events[0].order_id == oid
    finally:
        await finish(http, state, stream)


async def test_shutdown_cancels_original_ids_without_http_discovery(monkeypatch):
    fake, http, _, state, stream = await started(monkeypatch)
    try:
        await state.place_orders([OrderRequest("BTC", "buy", D("0.1"), D(99), "0x" + "a" * 32)])
        await state.open_orders()
        await state.cancel_all("BTC")
        assert await state.open_orders() == []
        assert [row.get("type") for row in fake.requests if "type" in row] == ["meta"]
        assert fake.ledger.info({"type": "openOrders", "user": OWNER}) == []
    finally:
        await finish(http, state, stream)


async def test_gap_stops_reads_writes_but_attempts_known_cancel_without_resnapshot(monkeypatch):
    fake, http, _, state, stream = await started(monkeypatch)
    try:
        await state.place_orders([OrderRequest("BTC", "buy", D("0.1"), D(99), "0x" + "a" * 32)])
        await state.open_orders()
        fake.emit_owner(skip=1)
        await asyncio.sleep(0)
        with pytest.raises(OneApiError):
            await state.account()
        with pytest.raises(OneApiError):
            await state.place_orders([OrderRequest("BTC", "sell", D("0.1"), D(101))])
        await state.cancel_all("BTC")  # Exact cancel receipts remain usable after a read gap.
        with pytest.raises(OneApiError):
            await state.account()
        with pytest.raises(OneApiError):
            await state.place_orders([OrderRequest("BTC", "sell", D("0.1"), D(101))])
        assert fake.ledger.info({"type": "openOrders", "user": OWNER}) == []
        assert len([r for r in fake.requests if r.get("action", {}).get("type") == "order"]) == 1
        assert [r.get("type") for r in fake.requests if "type" in r] == ["meta"]
    finally:
        await finish(http, state, stream)


async def test_cleanup_after_a_gap_does_not_cancel_an_order_that_filled_at_its_receipt(monkeypatch):
    # 3 Dec 17:19: an IOC flatten filled, the stream dropped before the owner cut marked it
    # terminal, and cleanup's cancel of the filled order was refused, ending the run.
    fake, http, source, state, stream = await started(monkeypatch)
    try:
        cloid = "0x" + "b" * 32

        async def filled(orders):
            return [OrderResult("filled", "777", cloid, filled_quantity=D("0.1"))]

        monkeypatch.setattr(source, "place_orders", filled)
        ioc = OrderRequest("BTC", "sell", D("0.1"), D(99), cloid, reduce_only=True)
        await state.place_orders([replace(ioc, time_in_force="Ioc")])
        fake.emit_owner(skip=1)
        await asyncio.sleep(0)
        sent = []

        async def cancel(requests):
            sent.extend(requests)
            return []

        monkeypatch.setattr(source, "cancel_orders", cancel)
        await state.cancel_all("BTC")
        assert sent == []
    finally:
        await finish(http, state, stream)


async def test_an_unconfirmed_cleanup_names_its_originals_and_a_proven_retry_lands(monkeypatch):
    # gmm#253: after a wake, cleanup's cancel of an original the venue already closed was
    # refused. The error names it, so history can prove it closed and the cleanup retry lands.
    fake, http, source, state, stream = await started(monkeypatch)
    try:
        for cloid in ("0x" + "a" * 32, "0x" + "c" * 32):
            await state.place_orders([OrderRequest("BTC", "buy", D("0.1"), D(99), cloid)])
        refused, _ = [row.order_id for row in await state.open_orders()]
        fake.emit_owner(skip=1)
        await asyncio.sleep(0)

        async def cancel(requests):
            return [
                CancelResult("rejected" if row.order_id == refused else "cancelled", row.order_id)
                for row in requests
            ]

        monkeypatch.setattr(source, "cancel_orders", cancel)
        with pytest.raises(CleanupUnconfirmed) as unconfirmed:
            await state.cancel_all("BTC")
        assert unconfirmed.value.requests == [CancelRequest("BTC", refused)]
        state.mark_closed(unconfirmed.value.requests)
        await state.cancel_all("BTC")
    finally:
        await finish(http, state, stream)


async def test_disconnect_and_reconnect_delta_gap_cannot_inherit_prior_state(monkeypatch):
    fake, http, source, state, stream = await started(monkeypatch)
    try:
        await fake.socket.close()
        await asyncio.wait_for(state._task, 1)
        with pytest.raises(OneApiError):
            await state.account()
        reconnected = LiveStateClient(source, config())
        frames = batch("mm-owner", owner_roots(OWNER), owner=OWNER, sequence=4, previous=2)
        with pytest.raises(OneApiError):
            for frame in frames:
                reconnected.consume(frame)
        with pytest.raises(OneApiError):
            await reconnected.account()
        assert [r.get("type") for r in fake.requests] == ["meta"]
    finally:
        await finish(http, state, stream)


async def test_atomic_batch_changes_nothing_until_end():
    state = LiveStateClient(None, config())
    seed(state)
    before = await state.account()
    frames = batch(
        "mm-owner", owner_roots(OWNER, equity="900"), owner=OWNER, sequence=2, previous=1
    )
    for frame in frames[:-1]:
        state.consume(frame)
        assert state._account == before
    state.consume(frames[-1])
    assert (await state.account()).equity == D(900)


@pytest.mark.parametrize(
    "mutation",
    [
        "owner",
        "epoch",
        "session",
        "gap",
        "previous",
        "missing",
        "duplicate",
        "cut",
        "safety",
        "unsequenced",
    ],
)
async def test_bad_stream_controls_latch_without_resuming(mutation):
    state = LiveStateClient(None, config())
    seed(state)
    frames = batch("mm-owner", owner_roots(OWNER), owner=OWNER, sequence=2, previous=1)
    if mutation in {"owner", "epoch", "session"}:
        for frame in frames:
            frame["glyde"][mutation] = "foreign"
    elif mutation == "gap":
        for frame in frames:
            frame["glyde"]["sequence"] = "3"
    elif mutation == "previous":
        for frame in frames:
            frame["glyde"]["previous"] = "0"
    elif mutation == "missing":
        frames.pop(1)
    elif mutation == "duplicate":
        frames.insert(1, deepcopy(frames[0]))
    elif mutation == "cut":
        frames[1]["glyde"]["cursor"]["command"] = "99"
    elif mutation == "safety":
        frames = [{"channel": "glydeSafety", "data": {"sourceUnsafe": True}}]
    else:
        frames = [{"channel": "clearinghouseState", "data": {}}]
    with pytest.raises((OneApiError, KeyError)):
        for frame in frames:
            state.consume(frame)
    with pytest.raises(OneApiError):
        seed(state)
    with pytest.raises(OneApiError):
        await state.account()


async def test_source_time_and_local_age_cannot_be_refreshed_by_cache_reads():
    state = LiveStateClient(None, config())
    with pytest.raises(OneApiError, match="stale"):
        seed(state, owner_roots(OWNER, stamp=time.time_ns() // 1_000_000 - 60000))
    state = LiveStateClient(None, config())
    seed(state)
    state._account = replace(state._account, received_at=time.monotonic() - 60)
    with pytest.raises(OneApiError, match="stale"):
        await state.account()


async def test_fill_duplicates_do_not_fire_twice_but_changed_identity_refuses():
    state = LiveStateClient(None, config())
    seed(state)
    for frame in batch(
        "mm-owner", owner_roots(OWNER, fills=[fill()]), owner=OWNER, sequence=2, previous=1
    ):
        state.consume(frame)
    for frame in batch(
        "mm-owner", owner_roots(OWNER, fills=[fill()]), owner=OWNER, sequence=3, previous=2
    ):
        state.consume(frame)
    queued = [state._deliver(state._events.get_nowait()) for _ in range(state._events.qsize())]
    assert sum(len(row["fills"]) for row in queued) == 1
    with pytest.raises(OneApiError):
        for frame in batch(
            "mm-owner",
            owner_roots(OWNER, fills=[fill(size="0.2")]),
            owner=OWNER,
            sequence=4,
            previous=3,
        ):
            state.consume(frame)


async def test_actual_live_runner_uses_http_only_for_startup(monkeypatch, tmp_path):
    from glyde_mm.runner import run

    monkeypatch.setenv("GLYDE_API_PRIVATE_KEY", KEY)
    monkeypatch.setenv("GLYDE_READ_API_KEY", "read-fixture")
    fake = SequencedFake()
    stop = asyncio.Event()
    http = httpx.AsyncClient(transport=httpx.MockTransport(fake.http))
    selected = replace(
        config(),
        strategy_config={
            "order_amount": "0.01",
            "bid_spread": "0.02",
            "ask_spread": "0.02",
            "order_refresh_time": 0.01,
        },
    )
    source = OneApiClient(selected, http_client=http, connect_ws=fake.connect)

    async def stop_after_refresh():
        await fake.refreshed.wait()
        stop.set()

    approved_market(selected, tmp_path)
    stopper = asyncio.create_task(stop_after_refresh())
    try:
        await asyncio.wait_for(
            run(
                selected,
                state_directory=tmp_path,
                client_factory=lambda _: source,
                stop_event=stop,
                report=lambda _: None,
            ),
            3,
        )
        assert [row["type"] for row in fake.requests if "type" in row] == [
            "clearinghouseState",
            "openOrders",
            "meta",
        ]
        assert (
            len([row for row in fake.requests if row.get("action", {}).get("type") == "order"]) == 2
        )
        assert fake.ledger.info({"type": "openOrders", "user": OWNER}) == []
    finally:
        stopper.cancel()
        await asyncio.gather(stopper, return_exceptions=True)
        await http.aclose()


async def test_incomplete_batch_deadline_blocks_without_more_network_data():
    state = LiveStateClient(None, config())
    seed(state)
    frames = batch("mm-owner", owner_roots(OWNER), owner=OWNER, sequence=2, previous=1)
    state.consume(frames[0])
    metadata, parts, started = state._pending["mm-owner"]
    state._pending["mm-owner"] = metadata, parts, started - 3
    with pytest.raises(OneApiError, match="incomplete"):
        await state.account()
    with pytest.raises(OneApiError):
        state.consume(frames[1])


async def test_bounded_delivery_queue_coalesces_fill_updates_instead_of_dropping_them():
    state = LiveStateClient(None, config())
    seed(state)
    for i in range(2, 35):
        roots = owner_roots(OWNER, fills=[fill(tid=i)])
        for frame in batch("mm-owner", roots, owner=OWNER, sequence=i, previous=i - 1):
            state.consume(frame)
    queued = [state._deliver(state._events.get_nowait()) for _ in range(state._events.qsize())]
    owner = [frame for frame in queued if frame["channel"] == "mmOwner"]
    assert len(owner) == 1
    assert [f.trade_id for f in owner[0]["fills"]] == [str(i) for i in range(2, 35)]
    assert (await state.account()).equity == D(1000)


async def test_cancel_ack_waits_for_push_before_reusing_account_and_orders(monkeypatch):
    fake, http, _, state, stream = await started(monkeypatch)
    try:
        result = await state.place_orders(
            [OrderRequest("BTC", "buy", D("0.1"), D(99), "0x" + "a" * 32)]
        )
        assert await state.open_orders()
        fake.emit_on_action = False
        await state.cancel_orders([CancelRequest("BTC", result[0].order_id)])
        cached = asyncio.create_task(state.account())
        await asyncio.sleep(0)
        assert not cached.done()
        fake.emit_owner()
        assert (await asyncio.wait_for(cached, 1)).positions == {}
        assert await state.open_orders() == []
        assert [row.get("type") for row in fake.requests if "type" in row] == ["meta"]
    finally:
        await finish(http, state, stream)


@pytest.mark.parametrize("invalid", ["absent", 0, True])
async def test_real_server_null_end_index_required_and_bad_end_never_commits(invalid):
    state = LiveStateClient(None, config())
    frames = batch("mm-owner", owner_roots(OWNER), owner=OWNER)
    assert frames[-1]["glyde"]["batch"]["index"] is None
    for frame in frames[:-1]:
        state.consume(frame)
    if invalid == "absent":
        del frames[-1]["glyde"]["batch"]["index"]
    else:
        frames[-1]["glyde"]["batch"]["index"] = invalid
    with pytest.raises(OneApiError):
        state.consume(frames[-1])
    assert state._account is None


def open_order(oid, px, cloid=None):
    return {"oid": oid, "coin": "BTC", "side": "B", "sz": "0.1", "limitPx": px, "cloid": cloid}


async def test_unparseable_untagged_open_order_is_skipped_and_logged_once(capsys):
    # A pending Market IOC from another trader arrived with limitPx "0" (28 Nov 2026).
    market_ioc = open_order(7, "0")
    state = LiveStateClient(None, config())
    roots = owner_roots(OWNER, orders=[market_ioc, open_order(8, "99")])
    seed(state, roots)
    for frame in batch("mm-owner", roots, owner=OWNER, sequence=2, previous=1):
        state.consume(frame)
    assert [order.order_id for order in await state.open_orders()] == ["8"]
    logged = capsys.readouterr().out
    assert logged.count("skipped unparseable untagged open order") == 1
    assert '"limitPx": "0"' in logged


async def test_unparseable_bot_open_order_still_refuses_the_snapshot():
    state = LiveStateClient(None, config())
    with pytest.raises(OneApiError, match="invalid streamed open order"):
        seed(state, owner_roots(OWNER, orders=[open_order(7, "0", "0x676d6d31" + "a" * 24)]))


async def test_an_owner_cut_reports_cash_its_fills_do_not_explain_as_a_transfer(monkeypatch):
    # 30 Nov 16:30: 13 USDC left the account and 12.99613 came back in a cut with a fill.
    fake, http, _, state, stream = await started(monkeypatch)
    try:
        while not state._events.empty():
            await anext(stream)
        fake.ledger._cash[OWNER] -= D("13")
        fake.emit_owner()
        await asyncio.sleep(0)
        transfers = []
        while not state._events.empty():
            frame = await anext(stream)
            if frame.get("channel") == "mmOwner":
                transfers.append(frame["transfer"])
        assert transfers and transfers[-1] == D("-13")
        await state.place_orders([OrderRequest("BTC", "buy", D("0.1"), D(100), "0x" + "b" * 32)])
        fake.ledger.market_order("BTC", buy=False, size="0.1")  # A fill in the same cut.
        fake.ledger._cash[OWNER] += D("12.99613")
        fake.emit_owner()
        await asyncio.sleep(0)
        transfers = []
        while not state._events.empty():
            frame = await anext(stream)
            if frame.get("channel") == "mmOwner":
                transfers.append((frame["transfer"], len(frame["fills"])))
        assert (D("12.99613"), 1) in transfers
    finally:
        await finish(http, state, stream)


def update(oid, status, cloid=BOT_CLOID_PREFIX + "a" * 24, coin="BTC"):
    return {"order": {"oid": oid, "coin": coin, "cloid": cloid}, "status": status}


async def test_owner_cuts_hand_terminal_bot_order_updates_to_the_consumer():
    # 2 Dec 02:32:37: Glyde cancelled a bot bid and the strategy was never told.
    state = LiveStateClient(None, config())
    seed(state, owner_roots(OWNER, updates=[update(1, "canceled")]))  # The snapshot is history.
    cuts = [
        [update(5, "canceled"), update(6, "open"), update(7, "canceled", cloid=None)],
        [update(8, "filled"), update(9, "marginCanceled", coin="ETH")],
    ]
    for i, updates in enumerate(cuts, start=2):
        roots = owner_roots(OWNER, updates=updates)
        for frame in batch("mm-owner", roots, owner=OWNER, sequence=i, previous=i - 1):
            state.consume(frame)
    queued = [state._deliver(state._events.get_nowait()) for _ in range(state._events.qsize())]
    owner = [frame for frame in queued if frame["channel"] == "mmOwner"]
    assert [frame["closed"] for frame in owner] == [
        [("BTC", "5", "canceled"), ("BTC", "8", "filled")]
    ]


async def test_live_runner_requotes_a_bid_glyde_cancelled_on_its_own(monkeypatch, tmp_path):
    # 2 Dec 02:32:37: the bot held a bid Glyde had cancelled as resting until the market moved.
    from glyde_mm.runner import run

    monkeypatch.setenv("GLYDE_API_PRIVATE_KEY", KEY)
    monkeypatch.setenv("GLYDE_READ_API_KEY", "read-fixture")
    fake = SequencedFake()
    stop = asyncio.Event()
    selected = replace(
        config(),
        strategy_config={
            "order_amount": "0.01",
            "bid_spread": "0.02",
            "ask_spread": "0.02",
            "order_refresh_time": 600,
        },
    )
    lines, placed, serve = [], asyncio.Event(), fake.http

    def http(request):
        response = serve(request)
        if fake.requests[-1].get("action", {}).get("type") == "order":
            placed.set()
        return response

    def bids():
        orders = fake.ledger.info({"type": "openOrders", "user": OWNER})
        return [o["oid"] for o in orders if o["side"] == "B"]

    async def cancel_bid_on_glyde():
        await placed.wait()
        (oid,) = bids()
        fake.ledger._cancel(OWNER, oid)
        fake.emit_owner(updates=[fake.ledger.info({"type": "historicalOrders", "user": OWNER})[0]])
        await fake.refreshed.wait()  # The runner's second order action.
        assert bids() not in ([], [oid])
        stop.set()

    client = httpx.AsyncClient(transport=httpx.MockTransport(http))
    source = OneApiClient(selected, http_client=client, connect_ws=fake.connect)
    approved_market(selected, tmp_path)
    venue = asyncio.create_task(cancel_bid_on_glyde())
    try:
        await asyncio.wait_for(
            run(
                selected,
                state_directory=tmp_path,
                client_factory=lambda _: source,
                stop_event=stop,
                report=lines.append,
            ),
            3,
        )
        assert [line for line in lines if "closed on Glyde" in line] == [
            "LIVE BTC: bid closed on Glyde (canceled); re-quoting"
        ]
    finally:
        venue.cancel()
        await asyncio.gather(venue, return_exceptions=True)
        await client.aclose()
