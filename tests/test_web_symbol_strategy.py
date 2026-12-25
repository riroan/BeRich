"""Tests for editing a symbol's strategy in place, and weight on add.

Before this, changing which strategy a symbol belonged to meant deleting the
symbol and re-adding it under the other strategy, which lost its weight.
"""

import asyncio

import pytest
from fastapi.testclient import TestClient

from src.data.storage import Storage
from src.web import app as web_app
from src.web.app import DashboardState


@pytest.fixture
def client(tmp_path, monkeypatch):
    db_url = f"sqlite+aiosqlite:///{tmp_path / 'strategies.db'}"

    async def seed():
        storage = Storage(db_url)
        await storage.initialize()
        await storage.create_strategy_config(
            name="rsi", class_path="src.strategy.rsi.RSIStrategy",
            market="nasdaq",
            symbols=[{"symbol": "AAPL", "max_weight": 35.0, "enabled": False}],
            params={},
        )
        await storage.create_strategy_config(
            name="momentum", class_path="src.strategy.mom.MomStrategy",
            market="nasdaq", symbols=[{"symbol": "MSFT", "max_weight": 10.0}],
            params={},
        )
        await storage.create_strategy_config(
            name="krx_rsi", class_path="src.strategy.rsi.RSIStrategy",
            market="krx", symbols=[], params={},
        )
        await storage.close()

    asyncio.run(seed())

    state = DashboardState()
    state.db_url = db_url
    monkeypatch.setattr(web_app, "MOCK_MODE", True)
    monkeypatch.setattr(web_app, "dashboard_state", state)
    return TestClient(web_app.create_app())


def test_move_symbol_to_another_strategy_keeps_weight_and_enabled(client):
    strategies = {
        s["name"]: s for s in client.get("/api/strategies").json()["strategies"]
    }

    resp = client.post(
        f"/api/symbols/{strategies['rsi']['id']}/strategy?symbol=AAPL",
        json={"strategy_name": "momentum"},
    )

    assert resp.status_code == 200
    assert resp.json() == {"symbol": "AAPL", "strategy_name": "momentum"}

    after = {
        s["name"]: s for s in client.get("/api/strategies").json()["strategies"]
    }
    assert after["rsi"]["symbols"] == []
    # The entry moves whole, so weight and the per-symbol enabled flag survive.
    assert after["momentum"]["symbols"] == [
        {"symbol": "MSFT", "max_weight": 10.0},
        {
            "symbol": "AAPL", "max_weight": 35.0, "enabled": False,
            "market": "nasdaq",
        },
    ]


def test_move_into_a_strategy_of_another_market_keeps_the_symbol_market(client):
    # A strategy holds several markets now, so this move is allowed. What
    # must not happen is AAPL silently becoming a KRX symbol.
    strategies = {
        s["name"]: s for s in client.get("/api/strategies").json()["strategies"]
    }

    resp = client.post(
        f"/api/symbols/{strategies['rsi']['id']}/strategy?symbol=AAPL",
        json={"strategy_name": "krx_rsi"},
    )

    assert resp.status_code == 200

    after = {
        s["name"]: s for s in client.get("/api/strategies").json()["strategies"]
    }
    assert after["rsi"]["symbols"] == []
    moved = after["krx_rsi"]["symbols"][0]
    assert moved["symbol"] == "AAPL"
    assert moved["market"] == "nasdaq"


def test_symbols_api_reports_the_symbol_market_not_the_config_market(client):
    strategies = {
        s["name"]: s for s in client.get("/api/strategies").json()["strategies"]
    }
    client.post(
        f"/api/symbols/{strategies['rsi']['id']}/strategy?symbol=AAPL",
        json={"strategy_name": "krx_rsi"},
    )

    rows = {
        r["symbol"]: r for r in client.get("/api/symbols").json()["symbols"]
    }

    assert rows["AAPL"]["strategy_name"] == "krx_rsi"
    assert rows["AAPL"]["market"] == "nasdaq"


def test_move_symbol_already_in_target_is_rejected(client):
    strategies = {
        s["name"]: s for s in client.get("/api/strategies").json()["strategies"]
    }
    client.post(
        f"/api/symbols/{strategies['rsi']['id']}/strategy?symbol=AAPL",
        json={"strategy_name": "momentum"},
    )
    # AAPL now lives in momentum; moving it there again must not duplicate it.
    resp = client.post(
        f"/api/symbols/{strategies['momentum']['id']}/strategy?symbol=MSFT",
        json={"strategy_name": "momentum"},
    )

    assert resp.status_code == 200
    after = {
        s["name"]: s for s in client.get("/api/strategies").json()["strategies"]
    }
    assert [s["symbol"] for s in after["momentum"]["symbols"]] == [
        "MSFT", "AAPL",
    ]


def test_add_symbol_uses_supplied_weight(client):
    resp = client.post(
        "/api/symbols",
        json={
            "symbol": "TSLA", "market": "nasdaq", "strategy_name": "momentum",
            "max_weight": 7.5,
        },
    )

    assert resp.status_code == 200
    after = {
        s["name"]: s for s in client.get("/api/strategies").json()["strategies"]
    }
    assert {
        "symbol": "TSLA", "market": "nasdaq", "max_weight": 7.5,
    } in after["momentum"]["symbols"]


def test_add_symbol_defaults_weight_when_omitted(client):
    client.post(
        "/api/symbols",
        json={
            "symbol": "TSLA", "market": "nasdaq", "strategy_name": "momentum",
        },
    )

    after = {
        s["name"]: s for s in client.get("/api/strategies").json()["strategies"]
    }
    assert {
        "symbol": "TSLA", "market": "nasdaq", "max_weight": 20.0,
    } in after["momentum"]["symbols"]


def test_add_symbol_rejects_out_of_range_weight(client):
    resp = client.post(
        "/api/symbols",
        json={
            "symbol": "TSLA", "market": "nasdaq", "strategy_name": "momentum",
            "max_weight": 0,
        },
    )

    assert resp.status_code == 400
    assert "between 1 and 100" in resp.json()["detail"]


def test_add_symbol_held_by_another_strategy_is_refused(client):
    """One position per symbol: two strategies would both trade it."""
    resp = client.post(
        "/api/symbols",
        json={"symbol": "aapl", "market": "nasdaq", "strategy_name": "momentum"},
    )

    assert resp.status_code == 400
    assert "already in 'rsi'" in resp.json()["detail"]
    after = {
        s["name"]: s for s in client.get("/api/strategies").json()["strategies"]
    }
    assert [s["symbol"] for s in after["momentum"]["symbols"]] == ["MSFT"]


@pytest.mark.parametrize("ticker", ["ZZ SP", "ZZ<B>X", "", "-AB", "AB/CD", "A" * 13])
def test_add_symbol_refuses_a_malformed_ticker(client, ticker):
    resp = client.post(
        "/api/symbols",
        json={"symbol": ticker, "market": "nasdaq", "strategy_name": "momentum"},
    )

    assert resp.status_code == 400
    assert "Ticker must be" in resp.json()["detail"]


@pytest.mark.parametrize("ticker", ["brk.b", "005930", "0001A0", "BF-B", "F"])
def test_add_symbol_accepts_real_ticker_shapes(client, ticker):
    resp = client.post(
        "/api/symbols",
        json={"symbol": ticker, "market": "nasdaq", "strategy_name": "momentum"},
    )

    assert resp.status_code == 200
    assert resp.json()["symbol"] == ticker.upper()


def test_add_symbol_refuses_an_unknown_market(client):
    resp = client.post(
        "/api/symbols",
        json={"symbol": "TSLA", "market": "mars", "strategy_name": "momentum"},
    )

    assert resp.status_code == 400


def test_add_form_opens_on_an_enabled_strategy(client):
    """A symbol added to a switched-off strategy would never trade."""
    client.put("/api/strategies/krx_rsi", json={"enabled": False})
    client.put("/api/strategies/momentum", json={"enabled": True})
    client.put("/api/strategies/rsi", json={"enabled": True})
    # 'krx_rsi' sorts first; it must not be the default once it is off
    html = client.get("/symbols").text
    form = html[html.index('id="strategy-select"'):]
    form = form[:form.index("</select>")]
    selected = [line for line in form.splitlines() if " selected" in line]
    assert len(selected) == 1
    assert 'value="momentum"' in selected[0]
    assert "krx_rsi (off)" in form


def test_concurrent_edits_to_one_strategy_are_all_kept(tmp_path, monkeypatch):
    """Each edit reads the whole symbol list and writes it back; overlapping
    ones used to overwrite each other (5 of 6 edits lost under load)."""
    import httpx

    db_url = f"sqlite+aiosqlite:///{tmp_path / 'race.db'}"
    symbols = ["AAPL", "MSFT", "NVDA", "GOOG", "AMZN", "TSLA"]

    async def run():
        storage = Storage(db_url)
        await storage.initialize()
        await storage.create_strategy_config(
            name="rsi", class_path="src.strategy.rsi.RSIStrategy", market="nasdaq",
            symbols=[{"symbol": s, "max_weight": 10.0} for s in symbols], params={},
        )
        await storage.close()

        state = DashboardState()
        state.db_url = db_url
        monkeypatch.setattr(web_app, "MOCK_MODE", True)
        monkeypatch.setattr(web_app, "dashboard_state", state)
        transport = httpx.ASGITransport(app=web_app.create_app())
        async with httpx.AsyncClient(transport=transport, base_url="http://t") as client:
            config_id = (await client.get("/api/strategies")).json()["strategies"][0]["id"]
            for round_no in range(3):
                wanted = {s: 11.5 + round_no + i for i, s in enumerate(symbols)}
                replies = await asyncio.gather(*(
                    client.post(
                        f"/api/symbols/{config_id}/weight", params={"symbol": s},
                        json={"max_weight": w},
                    )
                    for s, w in wanted.items()
                ))
                assert all(r.status_code == 200 for r in replies)
                saved = {
                    s["symbol"]: s["max_weight"]
                    for s in (await client.get("/api/strategies")).json()["strategies"][0]["symbols"]
                }
                assert saved == wanted

    asyncio.run(run())


# ---------- creating a strategy, validating a ticker ----------


def _new_strategy(name="fresh"):
    return {
        "name": name, "market": "nasdaq", "symbols": [], "params": {},
        "class_path": "src.strategy.builtin.rsi_mean_reversion.RSIMeanReversionStrategy",
    }


def test_duplicate_strategy_name_is_a_400(client):
    assert client.post("/api/strategies", json=_new_strategy()).status_code == 200

    resp = client.post("/api/strategies", json=_new_strategy())

    assert resp.status_code == 400
    assert "already exists" in resp.json()["detail"]


def test_duplicate_strategy_name_is_a_400_on_mysql_too(client, monkeypatch):
    """The handler looked for SQLite's wording ("UNIQUE") in the error.
    MySQL says "Duplicate entry", so in production this was a 500."""
    from sqlalchemy.exc import IntegrityError

    async def refuse(self, **kwargs):
        raise IntegrityError(
            "INSERT INTO strategy_configs ...", {},
            Exception('(1062, "Duplicate entry \'fresh\' for key \'name\'")'),
        )

    monkeypatch.setattr(Storage, "create_strategy_config", refuse)

    resp = client.post("/api/strategies", json=_new_strategy())

    assert resp.status_code == 400
    assert "already exists" in resp.json()["detail"]


def test_a_slow_ticker_check_does_not_hold_up_other_edits(client, monkeypatch):
    """The check ran inside the lock that serialises config edits: while
    the broker was slow to answer, every weight, switch and Settings save
    waited behind the Add request."""
    import threading
    import time

    state = web_app.dashboard_state
    state.kis_config, state.kis_auth = {"paper_trading": True}, object()
    release = threading.Event()

    async def slow_check(**kwargs):
        while not release.is_set():
            await asyncio.sleep(0.01)
        return {"valid": True, "price": "1"}

    # the route looks the helper up through its closure, so swap the session
    import aiohttp

    class _Slow:
        def __init__(self, *a, **k):
            pass

        async def __aenter__(self):
            await slow_check()
            raise aiohttp.ClientError("gone")

        async def __aexit__(self, *exc):
            return False

    monkeypatch.setattr(aiohttp, "ClientSession", _Slow)
    rsi_id = next(
        s["id"] for s in client.get("/api/strategies").json()["strategies"]
        if s["name"] == "rsi"
    )
    results = {}

    def add():
        results["add"] = client.post("/api/symbols", json={
            "symbol": "NVDA", "market": "nasdaq", "strategy_name": "rsi",
        })

    adding = threading.Thread(target=add)
    adding.start()
    time.sleep(0.2)                                   # the check is in flight
    started = time.monotonic()
    edit = client.post(f"/api/symbols/{rsi_id}/weight?symbol=AAPL", json={"max_weight": 12})
    waited = time.monotonic() - started
    release.set()
    adding.join(timeout=5)

    assert edit.status_code == 200 and waited < 1.0
    # and a broker that does not answer is a clear refusal, not a 500
    assert results["add"].status_code == 400
    assert "did not answer" in results["add"].json()["detail"]


def _symbols_of(client, name):
    return {
        s["name"]: s for s in client.get("/api/strategies").json()["strategies"]
    }[name]


def test_switching_a_symbol_to_a_wanted_state_is_not_a_flip(client):
    """The page says which state it wants, so a repeat (a retry after a
    lost reply, or a second device) cannot turn the symbol back on."""
    rsi = _symbols_of(client, "rsi")   # AAPL starts disabled
    url = f"/api/symbols/{rsi['id']}/toggle?symbol=AAPL"

    for _ in range(2):
        resp = client.post(url + "&enabled=false")
        assert resp.status_code == 200
        assert resp.json() == {"symbol": "AAPL", "enabled": False}
    assert _symbols_of(client, "rsi")["symbols"][0]["enabled"] is False

    for _ in range(2):
        resp = client.post(url + "&enabled=true")
        assert resp.json() == {"symbol": "AAPL", "enabled": True}
    assert _symbols_of(client, "rsi")["symbols"][0]["enabled"] is True


def test_toggle_without_a_wanted_state_still_flips(client):
    rsi = _symbols_of(client, "rsi")
    url = f"/api/symbols/{rsi['id']}/toggle?symbol=AAPL"

    assert client.post(url).json()["enabled"] is True
    assert client.post(url).json()["enabled"] is False


# ---- buy priority: a symbol's place in its strategy's list ----


def _names(client, strategy="rsi"):
    config = next(
        c for c in client.get("/api/strategies").json()["strategies"]
        if c["name"] == strategy
    )
    return config["id"], [s["symbol"] for s in config["symbols"]], config["symbols"]


def test_a_symbol_can_be_put_at_another_place(client):
    config_id, _, _ = _names(client)
    for symbol in ("NVDA", "TSLA"):
        assert client.post("/api/symbols", json={
            "symbol": symbol, "market": "nasdaq", "strategy_name": "rsi",
            "max_weight": 12.5, "sector": "",
        }).status_code == 200
    before = {s["symbol"]: s for s in _names(client)[2]}

    def put(symbol, position):
        resp = client.post(
            f"/api/symbols/{config_id}/order?symbol={symbol}",
            json={"position": position},
        )
        return resp.status_code, resp.json().get("order")

    assert put("TSLA", 0) == (200, ["TSLA", "AAPL", "NVDA"])
    assert put("TSLA", 0) == (200, ["TSLA", "AAPL", "NVDA"])     # sent twice
    assert put("AAPL", 99) == (200, ["TSLA", "NVDA", "AAPL"])
    assert put("ZZZ", 0)[0] == 404
    assert put("AAPL", -1)[0] == 422

    _, names, entries = _names(client)
    assert names == ["TSLA", "NVDA", "AAPL"]
    assert {s["symbol"]: s for s in entries} == before      # nothing else changed
