"""A split, a bad quote and a crash all look the same for one tick. Only the
crash may reach the stop loss."""

import json
from datetime import datetime, timedelta
from decimal import Decimal
from types import SimpleNamespace
from unittest.mock import AsyncMock

import pandas as pd
import pytest

from src.bot import price_guard
from src.bot.core import TradingBot
from src.core.types import Bar, Fill, Market, OrderSide, Position, Signal, SignalType
from src.execution.order_manager import OrderManager
from src.strategy.builtin.rsi_mean_reversion import RSIMeanReversionStrategy
from src.strategy.rsi_rules import calculate_rsi
from src.utils.scheduler import settled_bars

NOW = datetime(2026, 12, 23, 1, 0)


def _bars(scale=1.0, days=100):
    out = []
    for i, day in enumerate(pd.bdate_range(end="2026-12-21", periods=days)):
        p = Decimal(str(round((100 + (i % 2) * 0.5) * scale, 4)))
        out.append(Bar("AAPL", Market.NASDAQ, p, p, p, p, 1, day.to_pydatetime(), "1d"))
    return out


class _Broker:
    def __init__(self, bars, position=None):
        self.bars, self.position = bars, position

    async def get_historical_bars(self, symbol, market, days):
        return self.bars[-days:]

    async def get_positions(self, market):
        if self.position is None:
            return []
        quantity, avg = self.position
        return [Position("AAPL", market, quantity, Decimal(str(avg)), Decimal("1"), Decimal("0"))]


@pytest.fixture
def make(monkeypatch):
    monkeypatch.setattr(price_guard.asyncio, "sleep", AsyncMock())
    monkeypatch.setattr(price_guard, "settled_bars", lambda bars: bars)

    def build(held=0, avg=100):
        bot = TradingBot.__new__(TradingBot)
        strategy = RSIMeanReversionStrategy(symbols=["AAPL"], market=Market.NASDAQ)
        strategy.initialize({"AAPL": _bars()})
        if held:
            strategy.sync_position("AAPL", held, Decimal(str(avg)))
            strategy._sl_stages["AAPL"] = 0
        bot.broker = _Broker(_bars(), (held, avg) if held else None)
        bot.notifier = SimpleNamespace(send=AsyncMock())
        bot._after_fill = AsyncMock()
        bot.storage = SimpleNamespace(rescale_prices=AsyncMock())
        bot.dashboard = SimpleNamespace(price_history={"AAPL": [1]}, rsi_history={})
        return bot, strategy

    return build


async def _sees(bot, strategy, price, minutes=0):
    return await bot.price_is_plausible(
        strategy, "AAPL", price, now=NOW + timedelta(minutes=minutes),
    )


@pytest.mark.asyncio
async def test_ordinary_moves_pass(make):
    bot, strategy = make()
    for price in (100, 95, 110, 90, 112):
        assert await _sees(bot, strategy, price)


@pytest.mark.asyncio
async def test_one_bad_quote_changes_nothing(make):
    bot, strategy = make(held=10)
    assert await _sees(bot, strategy, 100)
    assert not await _sees(bot, strategy, 62)
    assert await _sees(bot, strategy, 100)
    assert not await _sees(bot, strategy, 62)       # the next one counts from the start


@pytest.mark.asyncio
@pytest.mark.parametrize("fall", [62, 50, 25])
async def test_a_crash_while_trading_passes_on_the_second_tick(make, fall):
    """At any size: a split takes effect between sessions."""
    bot, strategy = make(held=10)
    for minute, price in enumerate((100, 101, 99, 100)):
        assert await _sees(bot, strategy, price, minutes=minute)
    assert not await _sees(bot, strategy, fall, minutes=5)
    assert await _sees(bot, strategy, fall - 1, minutes=6)
    bot.notifier.send.assert_not_awaited()


@pytest.mark.asyncio
async def test_the_first_move_of_a_session_may_be_a_split(make):
    bot, strategy = make(held=10)
    for minute, price in enumerate((100, 101, 99, 100)):        # 11:00 in New York
        await _sees(bot, strategy, price, minutes=minute)
    later = 12 * 60                                             # 23:00: overnight
    # The quote settles on the closing price first; that is no trading
    assert await _sees(bot, strategy, 100.5, minutes=later)
    assert not await _sees(bot, strategy, 25, minutes=later + 1)
    assert not await _sees(bot, strategy, 25, minutes=later + 2)
    assert "분할" in bot.notifier.send.await_args.args[0]


@pytest.mark.asyncio
async def test_a_first_move_of_no_split_size_waits_five_minutes(make):
    bot, strategy = make(held=10)
    assert not await _sees(bot, strategy, 62)
    assert not await _sees(bot, strategy, 61, minutes=4)
    assert await _sees(bot, strategy, 61, minutes=5)
    bot.notifier.send.assert_not_awaited()


def _restarted(bot, strategy, make, bars=None):
    """A new process: the saved state, the broker, freshly loaded bars."""
    held = strategy.get_position("AAPL")
    after, fresh = make(held=held, avg=float(strategy._entry_prices.get("AAPL") or 100))
    after.broker = bot.broker
    after.restore_price_guard(json.loads(json.dumps(bot.export_price_guard())))
    fresh.initialize({"AAPL": after.split_adjusted("AAPL", bars or bot.broker.bars)})
    return after, fresh


@pytest.mark.asyncio
async def test_a_restart_during_the_wait_does_not_sell(make):
    """The bars then come on the new scale and match the new price: nothing
    but the saved state says that the cost basis is an old one."""
    bot, strategy = make(held=10)
    assert await _sees(bot, strategy, 100)
    bot.broker.bars = _bars(0.25)
    assert not await _sees(bot, strategy, 25, minutes=1)
    bot, strategy = _restarted(bot, strategy, make)
    assert not await _sees(bot, strategy, 25, minutes=3)
    # However long the balance takes
    assert not await _sees(bot, strategy, 25, minutes=26 * 60)
    bot.broker.position = (40, 25)
    assert await _sees(bot, strategy, 25, minutes=26 * 60 + 2)
    assert (strategy.get_position("AAPL"), strategy._entry_prices["AAPL"]) == (40, 25)
    # The bars were on it already and are not divided again
    assert strategy._daily_bars["AAPL"]["close"].iloc[-1] == pytest.approx(25, abs=0.2)


@pytest.mark.asyncio
async def test_a_split_while_the_bot_was_down(make):
    bot, strategy = make(held=10)
    # Last seen on the day of the newest bar, 11:00 in New York on the 21st
    assert await _sees(bot, strategy, 100, minutes=-24 * 60)
    bot.broker.bars = _bars(0.25)
    bot, strategy = _restarted(bot, strategy, make)
    assert not await _sees(bot, strategy, 25, minutes=0)
    assert not await _sees(bot, strategy, 25, minutes=25 * 60)  # proven: no time-out
    bot.broker.position = (40, 25)
    assert await _sees(bot, strategy, 25, minutes=25 * 60 + 2)
    assert strategy.get_position("AAPL") == 40


@pytest.mark.asyncio
async def test_a_split_is_put_into_kis_bars_until_kis_does(make):
    bot, strategy = make(held=10)
    bot.broker.position = (40, 25)
    assert await _sees(bot, strategy, 100)
    assert await _sees(bot, strategy, 25, minutes=1)
    old = [*_bars(), Bar("AAPL", Market.NASDAQ, *[Decimal("25")] * 4, 1,
                         datetime(2026, 12, 22), "1d")]
    bot, strategy = _restarted(bot, strategy, make, bars=old)
    closes = strategy._daily_bars["AAPL"]["close"]
    assert closes.iloc[0] == pytest.approx(25, abs=0.2) and closes.iloc[-1] == 25
    adjusted = [*_bars(0.25), old[-1]]
    assert bot.split_adjusted("AAPL", adjusted) == adjusted
    assert bot.split_adjusted("MSFT", old) == old


@pytest.mark.asyncio
async def test_a_failed_save_does_not_undo_a_takeover(make):
    bot, strategy = make(held=10)
    bot.broker.position, bot.broker.bars = (40, 25), _bars(0.25)
    bot._after_fill.side_effect = RuntimeError("MySQL server has gone away")
    bot.notifier.send.side_effect = RuntimeError("Discord is down")
    assert await _sees(bot, strategy, 25)
    assert await _sees(bot, strategy, 25, minutes=1)
    assert strategy.get_position("AAPL") == 40


@pytest.mark.asyncio
async def test_switching_a_symbol_off_and_on_ends_the_wait(make):
    bot, strategy = make(held=10)
    assert not await _sees(bot, strategy, 50)
    bot.forget_price("AAPL")
    assert await _sees(bot, strategy, 50, minutes=1)


@pytest.mark.parametrize("held, basis, quantity, average, ratio", [
    (10, 100, 40, 25, 4),
    (100, 100, 10, 1000, 0.1),
    (8, 100, 1, 500, 0.2),          # 1.6 shares: one, and cash
    (5, 100, 1, 400, 0.25),
    (3, 90, 4, 60, 1.5),            # 4.5 shares
    (10, 100, 20, 100, None),       # bought by hand
    (10, 100, 5, 100, None),        # sold by hand
    (1, 100, 2, 75, None),          # bought one at 50
    (10, 100, 20, 60, None),
    (10, 100, 10, 100, None),
    (0, None, 10, 100, None),
])
def test_a_split_is_told_from_a_trade(held, basis, quantity, average, ratio):
    got = price_guard.split_ratio_of(held, basis, quantity, average)
    assert got == (None if ratio is None else pytest.approx(ratio))


def test_the_us_date_of_a_korean_time():
    assert str(price_guard.us_trading_date(datetime(2026, 12, 23, 5, 59))) == "2026-12-22"
    # 20:00 in New York: the overnight session of the next date
    assert str(price_guard.us_trading_date(datetime(2026, 12, 23, 10, 0))) == "2026-12-23"


@pytest.mark.asyncio
async def test_a_split_the_bars_show_is_taken_over(make):
    bot, strategy = make(held=10)
    assert not await _sees(bot, strategy, 25)
    message = bot.notifier.send.await_args.args[0]
    assert "분할" in message and "손절을 포함해" in message

    bot.broker.bars = _bars(0.25)                   # the balance is not there yet
    assert not await _sees(bot, strategy, 25, minutes=2)
    assert strategy.get_position("AAPL") == 10
    assert bot.notifier.send.await_count == 1       # said once a day

    bot.broker.position = (40, 25)
    assert await _sees(bot, strategy, 25, minutes=4)
    assert (strategy.get_position("AAPL"), strategy._entry_prices["AAPL"]) == (40, 25)
    strategy.update_daily_close("AAPL", 25.1)
    assert 40 < strategy.get_current_rsi("AAPL") < 60
    assert await strategy.calculate_signal("AAPL") is None      # no stop, no buy
    bot._after_fill.assert_awaited_once()
    bot.storage.rescale_prices.assert_awaited_once_with("AAPL", 4)
    assert "환산했습니다" in bot.notifier.send.await_args.args[0]
    assert bot.dashboard.price_history == {}


@pytest.mark.asyncio
async def test_a_split_only_the_balance_shows_rescales_our_bars(make):
    bot, strategy = make(held=10)
    bot.broker.position = (1, 1000)                 # 1:10
    assert await _sees(bot, strategy, 1000)
    bot.storage.rescale_prices.assert_awaited_once_with("AAPL", 0.1)
    assert strategy._daily_bars["AAPL"]["close"].iloc[-1] == pytest.approx(1005, abs=6)
    strategy.update_daily_close("AAPL", 1001)
    assert 40 < strategy.get_current_rsi("AAPL") < 60


@pytest.mark.asyncio
async def test_the_balance_was_split_before_the_price(make):
    """The new count was taken over as shares bought elsewhere by then. With
    the old price the merger's new basis is a 90% loss."""
    bot, strategy = make(held=10)
    assert await _sees(bot, strategy, 100)
    bot.broker.position = (40, 25)
    strategy.sync_position("AAPL", 40, Decimal("25"))
    assert not await _sees(bot, strategy, 101, minutes=1)
    bot, strategy = _restarted(bot, strategy, make)
    assert not await _sees(bot, strategy, 100, minutes=10)
    assert await _sees(bot, strategy, 25, minutes=12)
    strategy.update_daily_close("AAPL", 25.1)
    assert 40 < strategy.get_current_rsi("AAPL") < 60


@pytest.mark.asyncio
async def test_a_split_kis_never_shows_is_waited_for_a_day(make):
    bot, strategy = make(held=10)
    assert not await _sees(bot, strategy, 25)
    assert not await _sees(bot, strategy, 25, minutes=23 * 60)
    assert await _sees(bot, strategy, 25, minutes=24 * 60)
    # With nothing held only a purchase waits
    bot, strategy = make()
    for hours in (0, 24, 95):
        assert not await _sees(bot, strategy, 25, minutes=hours * 60)
    assert await _sees(bot, strategy, 25, minutes=96 * 60)
    # 3:2 is also a bad day of a leveraged ETF: five minutes
    bot, strategy = make()
    assert not await _sees(bot, strategy, 66.7)
    assert not await _sees(bot, strategy, 66.7, minutes=4)
    assert await _sees(bot, strategy, 66.7, minutes=5)


@pytest.mark.asyncio
async def test_adjusted_past_bars_replace_ours_unless_theirs_have_the_cliff(make):
    bot, strategy = make()
    bot._guard()["seen"]["AAPL"] = price_guard._Seen(25.0, NOW.date())
    assert bot._replaced_adjusted_bars(strategy, "AAPL", _bars(0.25))
    assert strategy._daily_bars["AAPL"]["close"].iloc[0] < 30

    late = _bars()                                  # still on the old scale ...
    last = late[-1]
    late.append(Bar("AAPL", Market.NASDAQ, *[Decimal("25")] * 4, 1,
                    last.timestamp + timedelta(days=1), "1d"))
    assert not bot._replaced_adjusted_bars(strategy, "AAPL", late)     # ... with a cliff
    assert not bot._on_todays_scale("AAPL", last)
    assert strategy._daily_bars["AAPL"]["close"].iloc[0] < 30


@pytest.mark.asyncio
async def test_stored_prices_move_to_the_new_scale_and_back(tmp_path):
    from src.data.storage import Storage

    storage = Storage(f"sqlite+aiosqlite:///{tmp_path / 's.db'}")
    await storage.initialize()
    for symbol in ("AAPL", "MSFT"):
        await storage.save_price_rsi(symbol, Market.NASDAQ, Decimal("100"), 50.0)
    assert await storage.rescale_prices("AAPL", 4) == 1

    async def shown(symbol):
        ticks = await storage.get_price_rsi_history(symbol, limit=5)
        days = await storage.get_daily_close_rsi([symbol], limit=5)
        return float(ticks[-1]["price"]), float(days[symbol][-1]["close"])

    assert await shown("AAPL") == (25, 25)
    assert await shown("MSFT") == (100, 100)
    await storage.rescale_prices("AAPL", 1 / 4)
    assert await shown("AAPL") == (100, 100)
    with pytest.raises(ValueError):
        await storage.rescale_prices("AAPL", 0)
    await storage.close()


# ---------- the price at the moment of the order ----------


def _exit(reason, threshold, **meta):
    return Signal(SignalType.EXIT_LONG, "AAPL", Market.NASDAQ, 1.0, metadata={
        "reason": reason, "threshold": threshold, "avg_price": 100.0, **meta,
    })


@pytest.mark.parametrize("signal, price, goes", [
    (_exit("stop_loss", -10), "90", True),
    (_exit("stop_loss", -10), "70", True),          # further down: more so
    (_exit("stop_loss", -10), "90.01", False),
    (_exit("take_profit", 20), "120", True),
    (_exit("take_profit", 20), "119.9", False),
    (_exit("staged_sell_1", None, signal_price=100.0), "102.9", True),
    (_exit("staged_sell_1", None, signal_price=100.0), "96.9", False),
    (_exit("staged_sell_1", None), "50", True),     # nothing to compare with
])
def test_a_signal_is_checked_at_the_order_price(signal, price, goes):
    assert (OrderManager._no_longer_holds(signal, Decimal(price)) is None) is goes


# ---------- the strategy ----------


@pytest.mark.asyncio
async def test_a_new_listing_has_a_stop_loss_before_it_has_an_rsi():
    strategy = RSIMeanReversionStrategy(symbols=["NEW"], market=Market.NASDAQ)
    strategy.initialize({"NEW": _bars(days=5)})
    strategy.update_daily_close("NEW", 60.0)
    assert await strategy.calculate_signal("NEW") is None       # not held
    strategy.sync_position("NEW", 10, Decimal("100"))
    signal = await strategy.calculate_signal("NEW")
    assert signal.metadata["reason"] == "stop_loss" and signal.metadata["rsi"] is None
    strategy.update_daily_close("NEW", 99.0)
    assert await strategy.calculate_signal("NEW") is None


@pytest.mark.asyncio
@pytest.mark.parametrize("reason, sold, used", [
    ("staged_sell_1", 25, 1), ("staged_sell_1", 24, 0), ("stop_loss", 49, 0),
])
async def test_a_rung_mostly_filled_is_not_sent_again(reason, sold, used):
    strategy = RSIMeanReversionStrategy(symbols=["AAPL"], market=Market.NASDAQ)
    strategy.sync_position("AAPL", 100, Decimal("100"))
    await strategy.on_fill(Fill(
        "1", "AAPL", Market.NASDAQ, OrderSide.SELL, sold, Decimal("120"), Decimal("0"),
        NOW, metadata={"reason": reason, "stage": 1}, complete=False, mostly=sold * 2 >= 50,
    ))
    stages = strategy._sl_stages if reason == "stop_loss" else strategy._sell_stages
    assert stages["AAPL"] == used


def test_no_movement_is_not_oversold():
    for method in ("wilder", "cutler"):
        assert calculate_rsi(pd.Series([50.0] * 30), 14, method).iloc[-1] == 50


def test_a_bar_without_a_price_is_dropped():
    bars = _bars(days=3)
    bars[1].close = Decimal("0")
    assert len(settled_bars(bars, NOW)) == 2


# ---------- what an independent review found ----------

PREMARKET = 17 * 60                     # minutes from NOW to 04:00 in New York


def _late_bars(*closes):
    """KIS's bars, not adjusted, with the days since the 21st."""
    return [*_bars(), *(
        Bar("AAPL", Market.NASDAQ, *[Decimal(str(c))] * 4, 1, datetime(2026, 12, 22 + i), "1d")
        for i, c in enumerate(closes)
    )]


@pytest.mark.asyncio
@pytest.mark.parametrize("prices", [(50, 52, 56.1), (50, 47, 44.5), (33.3, 35, 37.5)])
async def test_a_split_that_moves_on_is_still_waited_for(make, prices):
    """12% on top of a 2:1 split is no split ratio any more. It then counted
    as a real move, and the stop sold everything."""
    bot, strategy = make(held=10)
    await _sees(bot, strategy, 100)
    for i, price in enumerate(prices):
        assert not await _sees(bot, strategy, price, minutes=PREMARKET + 10 * i)


@pytest.mark.asyncio
async def test_a_crash_is_not_proven_a_split_by_its_own_bar(make):
    """Down by half before the opening, seen at the old price overnight, and
    restarted after the close: the stop was off for ever."""
    bot, strategy = make(held=10)
    assert await _sees(bot, strategy, 100, minutes=PREMARKET - 60)
    assert not await _sees(bot, strategy, 50, minutes=PREMARKET)
    bot.broker.bars = _late_bars(49)
    bot, strategy = _restarted(bot, strategy, make)
    assert not await _sees(bot, strategy, 49, minutes=PREMARKET + 16 * 60)
    assert await _sees(bot, strategy, 45, minutes=PREMARKET + 24 * 60)


@pytest.mark.asyncio
@pytest.mark.parametrize("balance", [(20, 25), (45, 24.89), (12, 27)])
async def test_a_trade_by_hand_during_the_hold_does_not_lock_it(make, balance):
    bot, strategy = make(held=10)
    await _sees(bot, strategy, 100)
    bot.broker.bars = _bars(0.25)
    assert not await _sees(bot, strategy, 25, minutes=PREMARKET)
    bot.broker.position = balance
    strategy.sync_position("AAPL", balance[0], Decimal(str(balance[1])))
    assert await _sees(bot, strategy, 25, minutes=PREMARKET + 5)
    assert strategy.get_position("AAPL") == balance[0]


@pytest.mark.asyncio
async def test_a_balance_that_never_looks_split_is_taken_after_days(make):
    bot, strategy = make(held=10)
    await _sees(bot, strategy, 100)
    bot.broker.bars = _bars(0.25)
    assert not await _sees(bot, strategy, 25, minutes=PREMARKET)
    assert not await _sees(bot, strategy, 25, minutes=PREMARKET + 95 * 60)
    assert await _sees(bot, strategy, 25, minutes=PREMARKET + 96 * 60)


@pytest.mark.asyncio
@pytest.mark.parametrize("restart_first", [True, False])
async def test_closes_after_the_split_are_not_divided(make, restart_first):
    """KIS's bars stay on the old scale up to the split's day, and the
    balance follows days later: 100, 100, 25 read as an RSI of 4."""
    bot, strategy = make(held=10)
    await _sees(bot, strategy, 100)
    assert not await _sees(bot, strategy, 25, minutes=PREMARKET)
    bot.broker.bars = _late_bars(25, 25.2)
    if restart_first:
        bot, strategy = _restarted(bot, strategy, make)
        assert not await _sees(bot, strategy, 25, minutes=PREMARKET + 15 * 60)
    bot.broker.position = (40, 25)
    assert await _sees(bot, strategy, 25, minutes=PREMARKET + 23 * 60)
    for _ in range(2):
        closes = strategy._daily_bars["AAPL"]["close"]
        assert closes.max() < 26 and closes.min() > 24
        assert list(closes.iloc[-2:]) == [25, 25.2]
        bot, strategy = _restarted(bot, strategy, make)


@pytest.mark.asyncio
async def test_a_fall_on_top_of_a_split_is_both(make):
    bot, strategy = make(held=10)
    await _sees(bot, strategy, 100)
    bot.broker.bars, bot.broker.position = _bars(0.25), (40, 25)
    assert await _sees(bot, strategy, 19, minutes=PREMARKET)
    strategy.update_daily_close("AAPL", 19)
    signal = await strategy.calculate_signal("AAPL")
    assert signal.metadata["reason"] == "stop_loss"             # -24%, not -81%
    assert signal.metadata["avg_price"] == 25


@pytest.mark.asyncio
async def test_a_proven_split_is_not_switched_away(make):
    """Off and on again, or moved to another strategy: the old cost basis
    comes along and met the new price."""
    bot, strategy = make(held=10)
    await _sees(bot, strategy, 100)
    bot.broker.bars = _bars(0.25)
    assert not await _sees(bot, strategy, 25, minutes=PREMARKET)
    bot.forget_price("AAPL")
    assert not await _sees(bot, strategy, 25, minutes=PREMARKET + 2)
    # A real move is accepted, also when a restart comes in between
    bot, strategy = make(held=10)
    assert not await _sees(bot, strategy, 50)
    bot.forget_price("AAPL")
    bot, strategy = _restarted(bot, strategy, make)
    assert await _sees(bot, strategy, 50, minutes=60)


@pytest.mark.asyncio
async def test_bars_adjusted_before_the_price_moves(make):
    """New bars under the old price are an RSI of 100: it sold."""
    bot, strategy = make(held=10)
    await _sees(bot, strategy, 100)
    bot.broker.bars = _bars(0.25)
    bot, strategy = _restarted(bot, strategy, make)
    assert not await _sees(bot, strategy, 100, minutes=9 * 60)
    assert "시세($100.00)는 아직" in bot.notifier.send.await_args.args[0]
    assert not await _sees(bot, strategy, 25, minutes=PREMARKET)
    bot.broker.position = (40, 25)
    assert await _sees(bot, strategy, 25, minutes=PREMARKET + 2)


@pytest.mark.asyncio
async def test_a_strategy_without_a_cost_basis(make):
    from src.strategy.builtin.heikin_ashi_flip import HeikinAshiFlipStrategy

    bot, _ = make(held=10)
    strategy = HeikinAshiFlipStrategy(symbols=["AAPL"], market=Market.NASDAQ)
    strategy.initialize({"AAPL": _bars()})
    strategy._positions["AAPL"] = 10
    shown = bot.dashboard.positions = {"AAPL": SimpleNamespace(quantity=10, avg_price=100)}
    assert await _sees(bot, strategy, 100)
    bot.broker.position = (40, 25)
    shown["AAPL"] = SimpleNamespace(quantity=40, avg_price=25)
    assert not await _sees(bot, strategy, 100, minutes=1)
    strategy._positions["AAPL"] = 40
    bot.broker.bars = _bars(0.25)
    assert await _sees(bot, strategy, 25, minutes=PREMARKET)


@pytest.mark.asyncio
async def test_discord_is_asked_again_until_it_takes_the_message(make):
    bot, strategy = make(held=10)
    bot.notifier.send = AsyncMock(side_effect=[False, RuntimeError("down"), True, True])
    for minute in range(6):
        await _sees(bot, strategy, 25, minutes=minute)
    assert bot.notifier.send.await_count == 3


@pytest.mark.asyncio
async def test_a_strategy_replaced_while_kis_answers_is_left_alone(make):
    bot, strategy = make(held=10)
    bot.broker.bars, bot.broker.position = _bars(0.25), (40, 25)
    bot.strategy_engine = SimpleNamespace(get_strategies=lambda: [object()])
    assert not await _sees(bot, strategy, 25)
    assert strategy.get_position("AAPL") == 10


@pytest.mark.asyncio
async def test_a_fall_while_the_balance_is_late_does_not_lock_it(make):
    """At 15 after a 4:1 split the ratio explained the price no longer, and
    nothing ever ended the hold."""
    bot, strategy = make(held=10)
    await _sees(bot, strategy, 100)
    bot.broker.bars = _bars(0.25)
    assert not await _sees(bot, strategy, 25, minutes=PREMARKET)
    assert not await _sees(bot, strategy, 15, minutes=PREMARKET + 60)
    bot.broker.position = (40, 25)
    assert await _sees(bot, strategy, 15, minutes=PREMARKET + 120)


@pytest.mark.asyncio
async def test_a_real_move_after_a_takeover_is_no_second_split(make):
    """KIS's bars were still on the old scale: they looked split back."""
    bot, strategy = make(held=10)
    await _sees(bot, strategy, 100)
    bot.broker.position = (5, 200)
    assert await _sees(bot, strategy, 200, minutes=PREMARKET)
    assert not await _sees(bot, strategy, 95, minutes=PREMARKET + 24 * 60)
    assert not bot._guard()["jumps"]["AAPL"].split
    assert await _sees(bot, strategy, 95, minutes=PREMARKET + 48 * 60)
    assert strategy._daily_bars["AAPL"]["close"].min() > 190


@pytest.mark.asyncio
async def test_shares_bought_by_hand_during_the_hold_are_on_the_new_scale(make):
    bot, strategy = make()
    await _sees(bot, strategy, 100)
    assert not await _sees(bot, strategy, 25, minutes=PREMARKET)
    strategy.sync_position("AAPL", 10, Decimal("25"))
    bot.broker.position, bot.broker.bars = (10, 25), _bars(0.25)
    assert await _sees(bot, strategy, 25, minutes=PREMARKET + 60)


@pytest.mark.asyncio
async def test_a_three_for_two_split_that_passed_as_a_fall(make):
    """100 → 78 is no jump. The balance that follows is not ahead of it."""
    bot, strategy = make(held=10)
    await _sees(bot, strategy, 100)
    assert await _sees(bot, strategy, 78, minutes=PREMARKET)
    strategy.sync_position("AAPL", 15, Decimal("66.6667"))
    assert await _sees(bot, strategy, 77, minutes=PREMARKET + 5)


@pytest.mark.asyncio
@pytest.mark.parametrize("portion, still_armed", [(1.0, True), (0.5, False)])
async def test_shares_left_after_a_full_stop_are_still_stopped(portion, still_armed):
    """One bought by hand as the stop went out had no stop for days."""
    strategy = RSIMeanReversionStrategy(symbols=["AAPL"], market=Market.NASDAQ, params={
        "stop_loss_levels": [[-10, portion]],
    })
    strategy.initialize({"AAPL": _bars()})
    strategy.sync_position("AAPL", 11, Decimal("100"))
    await strategy.on_fill(Fill(
        "1", "AAPL", Market.NASDAQ, OrderSide.SELL, 10, Decimal("85"), Decimal("0"), NOW,
        metadata={"reason": "stop_loss", "stage": 1, "sell_portion": portion}, complete=True,
    ))
    assert strategy.get_position("AAPL") == 1
    strategy.update_daily_close("AAPL", 85)
    signal = await strategy.calculate_signal("AAPL")
    assert (signal is not None and signal.metadata["reason"] == "stop_loss") is still_armed
