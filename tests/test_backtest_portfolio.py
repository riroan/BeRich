"""Portfolio backtest: several symbols trading on one shared account."""

from __future__ import annotations

import asyncio
from unittest.mock import patch

import numpy as np
import pandas as pd
import pytest

from scripts.backtest_engine import run_portfolio_simulation, run_simulation
from scripts.backtest_registry import backtest_key_for_class_path
from scripts.backtest_rsi import RSIMeanReversionBacktest
from src.web.app import PortfolioBacktestRequest

RSI_CLASS = "src.strategy.builtin.rsi_mean_reversion.RSIMeanReversionStrategy"
PARAMS = {
    "rsi_period": 14, "cooldown_days": 1, "stop_loss_levels": [[-20, 0.3]],
    "avg_down_levels": [[35, 0.5], [30, 0.5]],
    "sell_levels": [[65, 0.5], [70, 1.0]],
}


def _frame(closes, start="2022-01-03"):
    idx = pd.bdate_range(start=start, periods=len(closes))
    c = pd.Series(closes, index=idx, dtype=float)
    return pd.DataFrame(
        {"Open": c, "High": c, "Low": c, "Close": c, "Volume": 1000}, index=idx,
    )


def _dip(n=140, depth=0.02, offset=0):
    """Quiet, a slide that walks the buy ladder, then a recovery."""
    quiet = [100 + (0.4 if i % 2 else -0.4) for i in range(30 + offset)]
    down = [100 * (1 - depth * i) for i in range(1, 16)]
    up = [down[-1] * (1 + 0.025 * i) for i in range(1, n - len(quiet) - 15 + 1)]
    return quiet + down + up


def _run(frames, weights, capital=100_000, **kw):
    return run_portfolio_simulation(
        frames,
        {s: RSIMeanReversionBacktest(dict(PARAMS)) for s in frames},
        weights, initial_capital=capital, **kw,
    )


def test_one_symbol_matches_the_single_symbol_run():
    df = _frame(_dip())
    single = run_simulation(
        df, "A", RSIMeanReversionBacktest(dict(PARAMS)), 100_000, max_weight=0.5,
    )
    portfolio = _run({"A": df}, {"A": 0.5})

    assert portfolio["total_return_pct"] == pytest.approx(single["total_return_pct"])
    assert portfolio["num_buys"] == single["num_buys"]
    assert portfolio["num_sells"] == single["num_sells"]
    assert portfolio["max_drawdown_pct"] == pytest.approx(single["max_drawdown_pct"])
    assert portfolio["equity"][0] == pytest.approx(100_000, rel=1e-6)


def test_max_weight_caps_each_symbol():
    # A single rung at 100% of the room: the buy is exactly the cap
    params = {**PARAMS, "avg_down_levels": [[35, 1.0]], "cooldown_days": 365,
              "sell_levels": [], "stop_loss_levels": []}
    # Slides, then stays flat: the position keeps the size it was bought at
    closes = [100 + (0.4 if i % 2 else -0.4) for i in range(30)]
    closes += [100 * (1 - 0.02 * i) for i in range(1, 16)] + [70.0] * 60
    result = run_portfolio_simulation(
        {"A": _frame(closes)}, {"A": RSIMeanReversionBacktest(params)}, {"A": 0.2},
        initial_capital=100_000,
    )
    assert result["num_buys"] == 1
    invested = [
        (e - result["final_capital"]) for e in result["equity"]
    ]  # sanity: equity never strays far from the capital
    assert max(abs(x) for x in invested) < 100_000 * 0.2
    # Never more than 20% of the account in the symbol
    assert 0 < result["avg_invested_pct"] <= 20.0


def test_symbols_share_the_cash():
    # Two symbols dip together, each allowed 100% of the account. Whoever is
    # processed first takes its cash; the second gets what is left.
    frames = {"A": _frame(_dip()), "B": _frame(_dip())}
    params = {**PARAMS, "avg_down_levels": [[35, 1.0]], "cooldown_days": 365,
              "sell_levels": [], "stop_loss_levels": []}
    result = run_portfolio_simulation(
        frames, {s: RSIMeanReversionBacktest(dict(params)) for s in frames},
        {"A": 1.0, "B": 1.0}, initial_capital=100_000,
    )
    by = {s["symbol"]: s for s in result["symbols"]}
    assert by["A"]["num_buys"] == 1
    assert by["B"]["num_buys"] == 0          # no cash left the same day
    assert result["final_capital"] >= 0


def test_capped_symbols_both_trade():
    frames = {"A": _frame(_dip()), "B": _frame(_dip(depth=0.025))}
    result = _run(frames, {"A": 0.4, "B": 0.4})
    by = {s["symbol"]: s for s in result["symbols"]}
    assert by["A"]["num_buys"] > 0 and by["B"]["num_buys"] > 0
    # Contributions add up to the account's return (no fees here)
    assert sum(s["contribution_pct"] for s in result["symbols"]) == pytest.approx(
        result["total_return_pct"], abs=1e-2,
    )


def test_different_calendars_are_merged():
    a = _frame(_dip())
    b = _frame(_dip(), start="2022-02-01")     # lists later
    result = _run({"A": a, "B": b}, {"A": 0.5, "B": 0.5})
    # Starts on A's first tradable bar, before B has any
    assert result["dates"][0] < "2022-02-01"
    assert result["dates"][-1] == b.index[-1].strftime("%Y-%m-%d")
    assert len(result["dates"]) == len(result["equity"]) == len(result["benchmark"])
    assert result["dates"] == sorted(result["dates"])


def test_benchmark_is_equal_weight_buy_and_hold():
    # A doubles, B is flat: half the money doubles → +50%
    n = 60
    a = _frame(list(np.linspace(100, 200, n)))
    b = _frame([50.0] * n)
    params = {**PARAMS, "avg_down_levels": [], "sell_levels": [], "stop_loss_levels": []}
    result = run_portfolio_simulation(
        {"A": a, "B": b},
        {s: RSIMeanReversionBacktest(dict(params)) for s in ("A", "B")},
        {"A": 0.5, "B": 0.5}, initial_capital=10_000,
    )
    first = float(a["Close"].iloc[len(a) - len(result["dates"])])
    expected = (200 / first - 1) * 100 / 2
    assert result["benchmark_return_pct"] == pytest.approx(expected, abs=0.01)
    assert result["total_return_pct"] == 0     # the strategy never traded
    assert result["alpha_pct"] == pytest.approx(-expected, abs=0.01)


def test_symbols_without_data_are_skipped_and_named():
    frames = {"A": _frame(_dip()), "EMPTY": _frame([100.0] * 5)}  # too short for RSI
    result = _run(frames, {"A": 0.5, "EMPTY": 0.5})
    assert result["skipped"] == ["EMPTY"]
    assert [s["symbol"] for s in result["symbols"]] == ["A"]


def test_costs_are_charged_across_the_portfolio():
    frames = {"A": _frame(_dip()), "B": _frame(_dip(depth=0.025))}
    free = _run(frames, {"A": 0.4, "B": 0.4})
    paid = _run(frames, {"A": 0.4, "B": 0.4}, commission_pct=0.25)
    assert paid["total_fees"] > 0
    assert paid["total_return_pct"] < free["total_return_pct"]


def test_fuzz_never_overdraws_the_account():
    for seed in range(40):
        rng = np.random.default_rng(seed)
        frames = {
            f"S{i}": _frame(list(100 * np.exp(np.cumsum(rng.normal(0, 0.03, 200)))))
            for i in range(6)
        }
        result = _run(
            frames, {s: 0.3 for s in frames}, capital=10_000, commission_pct=0.25,
        )
        assert result["final_capital"] >= -1e-6
        assert min(result["equity"]) > 0
        assert 0 <= result["avg_invested_pct"] <= 100.0001


# ---------- request and API ----------

def _body(**overrides):
    return {
        "start_date": "2024-01-02", "end_date": "2024-06-28",
        "initial_capital": 100000,
        "items": [
            {"symbol": "AAA", "market": "nasdaq", "weight": 40, "strategy": "LIVE"},
            {"symbol": "BBB", "market": "nyse", "weight": 40, "strategy": "LIVE"},
        ],
        **overrides,
    }


def test_request_rejects_duplicates_and_mixed_currencies():
    with pytest.raises(ValueError, match="more than once"):
        PortfolioBacktestRequest(**_body(items=[
            {"symbol": "AAA", "strategy": "LIVE"}, {"symbol": "aaa", "strategy": "LIVE"},
        ]))
    with pytest.raises(ValueError, match="KRX and US"):
        PortfolioBacktestRequest(**_body(items=[
            {"symbol": "AAA", "market": "nasdaq", "strategy": "LIVE"},
            {"symbol": "005930", "market": "krx", "strategy": "LIVE"},
        ]))
    with pytest.raises(ValueError, match="date_range_invalid"):
        PortfolioBacktestRequest(**_body(end_date="2023-01-01"))


def test_live_classes_map_to_their_backtests():
    assert backtest_key_for_class_path(RSI_CLASS) == "rsi"
    assert backtest_key_for_class_path("x.y.HeikinAshiFlipStrategy") == "ha"
    assert backtest_key_for_class_path("x.y.RSIHeikinAshiStrategy") == "rsi_ha"
    assert backtest_key_for_class_path("x.y.MomentumStrategy") is None
    assert backtest_key_for_class_path(None) is None


@pytest.fixture
def client(tmp_path, monkeypatch):
    from fastapi.testclient import TestClient

    from src.data.storage import Storage
    from src.web import app as web_app

    url = f"sqlite+aiosqlite:///{tmp_path / 'p.db'}"

    async def seed():
        s = Storage(url)
        await s.initialize()
        await s.create_strategy_config(
            name="LIVE", class_path=RSI_CLASS, market="nasdaq", enabled=True,
            symbols=[
                {"symbol": "AAA", "market": "nasdaq", "max_weight": 40.0},
                {"symbol": "BBB", "market": "nyse", "max_weight": 25.0},
                {"symbol": "OFF", "market": "nasdaq", "enabled": False},
            ],
            params=dict(PARAMS),
        )
        await s.create_strategy_config(
            name="MOMO", class_path="src.strategy.builtin.momentum.MomentumStrategy",
            market="nasdaq", enabled=True, symbols=[{"symbol": "ZZZ"}], params={},
        )
        await s.close()

    asyncio.run(seed())
    monkeypatch.setattr(web_app, "MOCK_MODE", True)
    state = web_app.DashboardState()
    state.db_url = url
    state.positions = {"AAA": object()}
    monkeypatch.setattr(web_app, "dashboard_state", state)
    web_app.limiter.reset()   # the rate limit is shared across the suite
    with TestClient(web_app.create_app()) as c:
        yield c


def test_current_portfolio_lists_enabled_symbols_with_their_strategy(client):
    data = client.get("/api/backtest/portfolio/current").json()

    assert data["items"] == [
        {"symbol": "AAA", "market": "nasdaq", "weight": 40.0, "strategy": "LIVE", "held": True},
        {"symbol": "BBB", "market": "nyse", "weight": 25.0, "strategy": "LIVE", "held": False},
    ]
    assert data["strategies"] == [{"name": "LIVE", "key": "rsi"}]
    assert data["unsupported"] == ["MOMO"]


def _download(frames):
    def fake(symbol, start=None, end=None, progress=False):
        return frames.get(symbol, pd.DataFrame())
    return fake


def test_api_runs_the_portfolio_with_the_saved_strategy(client):
    idx_start = "2023-06-01"
    frames = {
        "AAA": _frame(_dip(n=260, offset=130), start=idx_start),
        "BBB": _frame(_dip(n=260, depth=0.025, offset=130), start=idx_start),
    }
    with patch("scripts.backtest_engine.yf.download", side_effect=_download(frames)):
        response = client.post("/api/backtest/portfolio", json=_body(
            items=_body()["items"] + [
                {"symbol": "NODATA", "market": "nasdaq", "weight": 10, "strategy": "LIVE"},
            ],
        ))

    assert response.status_code == 200, response.text
    result = response.json()
    assert result["dates"][0] >= "2024-01-02"
    assert {s["symbol"] for s in result["symbols"]} == {"AAA", "BBB"}
    assert result["skipped"] == ["NODATA"]
    assert result["num_buys"] > 0
    assert {s["market"] for s in result["symbols"]} == {"nasdaq", "nyse"}


def test_api_rejects_an_unknown_strategy(client):
    response = client.post("/api/backtest/portfolio", json=_body(items=[
        {"symbol": "AAA", "market": "nasdaq", "weight": 40, "strategy": "NOPE"},
    ]))
    assert response.status_code == 422
    assert response.json()["error"] == "strategy_invalid"


def test_page_renders(client):
    html = client.get("/backtest/portfolio").text
    assert 'id="pb-load"' in html and 'id="pb-run"' in html


def test_the_risk_limit_on_one_stock_holds_in_the_backtest_too():
    """The bot trims a buy to risk.max_position_pct whatever the weight."""
    df = _frame(_dip())
    capped = _run({"A": df}, {"A": 0.8}, position_cap=0.25)
    assert capped["avg_invested_pct"] < _run({"A": df}, {"A": 0.8})["avg_invested_pct"]
    # below the limit it changes nothing
    assert _run({"A": df}, {"A": 0.2}, position_cap=0.25)["equity"] == _run({"A": df}, {"A": 0.2})["equity"]


def test_a_day_of_losses_ends_the_days_buying_as_it_does_live():
    """The bot refuses buys once the day's realized loss passes the limit
    (risk.max_daily_loss_pct); the backtest bought on."""
    from scripts.backtest_engine import BacktestSignal as Signal, _Account, _apply_bar, _Book

    class Scripted:
        def __init__(self, *signals):
            self.signals = signals

        def bind(self, pos):
            self.pos = pos

        def decide(self, date, row):
            return self.signals

        def on_fill(self, *args):
            pass

    def buys(limit, day_two=False):
        account = _Account(capital=10_000, loss_limit=limit)
        loser = _Book("A", Scripted(Signal("sell", 1.0, "stop_loss")), None)
        loser.pos.shares, loser.pos.cost = 100, 10_000.0            # bought at 100
        buyer = _Book("B", Scripted(Signal("buy", 0.5, "rsi")), None)
        day = pd.Timestamp("2026-03-02")
        books = [loser, buyer]

        def value():
            return account.capital + sum(b.pos.shares * b.last_price for b in books)

        _apply_bar(loser, account, day, {"Close": 95.0}, value, 0, 0)      # -500, 2.6%
        if day_two:
            day += pd.Timedelta(days=1)
        _apply_bar(buyer, account, day, {"Close": 10.0}, value, 0, 0)
        return len(buyer.buy_events)

    assert buys(limit=0.02) == 0
    assert buys(limit=0.03) == 1
    assert buys(limit=None) == 1
    assert buys(limit=0.02, day_two=True) == 1


def test_nearby_settings_change_one_thing_at_a_time():
    from scripts.backtest_nearby import compare_nearby

    frames = {"A": _frame(_dip()), "B": _frame(_dip(offset=4)), "H": _frame(_dip())}
    params = {
        "A": dict(PARAMS), "H": {},
        # -100 is how a stop is switched off
        "B": {k: v for k, v in PARAMS.items() if k != "stop_loss_levels"} | {"stop_loss": -100},
    }
    before = repr(params)
    rows = compare_nearby(
        frames, {"A": "rsi", "B": "rsi", "H": "ha"}, params,
        {"A": 0.3, "B": 0.3, "H": 0.3}, 100_000,
    )
    assert [r["label"] for r in rows] == [
        "Your settings", "Buy RSI 5 lower", "Buy RSI 5 higher", "Sell RSI 5 lower",
        "Sell RSI 5 higher", "No stop loss", "Stop loss -10%", "Stop loss -20%",
    ]
    assert repr(params) == before
    mine = run_portfolio_simulation(
        frames,
        {"A": RSIMeanReversionBacktest(params["A"]), "B": RSIMeanReversionBacktest(params["B"]),
         "H": __import__("scripts.backtest_ha", fromlist=["x"]).HeikinAshiFlipBacktest({})},
        {"A": 0.3, "B": 0.3, "H": 0.3}, initial_capital=100_000,
    )
    assert rows[0]["return_pct"] == mine["total_return_pct"]
    for r in rows:
        whole = (1 + r["first_half_pct"] / 100) * (1 + r["second_half_pct"] / 100) - 1
        assert whole * 100 == pytest.approx(r["return_pct"], abs=0.01)
    assert len({r["return_pct"] for r in rows}) > 3


def test_a_variant_that_is_the_setting_in_use_is_left_out():
    from scripts.backtest_nearby import compare_nearby

    def labels(params):
        rows = compare_nearby(
            {"A": _frame(_dip())}, {"A": "rsi"}, {"A": params}, {"A": 1.0}, 1000,
        )
        return [r["label"] for r in rows][5:]

    assert labels({"stop_loss": -10}) == ["No stop loss", "Stop loss -20%"]
    assert labels({"stop_loss": -100}) == ["Stop loss -10%", "Stop loss -20%"]
    assert labels({"stop_loss_levels": [[-20, 1.0]]}) == ["No stop loss", "Stop loss -10%"]


def test_api_compares_nearby_settings_on_the_prices_of_the_run(client, monkeypatch):
    from src.web import app as web_app

    # Every app the suite creates adds its limit to the shared limiter
    monkeypatch.setattr(web_app.limiter, "enabled", False)
    frames = {
        "AAA": _frame(_dip(n=260, offset=130), start="2023-06-01"),
        "BBB": _frame(_dip(n=260, depth=0.025, offset=130), start="2023-06-01"),
    }
    with patch("scripts.backtest_engine.yf.download", side_effect=_download(frames)) as asked:
        run = client.post("/api/backtest/portfolio", json=_body()).json()
        downloads = asked.call_count
        near = client.post("/api/backtest/portfolio/nearby", json=_body())
        assert asked.call_count == downloads        # not a second time
    assert near.status_code == 200, near.text
    rows = near.json()["rows"]
    assert rows[0]["label"] == "Your settings"
    assert rows[0]["return_pct"] == run["total_return_pct"]
    assert len(rows) > 4


def test_a_number_json_cannot_carry_is_refused_not_an_error(client):
    answer = client.post(
        "/api/backtest/portfolio", content='{"start_date": [1e999]}',
        headers={"content-type": "application/json"},
    )
    assert answer.status_code == 422
    first = answer.json()["detail"][0]
    assert first["loc"] == ["body", "start_date"] and first["msg"]
