"""The same portfolio backtest with settings near the ones in use.

One result does not say whether it comes from the settings or from luck. If
moving the RSI levels by five points turns a good result into a bad one, the
good one was luck. Each variant changes one thing and leaves the rest.
"""

from __future__ import annotations

import copy
from collections.abc import Callable, Iterator

import pandas as pd

from scripts.backtest_engine import run_portfolio_simulation
from scripts.backtest_registry import build_backtest

RSI_STEP = 5
# A stop that sells everything, in % from the average price; None is no stop
STOPS = (None, -10.0, -20.0)


def _shifted(field: str, default: list, by: int) -> Callable[[dict], dict]:
    def change(params: dict) -> dict:
        levels = params.get(field, default)
        return {**params, field: [
            [min(max(level + by, 1), 99), portion] for level, portion in levels
        ]}
    return change


def _stopped(at: float | None) -> Callable[[dict], dict]:
    def change(params: dict) -> dict:
        rest = {k: v for k, v in params.items() if k != "stop_loss"}
        return {**rest, "stop_loss_levels": None if at is None else [[at, 1.0]]}
    return change


def variants() -> Iterator[tuple[str, Callable[[dict], dict]]]:
    buys = [[30, 0.5], [25, 0.3], [20, 0.2]]        # the strategy's defaults
    sells = [[70, 0.3], [75, 0.4], [80, 0.5]]
    for by, way in ((-RSI_STEP, "lower"), (RSI_STEP, "higher")):
        yield f"Buy RSI {RSI_STEP} {way}", _shifted("avg_down_levels", buys, by)
    for by, way in ((-RSI_STEP, "lower"), (RSI_STEP, "higher")):
        yield f"Sell RSI {RSI_STEP} {way}", _shifted("sell_levels", sells, by)
    for at in STOPS:
        yield ("No stop loss" if at is None else f"Stop loss {at:g}%"), _stopped(at)


def _stop_of(params: dict) -> list | None:
    if "stop_loss_levels" in params:
        levels = params["stop_loss_levels"]
    else:
        levels = [[float(params.get("stop_loss", -10)), 1.0]]
    # -100% can never be reached: that is how a stop is switched off
    return [[float(at), float(part)] for at, part in levels or [] if at > -100] or None


def _same(a: dict, b: dict) -> bool:
    keys = ("avg_down_levels", "sell_levels")
    return _stop_of(a) == _stop_of(b) and all(a.get(k) == b.get(k) for k in keys)


def _row(label: str, result: dict, capital: float) -> dict:
    equity = result["equity"]
    # The two halves of the time apart: good in only one of them is luck too
    middle = equity[len(equity) // 2] if equity else capital
    return {
        "label": label,
        "return_pct": result["total_return_pct"],
        "max_drawdown_pct": result["max_drawdown_pct"],
        "first_half_pct": round((middle / capital - 1) * 100, 4) if capital else 0.0,
        "second_half_pct": round((equity[-1] / middle - 1) * 100, 4) if equity and middle else 0.0,
        "num_trades": result["num_buys"] + result["num_sells"],
        "win_rate_pct": result["win_rate_pct"],
    }


def compare_nearby(
    frames: dict[str, pd.DataFrame],
    keys: dict[str, str],
    params: dict[str, dict],
    weights: dict[str, float],
    initial_capital: float,
    **options,
) -> list[dict]:
    """The settings in use first, then one row for each variant that differs.

    ``keys`` and ``params`` are each symbol's backtest key and parameters.
    A Heikin-Ashi flip has none of these settings and trades on unchanged.
    """
    def run(settings: dict[str, dict]) -> dict:
        return run_portfolio_simulation(
            frames,
            {s: build_backtest(keys[s], copy.deepcopy(settings[s])) for s in frames},
            weights, initial_capital=initial_capital, **options,
        )

    rows = [_row("Your settings", run(params), initial_capital)]
    for label, change in variants():
        changed = {
            s: change(params[s]) if "rsi" in keys[s] else params[s] for s in frames
        }
        if all(_same(changed[s], params[s]) for s in frames):
            continue
        rows.append(_row(label, run(changed), initial_capital))
    return rows
