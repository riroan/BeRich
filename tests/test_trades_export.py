"""The trades as a file: what a spreadsheet or a tax return needs."""

import csv
import io
from datetime import date, datetime

from src.analytics.export import trades_csv
from src.web import app as web_app
from tests.test_untraded_holdings import client  # noqa: F401


def _rows(text):
    assert text.startswith("\ufeff")
    return list(csv.DictReader(io.StringIO(text[1:])))


def test_every_fill_oldest_first_with_its_settlement_day():
    fills = [
        {"timestamp": datetime(2026, 12, 31, 23, 40).isoformat(), "symbol": "AAPL",
         "market": "nasdaq", "side": "sell", "quantity": 3, "price": 200.5, "pnl": 12.345,
         "reason": "stop_loss", "order_id": "0012"},
        {"timestamp": datetime(2026, 12, 30, 5, 0).isoformat(), "symbol": "005930",
         "market": "krx", "side": "buy", "quantity": 1, "price": 70000.0, "pnl": None,
         "reason": None, "order_id": "=1+1"},
    ]
    bought, sold = _rows(trades_csv(fills))
    assert (bought["Side"], bought["Currency"], bought["Settles"]) == ("BUY", "KRW", "")
    assert bought["Realized P&L"] == "" and bought["Order"] == "'=1+1"
    assert (sold["Quantity"], sold["Price"], sold["Amount"]) == ("3", "200.5", "601.50")
    # New Year's Day is a holiday, the 2nd a Saturday: next year's income
    assert date.fromisoformat(sold["Settles"]) == date(2027, 1, 4)
    assert _rows(trades_csv([])) == []


def test_the_file_is_for_the_owner_only(client, monkeypatch):  # noqa: F811
    answer = client.get("/trades.csv")
    assert answer.status_code == 200
    assert "attachment" in answer.headers["content-disposition"]
    assert "no-store" in answer.headers["cache-control"]
    monkeypatch.setattr(web_app, "verify_session", lambda request: False)
    refused = client.get("/trades.csv", follow_redirects=False)
    assert refused.status_code == 302 and refused.headers["location"] == "/login"
