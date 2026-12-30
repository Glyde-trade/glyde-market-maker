import json

import websockets

from glyde_mm.client import OneApiClient
from glyde_mm.config import Config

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
