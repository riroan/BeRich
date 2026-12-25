"""The backtest trades during the day, where the bot does.

The bot looks at the price every few seconds. Judged on the close alone, a
day that dipped to a rung and recovered bought nothing.
"""

import asyncio
import datetime as datetime_mod
import os
from decimal import Decimal

import numpy as np
import pandas as pd
import pytest

os.environ.setdefault("DATABASE_URL", "sqlite+aiosqlite:///:memory:")

import src.strategy.builtin.rsi_mean_reversion as live_mod
from scripts.backtest_rsi import RSIMeanReversionBacktest, _run_simulation
from src.core.types import Fill, Market, OrderSide, SignalType
from src.strategy.rsi_rules import price_at_rsi, rsi_base, rsi_bases

PARAMS = {
    "stop_loss_levels": [[-10, 1.0]], "take_profit_levels": [], "cooldown_days": 3,
    "avg_down_levels": [[30, 0.5], [25, 1.0]], "sell_levels": [[70, 0.5], [75, 1.0]],
}
QUIET = [100 + (0.5 if i % 2 else -0.5) for i in range(40)]


def _frame(last: dict, quiet=QUIET):
    idx = pd.bdate_range("2026-01-05", periods=len(quiet) + 1)
    rows = [{"Open": c, "High": c + 0.2, "Low": c - 0.2, "Close": c} for c in quiet]
    return pd.DataFrame([*rows, last], index=idx).assign(Volume=1)


def _rung(target):
    return price_at_rsi(rsi_base(pd.Series(QUIET), 14), target)


def _run(last, intraday=True, **params):
    df = _frame(last)
    strategy_params = {**PARAMS, "intrabar_exits": intraday, **params}
    return _run_simulation(df, "X", strategy_params, 10_000, start=df.index[-1])


def test_the_bases_are_what_each_morning_started_from():
    closes = pd.Series(np.random.default_rng(1).normal(100, 3, 60))
    for method in ("wilder", "cutler"):
        table = rsi_bases(closes, 14, method)
        for day in (20, 41, 59):
            assert tuple(table.iloc[day]) == pytest.approx(rsi_base(closes[:day], 14, method))


def test_a_dip_that_recovers_buys_at_the_rung():
    rung = _rung(30)
    last = {"Open": 99, "High": 100.5, "Low": rung - 0.1, "Close": 100}
    assert _run(last, intraday=False)["num_buys"] == 0
    result = _run(last)
    assert [b["price"] for b in result["buy_trades"]] == [pytest.approx(rung)]


def test_a_gap_below_the_rungs_buys_at_the_open():
    last = {"Open": 86.0, "High": 87, "Low": 85.5, "Close": 86.5}
    assert _rung(25) > 86
    result = _run(last)
    assert [b["price"] for b in result["buy_trades"]] == [86.0, 86.0]


def test_shares_bought_on_the_way_down_can_be_stopped_the_same_day():
    """RSI 30, then RSI 25, then 10% below what they cost on average."""
    last = {"Open": 99, "High": 99.2, "Low": 80, "Close": 81}
    result = _run(last)
    assert result["num_buys"] == 2 and result["num_stop_losses"] == 1
    paid = np.average([b["price"] for b in result["buy_trades"]], weights=[1, 1])
    [stop] = [t for t in result["sell_trades"] if t["reason"] == "stop_loss"]
    assert stop["price"] == pytest.approx(paid * 0.9, rel=0.01)


def test_the_day_goes_through_its_low_before_its_high_when_it_closed_up():
    class Path(RSIMeanReversionBacktest):
        def _leg(self, date, base, start, end, down):
            self.legs.append((start, end, down))
            return iter(())

    for close, legs in ((101, [(100, 98), (98, 103)]), (99, [(100, 103), (103, 98)])):
        strategy = Path({**PARAMS, "intrabar_exits": True})
        strategy.legs = []
        df = strategy.prepare(_frame({"Open": 100, "High": 103, "Low": 98, "Close": close}))
        from scripts.backtest_engine import Position
        strategy.bind(Position())
        list(strategy.decide(df.index[-1], df.iloc[-1]))
        assert [leg[:2] for leg in strategy.legs if leg[0] != leg[1]] == legs


class _Clock(datetime_mod.datetime):
    _now = datetime_mod.datetime(2026, 1, 5)

    @classmethod
    def now(cls, tz=None):
        return cls._now


async def _live_return(paths, index, start) -> float:
    """The live strategy fed every tick, sized as the backtest sizes."""
    strategy = live_mod.RSIMeanReversionStrategy(
        symbols=["X"], market=Market.NASDAQ, params=PARAMS,
    )
    cash, closes = 1e6, [p[-1] for p in paths]
    for day in range(start, len(paths)):
        strategy._daily_bars["X"] = pd.DataFrame({"close": closes[:day]}, index=index[:day])
        for minute, price in enumerate(paths[day]):
            _Clock._now = index[day].to_pydatetime() + datetime_mod.timedelta(minutes=minute)
            strategy.update_daily_close("X", price)
            for _ in range(4):
                signal = await strategy.calculate_signal("X")
                if signal is None:
                    break
                if signal.signal_type is SignalType.ENTRY_LONG:
                    side, shares = OrderSide.BUY, int(cash * signal.strength / price)
                    if shares <= 0:
                        break
                else:
                    held = strategy.get_position("X")
                    side = OrderSide.SELL
                    shares = max(int(held * Decimal(str(signal.strength))), 1)
                cash += (-1 if side == OrderSide.BUY else 1) * shares * price
                await strategy.on_fill(Fill(
                    "1", "X", Market.NASDAQ, side, shares, Decimal(str(price)),
                    Decimal("0"), _Clock._now, metadata=signal.metadata,
                ))
    return ((cash + strategy.get_position("X") * closes[-1]) / 1e6 - 1) * 100


def test_it_comes_closer_to_the_bot_than_the_close_alone(monkeypatch):
    monkeypatch.setattr(live_mod, "datetime", _Clock)
    errors = {True: [], False: []}
    for seed in range(4):
        rng, price, paths = np.random.default_rng(seed), 100.0, []
        for _ in range(70):
            steps = rng.normal(0, 0.03 / np.sqrt(10), 10)
            paths.append(price * np.exp(rng.normal(0, 0.008) + np.cumsum([0, *steps])))
            price = paths[-1][-1]
        index = pd.bdate_range("2026-01-05", periods=len(paths))
        df = pd.DataFrame({
            "Open": [p[0] for p in paths], "High": [p.max() for p in paths],
            "Low": [p.min() for p in paths], "Close": [p[-1] for p in paths], "Volume": 1,
        }, index=index)
        live = asyncio.run(_live_return(paths, index, 25))
        for intraday, found in errors.items():
            result = _run_simulation(
                df.copy(), "X", {**PARAMS, "intrabar_exits": intraday}, 1e6, start=index[25],
            )
            found.append(abs(result["total_return_pct"] - live))
    assert np.mean(errors[True]) < 0.6 * np.mean(errors[False]), errors
