"""Backtest fidelity: what the simulator must share with the live bot.

Found in a QA pass: the web backtest collapsed the live stop ladder to a
single full exit, started trading on an unconverged RSI, decided only on
the close, charged no costs, and sized against the starting capital
rather than the account. These pin the fixes.
"""

from __future__ import annotations

import asyncio
import datetime as datetime_mod
from datetime import datetime
from unittest.mock import AsyncMock, MagicMock, patch

import numpy as np
import pandas as pd
import pytest

import src.strategy.builtin.rsi_mean_reversion as rsi_mod
from scripts.backtest_engine import WARMUP_DAYS, load_price_history, run_simulation
from scripts.backtest_ha import HeikinAshiFlipBacktest
from scripts.backtest_rsi import RSIMeanReversionBacktest, _run_simulation
from src.strategy.rsi_rules import calculate_rsi
from src.web.app import BacktestRequest

BASE = {
    "rsi_period": 14, "cooldown_days": 1,
    "avg_down_levels": [[35, 0.3], [30, 0.35], [25, 0.35]],
    "sell_levels": [[65, 0.3], [70, 0.3], [75, 0.4]],
}


def _frame(closes, start="2022-01-03", low=None, high=None, open_=None):
    idx = pd.bdate_range(start=start, periods=len(closes))
    c = pd.Series(closes, index=idx, dtype=float)
    return pd.DataFrame({
        "Open": c if open_ is None else pd.Series(open_, index=idx, dtype=float),
        "High": c if high is None else pd.Series(high, index=idx, dtype=float),
        "Low": c if low is None else pd.Series(low, index=idx, dtype=float),
        "Close": c, "Volume": 1000,
    }, index=idx)


def _walk(n, seed, vol=0.02):
    rng = np.random.default_rng(seed)
    return list(100 * np.exp(np.cumsum(rng.normal(0, vol, n))))


def _req(**overrides) -> BacktestRequest:
    return BacktestRequest(**{
        "symbol": "AAPL", "market": "nasdaq",
        "start_date": "2024-01-01", "end_date": "2024-06-01", **overrides,
    })


# ---------- the live PnL ladders reach the simulator ----------

def test_request_ladders_replace_the_scalars():
    body = _req(
        stop_loss=-20, stop_loss_levels=[[-20, 0.3]],
        take_profit_levels=[[10, 0.5], [20, 1.0]], reentry_cooldown_days=2,
    )
    strategy = RSIMeanReversionBacktest(
        RSIMeanReversionBacktest.params_from_request(body)
    )
    assert strategy.stop_loss_levels == [[-20, 0.3]]
    assert strategy.take_profit_levels == [[10, 0.5], [20, 1.0]]
    assert strategy.reentry_cooldown_days == 2


def test_an_empty_ladder_turns_that_exit_off():
    body = _req(stop_loss=-20, stop_loss_levels=[], sell_levels=[])
    strategy = RSIMeanReversionBacktest(
        RSIMeanReversionBacktest.params_from_request(body)
    )
    assert strategy.stop_loss_levels == [] and strategy.sell_levels == []


def test_without_ladders_the_scalar_still_applies():
    strategy = RSIMeanReversionBacktest(
        RSIMeanReversionBacktest.params_from_request(_req(stop_loss=-15))
    )
    assert strategy.stop_loss_levels == [[-15.0, 1.0]]


def test_a_partial_stop_ladder_is_not_a_full_exit():
    # The slide that showed the gap: -60.75% as one full exit, -40.37% as
    # the live 30% ladder.
    closes = [100] * 30 + [100 * (1 - 0.012 * i) for i in range(1, 60)]
    scalar = _run_simulation(_frame(closes), "X", {**BASE, "stop_loss": -20})
    ladder = _run_simulation(
        _frame(closes), "X", {**BASE, "stop_loss_levels": [[-20, 0.3]]},
    )
    assert ladder["num_stop_losses"] > scalar["num_stop_losses"]
    assert ladder["total_return_pct"] != scalar["total_return_pct"]


# ---------- request validation ----------

@pytest.mark.parametrize("field, levels", [
    ("buy_levels", [[30], [25, 0.3]]),                 # not a pair
    ("buy_levels", [[25, 0.5], [30, 0.5]]),            # shallower second rung
    ("sell_levels", [[70, 0.5], [65, 0.5]]),
    ("stop_loss_levels", [[-20, 0.5], [-10, 0.5]]),
    ("stop_loss_levels", [[5, 1.0]]),                  # a stop above entry
    ("take_profit_levels", [[20, 0.5], [10, 0.5]]),
    ("sell_levels", [[70, 1.5]]),                      # portion over 100%
])
def test_malformed_ladders_are_rejected_with_a_reason(field, levels):
    with pytest.raises(ValueError, match="level_invalid"):
        _req(**{field: levels})


def test_settings_the_live_bot_allows_are_accepted():
    body = _req(cooldown_days=0, sell_levels=[], buy_levels=[[30, 1.0]])
    assert body.cooldown_days == 0 and body.sell_levels == []


# ---------- warm-up ----------

def test_the_first_tradable_bar_has_a_converged_rsi():
    closes = _walk(400, seed=3)
    df = _frame(closes, start="2021-01-04")
    start = df.index[200].to_pydatetime()

    result = _run_simulation(df, "X", BASE, start=start)

    assert result["dates"][0] == df.index[200].strftime("%Y-%m-%d")
    assert len(result["dates"]) == 200
    full = calculate_rsi(df["Close"], 14)
    assert result["rsi_values"][0] == pytest.approx(float(full.iloc[200]), abs=0.01)
    # Buy & hold is measured over the same bars the strategy could trade
    expected = (closes[-1] - closes[200]) / closes[200] * 100
    assert result["buy_hold_return_pct"] == pytest.approx(expected, abs=1e-3)


def test_nothing_trades_before_the_start_date():
    # RSI collapses during the warm-up; no buy may be booked there
    closes = [100] * 20 + [100 * (1 - 0.02 * i) for i in range(1, 31)] + [40] * 60
    df = _frame(closes, start="2022-01-03")
    start = df.index[60].to_pydatetime()

    result = _run_simulation(df, "X", BASE, start=start)

    assert all(b["date"] >= df.index[60].strftime("%Y-%m-%d")
               for b in result["buy_trades"])


def test_history_is_loaded_from_before_the_start_date():
    storage = MagicMock(get_bars=AsyncMock(return_value=[]))
    idx = pd.bdate_range("2023-06-01", periods=260)
    frame = pd.DataFrame({"Close": np.linspace(100, 120, 260)}, index=idx)

    with patch("scripts.backtest_engine.yf.download", return_value=frame) as dl:
        df, source = asyncio.run(
            load_price_history("AAPL", "nasdaq", "2024-01-02", "2024-06-01", storage)
        )

    assert source == "yfinance"
    wanted = datetime(2024, 1, 2) - datetime_mod.timedelta(days=WARMUP_DAYS)
    assert dl.call_args.kwargs["start"] == wanted.strftime("%Y-%m-%d")
    assert storage.get_bars.await_args.kwargs["start"] == wanted


def test_only_warm_up_bars_is_no_data():
    storage = MagicMock(get_bars=AsyncMock(return_value=[]))
    idx = pd.bdate_range("2023-06-01", periods=30)   # ends before the start
    frame = pd.DataFrame({"Close": np.linspace(100, 120, 30)}, index=idx)

    with patch("scripts.backtest_engine.yf.download", return_value=frame):
        df, source = asyncio.run(
            load_price_history("AAPL", "nasdaq", "2024-01-02", "2024-06-01", storage)
        )

    assert source == "none" and df.empty


# ---------- intraday exits ----------

def _stop_case(intrabar: bool):
    # Bought at 100 on bar 40. Bar 45 dips to 78 intraday and closes at 95.
    closes = [100] * 40 + [100, 99, 98, 97, 96, 95] + [95] * 5
    lows = list(closes)
    lows[45] = 78
    params = {
        **BASE, "avg_down_levels": [[101, 1.0]], "sell_levels": [],
        "stop_loss_levels": [[-20, 1.0]], "intrabar_exits": intrabar,
    }
    return _run_simulation(_frame(closes, low=lows), "X", params)


def test_a_stop_touched_intraday_fires_at_its_trigger_price():
    result = _stop_case(intrabar=True)
    stops = [t for t in result["trades"] if t.sell_reason == "stop_loss"]
    assert len(stops) == 1
    assert stops[0].sell_price == pytest.approx(stops[0].buy_price * 0.8)
    assert stops[0].pnl_pct == pytest.approx(-20.0)


def test_close_only_mode_misses_that_stop():
    assert _stop_case(intrabar=False)["num_stop_losses"] == 0


def test_a_gap_through_the_stop_fills_at_the_open():
    closes = [100] * 40 + [100, 99, 98] + [70] + [70] * 5
    opens = list(closes)
    opens[43] = 72           # gapped below the -20% level of 80
    lows = list(closes)
    lows[43] = 69
    params = {
        **BASE, "avg_down_levels": [[101, 1.0]], "sell_levels": [],
        "stop_loss_levels": [[-20, 1.0]], "intrabar_exits": True,
    }
    result = _run_simulation(_frame(closes, low=lows, open_=opens), "X", params)
    stop = next(t for t in result["trades"] if t.sell_reason == "stop_loss")
    assert stop.sell_price == pytest.approx(72)


def test_take_profit_fires_on_the_intraday_high():
    closes = [100] * 40 + [100] * 6
    highs = list(closes)
    highs[44] = 112
    params = {
        **BASE, "avg_down_levels": [[101, 1.0]], "sell_levels": [],
        "stop_loss_levels": [], "take_profit_levels": [[10, 1.0]],
        "intrabar_exits": True,
    }
    result = _run_simulation(_frame(closes, high=highs), "X", params)
    tp = next(t for t in result["trades"] if t.sell_reason == "take_profit")
    assert tp.sell_price == pytest.approx(110)


# ---------- costs, sizing, data ----------

def test_costs_reduce_the_return_and_are_reported():
    closes = _walk(300, seed=7, vol=0.03)
    free = _run_simulation(_frame(closes), "X", BASE)
    paid = _run_simulation(
        _frame(closes), "X", BASE, commission_pct=0.25, slippage_pct=0.1,
    )
    assert free["total_fees"] == 0
    assert paid["total_fees"] > 0
    assert paid["total_return_pct"] < free["total_return_pct"]


def test_a_buy_never_spends_more_than_the_cash_including_commission():
    result = _run_simulation(
        _frame([100] * 40 + [100] * 5), "X",
        {**BASE, "avg_down_levels": [[101, 1.0]], "sell_levels": [], "stop_loss_levels": []},
        initial_capital=10_000, commission_pct=1.0,
    )
    # 10,000 / (100 × 1.01) = 99 shares, not 100
    assert result["trades"][0].shares == 99
    assert result["final_capital"] >= 0


def test_sizing_follows_the_account_value_like_the_live_bot():
    # First rung buys 50% of the cash, the second 50% of what is LEFT
    # (account value − held value), not 50% of the starting capital's room.
    closes = [100] * 40 + [100, 100] + [100] * 3
    strategy = RSIMeanReversionBacktest({
        **BASE, "cooldown_days": 365, "sell_levels": [], "stop_loss_levels": [],
        "avg_down_levels": [[101, 0.5], [101, 0.5]],
    })
    result = run_simulation(_frame(closes), "X", strategy, initial_capital=10_000)
    assert [b["stage"] for b in result["buy_trades"]][:2] == [1, 2]
    sold = sum(t.shares for t in result["trades"])
    assert sold == 50 + 25


def test_a_zero_price_bar_is_dropped_not_traded():
    closes = _walk(120, seed=3)
    clean = _run_simulation(_frame(closes), "X", BASE)
    closes[70] = 0.0
    dirty = _run_simulation(_frame(closes), "X", BASE)
    assert len(dirty["dates"]) == len(clean["dates"]) - 1
    assert all(t.sell_price > 0 for t in dirty["trades"])
    assert dirty["total_return_pct"] > -50


def test_win_rate_ignores_the_forced_close_at_the_end():
    # One winning staged sell, then the rest is force-closed at a loss
    closes = [100] * 30 + [100 * (1 - 0.02 * i) for i in range(1, 16)]
    closes += [closes[-1] * (1 + 0.03 * i) for i in range(1, 12)] + [60] * 3
    result = _run_simulation(_frame(closes), "X", {**BASE, "stop_loss_levels": []})
    reasons = [t.sell_reason for t in result["trades"]]
    assert "end_of_period" in reasons and len(reasons) > 1
    decided = [t for t in result["trades"] if t.sell_reason != "end_of_period"]
    wins = sum(1 for t in decided if t.pnl_pct > 0)
    assert result["win_rate_pct"] == pytest.approx(wins / len(decided) * 100, abs=0.01)


def test_heikin_ashi_fills_at_the_next_open():
    n = HeikinAshiFlipBacktest.WARMUP_BARS + 30
    closes = [100 - i * 0.5 for i in range(n // 2)]
    closes += [closes[-1] + i * 1.0 for i in range(1, n - n // 2 + 1)]
    opens = [c - 0.3 for c in closes]
    highs = [max(o, c) + 0.2 for o, c in zip(opens, closes)]
    lows = [min(o, c) - 0.2 for o, c in zip(opens, closes)]
    df = _frame(closes, open_=opens, high=highs, low=lows)

    result = run_simulation(df, "X", HeikinAshiFlipBacktest())

    assert result["buy_trades"], "the series must flip up at least once"
    first = result["buy_trades"][0]
    day = pd.Timestamp(first["date"])
    assert first["price"] == pytest.approx(float(df.loc[day, "Open"]))


@pytest.fixture(autouse=True)
def _real_clock(monkeypatch):
    # Other modules freeze the strategy clock; make sure it is the real one
    monkeypatch.setattr(rsi_mod, "datetime", datetime_mod.datetime)


# ---------- end to end through the API ----------

def test_api_runs_the_live_ladders_from_the_requested_start(tmp_path, monkeypatch):
    from fastapi.testclient import TestClient

    from src.web import app as web_app

    monkeypatch.setattr(web_app, "AUTH_PASSWORD", "test")
    monkeypatch.setattr(web_app, "MOCK_MODE", True)
    state = web_app.DashboardState()
    state.db_url = f"sqlite+aiosqlite:///{tmp_path / 'api.db'}"
    monkeypatch.setattr(web_app, "dashboard_state", state)

    # A long slide from the requested start, after 200 quiet warm-up days
    idx = pd.bdate_range("2023-06-01", periods=260)
    closes = [100 + (0.4 if i % 2 else -0.4) for i in range(160)]
    closes += [100 * (1 - 0.008 * i) for i in range(1, 101)]
    c = pd.Series(closes, index=idx, dtype=float)
    frame = pd.DataFrame(
        {"Open": c, "High": c * 1.005, "Low": c * 0.995, "Close": c, "Volume": 1000},
        index=idx,
    )
    start = idx[150].strftime("%Y-%m-%d")
    body = {
        "symbol": "TEST", "market": "nasdaq", "start_date": start,
        "end_date": "2024-06-01", "initial_capital": 100000,
        "stop_loss": -20, "stop_loss_levels": [[-10, 0.3]],
        "buy_levels": [[35, 0.5], [30, 0.5]], "sell_levels": [],
        "commission_pct": 0.25,
    }

    with patch("scripts.backtest_engine.yf.download", return_value=frame):
        with TestClient(web_app.create_app()) as client:
            response = client.post("/api/backtest", json=body)

    assert response.status_code == 200, response.text
    result = response.json()
    assert result["dates"][0] == start
    assert result["num_stop_losses"] > 1          # a 30% ladder, not one exit
    assert result["total_fees"] > 0
    assert "trades" not in result
