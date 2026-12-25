"""Figures the owner reads, checked against answers worked out by hand."""

import asyncio
from datetime import datetime, timedelta
from decimal import Decimal
from types import SimpleNamespace
from unittest.mock import AsyncMock

import pytest
from fastapi.testclient import TestClient

from src.analytics.cash_flows import date_flows_by_equity
from src.analytics.statistics import TradeStatistics
from src.bot.daily_briefing import collect_briefing
from src.bot.dashboard_sync import DashboardSyncMixin
from src.core.types import Fill, Market, OrderSide
from src.data.models import DailyCloseRSIModel, EquitySnapshot
from src.data.storage import Storage
from src.web import app as web_app
from src.web.app import DashboardState, aggregate_by_sector


def _site(tmp_path, monkeypatch, rows):
    db_url = f"sqlite+aiosqlite:///{tmp_path / 'fig.db'}"

    async def seed():
        storage = Storage(db_url)
        await storage.initialize()
        async with storage.async_session() as session:
            session.add_all(rows)
            await session.commit()
        await storage.close()

    asyncio.run(seed())
    state = DashboardState()
    state.db_url = db_url
    monkeypatch.setattr(web_app, "MOCK_MODE", True)
    monkeypatch.setattr(web_app, "dashboard_state", state)
    monkeypatch.setattr(web_app, "_fills_cache", {})
    web_app._equity_cache.clear()
    return TestClient(web_app.create_app()), state


def _snapshot(when, usd):
    return EquitySnapshot(
        timestamp=when, total_krw=0, total_usd=usd, cash_krw=0, cash_usd=0,
        position_value_krw=0, position_value_usd=0, adjusted_total_usd=usd,
        settlement_adjustment_usd=0,
    )


def test_today_change_is_against_the_last_close_not_the_last_tick(tmp_path, monkeypatch):
    today = datetime.now().date()
    client, state = _site(tmp_path, monkeypatch, [
        DailyCloseRSIModel(symbol="AAPL", day=today - timedelta(days=3), close=90, rsi=40),
        DailyCloseRSIModel(symbol="AAPL", day=today - timedelta(days=1), close=100, rsi=45),
        DailyCloseRSIModel(symbol="AAPL", day=today, close=110, rsi=50),
    ])
    state.rsi_prices["AAPL"] = {"price": 110.11, "market": "NASDAQ"}
    page = client.get("/symbol/AAPL").text
    assert page.count("+10.11%") == 2       # phone and desktop


def test_drawdown_and_return_cover_the_whole_account(tmp_path, monkeypatch):
    """70k in March, 150k in April: a 30% drawdown, older than 90 days."""
    now = datetime.now()
    rows = [
        _snapshot(now - timedelta(days=days), usd)
        for days, usd in ((300, 100_000), (270, 70_000), (240, 150_000), (1, 147_000))
    ]
    client, _ = _site(tmp_path, monkeypatch, rows)
    drawdown = client.get("/api/analytics/drawdown").json()
    assert "30.0" in str(drawdown)
    days = client.get("/api/equity-history?daily=true").json()["data"]
    assert len(days) == 4


def test_a_holding_without_a_strategy_is_still_in_a_sector():
    rows = aggregate_by_sector(
        symbols=[
            {"symbol": "AAPL", "max_weight": 20.0, "sector": "정보기술"},
            {"symbol": "ORPH", "max_weight": 0.0, "sector": None},
        ],
        positions=[
            {"symbol": "AAPL", "quantity": 1, "current_price": 60.0},
            {"symbol": "ORPH", "quantity": 1, "current_price": 40.0},
        ],
        fills=[], total_value=100.0,
    )
    assert sum(r["actual_pct"] for r in rows) == pytest.approx(100.0)


def test_a_deposit_goes_to_its_own_jump_not_to_a_closer_amount():
    t0 = datetime(2026, 12, 1, 23, 0)
    values = [100_000, 101_980, 101_980, 104_130]
    times = [t0, t0 + timedelta(hours=1), t0 + timedelta(days=2),
             t0 + timedelta(days=2, minutes=5)]
    history = [
        {"timestamp": t.isoformat(), "total_usd": v, "total_krw": 0.0}
        for t, v in zip(times, values)
    ]
    flow = {
        "amount_usd": 2000.0, "flow_type": "adjustment",
        "timestamp": (times[3] + timedelta(minutes=1)).isoformat(),
    }
    assert date_flows_by_equity(history, [flow])[0]["timestamp"] == times[3].isoformat()


def _briefing(points, now):
    storage = SimpleNamespace(
        get_fills=AsyncMock(return_value=[]),
        get_cash_flows=AsyncMock(return_value=[]),
        get_equity_history=AsyncMock(return_value=[
            {"timestamp": t.isoformat(), "total_usd": v, "total_krw": 0.0}
            for t, v in points
        ]),
    )
    return asyncio.run(collect_briefing(storage, None, None, now))


def test_the_briefing_starts_where_the_last_one_ended():
    """Monday's gap down happens before Monday's first snapshot."""
    tuesday = datetime(2026, 12, 15, 7, 0)
    b = _briefing([
        (datetime(2026, 12, 12, 6, 55), 100_000.0),
        (datetime(2026, 12, 14, 10, 0), 97_000.0),
        (datetime(2026, 12, 15, 6, 55), 98_000.0),
    ], tuesday)
    assert (b.equity_start, b.equity_end) == (100_000.0, 98_000.0)


def test_a_balance_of_zero_is_not_a_loss_of_everything():
    now = datetime(2026, 12, 15, 7, 0)
    b = _briefing([
        (now - timedelta(hours=12), 100_000.0), (now - timedelta(minutes=5), 0.0),
    ], now)
    assert b.equity_end == 100_000.0

    bot = DashboardSyncMixin()
    bot.dashboard = DashboardState()
    bot.storage = SimpleNamespace(save_equity_snapshot=AsyncMock())
    bot._equity_save_seconds, bot._equity_saved_at = 300.0, None
    asyncio.run(bot._save_equity_snapshot())
    bot.storage.save_equity_snapshot.assert_not_awaited()
    bot.dashboard.balance_usd = Decimal("5")
    asyncio.run(bot._save_equity_snapshot())
    bot.storage.save_equity_snapshot.assert_awaited_once()


def test_a_sale_at_cost_stays_a_sale(tmp_path):
    async def run():
        storage = Storage(f"sqlite+aiosqlite:///{tmp_path / 'z.db'}")
        await storage.initialize()
        await storage.save_fill(Fill(
            order_id="1", symbol="AAPL", market=Market.NASDAQ, side=OrderSide.SELL,
            quantity=1, price=Decimal("100"), commission=Decimal("0"),
            timestamp=datetime.now(), pnl=Decimal("0"), rsi=0.0, reason="stop_loss",
        ))
        fills = await storage.get_all_fills()
        await storage.close()
        return fills

    fill = asyncio.run(run())[0]
    pnl = fill["pnl"] if isinstance(fill, dict) else fill.pnl
    assert pnl is not None and float(pnl) == 0


def test_no_trades_in_30_days_is_not_a_win_rate_of_zero():
    old = (datetime.now() - timedelta(days=60)).isoformat()
    calc = TradeStatistics([])
    assert calc._calculate_recent_win_rate(
        [{"pnl": 5, "timestamp": old}], 30,
    ) is None
