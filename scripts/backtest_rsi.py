#!/usr/bin/env python3
"""RSI Mean Reversion Strategy Backtest

The decision logic lives in `RSIMeanReversionBacktest`; the money-side
accounting is `scripts.backtest_engine.run_simulation()`, shared with every
other backtest strategy. `_run_simulation()` stays as the RSI-flavoured
entry both the CLI (`python -m scripts.backtest_rsi`) and the parity tests
call, so CLI and web produce identical results from identical input data.
"""

import sys
from datetime import datetime, timedelta
from pathlib import Path
from typing import TYPE_CHECKING, Iterator, Optional

import pandas as pd
import yfinance as yf

sys.path.insert(0, str(Path(__file__).parent.parent))

from src.strategy.rsi_rules import (
    RSIBase,
    calculate_rsi,
    as_levels,
    price_at_rsi,
    resolve_buy_stage,
    resolve_sell_stage,
    resolve_stop_loss_stage,
    resolve_take_profit_stage,
    rsi_bases,
)
from scripts._backtest_seed import BACKTEST_STRATEGIES
from scripts.backtest_engine import (  # noqa: F401  (re-exported for callers)
    WARMUP_DAYS,
    BacktestSignal,
    BacktestStrategy,
    Trade,
    get_yfinance_symbol,
    load_price_history,
    run_simulation,
    run_symbol_async,
)

if TYPE_CHECKING:
    from src.data.storage import Storage


# What a day's RSI starts from, carried on each row (see rsi_bases)
_BASE_COLUMNS = ("RSI_close", "RSI_gains", "RSI_losses")


class RSIMeanReversionBacktest(BacktestStrategy):
    """Averaging-down buy ladder + staged RSI sells + PnL ladders.

    Mirrors src/strategy/builtin/rsi_mean_reversion.py bar for bar — see
    tests/test_live_backtest_parity.py, which asserts the two agree.
    """

    key = "rsi"
    uses_rsi_params = True

    def __init__(self, params: dict | None = None):
        super().__init__(params)
        p = self.params
        self.rsi_period = p.get("rsi_period", 14)
        self.rsi_method = p.get("rsi_method", "wilder")
        # Explicit empty ladder = no exit on that side; missing key falls back
        # to the scalar. Must match the live strategy exactly.
        if "stop_loss_levels" in p:
            self.stop_loss_levels = p["stop_loss_levels"]
        else:
            self.stop_loss_levels = as_levels(p.get("stop_loss", -10))
        if "take_profit_levels" in p:
            self.take_profit_levels = p["take_profit_levels"]
        else:
            self.take_profit_levels = as_levels(p.get("take_profit"))
        self.cooldown_days = p.get("cooldown_days", 1)
        # Must mirror rsi_mean_reversion exactly: 0 = re-enter immediately
        # after a full exit, which is what happens when a symbol's state is
        # wiped.
        self.reentry_cooldown_days = p.get("reentry_cooldown_days", 0)
        self.stop_loss_reentry_days = p.get("stop_loss_reentry_days", 3)
        self.reset_requires_recovery = p.get("reset_requires_recovery", False)
        self.recovery_rsi = p.get("recovery_rsi", 50)
        self.avg_down_levels = p.get(
            "avg_down_levels", [[30, 0.5], [25, 0.3], [20, 0.2]],
        )
        # Same default as RSIMeanReversionStrategy.calculate_signal
        self.sell_levels = p.get(
            "sell_levels", [[70, 0.3], [75, 0.4], [80, 0.5]],
        )
        # The live bot looks at the price every few seconds, so a stop or an
        # RSI rung fires the moment its price is touched — not at the close.
        # With this on, a daily bar's open/low/high stand in for the ticks
        # (see _during_the_day). Off = decide on the close only.
        self.intrabar_exits = bool(p.get("intrabar_exits", False))

        # Ladder state
        self.buy_stage = 0
        self.sell_stage = 0
        self.tp_stage = 0
        self.sl_stage = 0
        self.last_buy_date = None
        self.last_sell_date = None
        self.last_exit_date = None
        self.last_sl_date = None
        self.last_stop_exit_date = None
        self.rsi_recovered = False
        self._stopped_today = False

    @classmethod
    def params_from_request(cls, body) -> dict:
        params = {
            "rsi_period": body.rsi_period,
            "rsi_method": body.rsi_method,
            "stop_loss": body.stop_loss,
            "take_profit": body.take_profit,
            "cooldown_days": body.cooldown_days,
            "reentry_cooldown_days": body.reentry_cooldown_days,
            "stop_loss_reentry_days": body.stop_loss_reentry_days,
            "reset_requires_recovery": body.reset_requires_recovery,
            "recovery_rsi": body.recovery_rsi,
            "avg_down_levels": body.buy_levels,
            "sell_levels": body.sell_levels,
            "intrabar_exits": body.intrabar_exits,
        }
        # A ladder, when sent, wins over its scalar exactly as in the live
        # strategy: an empty one means "no exit on that side".
        if body.stop_loss_levels is not None:
            params["stop_loss_levels"] = body.stop_loss_levels
        if body.take_profit_levels is not None:
            params["take_profit_levels"] = body.take_profit_levels
        return params

    @property
    def name(self) -> str:
        return "RSI Mean Reversion"

    def prepare(self, df: pd.DataFrame) -> pd.DataFrame:
        df["RSI"] = calculate_rsi(df["Close"], self.rsi_period, self.rsi_method)
        df[list(_BASE_COLUMNS)] = rsi_bases(
            df["Close"], self.rsi_period, self.rsi_method,
        ).to_numpy()
        return df.dropna()

    def indicator_series(self, df: pd.DataFrame) -> list[float]:
        return [round(float(r), 2) for r in df["RSI"].tolist()]

    def decide(self, date, row) -> Iterator[BacktestSignal]:
        # Optional legacy gate: require RSI to recover once after a buy
        # before cooldown can repeat the current buy stage. Default matches
        # the live bot: cooldown_days alone unlocks stage repetition.
        if (
            self.reset_requires_recovery
            and self.last_buy_date is not None
            and row["RSI"] >= self.recovery_rsi
        ):
            self.rsi_recovered = True
        self._rearm_stop(date)

        if self._has_range(row):
            yield from self._during_the_day(date, row)

        # The bot looks again every few seconds and acts on one rung at a
        # time, so a day that ends three rungs down has bought all three. A
        # bar used to give one rung only, and a crash that the bot buys in
        # full was bought a third of. Ends when nothing is left to do, or
        # nothing came of the last signal (no cash, or a buy held back).
        # The limit is for ladders that undo each other (sell all at RSI 40,
        # buy at 50), which would go round for ever.
        rungs = sum(len(levels or []) for levels in (
            self.stop_loss_levels, self.take_profit_levels,
            self.sell_levels, self.avg_down_levels,
        ))
        for _ in range(rungs):
            signal = self._next_signal(date, row)
            if signal is None:
                return
            before = self._progress()
            yield signal
            if self._progress() == before:
                return

    def _progress(self) -> tuple:
        return (
            self.pos.shares, self.buy_stage, self.sell_stage,
            self.tp_stage, self.sl_stage,
        )

    def _rearm_stop(self, date) -> None:
        """Re-arm the loss ladder cooldown_days (at least 1) after its last
        rung filled — mirrors rsi_mean_reversion."""
        if self.pos.shares > 0 and self.sl_stage > 0 and (
            self.last_sl_date is None
            or (date - self.last_sl_date).days >= max(self.cooldown_days, 1)
        ):
            self.sl_stage = 0

    def _next_signal(self, date, row) -> BacktestSignal | None:
        """What the bot does at this bar's close, one look: the twin of
        RSIMeanReversionStrategy.calculate_signal."""
        rsi = row["RSI"]

        # 1) PnL ladders. A position sits on one side of its entry, so the
        # two are mutually exclusive; losses are checked first to keep the
        # ordering explicit.
        if self.pos.shares > 0:
            pnl_pct = self.pos.pnl_pct(row["Close"])
            for levels, stage, reason, resolve in (
                (self.stop_loss_levels, self.sl_stage, "stop_loss",
                 resolve_stop_loss_stage),
                (self.take_profit_levels, self.tp_stage, "take_profit",
                 resolve_take_profit_stage),
            ):
                if not levels:
                    continue
                stage_idx, _ = resolve(pnl_pct, stage, levels)
                if stage_idx is not None:
                    return BacktestSignal(
                        side="sell",
                        portion=levels[stage_idx][1],
                        reason=reason,
                        stage=stage_idx + 1,
                        record_empty_fill=True,
                    )

        # 2) Staged RSI sells.
        if self.pos.shares > 0:
            sell_repeat_ready = (
                self.last_sell_date is not None
                and (date - self.last_sell_date).days >= max(self.cooldown_days, 1)
            )
            sell_stage_idx, _ = resolve_sell_stage(
                rsi, self.sell_stage, self.sell_levels, sell_repeat_ready,
            )
            if sell_stage_idx is not None:
                return BacktestSignal(
                    side="sell",
                    portion=self.sell_levels[sell_stage_idx][1],
                    reason=f"sell_stage_{sell_stage_idx + 1}",
                    stage=sell_stage_idx + 1,
                )

        # 3) Averaging-down buys.
        if (
            self.reentry_cooldown_days
            and self.pos.shares == 0
            and self.last_exit_date is not None
            and (date - self.last_exit_date).days < self.reentry_cooldown_days
        ):
            return None
        if (
            self.stop_loss_reentry_days
            and self.pos.shares == 0
            and self.last_stop_exit_date is not None
            and (date - self.last_stop_exit_date).days
            < self.stop_loss_reentry_days
        ):
            return None

        buy_repeat_ready = (
            self.last_buy_date is not None
            and (date - self.last_buy_date).days >= max(self.cooldown_days, 1)
            and (not self.reset_requires_recovery or self.rsi_recovered)
        )
        buy_stage_idx, _ = resolve_buy_stage(
            rsi, self.buy_stage, self.avg_down_levels, buy_repeat_ready,
        )
        if buy_stage_idx is None:
            return None
        # No averaging down inside the stop-loss zone — mirrors
        # rsi_mean_reversion.
        if (
            self.pos.shares > 0
            and self.stop_loss_levels
            and self.pos.pnl_pct(row["Close"]) <= self.stop_loss_levels[0][0]
        ):
            return None
        return BacktestSignal(
            side="buy",
            portion=self.avg_down_levels[buy_stage_idx][1],
            reason=f"avg_down_stage_{buy_stage_idx + 1}",
            stage=buy_stage_idx + 1,
        )

    def _has_range(self, row) -> bool:
        if not self.intrabar_exits:
            return False
        return all(
            k in row.index and pd.notna(row[k])
            for k in ("Open", "High", "Low", *_BASE_COLUMNS)
        )

    def _during_the_day(self, date, row) -> Iterator[BacktestSignal]:
        """What the bot does between the open and the close.

        It acts on the price it sees every few seconds. A daily bar stands
        in for that with a path: open, low, high on a day that closed up;
        open, high, low on one that closed down. Along it the stop, the
        profit target and the RSI rungs trade in the order they are touched,
        each at its own price (at the open when the bar gapped past it).

        A day whose range holds both the stop and something to sell above
        does not say which came first: the stop wins, the cautious reading.
        """
        open_, high, low = (float(row[k]) for k in ("Open", "High", "Low"))
        stop = self._stop_trigger()
        path = [open_, open_, low, high]
        if row["Close"] < open_ and not (stop is not None and low <= stop):
            path = [open_, open_, high, low]

        base = RSIBase(*(float(row[c]) for c in _BASE_COLUMNS))
        self._stopped_today = False
        for start, end in zip(path, path[1:]):
            if end <= start:
                yield from self._leg(date, base, start, end, down=True)
            if end >= start:
                yield from self._leg(date, base, start, end, down=False)

    def _leg(self, date, base, start, end, down: bool) -> Iterator[BacktestSignal]:
        """One stretch of the day, in which the price goes one way."""
        first = max if down else min        # of two triggers, the nearer one
        done: set[str] = set()
        for _ in range(12):
            exits = self._stop_trigger() if down else self._profit_trigger()
            rung = self._rung_trigger(date, base, "buy" if down else "sell")
            found = {
                name: trigger for name, trigger in (("exit", exits), ("rung", rung))
                if trigger is not None and name not in done
                and (trigger >= end if down else trigger <= end)
            }
            if not down and self._stopped_today:
                return
            if not found:
                return
            name = first(found, key=lambda n: (found[n], n == "exit" if down else n != "exit"))
            price = min(start, found[name]) if down else max(start, found[name])
            if name == "exit":
                levels, stage, reason = (
                    (self.stop_loss_levels, self.sl_stage, "stop_loss") if down
                    else (self.take_profit_levels, self.tp_stage, "take_profit")
                )
                signal = BacktestSignal(
                    side="sell", portion=levels[stage][1], reason=reason,
                    stage=stage + 1, record_empty_fill=True, price=price,
                )
            else:
                signal = self._next_signal(date, {
                    "Close": price, "RSI": self._rung_rsi(date, "buy" if down else "sell"),
                })
                if signal is None or signal.side != ("buy" if down else "sell"):
                    done.add(name)          # held back: a wait after an exit, ...
                    continue
                signal.price = price
            before = self._progress()
            yield signal
            if self._progress() == before:
                done.add(name)              # no cash, or not let through
            elif signal.reason == "stop_loss":
                self._stopped_today = True

    def _stop_trigger(self) -> float | None:
        levels = self.stop_loss_levels
        if self.pos.shares <= 0 or not levels or self.sl_stage >= len(levels):
            return None
        return self.pos.avg_price * (1 + levels[self.sl_stage][0] / 100)

    def _profit_trigger(self) -> float | None:
        levels = self.take_profit_levels
        if self.pos.shares <= 0 or not levels or self.tp_stage >= len(levels):
            return None
        return self.pos.avg_price * (1 + levels[self.tp_stage][0] / 100)

    def _rung_rsi(self, date, side: str) -> float | None:
        """The RSI at which the next rung of a ladder fires."""
        if side == "buy":
            levels, stage, last, nearer = (
                self.avg_down_levels, self.buy_stage, self.last_buy_date, max,
            )
            ready = not self.reset_requires_recovery or self.rsi_recovered
        else:
            levels, stage, last, nearer = (
                self.sell_levels, self.sell_stage, self.last_sell_date, min,
            )
            ready = self.pos.shares > 0
            if not ready:
                return None
        due = [levels[stage][0]] if stage < len(levels or []) else []
        if (
            levels and stage > 0 and ready and last is not None
            and (date - last).days >= max(self.cooldown_days, 1)
        ):
            due.append(levels[0][0])        # the ladder starts over
        return nearer(due) if due else None

    def _rung_trigger(self, date, base: RSIBase, side: str) -> float | None:
        rsi = self._rung_rsi(date, side)
        return None if rsi is None else price_at_rsi(base, rsi)

    def on_fill(self, signal, date, price, filled, shares_before) -> None:
        if signal.side == "buy":
            self.buy_stage = signal.stage
            if shares_before == 0:
                # Only a fresh entry re-arms the loss ladder
                self.sl_stage = 0
                self.last_sl_date = None
                self.sell_stage = 0
                self.last_exit_date = None
                self.last_stop_exit_date = None
            self.last_buy_date = date
            self.rsi_recovered = False
            return

        if signal.reason == "stop_loss":
            self.sl_stage = signal.stage
            self.last_sl_date = date
        elif signal.reason == "take_profit":
            self.tp_stage = signal.stage
        else:
            self.sell_stage = signal.stage
            self.last_sell_date = date

        if self.pos.shares == 0:
            self.buy_stage = 0
            self.sell_stage = 0
            self.tp_stage = 0
            self.sl_stage = 0
            self.last_sl_date = None
            self.last_sell_date = None
            self.last_exit_date = date
            self.last_stop_exit_date = (
                date if signal.reason == "stop_loss" else None
            )


def _run_simulation(
    df: pd.DataFrame,
    symbol: str,
    params: dict,
    initial_capital: float = 10_000_000,
    verbose: bool = False,
    **engine_options,
) -> dict:
    """Run the RSI Mean Reversion simulation on a price DataFrame.

    ``engine_options`` go to run_simulation (start, commission_pct, ...).
    """
    return run_simulation(
        df, symbol, RSIMeanReversionBacktest(params), initial_capital, verbose,
        **engine_options,
    )


def backtest_symbol(
    symbol: str,
    market: str,
    start_date: str,
    end_date: str,
    params: dict,
    initial_capital: float = 10_000_000,
) -> Optional[dict]:
    """CLI sync entry. yfinance only. Prints per-trade events."""
    yf_symbol = get_yfinance_symbol(symbol, market)
    print(f"\n{'='*60}")
    print(f"Backtesting {symbol} ({market.upper()})")
    print(f"{'='*60}")

    # Same warm-up as the web path, so both size up the same RSI
    start = datetime.fromisoformat(start_date)
    fetch_from = (start - timedelta(days=WARMUP_DAYS)).strftime("%Y-%m-%d")
    df = yf.download(yf_symbol, start=fetch_from, end=end_date, progress=False)
    if df.empty or df.index[-1] < pd.Timestamp(start):
        print(f"No data found for {symbol}")
        return None
    if isinstance(df.columns, pd.MultiIndex):
        df.columns = df.columns.get_level_values(0)

    traded = df[df.index >= pd.Timestamp(start)]
    print(f"Period: {traded.index[0].strftime('%Y-%m-%d')} ~ {traded.index[-1].strftime('%Y-%m-%d')}")
    print(f"Trading days: {len(traded)}")

    result = _run_simulation(
        df, symbol, params, initial_capital, verbose=True, start=start,
    )
    result["market"] = market
    result["data_source"] = "yfinance"

    print(f"\n--- Results for {symbol} ---")
    print(f"Total Return:      {result['total_return_pct']:+.2f}%")
    print(f"Buy & Hold:        {result['buy_hold_return_pct']:+.2f}%")
    print(f"Trades:            {result['num_trades']}")
    print(f"Win Rate:          {result['win_rate_pct']:.1f}%")
    return result


async def backtest_symbol_async(
    symbol: str,
    market: str,
    start_date: str,
    end_date: str,
    params: dict,
    storage: "Storage",
    initial_capital: float = 10_000_000,
) -> tuple[Optional[dict], Optional[str]]:
    """Web async entry for the RSI strategy (thin wrapper over the engine)."""
    return await run_symbol_async(
        symbol, market, start_date, end_date,
        RSIMeanReversionBacktest(params), storage, initial_capital,
    )


def main():
    start_date = datetime(2020, 1, 1)
    end_date = datetime(2023, 1, 1)

    print("=" * 60)
    print("RSI MEAN REVERSION STRATEGY BACKTEST")
    print(f"Period: {start_date.strftime('%Y-%m-%d')} ~ {end_date.strftime('%Y-%m-%d')}")
    print("=" * 60)

    all_results = []
    for strategy_config in BACKTEST_STRATEGIES:
        if not strategy_config.get("enabled"):
            continue
        market = strategy_config.get("market", "krx")
        symbols = strategy_config.get("symbols", [])
        params = strategy_config.get("params", {})
        for symbol in symbols:
            result = backtest_symbol(
                symbol=symbol, market=market,
                start_date=start_date.strftime("%Y-%m-%d"),
                end_date=end_date.strftime("%Y-%m-%d"),
                params=params, initial_capital=10_000_000,
            )
            if result:
                all_results.append(result)

    print("\n" + "=" * 60)
    print("SUMMARY")
    print("=" * 60)
    print(f"{'Symbol':<10} {'Market':<8} {'Return':>10} {'B&H':>10} {'Trades':>8} {'WinRate':>8}")
    print("-" * 60)

    total_return_sum = 0
    buy_hold_sum = 0
    for r in all_results:
        print(f"{r['symbol']:<10} {r['market'].upper():<8} {r['total_return_pct']:>+9.2f}% {r['buy_hold_return_pct']:>+9.2f}% {r['num_trades']:>8} {r['win_rate_pct']:>7.1f}%")
        total_return_sum += r["total_return_pct"]
        buy_hold_sum += r["buy_hold_return_pct"]

    if all_results:
        avg_return = total_return_sum / len(all_results)
        avg_bh = buy_hold_sum / len(all_results)
        print("-" * 60)
        print(f"{'AVERAGE':<10} {'':<8} {avg_return:>+9.2f}% {avg_bh:>+9.2f}%")
        print("\n" + "=" * 60)
        if avg_return > avg_bh:
            print(f"Strategy OUTPERFORMED Buy & Hold by {avg_return - avg_bh:.2f}%p")
        else:
            print(f"Strategy UNDERPERFORMED Buy & Hold by {avg_bh - avg_return:.2f}%p")


if __name__ == "__main__":
    main()
