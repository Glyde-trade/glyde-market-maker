import json
from typing import Any

import pytest
import websockets
from live_wire import batch, owner_roots

from glyde_mm.client import OneApiClient, OneApiError
from glyde_mm.config import Config
from glyde_mm.live_state import LiveStateClient

OWNER = "0x" + "1" * 40


def resting(count: int) -> list[dict[str, object]]:
    return [
        {"coin": "BTC", "side": "B", "limitPx": f"{87000 - i}.0", "oid": 1 + i, "pad": "x" * 480}
        for i in range(count)
    ]


async def test_an_open_orders_list_of_two_mebibytes_reaches_the_bot() -> None:
    """Glyde sends the whole list in one frame, up to 2 MiB; a lower limit here drops the socket."""
    orders = resting(3600)
    frame = json.dumps({"channel": "openOrders", "data": {"user": OWNER, "orders": orders}})
    assert 1.9 * 2**20 < len(frame) < 2**21

    async def serve(socket: websockets.ServerConnection) -> None:
        await socket.recv()
        await socket.send(frame)
        await socket.wait_closed()

    async with websockets.serve(serve, "127.0.0.1", 0) as server:
        port = next(iter(server.sockets)).getsockname()[1]
        async with OneApiClient(Config(base_url=f"http://127.0.0.1:{port}/v1")) as client:
            stream = client.stream([{"type": "l2Book", "coin": "BTC"}])
            try:
                received = await anext(stream)
            finally:
                await stream.aclose()
    assert received["data"]["orders"] == orders


def entry_rows(count: int) -> list[dict[str, Any]]:
    """Resting entries that each have a take profit and a stop loss waiting, as Glyde lists them."""

    def row(oid: int, **fields: Any) -> dict[str, Any]:
        return {
            "coin": "BTC",
            "side": "A",
            "limitPx": "88000.0",
            "sz": "0.0125",
            "oid": oid,
            "timestamp": 1798665432123,
            "triggerCondition": "Price above 88000.0",
            "isTrigger": True,
            "triggerPx": "88000.0",
            "children": [],
            "isPositionTpsl": False,
            "reduceOnly": True,
            "orderType": "Take Profit Market",
            "origSz": "0.0125",
            "tif": None,
            "cloid": None,
            "glydeWaiting": True,
            **fields,
        }

    rows = []
    for i in range(count):
        legs = [row(3 * i + 2), row(3 * i + 3, orderType="Stop Market")]
        entry = {"side": "B", "isTrigger": False, "triggerCondition": "N/A", "triggerPx": "0.0"}
        plain = {"children": legs, "reduceOnly": False, "orderType": "Limit", "tif": "Gtc"}
        rows += [row(3 * i + 1, **entry, **plain), *legs]
    return rows


def split_updates(frames: list[dict[str, Any]], parts: int) -> list[dict[str, Any]]:
    """Glyde sends a long orderUpdates list as several parts of the same subscription."""
    updates = next(f for f in frames if f["channel"] == "orderUpdates")
    rows, size = updates["data"], -(-len(updates["data"]) // parts)
    out: list[dict[str, Any]] = []
    for frame in frames[:-1]:
        chunks = (
            [rows[i : i + size] for i in range(0, len(rows), size)]
            if frame is updates
            else [frame["data"]]
        )
        out += [{"channel": frame["channel"], "data": chunk} for chunk in chunks]
    declared = [
        {"index": i, "subscriptionId": f"s-{f['channel']}", "channel": f["channel"]}
        for i, f in enumerate(out)
    ]
    out.append({"channel": "glydeBatchEnd", "data": {}})
    for i, frame in enumerate(out):
        meta = json.loads(json.dumps(frames[-1]["glyde"]))
        meta["batch"]["parts"] = declared
        meta["batch"]["index"] = i if i < len(declared) else None
        frame["glyde"] = meta
    return out


def live(count: int) -> tuple[LiveStateClient, list[dict[str, Any]]]:
    config = Config(mode="live", owner=OWNER, vault_address="0x" + "4" * 40)
    rows = entry_rows(count)
    updates = [
        {
            "order": {k: r[k] for k in ("coin", "side", "limitPx", "sz", "oid", "timestamp")},
            "status": "open",
            "statusTimestamp": r["timestamp"],
        }
        for r in rows
    ]
    frames = batch("mm-owner", owner_roots(OWNER, orders=rows, updates=updates), owner=OWNER)
    return LiveStateClient(OneApiClient(config), config), frames


async def test_an_account_with_800_protected_entries_starts() -> None:
    state, frames = live(800)
    for frame in split_updates(frames, 4):
        state.consume(frame)
    assert {o.order_id for o in await state.open_orders()} == {str(i) for i in range(1, 2401)}


async def test_every_part_of_the_order_updates_counts() -> None:
    state, frames = live(2)
    closed = next(f for f in frames if f["channel"] == "orderUpdates")["data"]
    closed[0]["order"]["oid"], closed[0]["status"] = 900, "canceled"
    closed[-1]["order"]["oid"], closed[-1]["status"] = 901, "canceled"
    for frame in split_updates(frames, 3):
        state.consume(frame)
    assert {"900", "901"} <= set(state._terminal)


@pytest.mark.parametrize("channel", ["openOrders", "clearinghouseState", "userFills"])
def test_only_order_updates_may_come_in_parts(channel: str) -> None:
    state, frames = live(1)
    declared = frames[0]["glyde"]["batch"]["parts"]
    extra = {"index": 4, "subscriptionId": f"s-{channel}", "channel": channel}
    for frame in frames:
        frame["glyde"]["batch"]["parts"] = [*declared, extra]
    with pytest.raises(OneApiError, match="invalid live batch membership"):
        state.consume(frames[0])


def test_parts_of_two_subscriptions_are_refused() -> None:
    state, frames = live(1)
    frames = split_updates(frames, 3)
    for frame in frames:
        frame["glyde"]["batch"]["parts"][3]["subscriptionId"] = "another"
    with pytest.raises(OneApiError, match="invalid live batch membership"):
        state.consume(frames[0])
