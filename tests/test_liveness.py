"""gmm#185: glydeLiveness proves a quiet owner stream current and flags a stalled one at once."""

from __future__ import annotations

import time
from dataclasses import replace

import pytest
from live_wire import batch, owner_roots
from test_live_state import OWNER, config, seed

from glyde_mm.client import OneApiError
from glyde_mm.live_state import LIVENESS_SILENCE_SECONDS, LiveStateClient


def cut(n):
    return {"command": str(n), "transaction": str(n)}


def liveness(evaluated, owner=None, published=1, committed=None):
    return {
        "channel": "glydeLiveness",
        "data": {
            "group": "g",
            "committed": cut(committed if committed is not None else evaluated),
            "evaluated": cut(evaluated),
            "owner": None if owner is None else cut(owner),
            "published": None if published is None else cut(published),
        },
    }


def installed():
    state = LiveStateClient(None, config())
    seed(state)  # Owner snapshot at cursor 1.
    return state


def test_the_bot_subscribes_to_glyde_liveness():
    assert {"type": "glydeLiveness"} in LiveStateClient(None, config()).subscriptions()


def test_liveness_keeps_a_quiet_owner_stream_current_past_the_account_age():
    state = installed()
    state._account = replace(state._account, received_at=time.monotonic() - 9.5)
    state._account_time -= 9500
    state.consume(liveness(evaluated=5))
    state._account = replace(state._account, received_at=state._account.received_at - 5)
    state.check()  # Glyde evaluated this owner after the applied cut and found nothing new.


def test_silence_from_both_owner_frames_and_liveness_resyncs_after_six_seconds():
    state = installed()
    state.consume(liveness(evaluated=2))
    state._heard_at -= LIVENESS_SILENCE_SECONDS - 0.5
    state.check()
    state._heard_at -= 1
    with pytest.raises(OneApiError, match="silent owner stream"):
        state.check()


def test_owner_frames_count_as_heard_when_liveness_is_not_sent():
    # A busy account gets no liveness frames (30 Nov: owner batches every ~1s for minutes).
    state = installed()
    state._heard_at -= LIVENESS_SILENCE_SECONDS - 1
    for frame in batch("mm-owner", owner_roots(OWNER), owner=OWNER, sequence=2, previous=1):
        state.consume(frame)
    state._heard_at -= LIVENESS_SILENCE_SECONDS - 1
    state.check()


def test_an_owner_change_unchecked_on_two_frames_in_a_row_resyncs():
    state = installed()
    state.consume(liveness(evaluated=3, owner=4))
    state.consume(liveness(evaluated=5, owner=4))  # Caught up: the streak resets.
    state.consume(liveness(evaluated=5, owner=6))
    with pytest.raises(OneApiError, match="behind"):
        state.consume(liveness(evaluated=5, owner=6))


def test_a_publication_ahead_of_what_the_bot_received_resyncs():
    state = installed()
    state.consume(liveness(evaluated=3, published=1))
    with pytest.raises(OneApiError, match="publication lost"):
        state.consume(liveness(evaluated=3, published=2))


def queued(state):
    frames = []
    while not state._events.empty():
        frames.append(state._deliver(state._events.get_nowait()))
    return frames


def test_liveness_that_keeps_the_account_current_hands_the_runner_an_owner_cut():
    # GLYDE-477 (2 Dec 01:42:57, 02:37:27, 02:39:09): the runner's risk guard keeps its own copy
    # of the account, refreshed only by an owner cut or an order placement. Liveness kept the
    # stream's account current, so a quiet owner tripped stale_account after account_age.
    state = installed()
    queued(state)
    state.consume(liveness(evaluated=5))
    assert queued(state) == [{"channel": "mmOwner", "fills": [], "closed": [], "transfer": None}]


def test_liveness_that_does_not_cover_the_account_hands_the_runner_nothing():
    state = installed()
    queued(state)
    state.consume(liveness(evaluated=5, owner=5))
    assert queued(state) == []


def test_liveness_does_not_refresh_an_account_it_does_not_cover():
    state = installed()
    state._account = replace(state._account, received_at=time.monotonic() - 9.5)
    state.consume(liveness(evaluated=5, owner=5))  # A change past the applied cut is pending.
    state._account = replace(state._account, received_at=state._account.received_at - 1)
    with pytest.raises(OneApiError, match="stale"):
        state.check()


@pytest.mark.parametrize(
    "data",
    [
        None,
        {"evaluated": cut(1), "owner": None, "published": cut(1)},
        {"committed": cut(1), "evaluated": {"command": "x"}, "owner": None, "published": cut(1)},
    ],
)
def test_a_malformed_liveness_frame_resyncs(data):
    state = installed()
    with pytest.raises(OneApiError, match="liveness"):
        state.consume({"channel": "glydeLiveness", "data": data})


def test_the_first_liveness_frame_per_connection_is_reported_once():
    seen = []
    state = LiveStateClient(None, config(), on_liveness=seen.append)
    seed(state)
    state.consume(liveness(evaluated=3, committed=7))
    state.consume(liveness(evaluated=7))
    assert seen == [4]  # Commands the engine had committed past this owner's evaluation.


def test_run_log_records_owner_liveness(tmp_path):
    from glyde_mm.runlog import RunLog

    with RunLog(tmp_path / "logs", mode="live", strategy="pure_market_making") as log:
        log.emit("owner_liveness", committed_lag=4)
        with pytest.raises(ValueError):
            log.emit("owner_liveness", committed_lag=-1)
        text = log.path.read_text()
    assert '"event":"owner_liveness"' in text and '"committed_lag":4' in text
