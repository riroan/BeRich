"""Sharpe ratio comes from daily returns, not snapshot-to-snapshot ones."""

import math
from datetime import datetime, timedelta

import pytest

from src.web.app import DashboardState, daily_sharpe


def _series(daily_closes, per_day=1, start=datetime(2026, 1, 5, 9, 0)):
    """per_day snapshots a day; the last one of each day is its close."""
    out = []
    previous = daily_closes[0]
    for i, close in enumerate(daily_closes):
        for k in range(per_day):
            value = previous + (close - previous) * (k + 1) / per_day
            out.append({
                "timestamp": (start + timedelta(days=i, minutes=k)).isoformat(),
                "twr_index": value,
                "total_usd": value * 10,
            })
        previous = close
    return out


CLOSES = [100, 101, 100.5, 102, 101.2, 103, 102.1, 104, 103.5, 105]


def test_matches_the_textbook_formula():
    returns = [b / a - 1 for a, b in zip(CLOSES, CLOSES[1:])]
    mean = sum(returns) / len(returns)
    std = math.sqrt(sum((r - mean) ** 2 for r in returns) / (len(returns) - 1))
    expected = mean / std * math.sqrt(len(returns) / (9 / 365.25))

    ratio, days = daily_sharpe(_series(CLOSES))

    assert days == 9
    assert ratio == pytest.approx(expected)


def test_snapshot_frequency_does_not_change_it():
    """The old figure grew with the number of snapshots in a day."""
    once, _ = daily_sharpe(_series(CLOSES, per_day=1))
    often, _ = daily_sharpe(_series(CLOSES, per_day=300))
    assert often == pytest.approx(once)


def test_too_few_days_gives_no_ratio():
    ratio, days = daily_sharpe(_series(CLOSES[:4]))
    assert ratio is None
    assert days == 3


def test_a_flat_account_gives_no_ratio():
    ratio, _ = daily_sharpe(_series([100] * 10))
    assert ratio is None


def test_performance_reports_the_days_behind_the_ratio():
    state = DashboardState()
    state.equity_history = [
        {"timestamp": p["timestamp"], "total_usd": p["total_usd"],
         "total_krw": 0.0, "adjusted_total_usd": p["total_usd"]}
        for p in _series(CLOSES, per_day=3)
    ]
    state.calculate_performance()
    assert state.performance.sharpe_days == 9
    assert state.performance.sharpe_ratio != 0


def test_daily_extremes_name_the_best_and_worst_days():
    from src.web.app import daily_extremes

    stats = daily_extremes(_series(CLOSES))

    returns = [b / a - 1 for a, b in zip(CLOSES, CLOSES[1:])]
    assert stats["best_pct"] == pytest.approx(max(returns) * 100)
    assert stats["worst_pct"] == pytest.approx(min(returns) * 100)
    # day 0 is 2026-01-05; a return belongs to the day it ends on
    best_at = datetime(2026, 1, 5) + timedelta(days=returns.index(max(returns)) + 1)
    assert stats["best_day"] == best_at.date().isoformat()
    assert stats["up_days"] + stats["down_days"] == 9
    assert stats["up_days"] == sum(1 for r in returns if r > 0)


def test_closed_days_count_as_neither_up_nor_down():
    from src.web.app import daily_extremes

    stats = daily_extremes(_series([100, 101, 101, 101, 102, 101, 103]))

    assert (stats["up_days"], stats["down_days"]) == (3, 1)


def test_daily_extremes_need_enough_days():
    from src.web.app import daily_extremes

    assert daily_extremes(_series(CLOSES[:4])) is None
