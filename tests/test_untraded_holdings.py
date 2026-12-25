"""Shares held of a symbol no running strategy trades.

Switched off on the Symbols page, a held symbol kept its old stop line on
every page ("Past stop", Near Stop Loss) while nothing would sell it.
"""

import asyncio
import re
from datetime import datetime
from decimal import Decimal

import pytest
from fastapi.testclient import TestClient

from src.data.storage import Storage
from src.web import app as web_app
from src.web.app import DashboardState

STOP = {"stop_loss_levels": [[-10, 1.0]]}


@pytest.fixture
def client(tmp_path, monkeypatch):
    db_url = f"sqlite+aiosqlite:///{tmp_path / 'held.db'}"

    async def seed():
        storage = Storage(db_url)
        await storage.initialize()
        await storage.create_strategy_config(
            name="RSI", class_path="src.strategy.builtin.rsi_mean_reversion.RSIMeanReversionStrategy",
            market="nasdaq",
            symbols=[{"symbol": "AAPL"}, {"symbol": "KORU", "enabled": False}],
            params=STOP, enabled=True,
        )
        records = [
            {
                "symbol": symbol, "market": "nasdaq", "quantity": 5,
                "avg_price": 100.0, "current_price": 80.0,
                "pnl": -100.0, "pnl_pct": -20.0,
            }
            for symbol in ("AAPL", "KORU", "BYHAND")
        ]
        await storage.close()
        return records

    records = asyncio.run(seed())

    async def current(self):
        return records

    monkeypatch.setattr(Storage, "get_current_positions", current)
    state = DashboardState()
    state.db_url = db_url
    state.balance_usd = Decimal("5000")
    state.last_update = datetime.now()
    monkeypatch.setattr(web_app, "MOCK_MODE", True)
    monkeypatch.setattr(web_app, "dashboard_state", state)
    return TestClient(web_app.create_app())


def test_no_stop_is_shown_for_shares_nobody_trades(client):
    page = client.get("/").text
    risk = page[page.index('id="risk-list"'):page.index('id="positions-table"')]
    assert "AAPL" in risk
    assert "KORU" not in risk and "BYHAND" not in risk
    rows = dict(re.findall(
        r'data-symbol="(\w+)" data-pnl.*?<td data-label="Symbol"(.*?)</td>', page, re.S,
    ))
    assert "Not traded" not in rows["AAPL"]
    assert "Not traded" in rows["KORU"]
    assert "Not traded" in rows["BYHAND"]


def test_symbol_page_says_the_bot_leaves_it_alone(client):
    off = client.get("/symbol/KORU").text
    assert "Not traded: the bot will not sell" in off
    assert "Past stop" not in off
    on = client.get("/symbol/AAPL").text
    assert "Not traded" not in on
    assert "Past stop" in on


def test_switches_know_what_is_held(client):
    symbols = client.get("/symbols").text
    assert re.search(r'data-symbol="AAPL"[^>]*data-held="5"', symbols)
    settings = client.get("/settings").text
    # KORU is off already: switching the strategy off changes nothing for it
    assert 'STRATEGY_HELD = { "RSI": ["AAPL"], }' in settings
    assert 'STRATEGY_BACKTEST = { "RSI": "rsi", }' in settings
