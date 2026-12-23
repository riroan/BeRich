"""The dashboard's "today" change is the calendar day's P&L: measured from
the account value at midnight KST, with later deposits and withdrawals
taken out."""
from datetime import datetime

from src.web.app import day_boundary, day_start_equity


def _pt(ts: str, usd: float) -> dict:
    return {"timestamp": ts, "total_usd": usd}


NOW = datetime(2026, 12, 17, 12, 0)


def test_the_day_starts_at_midnight():
    assert day_boundary(NOW) == datetime(2026, 12, 17, 0, 0)
    assert day_boundary(datetime(2026, 12, 17, 0, 0, 1)) == datetime(2026, 12, 17, 0, 0)
    assert day_boundary(datetime(2026, 12, 16, 23, 59)) == datetime(2026, 12, 16, 0, 0)


def test_uses_last_snapshot_at_or_before_midnight():
    history = [
        _pt("2026-12-16T22:00:00", 99_000),
        _pt("2026-12-16T23:55:00", 100_000),
        _pt("2026-12-17T00:05:00", 101_000),  # after midnight: not the base
        _pt("2026-12-17T06:55:00", 105_000),
    ]
    assert day_start_equity(history, [], NOW) == 100_000


def test_last_nights_session_stays_in_today_through_the_morning():
    """With the old 07:00 start, a loss made overnight read $0 by breakfast."""
    history = [
        _pt("2026-12-16T23:55:00", 100_000),
        _pt("2026-12-17T06:55:00", 97_000),   # the regular session lost 3%
    ]
    base = day_start_equity(history, [], datetime(2026, 12, 17, 9, 0))
    assert base == 100_000
    assert 97_000 - base == -3_000


def test_a_snapshot_exactly_at_midnight_is_the_base():
    history = [
        _pt("2026-12-16T23:55:00", 100_000),
        _pt("2026-12-17T00:00:00", 100_400),
    ]
    assert day_start_equity(history, [], NOW) == 100_400


def test_a_weekend_uses_the_last_snapshot_before_it():
    # Nothing is recorded between Saturday morning and Monday
    history = [_pt("2026-12-19T06:55:00", 100_000)]
    sunday_noon = datetime(2026, 12, 20, 12, 0)
    assert day_start_equity(history, [], sunday_noon) == 100_000


def test_deposit_after_the_baseline_is_not_profit():
    history = [_pt("2026-12-16T23:55:00", 100_000)]
    flows = [
        {"timestamp": "2026-12-01T10:00:00", "amount_usd": 50_000, "flow_type": "initial"},
        {"timestamp": "2026-12-17T08:00:00", "amount_usd": 5_000, "flow_type": "deposit"},
        {"timestamp": "2026-12-10T08:00:00", "amount_usd": 9_000, "flow_type": "deposit"},
    ]
    assert day_start_equity(history, flows, NOW) == 105_000


def test_prefers_the_settlement_adjusted_value():
    history = [{"timestamp": "2026-12-16T23:55:00", "total_usd": 100_000, "adjusted_total_usd": 99_500}]
    assert day_start_equity(history, [], NOW) == 99_500


def test_none_without_a_usable_baseline():
    assert day_start_equity([], [], NOW) is None
    assert day_start_equity([_pt("2026-12-17T09:00:00", 100_000)], [], NOW) is None
    assert day_start_equity([_pt("2026-12-16T23:00:00", 0)], [], NOW) is None
    assert day_start_equity([_pt("garbage", 100_000)], [], NOW) is None
