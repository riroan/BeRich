"""A deposit is taken out of the return where its money arrived, not at the
minute it was written down."""

from datetime import datetime, timedelta

import pytest

from src.analytics.cash_flows import date_flows_by_equity
from src.web.app import DashboardState, day_start_equity, flow_adjusted_series

T0 = datetime(2026, 12, 1, 23, 0)


def _history(jump_at=20, amount=2000.0, n=120, base=10_000.0):
    return [
        {
            "timestamp": (T0 + timedelta(minutes=5 * i)).isoformat(),
            "total_usd": base + (i % 3) + (amount if i >= jump_at else 0),
            "total_krw": 0.0,
        }
        for i in range(n)
    ]


def _flow(minutes, amount=2000.0):
    return {
        "amount_usd": amount, "flow_type": "adjustment",
        "timestamp": (T0 + timedelta(minutes=minutes)).isoformat(),
    }


@pytest.mark.parametrize("amount", [2000.0, -2000.0])
@pytest.mark.parametrize("recorded", [-600, 98, 101, 160, 60 * 24 * 3])
def test_a_deposit_is_never_a_drawdown_or_a_gain(recorded, amount):
    """Recorded an hour late, a $2,000 deposit read as +20% then -16.7%."""
    state = DashboardState()
    state.equity_history = _history(amount=amount)
    state.cash_flows = [_flow(recorded, amount)]
    state.calculate_performance()
    assert state.performance.mdd < 0.1
    series, _ = flow_adjusted_series(state.equity_history, state.cash_flows)
    assert series[-1]["twr_index"] == pytest.approx(100, abs=0.1)


def test_two_equal_deposits_take_one_jump_each():
    history = _history(jump_at=20)
    for point in history[60:]:
        point["total_usd"] += 2000
    dated = date_flows_by_equity(history, [_flow(700), _flow(701)])
    assert sorted(f["timestamp"] for f in dated) == [
        history[20]["timestamp"], history[60]["timestamp"],
    ]


def test_a_flow_with_no_jump_to_match_keeps_its_time():
    flows = [_flow(160, 5000.0), _flow(160, 20.0), {**_flow(0), "flow_type": "initial"}]
    assert date_flows_by_equity(_history(), flows) == flows
    assert date_flows_by_equity([], flows) == flows


def test_yesterdays_deposit_recorded_today_is_not_todays_loss():
    history = _history(jump_at=2, n=13)                          # arrived 23:10
    noon = datetime(2026, 12, 2, 12, 0)
    recorded = {**_flow(0), "timestamp": "2026-12-02T09:00:00"}
    base = day_start_equity(history, [recorded], noon)
    assert base == pytest.approx(12_000, abs=3)
