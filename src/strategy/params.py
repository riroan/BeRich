"""Shape and range checks for saved strategy parameters.

Saved parameters are read by the live strategies, by every dashboard page
and by the backtests, and are hot-reloaded into the running bot the moment
they are stored. A value of the wrong shape therefore breaks all of them at
once, so nothing is stored without passing through here.

Unknown keys are left alone: a strategy may read parameters this module has
never heard of.
"""

from __future__ import annotations

import math
from typing import Any

MAX_LEVELS = 10

# name: (lowest, highest)
_INTS = {
    "rsi_period": (1, 100),
    # At least a day: the ladders re-arm after it, and 0 re-armed them on
    # the next tick
    "cooldown_days": (1, 365),
    "reentry_cooldown_days": (0, 365),
    "stop_loss_reentry_days": (0, 365),
    "fast_ma": (1, 500),
    "slow_ma": (1, 500),
}
# name: (lowest, highest, may be null)
_NUMBERS = {
    "stop_loss": (-100.0, -0.01, True),
    "take_profit": (0.01, 1000.0, True),
    "recovery_rsi": (0.0, 100.0, False),
}
# name: (label, thresholds must get ..., lowest, highest)
_LADDERS = {
    "avg_down_levels": ("Buy levels", "lower", 0.0, 100.0),
    "sell_levels": ("Sell levels", "higher", 0.0, 100.0),
    "stop_loss_levels": ("Stop loss levels", "lower", -100.0, -0.01),
    "take_profit_levels": ("Take profit levels", "higher", 0.01, 1000.0),
}


def _is_number(value: Any) -> bool:
    return (
        isinstance(value, (int, float))
        and not isinstance(value, bool)
        and math.isfinite(value)
    )


def _check_ladder(name: str, levels: Any) -> None:
    label, deeper, low, high = _LADDERS[name]
    if not isinstance(levels, list):
        raise ValueError(f"{label} must be a list of [threshold, portion] rows")
    if len(levels) > MAX_LEVELS:
        raise ValueError(f"{label} can have at most {MAX_LEVELS} rows")
    previous = None
    for index, level in enumerate(levels, start=1):
        if (
            not isinstance(level, (list, tuple))
            or len(level) != 2
            or not all(_is_number(v) for v in level)
        ):
            raise ValueError(f"{label} row {index} must be two numbers")
        threshold, portion = level
        if not (low <= threshold <= high):
            raise ValueError(
                f"{label} row {index}: {threshold:g} must be between "
                f"{low:g} and {high:g}"
            )
        # 0% is not "off": a sell rung of 0 used to sell everything, and a
        # buy rung of 0 can never fill, which stalls the ladder at that rung
        if not (0 < portion <= 1.001):
            raise ValueError(
                f"{label} row {index}: portion must be above 0% and at most "
                f"100% (remove the row to switch it off)"
            )
        # A later rung that is not deeper than the one before can never fire
        if previous is not None and (
            threshold >= previous if deeper == "lower" else threshold <= previous
        ):
            raise ValueError(f"{label} must get {deeper} row by row")
        previous = threshold


def validate_strategy_params(params: Any) -> dict:
    """Return params unchanged, or raise ValueError saying what is wrong."""
    if not isinstance(params, dict):
        raise ValueError("params must be an object")

    for name, (low, high) in _INTS.items():
        if name not in params:
            continue
        value = params[name]
        if not _is_number(value) or value != int(value):
            raise ValueError(f"{name} must be a whole number")
        if not (low <= value <= high):
            raise ValueError(f"{name} must be between {low} and {high}")

    for name, (low_f, high_f, nullable) in _NUMBERS.items():
        if name not in params:
            continue
        value = params[name]
        if value is None and nullable:
            continue
        if not _is_number(value):
            raise ValueError(f"{name} must be a number")
        if not (low_f <= value <= high_f):
            raise ValueError(f"{name} must be between {low_f:g} and {high_f:g}")

    if "rsi_method" in params and params["rsi_method"] not in ("wilder", "cutler"):
        raise ValueError("rsi_method must be 'wilder' or 'cutler'")
    if "reset_requires_recovery" in params and not isinstance(
        params["reset_requires_recovery"], bool,
    ):
        raise ValueError("reset_requires_recovery must be true or false")

    for name in _LADDERS:
        if name in params:
            _check_ladder(name, params[name])

    return params
