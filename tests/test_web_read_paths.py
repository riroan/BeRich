"""Read paths that every page takes: they must not redo work that cannot
have changed, and the shortcuts must return what the long way did."""

import asyncio
from datetime import datetime, timedelta
from decimal import Decimal

import pytest
from fastapi.testclient import TestClient

from src.core.types import Fill, Market, OrderSide
from src.data.storage import Storage, _last_per_window
from src.web import app as web_app
from src.web.app import DashboardState


def _fill(i, when):
    return Fill(
        order_id=f"o{i}", symbol="AAPL", market=Market.NASDAQ,
        side=OrderSide.SELL if i % 2 else OrderSide.BUY, quantity=1,
        price=Decimal("100"), commission=Decimal("0"), timestamp=when,
        pnl=Decimal("5") if i % 2 else None, rsi=50.0,
        reason="staged_sell_1" if i % 2 else "avg_down_stage_1",
    )


@pytest.fixture
def site(tmp_path, monkeypatch):
    db_url = f"sqlite+aiosqlite:///{tmp_path / 'read.db'}"

    async def seed():
        storage = Storage(db_url)
        await storage.initialize()
        for i in range(6):
            await storage.save_fill(_fill(i, datetime.now() - timedelta(hours=6 - i)))
        await storage.close()

    asyncio.run(seed())
    state = DashboardState()
    state.db_url = db_url
    monkeypatch.setattr(web_app, "MOCK_MODE", True)
    monkeypatch.setattr(web_app, "dashboard_state", state)
    monkeypatch.setattr(web_app, "_fills_cache", {})
    return TestClient(web_app.create_app()), state, db_url


def test_fills_are_read_once_while_nothing_changes(site, monkeypatch):
    client, state, _ = site
    reads = []
    original = Storage.get_all_fills

    async def counting(self):
        reads.append(1)
        return await original(self)

    monkeypatch.setattr(Storage, "get_all_fills", counting)

    first = client.get("/trades").text
    second = client.get("/trades").text
    client.get("/")

    assert len(reads) == 1
    assert first.count('"AAPL"') == second.count('"AAPL"') > 0
    assert len(state.trade_logs) == 6


def test_a_new_fill_is_picked_up(site):
    client, state, db_url = site
    client.get("/trades")

    async def add():
        storage = Storage(db_url)
        await storage.initialize()
        await storage.save_fill(_fill(99, datetime.now()))
        await storage.close()

    asyncio.run(add())
    client.get("/trades")

    assert len(state.trade_logs) == 7


def test_bot_added_entries_do_not_leak_into_the_next_page(site):
    """Each load starts from the fills in the database, cached or not."""
    client, state, _ = site
    client.get("/trades")
    state.add_trade_log(
        symbol="ZZZ", market="NASDAQ", action="buy", price=1.0, quantity=1,
        trigger_rule="test",
    )
    assert len(state.trade_logs) == 7

    client.get("/trades")

    assert [log.symbol for log in state.trade_logs].count("ZZZ") == 0
    assert len(state.trade_logs) == 6


@pytest.mark.asyncio
async def test_thinning_in_the_database_matches_thinning_in_python(tmp_path):
    storage = Storage(f"sqlite+aiosqlite:///{tmp_path / 'eq.db'}")
    await storage.initialize()
    from src.data.models import EquitySnapshot

    start = datetime.now().replace(microsecond=0) - timedelta(hours=5)
    async with storage.async_session() as session:
        for i in range(240):          # one snapshot every 50 s
            session.add(EquitySnapshot(
                timestamp=start + timedelta(seconds=50 * i),
                total_krw=Decimal("0"), total_usd=Decimal(str(1000 + i)),
                cash_krw=Decimal("0"), cash_usd=Decimal("0"),
                position_value_krw=Decimal("0"), position_value_usd=Decimal("0"),
                adjusted_total_usd=Decimal(str(1000 + i)),
            ))
        await session.commit()

    every = await storage.get_equity_history(slim=True)
    thinned = await storage.get_equity_history(slim=True, thin_seconds=300)
    await storage.close()

    expected = _last_per_window(
        [(datetime.fromisoformat(p["timestamp"]), p) for p in every], 300,
    )
    assert thinned == [p for _, p in expected]
    assert len(thinned) < len(every) / 4
    assert thinned[-1] == every[-1]


def test_day_start_baseline_is_read_once_per_day_and_follows_deposits(
    tmp_path, monkeypatch,
):
    import re

    from src.data.models import EquitySnapshot
    from src.web.app import day_boundary

    db_url = f"sqlite+aiosqlite:///{tmp_path / 'day.db'}"

    async def seed():
        storage = Storage(db_url)
        await storage.initialize()
        async with storage.async_session() as session:
            session.add(EquitySnapshot(
                timestamp=day_boundary() - timedelta(minutes=10),
                total_krw=Decimal("0"), total_usd=Decimal("1000"),
                cash_krw=Decimal("0"), cash_usd=Decimal("0"),
                position_value_krw=Decimal("0"), position_value_usd=Decimal("0"),
                adjusted_total_usd=Decimal("1000"),
            ))
            await session.commit()
        await storage.save_cash_flow(
            Decimal("1000"), "initial", timestamp=day_boundary() - timedelta(days=30),
        )
        await storage.close()

    asyncio.run(seed())
    state = DashboardState()
    state.db_url = db_url
    state.balance_usd = Decimal("1100")
    monkeypatch.setattr(web_app, "MOCK_MODE", True)
    monkeypatch.setattr(web_app, "dashboard_state", state)
    monkeypatch.setattr(web_app, "_day_start_cache", {})
    monkeypatch.setattr(web_app, "_fills_cache", {})
    reads = []
    original = Storage.get_equity_history

    async def counting(self, *args, **kwargs):
        if "thin_seconds" not in kwargs:  # not the 30-day curve's read
            reads.append(kwargs)
        return await original(self, *args, **kwargs)

    monkeypatch.setattr(Storage, "get_equity_history", counting)
    client = TestClient(web_app.create_app())

    def base():
        return float(re.search(r'data-day-base="([^"]*)"', client.get("/").text).group(1))

    assert base() == pytest.approx(1000.0)
    assert base() == pytest.approx(1000.0)
    assert len(reads) == 1

    # a deposit made today moves the baseline, so the answer is not reused
    client.post("/api/principal", json={"principal_usd": 1500})
    assert base() == pytest.approx(1500.0)


# ---------- the day the dashboard is showing ----------


def test_page_and_live_updates_carry_the_servers_day(site):
    """An open dashboard compares the two and reloads when the server's day
    moves on, instead of trusting a timer on the device's own clock."""
    client = site[0]
    today = web_app.day_boundary().date().isoformat()

    assert f'data-day="{today}"' in client.get("/").text
    assert web_app.get_dashboard_snapshot()["day"] == today


# ---------- what the browser is told to keep ----------


def _static(name):
    from pathlib import Path
    return (Path(web_app.__file__).parent / "static" / name).read_text()


def test_offline_page_does_not_pin_a_stylesheet_for_a_year():
    """Any ?v= URL is served as immutable for a year, and the offline page
    carried a fixed ?v=10 that never changed with the stylesheet."""
    assert "style.css?v=" not in _static("offline.html")


def test_service_worker_precaches_from_the_server_not_the_http_cache():
    sw = _static("sw.js")
    assert 'cache: "reload"' in sw
    assert '"/static/style.css"' in sw      # the offline page's copy


class TestSymbolNeighbours:
    """The arrows on the symbol page"""

    def test_a_holding_pages_through_the_holdings(self):
        from src.web.app import symbol_neighbours

        held = ["TSLA", "AAPL", "NVDA"]
        watched = ["AAPL", "NVDA", "TSLA", "QQQ", "SCHD"]
        assert symbol_neighbours("NVDA", held, watched) == ("AAPL", "TSLA")
        # wraps at both ends
        assert symbol_neighbours("AAPL", held, watched) == ("TSLA", "NVDA")
        assert symbol_neighbours("TSLA", held, watched) == ("NVDA", "AAPL")

    def test_a_watched_symbol_pages_through_the_rest_of_the_list(self):
        from src.web.app import symbol_neighbours

        held = ["AAPL"]
        watched = ["AAPL", "QQQ", "SCHD", "MSFT"]
        assert symbol_neighbours("QQQ", held, watched) == ("MSFT", "SCHD")

    def test_nothing_to_page_to(self):
        from src.web.app import symbol_neighbours

        assert symbol_neighbours("AAPL", ["AAPL"], ["AAPL", "QQQ"]) == (None, None)
        assert symbol_neighbours("ZZZZ", ["AAPL", "TSLA"], ["QQQ", "SCHD"]) == (None, None)


class TestMissingPage:
    """An address that leads nowhere"""

    def _client(self, monkeypatch):
        from fastapi.testclient import TestClient

        from src.web import app as web_app
        from src.web.app import DashboardState

        monkeypatch.setattr(web_app, "MOCK_MODE", True)
        monkeypatch.setattr(web_app, "dashboard_state", DashboardState())
        return TestClient(web_app.create_app(), follow_redirects=False)

    def test_a_browser_gets_a_page_with_the_way_back(self, monkeypatch):
        client = self._client(monkeypatch)
        for path in ("/nope", "/symbol/A%20B"):
            resp = client.get(path, headers={"Accept": "text/html,*/*"})
            assert resp.status_code == 404
            assert "This page does not exist" in resp.text
            assert 'class="bottom-nav' in resp.text

    def test_the_api_and_scripts_keep_the_plain_answer(self, monkeypatch):
        client = self._client(monkeypatch)
        api = client.get("/api/nope", headers={"Accept": "text/html"})
        assert api.status_code == 404
        assert api.json() == {"detail": "Not Found"}
        # a fetch() or curl asking for JSON is not a person looking at a page
        plain = client.get("/nope", headers={"Accept": "application/json"})
        assert plain.json() == {"detail": "Not Found"}

    def test_without_a_sign_in_nothing_of_the_app_is_drawn(self, monkeypatch):
        from fastapi.testclient import TestClient

        from src.web import app as web_app

        monkeypatch.setattr(web_app, "MOCK_MODE", False)
        client = TestClient(web_app.create_app(), follow_redirects=False)
        resp = client.get("/nope", headers={"Accept": "text/html"})
        assert resp.status_code == 404
        assert resp.json() == {"detail": "Not Found"}


class TestFailedPage:
    """A page whose handler raises"""

    def _client(self, monkeypatch):
        from fastapi.testclient import TestClient

        from src.web import app as web_app
        from src.web.app import DashboardState

        monkeypatch.setattr(web_app, "MOCK_MODE", True)
        monkeypatch.setattr(web_app, "dashboard_state", DashboardState())

        def broken(*args, **kwargs):
            raise RuntimeError("database is away")

        # both the dashboard and /api/positions go through this
        monkeypatch.setattr(DashboardState, "apply_position_plans", broken)
        return TestClient(
            web_app.create_app(), follow_redirects=False, raise_server_exceptions=False,
        )

    def test_a_browser_gets_a_page_it_can_leave(self, monkeypatch):
        resp = self._client(monkeypatch).get("/", headers={"Accept": "text/html"})
        assert resp.status_code == 500
        assert "Try again" in resp.text
        assert "database is away" not in resp.text   # the reason stays in the log

    def test_the_api_answers_in_json(self, monkeypatch):
        resp = self._client(monkeypatch).get("/api/positions")
        assert resp.status_code == 500
        assert resp.json() == {"detail": "Internal Server Error"}


class TestLastTradeKey:
    """What tells an open dashboard that Recent Trades is behind"""

    def test_none_without_trades_and_changes_with_each_new_one(self, monkeypatch):
        from src.web import app as web_app
        from src.web.app import DashboardState

        state = DashboardState()
        monkeypatch.setattr(web_app, "dashboard_state", state)
        assert web_app.last_trade_key() is None
        assert web_app.get_dashboard_snapshot()["last_trade"] is None

        state.add_trade_log("AAPL", "NASDAQ", "buy", 100.0, 3, "staged_buy_1",
                            timestamp="2026-12-24 10:00:00")
        first = web_app.last_trade_key()
        assert first == "2026-12-24 10:00:00|AAPL|buy|3"

        state.add_trade_log("AAPL", "NASDAQ", "sell", 110.0, 3, "staged_sell_1",
                            timestamp="2026-12-24 11:00:00")
        assert web_app.last_trade_key() != first
        assert web_app.get_dashboard_snapshot()["last_trade"] == web_app.last_trade_key()

    def test_the_dashboard_card_carries_the_same_key(self, monkeypatch):
        from fastapi.testclient import TestClient

        from src.web import app as web_app
        from src.web.app import DashboardState

        state = DashboardState()
        state.add_trade_log("NVDA", "NASDAQ", "buy", 50.0, 2, "staged_buy_1",
                            timestamp="2026-12-24 09:30:00")
        monkeypatch.setattr(web_app, "MOCK_MODE", True)
        monkeypatch.setattr(web_app, "dashboard_state", state)
        html = TestClient(web_app.create_app()).get("/").text
        assert 'data-last-trade="2026-12-24 09:30:00|NVDA|buy|2"' in html


def test_live_updates_carry_the_pause_state(monkeypatch):
    """An open page learns of a pause made elsewhere from the next update."""
    from src.web import app as web_app
    from src.web.app import DashboardState

    state = DashboardState()
    monkeypatch.setattr(web_app, "dashboard_state", state)
    assert web_app.get_dashboard_snapshot()["trading_paused"] is False
    state.trading_paused = True
    assert web_app.get_dashboard_snapshot()["trading_paused"] is True


def test_trend_line_needs_three_days_and_spans_the_box():
    def line_of(*values):
        # Recorded every other day: the span is in calendar days
        return web_app._trend_line(
            {f"2026-03-{1 + 2 * i:02d}": v for i, v in enumerate(values)},
        )

    assert line_of(1.0, 1.1) is None
    assert line_of(0.0, 1.0, 2.0) is None
    line = line_of(1.0, 0.9, 1.05)
    assert line["days"] == 4
    assert line["path"] == "M0.00 10.00 L50.00 26.00 L100.00 2.00"
    assert round(line["change"], 6) == 5.0
    # A flat month draws a line, not a division by zero
    assert line_of(1.0, 1.0, 1.0)["change"] == 0


def test_dashboard_month_curve_leaves_deposits_out(tmp_path, monkeypatch):
    from src.data.models import EquitySnapshot

    db_url = f"sqlite+aiosqlite:///{tmp_path / 'trend.db'}"
    now = datetime.now()

    async def seed():
        storage = Storage(db_url)
        await storage.initialize()
        # 1000 -> 1100 (+10%), then 1000 paid in, then flat at 2100
        async with storage.async_session() as session:
            for days, total in ((4, 1000), (3, 1100), (2, 2100), (1, 2100)):
                session.add(EquitySnapshot(
                    timestamp=now - timedelta(days=days),
                    total_krw=Decimal("0"), total_usd=Decimal(total),
                    cash_krw=Decimal("0"), cash_usd=Decimal("0"),
                    position_value_krw=Decimal("0"),
                    position_value_usd=Decimal("0"),
                    adjusted_total_usd=Decimal(total),
                ))
            await session.commit()
        await storage.save_cash_flow(
            Decimal("1000"), "adjustment",
            timestamp=now - timedelta(days=2, hours=1),
        )
        await storage.close()

    asyncio.run(seed())
    state = DashboardState()
    state.db_url = db_url
    state.balance_usd = Decimal("2100")
    monkeypatch.setattr(web_app, "MOCK_MODE", True)
    monkeypatch.setattr(web_app, "dashboard_state", state)
    monkeypatch.setattr(web_app, "_trend_cache", {})
    page = TestClient(web_app.create_app()).get("/").text
    assert 'class="hero-trend positive"' in page
    assert "<b>+10.0%</b> 3 days" in page
