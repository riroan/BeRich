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


def test_switching_a_symbol_shows_without_a_page_load(client):
    client.get("/")
    config = client.get("/api/strategies").json()["strategies"][0]["id"]
    for on in (True, False):
        answer = client.post(
            f"/api/symbols/{config}/toggle", params={"symbol": "KORU", "enabled": on},
        )
        assert answer.status_code == 200
        assert ("KORU" in web_app.dashboard_state.traded_symbols) is on


def test_portfolio_adds_up_what_the_stops_leave_at_stake():
    from src.web.app import PositionInfo, risk_to_stops

    def held(symbol, price, stop, **kw):
        return PositionInfo(
            symbol=symbol, market="NASDAQ", quantity=10, avg_price=100,
            current_price=price, pnl=0, pnl_pct=price - 100,
            stop_price=stop, stop_loss_pct=-10, **kw,
        )

    risk = risk_to_stops([
        held("UP", 120, 90),            # 300 down to its stop
        held("PAST", 85, 90),           # sells where it is
        held("BARE", 100, None).model_copy(update={"stop_loss_pct": web_app.NO_STOP_PCT}),
    ])
    assert risk == {"loss": 300.0, "without": ["BARE"]}


def test_portfolio_page_names_holdings_without_a_stop(client):
    page = client.get("/portfolio").text
    assert "If every stop is hit" in page
    hero = page[page.index("No stop loss"):page.index("</dl>")]
    assert "KORU" in hero and "BYHAND" in hero and "AAPL" not in hero


def test_a_symbol_held_back_says_so(client):
    """No stop loss goes out while a jump may be a split."""
    assert "On hold" not in client.get("/").text + client.get("/symbol/AAPL").text
    web_app.dashboard_state.on_hold.update({"AAPL", "KORU"})
    page = client.get("/").text
    assert page.count(">On hold<") == 1             # KORU is not traded at all
    assert "On hold: the price jumped" in client.get("/symbol/AAPL").text
    assert "On hold" not in client.get("/symbol/KORU").text
    live = {p["symbol"]: p["on_hold"] for p in web_app._planned_positions()}
    assert live["AAPL"]
    web_app.dashboard_state.on_hold.clear()
    assert not any(p["on_hold"] for p in web_app._planned_positions())


def test_a_rung_no_day_can_reach_is_shown_as_rsi(client, monkeypatch):
    """RSI 67 to 30 in one day came out as "Next buy $2.35, -96%"."""
    def next_buy(price):
        monkeypatch.setattr(DashboardState, "price_at_rsi", lambda self, s, rsi: price)
        page = client.get("/symbol/AAPL").text
        return re.sub(r"<[^>]+>|\s+", " ", page[page.index("Next Buy"):][:900])

    assert "$70.00" in next_buy(70.0) and "-12.5%" in next_buy(70.0)
    far = next_buy(3.0)
    assert "$3.00" not in far and "RSI ≤" in far and "Out of a day's reach" in far
