"""The dashboard's "today" change is measured from the account value at the
07:00 KST rollover, with later deposits and withdrawals taken out."""
from datetime import datetime

from src.web.app import day_start_equity


def _pt(ts: str, usd: float) -> dict:
    return {"timestamp": ts, "total_usd": usd}


NOW = datetime(2026, 12, 17, 12, 0)


def test_uses_last_snapshot_at_or_before_todays_rollover():
    history = [
        _pt("2026-12-16T23:40:00", 100_000),
        _pt("2026-12-17T06:55:00", 101_000),
        _pt("2026-12-17T09:00:00", 105_000),  # after the rollover: not the base
    ]
    assert day_start_equity(history, [], NOW) == 101_000


def test_before_seven_the_day_started_yesterday():
    history = [
        _pt("2026-12-16T06:50:00", 100_000),
        _pt("2026-12-17T01:00:00", 103_000),
    ]
    assert day_start_equity(history, [], datetime(2026, 12, 17, 2, 0)) == 100_000


def test_deposit_after_the_baseline_is_not_profit():
    history = [_pt("2026-12-17T06:55:00", 100_000)]
    flows = [
        {"timestamp": "2026-12-01T10:00:00", "amount_usd": 50_000, "flow_type": "initial"},
        {"timestamp": "2026-12-17T08:00:00", "amount_usd": 5_000, "flow_type": "deposit"},
        {"timestamp": "2026-12-10T08:00:00", "amount_usd": 9_000, "flow_type": "deposit"},
    ]
    assert day_start_equity(history, flows, NOW) == 105_000


def test_prefers_the_settlement_adjusted_value():
    history = [{"timestamp": "2026-12-17T06:55:00", "total_usd": 100_000, "adjusted_total_usd": 99_500}]
    assert day_start_equity(history, [], NOW) == 99_500


def test_none_without_a_usable_baseline():
    assert day_start_equity([], [], NOW) is None
    assert day_start_equity([_pt("2026-12-17T09:00:00", 100_000)], [], NOW) is None
    assert day_start_equity([_pt("2026-12-17T06:00:00", 0)], [], NOW) is None
    assert day_start_equity([_pt("garbage", 100_000)], [], NOW) is None
