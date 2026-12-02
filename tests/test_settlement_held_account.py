"""GLYDE-477: while hourly funding settles, Glyde skips a live clearinghouseState update.

The owner delta then carries openOrders, orderUpdates and userFills only (Glyde's
"Withdrawable while funding settles" contract). 2 Dec 08:00, 09:00 and 10:00: the bot treated
that as a gap and resnapshotted at every funding cut.
"""

from __future__ import annotations

from decimal import Decimal as D

import pytest
from live_wire import batch, owner_roots
from test_live_state import OWNER, config, fill, seed

from glyde_mm.client import OneApiError
from glyde_mm.live_state import LiveStateClient


def held(roots):
    return {name: value for name, value in roots.items() if name != "clearinghouseState"}


def owner_cuts(state):
    frames = []
    while not state._events.empty():
        frame = state._deliver(state._events.get_nowait())
        if frame is not None and frame.get("channel") == "mmOwner":
            frames.append(frame)
    return frames


def installed():
    state = LiveStateClient(None, config())
    seed(state)
    owner_cuts(state)
    return state


def test_an_owner_delta_without_its_account_keeps_the_last_account_and_applies_the_rest():
    state = installed()
    account, stamp = state._account, state._account_time
    roots = held(owner_roots(OWNER, fills=[fill(oid=3, tid=1)]))
    for frame in batch("mm-owner", roots, owner=OWNER, sequence=2, previous=1):
        state.consume(frame)
    assert state._account == account and state._account_time == stamp
    cuts = owner_cuts(state)
    assert len(cuts) == 1 and len(cuts[0]["fills"]) == 1
    assert cuts[0]["transfer"] is None  # Cash is unknown until the settled account arrives.


def test_the_settled_account_after_a_held_cut_counts_the_held_fills_as_trading():
    state = installed()
    traded = dict(fill(oid=3, tid=1), closedPnl="2", fee="0.5")
    for frame in batch(
        "mm-owner", held(owner_roots(OWNER, fills=[traded])), owner=OWNER, sequence=2, previous=1
    ):
        state.consume(frame)
    owner_cuts(state)
    # Settled: the held fill's 1.5 plus 2 of funding, which alone is cash the fills don't explain.
    settled = owner_roots(OWNER, fills=[traded], equity="1003.5")
    for frame in batch("mm-owner", settled, owner=OWNER, sequence=3, previous=2):
        state.consume(frame)
    assert state._account.equity == D("1003.5")
    assert [cut["transfer"] for cut in owner_cuts(state)] == [D(2)]


@pytest.mark.parametrize("missing", ["openOrders", "orderUpdates", "userFills"])
def test_an_owner_delta_missing_any_other_channel_still_resnapshots(missing):
    state = installed()
    roots = {name: value for name, value in owner_roots(OWNER).items() if name != missing}
    with pytest.raises(OneApiError, match="baseline or predecessor missing"):
        for frame in batch("mm-owner", roots, owner=OWNER, sequence=2, previous=1):
            state.consume(frame)


def test_a_snapshot_without_its_account_installs_nothing():
    state = LiveStateClient(None, config())
    seed(state, held(owner_roots(OWNER)))
    assert state._account is None and owner_cuts(state) == []
