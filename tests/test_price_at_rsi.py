"""The price at which a rung fires today is the exact inverse of the RSI the
strategy trades by."""

import random
from datetime import datetime
from decimal import Decimal

import pandas as pd
import pytest

from src.core.types import Bar, Market
from src.strategy.builtin.rsi_mean_reversion import RSIMeanReversionStrategy
from src.strategy.rsi_rules import RSIBase, calculate_rsi, price_at_rsi, rsi_base
from src.web.app import DashboardState


@pytest.mark.parametrize("method", ["wilder", "cutler"])
@pytest.mark.parametrize("period", [7, 14])
def test_the_rsi_at_that_price_is_the_target(method, period):
    rng = random.Random(period)
    for _ in range(40):
        closes = [100.0]
        for _ in range(rng.randint(period + 1, 99)):
            closes.append(closes[-1] * (1 + rng.gauss(0, 0.02)))
        base = rsi_base(pd.Series(closes), period, method)
        for target in (20, 30, 35, 50, 65, 80):
            price = price_at_rsi(base, target)
            if price is None:
                continue        # below zero: this one is out of reach today
            rsi = calculate_rsi(pd.Series([*closes, price]), period, method)
            assert rsi.iloc[-1] == pytest.approx(target, abs=1e-6)


def test_out_of_reach_is_none():
    assert price_at_rsi(RSIBase(10.0, 500.0, 1.0), 30) is None     # below zero
    assert price_at_rsi(RSIBase(10.0, 1.0, 1.0), 0) is None
    assert rsi_base(pd.Series([1.0] * 14), 14) is None              # too few days


def test_the_strategy_reaches_its_rung_at_the_price_shown():
    strategy = RSIMeanReversionStrategy(symbols=["AAPL"], market=Market.NASDAQ)
    rng, price, bars = random.Random(3), 100.0, []
    for day in pd.bdate_range("2026-08-03", periods=90):
        price *= 1 + rng.gauss(0, 0.015)
        p = Decimal(str(round(price, 2)))
        bars.append(Bar("AAPL", Market.NASDAQ, p, p, p, p, 1, day.to_pydatetime(), "1d"))
    strategy.initialize({"AAPL": bars})

    state = DashboardState()
    state.update_rsi("AAPL", 50.0, base=strategy.get_rsi_base("AAPL"))
    at = state.price_at_rsi("AAPL", 30)
    strategy.update_daily_close("AAPL", at)
    assert strategy.get_current_rsi("AAPL") == pytest.approx(30)
    assert state.price_at_rsi("MSFT", 30) is None and state.price_at_rsi("AAPL", None) is None


def test_positions_carry_the_price_of_their_next_rungs():
    state = DashboardState()
    state.last_update = datetime.now()
    state.symbol_params = {"AAPL": {
        "avg_down_levels": [[35, 0.5], [30, 0.5]], "sell_levels": [[65, 1.0]],
        "stop_loss_levels": [],
    }}
    state.traded_symbols = {"AAPL"}
    state.rsi_bases["AAPL"] = RSIBase(100.0, 13.0, 13.0)
    state.replace_positions_from_records([{
        "symbol": "AAPL", "market": "nasdaq", "quantity": 5, "avg_price": 100.0,
        "current_price": 100.0, "pnl": 0.0, "pnl_pct": 0.0, "buy_stage": 1,
        "last_buy_date": datetime.now().isoformat(), "stage_cooldown_days": 3,
    }])
    state.apply_position_plans()
    pos = state.positions["AAPL"]
    assert (pos.next_buy_rsi, pos.next_buy_stage, pos.next_sell_stage) == (30, 2, 1)
    # RSI 30: losses 13 * 70/30 = 30.33, so 17.33 more than there are
    assert pos.next_buy_price == pytest.approx(100 - (13 * 70 / 30 - 13))
    assert pos.next_sell_price == pytest.approx(100 + (13 * 65 / 35 - 13))

    state.traded_symbols = set()        # switched off: nothing fires
    state.apply_position_plans()
    assert state.positions["AAPL"].next_buy_price is None
