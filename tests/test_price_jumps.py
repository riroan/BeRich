"""A split, a bad quote and a crash all look the same for one tick. Only the
crash may reach the stop loss."""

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
async def test_a_real_crash_passes_on_the_second_tick(make):
    bot, strategy = make(held=10)
    assert not await _sees(bot, strategy, 62)
    assert await _sees(bot, strategy, 61)
    bot.notifier.send.assert_not_awaited()


@pytest.mark.asyncio
async def test_a_split_the_bars_show_is_taken_over(make):
    bot, strategy = make(held=10)
    assert not await _sees(bot, strategy, 25)
    message = bot.notifier.send.await_args.args[0]
    assert "분할" in message and "손절을 포함해" in message

    bot.broker.bars = _bars(0.25)                   # the balance is not there yet
    assert not await _sees(bot, strategy, 25, minutes=2)
    assert strategy.get_position("AAPL") == 10
    assert bot.notifier.send.await_count == 1       # said once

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
    """The new count was taken over as shares bought elsewhere by then."""
    bot, strategy = make(held=40, avg=25)
    assert not await _sees(bot, strategy, 25)       # nothing says so yet
    bot.note_count_change("AAPL", 10, 40, datetime.now())
    assert await _sees(bot, strategy, 25, minutes=2)
    strategy.update_daily_close("AAPL", 25.1)
    assert 40 < strategy.get_current_rsi("AAPL") < 60


@pytest.mark.asyncio
async def test_a_split_kis_never_shows_is_waited_for_a_day(make):
    bot, strategy = make()
    assert not await _sees(bot, strategy, 25)
    assert not await _sees(bot, strategy, 25, minutes=23 * 60)
    assert await _sees(bot, strategy, 25, minutes=24 * 60)
    # 3:2 is also a bad day of a leveraged ETF: half an hour
    bot, strategy = make()
    assert not await _sees(bot, strategy, 66.7)
    assert not await _sees(bot, strategy, 66.7, minutes=29)
    assert await _sees(bot, strategy, 66.7, minutes=30)


@pytest.mark.asyncio
async def test_adjusted_past_bars_replace_ours_unless_theirs_have_the_cliff(make):
    bot, strategy = make()
    bot._guard_state()[0]["AAPL"] = 25.0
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
