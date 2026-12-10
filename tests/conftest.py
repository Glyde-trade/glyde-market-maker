import pytest

from glyde_mm import client


@pytest.fixture(autouse=True)
def unpaced_order_entries(request, monkeypatch):
    """Offline venues admit everything; tests marked ``paced`` keep Glyde's entry buckets."""
    if request.node.get_closest_marker("paced") is None:
        monkeypatch.setattr(client, "ORDER_ENTRY_RATES", {})


@pytest.fixture(autouse=True)
def mid_hour_wall_clock(request, monkeypatch):
    """Pin wall time to :30 past the hour so the default funding-cut guard (:59:50-:00:05) never
    turns a test flaky; tests of the guard set wall_time themselves."""
    import glyde_mm.strategies.pure_market_making as pmm

    monkeypatch.setattr(pmm, "wall_time", lambda: 1_700_001_800.0)
