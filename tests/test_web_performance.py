"""Tests for dashboard performance metric rendering."""

import asyncio
import re
from datetime import date, datetime, timedelta
from decimal import Decimal
from pathlib import Path

import pytest
from fastapi.testclient import TestClient

from src.core.types import Fill, Market, OrderSide
from src.data.storage import Storage
from src.web import app as web_app
from src.web.app import DashboardState


def _winning_sell_fills():
    return [
        {"side": "SELL", "pnl": 5.08},
        {"side": "SELL", "pnl": 6.27},
        {"side": "SELL", "pnl": 6.16},
        {"side": "SELL", "pnl": 29.26},
        {"side": "SELL", "pnl": 35.86},
        {"side": "BUY", "pnl": None},
    ]


def test_profit_factor_is_unbounded_when_no_losing_sells():
    state = DashboardState()
    state.fills = _winning_sell_fills()

    state.calculate_performance()

    assert state.performance.total_pnl == pytest.approx(82.63)
    assert state.performance.total_trades == 5
    assert state.performance.winning_trades == 5
    assert state.performance.losing_trades == 0
    assert state.performance.profit_factor is None


def test_performance_page_displays_infinity_for_no_losing_sells():
    original_mock_mode = web_app.MOCK_MODE
    original_dashboard_state = web_app.dashboard_state
    web_app.MOCK_MODE = True
    web_app.dashboard_state = DashboardState()
    web_app.dashboard_state.fills = _winning_sell_fills()

    try:
        # Trade statistics live on Analytics; Performance is account-level
        response = TestClient(web_app.create_app()).get("/analytics")
    finally:
        web_app.MOCK_MODE = original_mock_mode
        web_app.dashboard_state = original_dashboard_state

    assert response.status_code == 200
    assert "$82.63" in response.text
    assert "&infin;" in response.text


def test_performance_prefers_adjusted_equity_history():
    state = DashboardState()
    state.equity_history = [
        {
            "timestamp": "2026-06-01T00:00:00",
            "total_usd": 1000,
            "adjusted_total_usd": 1000,
        },
        {
            "timestamp": "2026-06-02T00:00:00",
            "total_usd": 900,
            "adjusted_total_usd": 1200,
        },
    ]
    state.cash_flows = [
        {
            "timestamp": "2026-06-01T00:00:00",
            "amount_usd": 1000.0,
            "flow_type": "initial",
        },
    ]

    state.calculate_performance()

    # +20% off adjusted_total_usd; total_usd would have said -10%
    assert state.performance.total_return_pct == pytest.approx(20.0)
    assert state.performance.total_return_usd == pytest.approx(200.0)
    assert state.performance.mdd == pytest.approx(0.0)


def test_deposit_flow_does_not_count_as_return():
    state = DashboardState()
    state.equity_history = [
        {"timestamp": "2026-06-01T00:00:00", "total_usd": 1000},
        {"timestamp": "2026-06-02T00:00:00", "total_usd": 1100},
        # $1000 deposited between here and the next snapshot
        {"timestamp": "2026-06-03T00:00:00", "total_usd": 2100},
        {"timestamp": "2026-06-04T00:00:00", "total_usd": 2310},
    ]
    state.cash_flows = [
        {
            "timestamp": "2026-06-01T00:00:00",
            "amount_usd": 1000.0,
            "flow_type": "initial",
        },
        {
            "timestamp": "2026-06-02T12:00:00",
            "amount_usd": 1000.0,
            "flow_type": "adjustment",
        },
    ]

    state.calculate_performance()

    # $2000 in, worth $2310: +$310 on principal. The deposit raises the
    # denominator instead of counting as gain (naive first-vs-last math
    # against the opening $1000 would report +131%).
    assert state.performance.total_return_usd == pytest.approx(310.0)
    assert state.performance.total_return_pct == pytest.approx(15.5)
    assert state.performance.mdd == pytest.approx(0.0)


def test_withdrawal_flow_does_not_count_as_loss():
    state = DashboardState()
    state.equity_history = [
        {"timestamp": "2026-06-01T00:00:00", "total_usd": 1000},
        {"timestamp": "2026-06-02T00:00:00", "total_usd": 500},
    ]
    state.cash_flows = [
        {
            "timestamp": "2026-06-01T00:00:00",
            "amount_usd": 1000.0,
            "flow_type": "initial",
        },
        {
            "timestamp": "2026-06-01T12:00:00",
            "amount_usd": -500.0,
            "flow_type": "adjustment",
        },
    ]

    state.calculate_performance()

    # $500 left in, worth $500: flat. The withdrawal lowers the denominator
    # rather than reading as a -50% loss.
    assert state.performance.total_return_pct == pytest.approx(0.0)
    assert state.performance.total_return_usd == pytest.approx(0.0)
    assert state.performance.mdd == pytest.approx(0.0)


def test_initial_principal_registration_does_not_change_metrics():
    state = DashboardState()
    state.equity_history = [
        {"timestamp": "2026-06-01T00:00:00", "total_usd": 1000},
        {"timestamp": "2026-06-02T00:00:00", "total_usd": 1100},
    ]
    state.cash_flows = [
        {
            "timestamp": "2026-06-01T12:00:00",
            "amount_usd": 1000.0,
            "flow_type": "initial",
        },
    ]

    state.calculate_performance()

    assert state.performance.total_return_pct == pytest.approx(10.0)


def test_principal_api_records_delta_ledger(tmp_path):
    db_url = f"sqlite+aiosqlite:///{tmp_path / 'flows.db'}"

    async def init_db():
        storage = Storage(db_url)
        await storage.initialize()
        await storage.close()

    asyncio.run(init_db())
    original_mock_mode = web_app.MOCK_MODE
    original_dashboard_state = web_app.dashboard_state
    web_app.MOCK_MODE = True
    web_app.dashboard_state = DashboardState()
    web_app.dashboard_state.db_url = db_url

    try:
        client = TestClient(web_app.create_app())
        first = client.post("/api/principal", json={"principal_usd": 1000})
        second = client.post("/api/principal", json={"principal_usd": 1500})
        current = client.get("/api/principal")
    finally:
        web_app.MOCK_MODE = original_mock_mode
        web_app.dashboard_state = original_dashboard_state

    assert first.status_code == 200
    assert first.json()["principal_usd"] == pytest.approx(1000.0)
    assert second.json()["principal_usd"] == pytest.approx(1500.0)

    flows = current.json()["flows"]
    assert current.json()["principal_usd"] == pytest.approx(1500.0)
    assert [f["flow_type"] for f in flows] == ["initial", "adjustment"]
    assert flows[1]["amount_usd"] == pytest.approx(500.0)


def test_principal_backfill_dates_the_flow_when_the_money_moved(tmp_path):
    db_url = f"sqlite+aiosqlite:///{tmp_path / 'backfill.db'}"

    async def init_db():
        storage = Storage(db_url)
        await storage.initialize()
        await storage.close()

    asyncio.run(init_db())
    original_mock_mode = web_app.MOCK_MODE
    original_dashboard_state = web_app.dashboard_state
    web_app.MOCK_MODE = True
    web_app.dashboard_state = DashboardState()
    web_app.dashboard_state.db_url = db_url

    try:
        client = TestClient(web_app.create_app())
        client.post(
            "/api/principal",
            json={"principal_usd": 1000, "occurred_on": "2026-06-01"},
        )
        # A deposit that arrived in June but is only being entered now.
        client.post(
            "/api/principal",
            json={"principal_usd": 1500, "occurred_on": "2026-06-04"},
        )
        undated = client.post("/api/principal", json={"principal_usd": 1600})
        future = client.post(
            "/api/principal",
            json={"principal_usd": 9999, "occurred_on": "2099-01-01"},
        )
        current = client.get("/api/principal")
    finally:
        web_app.MOCK_MODE = original_mock_mode
        web_app.dashboard_state = original_dashboard_state

    assert undated.status_code == 200
    assert future.status_code == 400

    flows = current.json()["flows"]
    assert current.json()["principal_usd"] == pytest.approx(1600.0)
    # Backfilled flows carry the date the money moved, not the entry time.
    assert flows[0]["timestamp"].startswith("2026-06-01")
    assert flows[1]["timestamp"].startswith("2026-06-04")
    assert flows[1]["amount_usd"] == pytest.approx(500.0)
    # Omitting the date still means "now", so the common case is unchanged.
    assert flows[2]["timestamp"].startswith(date.today().isoformat())


def test_performance_page_computes_metrics_from_db_equity(tmp_path):
    db_url = f"sqlite+aiosqlite:///{tmp_path / 'equity.db'}"
    # Recent days, not fixed dates: the page reads the last 90 days, and
    # hard-coded July dates silently fell out of that window.
    d0 = (datetime.now() - timedelta(days=3)).replace(
        hour=10, minute=0, second=0, microsecond=0,
    )
    d1, d2 = d0 + timedelta(days=1), d0 + timedelta(days=2)
    deposit_at = d1.replace(hour=15)

    async def seed_db():
        from sqlalchemy import select
        from src.data.models import EquitySnapshot

        storage = Storage(db_url)
        await storage.initialize()
        rows = [
            (d0, "1000"),
            (d1, "1100"),
            (d2, "2100"),
        ]
        for _, usd in rows:
            await storage.save_equity_snapshot(
                total_krw=Decimal("0"), total_usd=Decimal(usd),
                cash_krw=Decimal("0"), cash_usd=Decimal(usd),
                position_value_krw=Decimal("0"),
                position_value_usd=Decimal("0"),
            )
        async with storage.async_session() as session:
            snaps = (await session.execute(
                select(EquitySnapshot).order_by(EquitySnapshot.id)
            )).scalars().all()
            for snap, (ts, _) in zip(snaps, rows):
                snap.timestamp = ts
            await session.commit()
        await storage.save_cash_flow(
            Decimal("1000"), flow_type="initial",
            timestamp=d0.replace(hour=9),
        )
        # $1000 deposited before the 2100 snapshot
        await storage.save_cash_flow(
            Decimal("1000"), flow_type="adjustment",
            timestamp=deposit_at,
        )
        await storage.close()

    asyncio.run(seed_db())
    original_mock_mode = web_app.MOCK_MODE
    original_dashboard_state = web_app.dashboard_state
    web_app.MOCK_MODE = True
    web_app.dashboard_state = DashboardState()
    web_app.dashboard_state.db_url = db_url

    try:
        response = TestClient(web_app.create_app()).get("/performance")
    finally:
        web_app.MOCK_MODE = original_mock_mode
        web_app.dashboard_state = original_dashboard_state

    assert response.status_code == 200
    # $2000 in, worth $2100 — not the naive +110% off the opening $1000
    assert "+5.00%" in response.text
    # The equity chart's principal line steps from the ledger it's handed
    assert re.search(
        r'"flow_type": "adjustment", "id": \d+, '
        rf'"timestamp": "{re.escape(deposit_at.isoformat())}"',
        response.text,
    )


def test_performance_page_loads_fills_from_db(tmp_path):
    db_url = f"sqlite+aiosqlite:///{tmp_path / 'fills.db'}"

    async def seed_db():
        storage = Storage(db_url)
        await storage.initialize()
        for idx, pnl in enumerate([5.08, 6.27, 6.16, 29.26, 35.86], start=1):
            await storage.save_fill(
                Fill(
                    order_id=f"sell-{idx}",
                    symbol="AAPL",
                    market=Market.NASDAQ,
                    side=OrderSide.SELL,
                    quantity=1,
                    price=Decimal("100"),
                    commission=Decimal("0"),
                    pnl=Decimal(str(pnl)),
                    timestamp=datetime(2026, 6, idx, 9, 30),
                )
            )
        await storage.save_fill(
            Fill(
                order_id="buy-1",
                symbol="AAPL",
                market=Market.NASDAQ,
                side=OrderSide.BUY,
                quantity=1,
                price=Decimal("95"),
                commission=Decimal("0"),
                pnl=None,
                timestamp=datetime(2026, 5, 31, 9, 30),
            )
        )
        await storage.close()

    asyncio.run(seed_db())
    original_mock_mode = web_app.MOCK_MODE
    original_dashboard_state = web_app.dashboard_state
    web_app.MOCK_MODE = True
    web_app.dashboard_state = DashboardState()
    web_app.dashboard_state.db_url = db_url

    try:
        client = TestClient(web_app.create_app())
        response = client.get("/analytics")
        trade_logs_response = client.get("/api/trade-logs")
    finally:
        web_app.MOCK_MODE = original_mock_mode
        web_app.dashboard_state = original_dashboard_state

    assert response.status_code == 200
    assert "$82.63" in response.text
    assert "&infin;" in response.text
    assert trade_logs_response.status_code == 200
    assert trade_logs_response.json()[0]["symbol"] == "AAPL"


def test_equity_chart_plots_raw_balance_not_deposit_adjusted():
    """The Equity Curve chart must agree with the BALANCE stat above it.

    deposit_adjusted_usd strips registered deposits out by their recorded
    date, which isn't reliably when the money arrived (the same flaw Total
    Return moved off of in 1712678) — so preferring it here pinned the
    curve's latest point below BALANCE by the size of every deposit ever
    registered. The chart must read raw total_usd/adjusted_total_usd
    (identical at snapshot time), not deposit_adjusted_usd. Monthly
    Returns' separate monthlyValue() is unaffected — it uses twr_index on
    purpose.
    """
    html = Path("src/web/templates/performance.html").read_text()
    match = re.search(
        r"function equityUsdValue\(point\) \{\s*return ([^;]+);",
        html,
    )
    assert match, "equityUsdValue() not found in performance.html"
    assert "deposit_adjusted_usd" not in match.group(1)
    assert "adjusted_total_usd" in match.group(1)


def test_principal_form_has_no_backdate_field():
    """User has decided deposits are always entered same-day going
    forward, so the form no longer offers a backdate input — every
    deposit is stamped with the edit moment (occurred_on omitted, which
    /api/principal already treats as "now"). The API itself still accepts
    occurred_on for programmatic backfills; only the UI stopped using it.
    """
    html = Path("src/web/templates/performance.html").read_text()
    assert "principal-date" not in html
    assert "occurred_on" not in html


def _principal_client(tmp_path, monkeypatch):
    db_url = f"sqlite+aiosqlite:///{tmp_path / 'principal.db'}"
    state = DashboardState()
    state.db_url = db_url
    monkeypatch.setattr(web_app, "MOCK_MODE", True)
    monkeypatch.setattr(web_app, "dashboard_state", state)
    return TestClient(web_app.create_app())


def test_last_principal_entry_can_be_undone(tmp_path, monkeypatch):
    """A mistyped deposit used to be permanent: the form only added."""
    client = _principal_client(tmp_path, monkeypatch)
    client.post("/api/principal", json={"principal_usd": 1000})
    client.post("/api/principal", json={"principal_usd": 6000})

    undone = client.delete("/api/principal/last")

    assert undone.status_code == 200
    assert undone.json()["removed"]["amount_usd"] == pytest.approx(5000.0)
    assert undone.json()["principal_usd"] == pytest.approx(1000.0)
    flows = client.get("/api/principal").json()["flows"]
    assert [f["flow_type"] for f in flows] == ["initial"]


def test_undo_removes_the_entry_recorded_last_not_dated_last(tmp_path, monkeypatch):
    client = _principal_client(tmp_path, monkeypatch)
    client.post("/api/principal", json={"principal_usd": 1000})
    # a backfilled entry is dated before the first one but was typed last
    client.post(
        "/api/principal",
        json={"principal_usd": 1300, "occurred_on": "2020-01-02"},
    )

    undone = client.delete("/api/principal/last")

    assert undone.json()["removed"]["amount_usd"] == pytest.approx(300.0)
    assert undone.json()["principal_usd"] == pytest.approx(1000.0)


def test_undo_with_nothing_recorded_is_a_404(tmp_path, monkeypatch):
    client = _principal_client(tmp_path, monkeypatch)
    assert client.delete("/api/principal/last").status_code == 404


def test_principal_refuses_an_absurd_amount(tmp_path, monkeypatch):
    client = _principal_client(tmp_path, monkeypatch)
    client.post("/api/principal", json={"principal_usd": 1000})

    resp = client.post("/api/principal", json={"principal_usd": 1e12})

    assert resp.status_code == 400
    assert client.get("/api/principal").json()["principal_usd"] == pytest.approx(1000.0)


def test_principal_form_offers_withdrawal_and_undo(tmp_path, monkeypatch):
    client = _principal_client(tmp_path, monkeypatch)
    client.post("/api/principal", json={"principal_usd": 1000})

    html = client.get("/performance").text

    assert 'value="withdrawal"' in html
    assert 'id="principal-undo-btn"' in html
