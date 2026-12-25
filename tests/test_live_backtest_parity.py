"""The live strategy and the backtest simulator must decide identically.

`src/strategy/rsi_rules.py` says so in its docstring, but nothing enforced it:
the two run different loops over the same resolvers. This replays one close
series through both and compares the decisions.

It is also the characterization gate for refactoring. A refactor that changes
what the bot trades fails `test_decision_sequence_is_unchanged`, even if both
implementations change together and parity still holds.
"""

from __future__ import annotations

import asyncio
import datetime as datetime_mod
import os
import random
from decimal import Decimal

import pandas as pd
import pytest
os.environ.setdefault("DATABASE_URL", "sqlite+aiosqlite:///:memory:")

import src.strategy.builtin.rsi_mean_reversion as rsi_mod  # noqa: E402
from scripts.backtest_rsi import _run_simulation  # noqa: E402
from src.core.types import Fill, Market, OrderSide, SignalType  # noqa: E402
from src.strategy.builtin.rsi_mean_reversion import (  # noqa: E402
    RSIMeanReversionStrategy,
)

CAPITAL = 1_000_000.0
START = "2022-01-03"

# The live NASDAQ_RSI_MeanReversion parameters.
LIVE_PARAMS = {
    "rsi_period": 14,
    "rsi_method": "wilder",
    "stop_loss": -100,
    "cooldown_days": 3,
    "avg_down_levels": [[35, 0.5], [30, 0.7], [25, 1.0]],
    "sell_levels": [[65, 0.5], [70, 0.5], [75, 0.9]],
}


def _closes() -> list[float]:
    """Quiet, then a decline that buys the ladder down, then a long recovery."""
    base = [100 + (0.4 if i % 2 else -0.4) for i in range(30)]
    down = [100 * (1 - 0.015 * i) for i in range(1, 21)]
    up = [down[-1] * (1 + 0.018 * i) for i in range(1, 41)]
    return [round(c, 2) for c in base + down + up]


CLOSES = _closes()
INDEX = pd.bdate_range(start=START, periods=len(CLOSES))


class _FrozenClock(datetime_mod.datetime):
    """The live cooldown reads the wall clock, so a replay must own it.

    Without this the strategy cannot be driven faster than real time: every
    bar lands within milliseconds, no cooldown ever elapses, and the sell
    ladder stalls after one cycle. That is why no parity test existed.
    """

    _now = datetime_mod.datetime(2022, 1, 3)

    @classmethod
    def now(cls, tz=None):
        return cls._now


# How often the live strategy is asked on each bar. The bot asks every few
# seconds, so it gets as many turns a day as its ladders have rungs.
TICKS = 12


def _ohlc(closes=CLOSES, index=INDEX) -> pd.DataFrame:
    return pd.DataFrame(
        {
            "Open": closes,
            "High": [c * 1.01 for c in closes],
            "Low": [c * 0.99 for c in closes],
            "Close": closes,
            "Volume": [1000] * len(closes),
        },
        index=index,
    )


async def _replay_live(
    params: dict, ticks: int = TICKS, closes=CLOSES, index=INDEX,
) -> list[tuple]:
    """Drive the live strategy bar by bar, sizing exactly like the backtest.

    Sizing is deliberately copied rather than shared: the point is to hold
    everything except the trading RULES constant, so any difference that
    shows up is a rule difference.
    """
    strategy = RSIMeanReversionStrategy(
        symbols=["X"], market=Market.NASDAQ, params=params,
    )
    capital = CAPITAL
    decisions: list[tuple] = []

    for i, price in enumerate(closes):
        _FrozenClock._now = index[i].to_pydatetime()
        strategy._daily_bars["X"] = pd.DataFrame(
            {"close": closes[: i + 1]}, index=index[: i + 1],
        )
        strategy._live_price.pop("X", None)

        for _ in range(ticks):
            signal = await strategy.calculate_signal("X")
            if signal is None:
                break

            position = strategy.get_position("X")
            reason = signal.metadata.get("reason", "")

            if signal.signal_type is SignalType.ENTRY_LONG:
                # Live sizing at max_weight 100%: room = account value − held
                # value, which is the cash.
                room = capital
                quantity = int(min(room * signal.strength, capital) / price)
                if quantity <= 0:
                    break
                capital -= quantity * price
                side = OrderSide.BUY
            else:
                quantity = int(position * Decimal(str(signal.strength)))
                if quantity == 0 and position > 0:
                    quantity = 1
                if quantity <= 0:
                    break
                capital += quantity * price
                side = OrderSide.SELL

            decisions.append((i, reason, round(signal.strength, 3), quantity))
            await strategy.on_fill(Fill(
                order_id=str(i), symbol="X", market=Market.NASDAQ, side=side,
                quantity=quantity, price=Decimal(str(price)),
                commission=Decimal("0"), timestamp=index[i].to_pydatetime(),
                metadata=dict(signal.metadata), reason=reason,
            ))

    return decisions


def _replay_backtest(params: dict, closes=CLOSES, index=INDEX) -> list[tuple]:
    result = _run_simulation(
        _ohlc(closes, index), "X", params, initial_capital=CAPITAL,
    )
    bar_of = {d.date(): i for i, d in enumerate(index)}

    decisions = [
        (bar_of[pd.Timestamp(b["date"]).date()],
         f"avg_down_stage_{b['stage']}", None, None)
        for b in result["buy_trades"]
    ]
    decisions += [
        (bar_of[t.sell_date.date()], t.sell_reason,
         round(t.portion, 3), t.shares)
        for t in result["trades"] if t.sell_date is not None
    ]
    return sorted(decisions)


def _normalize(reason: str) -> str:
    """The two sides label the same event differently."""
    return reason.replace("sell_stage_", "staged_sell_")


@pytest.fixture(autouse=True)
def _frozen_clock(monkeypatch):
    monkeypatch.setattr(rsi_mod, "datetime", _FrozenClock)


def _both(params: dict) -> tuple[list, list]:
    return asyncio.run(_replay_live(params)), _replay_backtest(params)


# ---------- parity ----------

def test_sell_decisions_match_bar_for_bar():
    live, backtest = _both(LIVE_PARAMS)

    live_sells = [
        (bar, _normalize(reason), portion, qty)
        for bar, reason, portion, qty in live
        if not reason.startswith("avg_down")
    ]
    backtest_sells = [
        (bar, _normalize(reason), portion, qty)
        for bar, reason, portion, qty in backtest
        if not reason.startswith("avg_down")
    ]

    # Same bar, same rung, same portion, same share count.
    assert live_sells == backtest_sells
    assert live_sells, "fixture must actually exercise the sell ladder"


def test_buy_decisions_match_bar_for_bar():
    live, backtest = _both(LIVE_PARAMS)

    live_buys = [
        (bar, reason) for bar, reason, _, _ in live
        if reason.startswith("avg_down")
    ]
    backtest_buys = [
        (bar, reason) for bar, reason, _, _ in backtest
        if reason.startswith("avg_down")
    ]

    assert live_buys == backtest_buys
    assert live_buys, "fixture must actually exercise the buy ladder"


def test_parity_holds_without_the_cooldown_too():
    # Cooldown gates ladder repetition on both sides through different
    # clocks, so it gets its own run.
    live, backtest = _both({**LIVE_PARAMS, "cooldown_days": 0})

    def sells(rows):
        return [
            (bar, _normalize(reason), portion, qty)
            for bar, reason, portion, qty in rows
            if not reason.startswith("avg_down")
        ]

    assert sells(live) == sells(backtest)
    # Removing the gate must actually change something, or this run is just
    # the previous test again.
    assert sells(live) != sells(asyncio.run(_replay_live(LIVE_PARAMS)))


def test_a_crash_through_several_rungs_buys_them_all():
    """The day the ladder is there for. The bot bought every rung it fell
    through; the backtest bought one and reported a different strategy."""
    closes = [100 + (0.4 if i % 2 else -0.4) for i in range(30)]
    closes += [70.0] + [70 * (1 + 0.02 * i) for i in range(1, 31)]
    index = pd.bdate_range(start=START, periods=len(closes))
    params = {**LIVE_PARAMS, "stop_loss_levels": []}

    live = asyncio.run(_replay_live(params, closes=closes, index=index))
    backtest = _replay_backtest(params, closes, index)

    first_day = [reason for bar, reason, *_ in live if bar == 30]
    assert first_day == ["avg_down_stage_1", "avg_down_stage_2", "avg_down_stage_3"]
    assert [r for bar, r, *_ in backtest if bar == 30] == first_day


def _events(rows) -> dict:
    """What happened on each bar, whichever order the lists put it in."""
    out: dict = {}
    for bar, reason, _portion, quantity in rows:
        if reason == "end_of_period":
            continue    # the simulator closing its books, not a decision
        is_buy = reason.startswith("avg_down")
        out.setdefault(bar, []).append(
            (_normalize(reason), None if is_buy else quantity)
        )
    return {bar: sorted(events, key=str) for bar, events in out.items()}


@pytest.mark.parametrize("seed", range(40))
def test_any_settings_on_any_prices_agree(seed):
    rng = random.Random(seed)
    # quiet for as long as the bot needs before it has an RSI to act on
    price, closes = 100.0, [100 + (0.4 if i % 2 else -0.4) for i in range(30)]
    for _ in range(140):
        # mostly quiet, now and then a jump big enough to cross several rungs
        step = rng.gauss(0.0, 0.02)
        if rng.random() < 0.08:
            step += rng.choice([-0.18, -0.1, 0.1, 0.16])
        price = max(price * (1 + step), 5.0)
        closes.append(round(price, 2))
    index = pd.bdate_range(start=START, periods=len(closes))

    def ladder(start, step, count, portions=(0.3, 0.5, 0.7, 1.0)):
        return [[start + step * i, rng.choice(portions)] for i in range(count)]

    params = {
        "rsi_period": rng.choice([7, 14]),
        "rsi_method": rng.choice(["wilder", "cutler"]),
        "cooldown_days": rng.choice([0, 1, 3, 7]),
        "reentry_cooldown_days": rng.choice([0, 5]),
        "stop_loss_reentry_days": rng.choice([0, 3]),
        "avg_down_levels": ladder(rng.choice([35, 30]), -5, rng.randint(1, 3)),
        "sell_levels": ladder(rng.choice([60, 70]), 5, rng.randint(0, 3)),
        "stop_loss_levels": ladder(-8, -8, rng.randint(0, 3)),
        "take_profit_levels": ladder(10, 10, rng.randint(0, 2)),
    }
    live = asyncio.run(_replay_live(params, closes=closes, index=index))
    assert _events(live) == _events(_replay_backtest(params, closes, index)), params


# ---------- characterization ----------

def test_decision_sequence_is_unchanged():
    """Golden output. Parity alone cannot catch both sides moving together.

    Update this list ONLY when a trading rule is deliberately changed, and
    say so in the commit.

    The quantities follow this file's copy of the sizing, which mirrors the
    live order manager: room = account value × max_weight − held value.
    """
    live = asyncio.run(_replay_live(LIVE_PARAMS, ticks=1))

    assert live == [
        (32, "avg_down_stage_1", 0.5, 5235),
        (33, "avg_down_stage_2", 0.7, 3723),
        (35, "avg_down_stage_3", 1.0, 1649),
        (63, "staged_sell_1", 0.5, 5303),
        (65, "staged_sell_2", 0.5, 2652),
        (68, "staged_sell_3", 0.9, 2386),
        (70, "staged_sell_1", 0.5, 133),
        (71, "staged_sell_2", 0.5, 66),
        (72, "staged_sell_3", 0.9, 60),
        (75, "staged_sell_1", 0.5, 3),
        (76, "staged_sell_2", 0.5, 2),
        (77, "staged_sell_3", 0.9, 1),
        (80, "staged_sell_1", 0.5, 1),
    ]


# ---------- known divergences, asserted so they cannot drift silently ----------

def test_the_two_sides_still_label_the_same_event_differently():
    live, backtest = _both(LIVE_PARAMS)

    live_reasons = {r for _, r, p, _ in live if p is not None}
    backtest_reasons = {r for _, r, p, _ in backtest if p is not None}

    assert live_reasons and backtest_reasons
    assert live_reasons.isdisjoint(backtest_reasons), (
        "if the labels were unified, drop _normalize and this test"
    )


def test_the_defaults_agree_when_params_are_omitted():
    """A backtest run without explicit levels simulates the live strategy.

    They used to differ (live sold at RSI 70/75/80, the simulator at
    65/70/75), so an ad-hoc run with no levels tested a different strategy.
    """
    live = asyncio.run(_replay_live({"stop_loss": -100}))
    backtest = _replay_backtest({"stop_loss": -100})

    sells = lambda xs: [  # noqa: E731
        (i, _normalize(r), q) for i, r, p, q in xs if not r.startswith("avg_down")
    ]
    assert sells(live) == sells(backtest)
    assert sells(live), "the series must actually sell for this to mean anything"

    from scripts.backtest_rsi import RSIMeanReversionBacktest

    assert RSIMeanReversionBacktest({}).sell_levels == [[70, 0.3], [75, 0.4], [80, 0.5]]
