"""The account beside the S&P 500 over the same days."""

import asyncio
from datetime import date, datetime, timedelta
from decimal import Decimal

import pytest
from fastapi.testclient import TestClient

from src.analytics import benchmark
from src.analytics.benchmark import benchmark_closes, compare, index_by_us_day
from src.web import app as web_app


def test_a_korean_morning_belongs_to_the_us_day_before():
    series = [
        {"timestamp": "2026-12-22T23:55:00", "twr_index": 100.0},   # 09:55 in New York
        {"timestamp": "2026-12-23T05:59:00", "twr_index": 101.0},   # just before the close
        {"timestamp": "2026-12-23T07:00:00", "twr_index": 102.0},   # the 23rd has begun
        {"timestamp": "2026-12-23T08:00:00", "twr_index": 0},       # not a value
    ]
    assert index_by_us_day(series) == {date(2026, 12, 22): 101.0, date(2026, 12, 23): 102.0}


def test_both_sides_cover_the_same_days():
    days = [date(2026, 9, 1) + timedelta(days=i) for i in range(116)]      # to 25 Dec
    account = {d: 100.0 + i for i, d in enumerate(days)}
    # No weekend closes, and the last session is the 24th
    market = {
        d: 500.0 + 2 * i for i, d in enumerate(days)
        if d.weekday() < 5 and d <= date(2026, 12, 24)
    }
    rows = {r["label"]: r for r in compare(account, market)}
    assert list(rows) == ["1 month", "3 months", "All"]     # the year began before the record
    month = rows["1 month"]
    assert (month["from"], month["to"]) == ("2026-11-24", "2026-12-24")
    assert month["account"] == pytest.approx((214 / 184 - 1) * 100)
    assert month["market"] == pytest.approx((728 / 668 - 1) * 100)
    assert month["diff"] == pytest.approx(month["account"] - month["market"])
    assert rows["All"]["account"] == pytest.approx(114)


def test_nothing_to_compare():
    assert compare({}, {date(2026, 1, 2): 1.0}) == []
    assert compare({date(2026, 1, 1): 1.0, date(2026, 1, 2): 1.0}, {}) == []


def test_a_failed_fetch_keeps_the_last_answer(monkeypatch):
    start = date(2026, 9, 1)
    answers = [{start: 500.0}, {}, {start: 501.0}]
    monkeypatch.setattr(benchmark, "_cache", {})
    monkeypatch.setattr(benchmark, "_fetching", {})
    monkeypatch.setattr(benchmark, "_fetch", lambda s: answers.pop(0))

    async def ask():
        first = await asyncio.gather(benchmark_closes(start), benchmark_closes(start))
        assert first == [{start: 500.0}] * 2 and len(answers) == 2      # asked once
        benchmark._cache[start] = (benchmark._cache[start][0] - benchmark.TTL, first[0])
        assert await benchmark_closes(start) == {start: 500.0}          # Yahoo is down
        assert len(answers) == 1
        assert await benchmark_closes(start) == {start: 500.0}          # not asked at once
        assert len(answers) == 1

    asyncio.run(ask())


@pytest.mark.parametrize("closes, reason", [(True, None), (False, "market")])
def test_the_endpoint_says_why_there_is_nothing(closes, reason, monkeypatch, tmp_path):
    state = web_app.DashboardState()
    now = datetime.now().replace(hour=12)
    state.equity_history = [
        {"timestamp": (now - timedelta(days=9 - i)).isoformat(), "total_usd": 1000.0 + i,
         "adjusted_total_usd": 1000.0 + i}
        for i in range(9)
    ]
    state.balance_usd = Decimal("1000")
    monkeypatch.setattr(web_app, "MOCK_MODE", True)
    monkeypatch.setattr(web_app, "dashboard_state", state)
    monkeypatch.setattr(benchmark, "_cache", {})
    monkeypatch.setattr(benchmark, "_fetching", {})
    monkeypatch.setattr(benchmark, "_fetch", lambda start: {
        start + timedelta(days=i): 500.0 for i in range(-3, 12)
    } if closes else {})
    got = TestClient(web_app.create_app()).get("/api/benchmark").json()
    assert got["reason"] == reason
    if closes:
        [row] = got["rows"]
        assert row["label"] == "All" and row["market"] == 0
        assert row["account"] == pytest.approx(0.8)
