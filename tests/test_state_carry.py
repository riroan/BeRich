"""What a symbol's strategy knows about it survives the ways its instance
can change: a move from a strategy that keeps no cost basis, a rename, the
last symbol switched off and on, a fill that landed while the bot was down."""

import json
from datetime import datetime, timedelta
from decimal import Decimal
from types import SimpleNamespace
from unittest.mock import AsyncMock, patch

import pytest

from src.bot.core import TradingBot
from src.bot.position_state import (
    apply_position_record, clear_symbol_state, mark_stage_used,
    snapshot_symbol_state,
)
from src.bot.runtime_state import PARKED_KEY, RUNTIME_STATE_KEY, RuntimeStateMixin
from src.core.types import Market
from src.strategy.builtin.heikin_ashi_flip import HeikinAshiFlipStrategy
from src.strategy.builtin.rsi_mean_reversion import RSIMeanReversionStrategy
from src.utils.notifier import DiscordNotifier


def _rsi(name, symbols=("AAPL",)):
    return RSIMeanReversionStrategy(
        symbols=list(symbols), market=Market.NASDAQ, params={}, config_name=name,
    )


def _bars(n=40, step=1.0, end=datetime(2026, 12, 22)):
    return [
        SimpleNamespace(
            timestamp=end - timedelta(days=n - i),
            open=Decimal(str(100 + i * step)), high=Decimal(str(100 + i * step)),
            low=Decimal(str(100 + i * step)), close=Decimal(str(100 + i * step)),
            volume=1000,
        )
        for i in range(n)
    ]


def _cfg(name, symbols):
    return {
        "name": name, "enabled": True, "market": "nasdaq",
        "symbols": [{"symbol": s, "market": "nasdaq"} for s in symbols],
    }


def _sync_bot(strategies, configs, positions=None):
    bot = TradingBot.__new__(TradingBot)
    bot.storage = SimpleNamespace(get_all_strategy_configs=AsyncMock(return_value=configs))
    bot.strategy_engine = SimpleNamespace(get_strategies=lambda: strategies)
    bot.broker = SimpleNamespace(get_historical_bars=AsyncMock(return_value=_bars()))
    bot.dashboard = SimpleNamespace(positions=positions or {}, rsi_values={}, rsi_prices={}, rsi_bases={})
    bot.notifier = None
    bot._parked_symbol_state = {}
    bot._history_retry = {}
    bot._reload_retry_pending = False
    bot._reload_not_before = datetime.min
    bot.reload_strategies = AsyncMock()
    return bot


async def _sync(bot):
    with patch("src.bot.tick_handler.asyncio.sleep", new=AsyncMock()):
        await bot._sync_enabled_symbols()


# ---------- cost basis ----------


def test_a_strategy_without_a_cost_basis_snapshots_none_not_zero():
    ha = HeikinAshiFlipStrategy(
        symbols=["AAPL"], market=Market.NASDAQ, params={}, config_name="ha",
    )
    ha._positions["AAPL"] = 10

    assert snapshot_symbol_state(ha, "AAPL").avg_price is None


def test_an_unknown_basis_is_not_stored_as_zero():
    target = _rsi("rsi")
    record = SimpleNamespace(quantity=10, avg_price=None, market="NASDAQ")

    assert apply_position_record(target, "AAPL", record)
    assert target._positions["AAPL"] == 10
    assert "AAPL" not in target._entry_prices


@pytest.mark.asyncio
async def test_a_move_from_a_strategy_without_a_basis_takes_the_brokers():
    """It used to arrive with a cost basis of 0: no stop loss at -40%, an
    averaging-down buy instead, and a division by zero on every sell."""
    ha = HeikinAshiFlipStrategy(
        symbols=["MSFT", "AAPL"], market=Market.NASDAQ, params={}, config_name="ha",
    )
    rsi = _rsi("rsi", ["NVDA"])
    ha._positions["AAPL"] = 10
    record = SimpleNamespace(
        quantity=10, avg_price=100.0, market="NASDAQ", buy_stage=0, sell_stage=0,
    )
    bot = _sync_bot(
        [ha, rsi], [_cfg("ha", ["MSFT"]), _cfg("rsi", ["NVDA", "AAPL"])],
        positions={"AAPL": record},
    )

    await _sync(bot)

    assert rsi._positions["AAPL"] == 10
    assert rsi._entry_prices["AAPL"] == Decimal("100.0")
    rsi.update_daily_close("AAPL", 60.0)       # 40% under the real basis
    signal = await rsi.calculate_signal("AAPL")
    assert signal is not None and signal.metadata["reason"] == "stop_loss"


@pytest.mark.asyncio
async def test_a_zero_basis_does_not_break_the_sell_path():
    rsi = _rsi("rsi")
    rsi.initialize({"AAPL": _bars()})
    rsi._positions["AAPL"] = 10
    rsi._entry_prices["AAPL"] = Decimal("0")   # left by an older version
    rsi._buy_stages["AAPL"] = 1
    rsi.update_daily_close("AAPL", 200.0)      # RSI far above the sell rungs

    signal = await rsi.calculate_signal("AAPL")

    assert signal is not None and signal.metadata["reason"].startswith("staged_sell")


# ---------- price history ----------


def test_clearing_a_symbol_forgets_its_bars():
    rsi = _rsi("rsi")
    rsi.initialize({"AAPL": _bars()})
    assert rsi.has_history("AAPL")

    clear_symbol_state(rsi, "AAPL")

    assert not rsi.has_history("AAPL")
    assert "AAPL" not in rsi._daily_bars
    assert "AAPL" not in rsi._last_confirmed_date


@pytest.mark.asyncio
async def test_a_symbol_switched_back_on_gets_fresh_history():
    """It kept the bars it had when it was switched off; weeks later RSI
    was computed across the hole until the next restart."""
    rsi = _rsi("rsi", ["AAPL", "MSFT"])
    old = _bars(end=datetime(2026, 10, 31))
    rsi.initialize({"AAPL": old, "MSFT": _bars()})
    bot = _sync_bot([rsi], [_cfg("rsi", ["MSFT"])])
    await _sync(bot)                                   # AAPL off
    bot.broker.get_historical_bars.reset_mock()
    bot.storage.get_all_strategy_configs.return_value = [_cfg("rsi", ["MSFT", "AAPL"])]

    await _sync(bot)                                   # and on again

    bot.broker.get_historical_bars.assert_awaited_once()
    assert rsi._last_confirmed_date["AAPL"] == datetime(2026, 12, 21).date()


# ---------- fills that were never seen ----------


def test_a_missed_fill_after_a_ladder_restart_sets_the_stage_back():
    """Saved stage 3, cooldown over, rung 1 ordered again and filled during
    a restart. max(3, 1) kept the 3 and its old clock: rung 1 went out twice."""
    rsi = _rsi("rsi")
    rsi._positions["AAPL"] = 12
    rsi._buy_stages["AAPL"] = 3
    rsi._last_buy_time["AAPL"] = datetime.now() - timedelta(days=5)

    moved = mark_stage_used(rsi, "AAPL", "buy", {"stage": 1}, complete=True)

    assert moved and rsi._buy_stages["AAPL"] == 1
    assert datetime.now() - rsi._last_buy_time["AAPL"] < timedelta(seconds=5)


def test_a_missed_sell_restarts_the_sell_clock_even_at_the_same_stage():
    rsi = _rsi("rsi")
    rsi._positions["AAPL"] = 7
    rsi._sell_stages["AAPL"] = 1
    rsi._last_sell_time["AAPL"] = datetime.now() - timedelta(days=5)

    mark_stage_used(rsi, "AAPL", "sell", {"stage": 1, "reason": "staged_sell_1"}, complete=True)

    assert rsi._sell_stages["AAPL"] == 1
    assert datetime.now() - rsi._last_sell_time["AAPL"] < timedelta(seconds=5)


def test_a_stop_out_missed_while_down_starts_the_reentry_wait():
    rsi = _rsi("rsi")
    rsi._positions["AAPL"] = 0          # the broker shows it gone

    assert mark_stage_used(rsi, "AAPL", "sell", {"stage": 1, "reason": "stop_loss"}, True)

    assert "AAPL" in rsi._last_stop_exit_time and "AAPL" in rsi._last_exit_time


def test_a_plain_exit_missed_while_down_does_not_block_like_a_stop():
    rsi = _rsi("rsi")
    rsi._positions["AAPL"] = 0
    rsi._last_stop_exit_time["AAPL"] = datetime.now() - timedelta(days=9)

    mark_stage_used(rsi, "AAPL", "sell", {"stage": 3, "reason": "staged_sell_3"}, True)

    assert "AAPL" in rsi._last_exit_time
    assert "AAPL" not in rsi._last_stop_exit_time


# ---------- timers ----------


class _Store:
    def __init__(self):
        self.data = {}

    async def get_bot_state(self, key):
        return self.data.get(key)

    async def set_bot_state(self, key, value):
        self.data[key] = value


class _Bot(RuntimeStateMixin):
    def __init__(self, storage, strategies):
        self.storage = storage
        self.strategies = strategies
        self.strategy_engine = SimpleNamespace(get_strategies=lambda: self.strategies)
        self.notifier = DiscordNotifier(webhook_url=None)
        self.order_manager = SimpleNamespace(_buy_backoff={})
        self._running = True


@pytest.fixture
def _no_pause(monkeypatch):
    from src.web import app as web_app
    monkeypatch.setattr(web_app, "dashboard_state", web_app.DashboardState())


def test_a_renamed_strategy_keeps_its_timers_on_reload():
    """Timers are matched by config name; a rename left the new instance
    with a spent stop rung and no time for it, which re-armed the ladder on
    the next tick and sold again."""
    old, new = _rsi("before"), _rsi("after")
    when = datetime.now() - timedelta(hours=3)
    old._last_sl_time["AAPL"] = when
    old._last_stop_exit_time["AAPL"] = when
    bot = _Bot(_Store(), [new])

    bot.carry_strategy_timers([old], [new])
    bot.rehome_strategy_timers([old], [new])

    assert new._last_sl_time["AAPL"] == when
    assert new._last_stop_exit_time["AAPL"] == when


def test_timers_of_a_dropped_strategy_wait_for_the_symbol():
    old = _rsi("solo")
    when = datetime.now() - timedelta(hours=1)
    old._last_stop_exit_time["AAPL"] = when
    bot = _Bot(_Store(), [])

    bot.rehome_strategy_timers([old], [])              # its only symbol switched off
    assert bot._parked_timer_map()["_last_stop_exit_time"]["AAPL"] == when

    back = _rsi("solo")
    bot.rehome_strategy_timers([], [back])             # and on again
    assert back._last_stop_exit_time["AAPL"] == when
    assert "AAPL" not in bot._parked_timer_map()["_last_stop_exit_time"]


@pytest.mark.asyncio
async def test_parked_timers_survive_a_restart(_no_pause):
    store = _Store()
    when = (datetime.now() - timedelta(hours=2)).replace(microsecond=0)
    before = _Bot(store, [])
    before._parked_timer_map()["_last_stop_exit_time"] = {"AAPL": when}
    await before.save_runtime_state()
    assert PARKED_KEY in json.loads(store.data[RUNTIME_STATE_KEY])["strategies"]

    idle = _Bot(store, [])                              # still switched off
    await idle.load_runtime_state()
    assert idle._parked_timer_map()["_last_stop_exit_time"]["AAPL"] == when

    back = _rsi("solo")
    after = _Bot(store, [back])
    await after.load_runtime_state()
    assert back._last_stop_exit_time["AAPL"] == when


@pytest.mark.asyncio
async def test_timers_saved_under_a_name_that_is_gone_follow_the_symbol(_no_pause):
    store = _Store()
    when = (datetime.now() - timedelta(hours=2)).replace(microsecond=0)
    store.data[RUNTIME_STATE_KEY] = json.dumps({
        "strategies": {"old_name": {"_last_sl_time": {"AAPL": when.isoformat()}}},
    })
    renamed = _rsi("new_name")
    bot = _Bot(store, [renamed])

    await bot.load_runtime_state()

    assert renamed._last_sl_time["AAPL"] == when


@pytest.mark.asyncio
async def test_a_removed_symbol_parks_its_timers_and_gets_them_back_elsewhere():
    """Flat after a stop-out, then moved to another strategy: the re-entry
    wait has to move with it."""
    a, b = _rsi("a", ["AAPL", "MSFT"]), _rsi("b", ["NVDA"])
    for s in (a, b):
        s.initialize({sym: _bars() for sym in s.symbols})
    when = datetime.now() - timedelta(hours=1)
    a._last_stop_exit_time["AAPL"] = when
    bot = _sync_bot([a, b], [_cfg("a", ["MSFT"]), _cfg("b", ["NVDA", "AAPL"])])

    await _sync(bot)

    assert b._last_stop_exit_time["AAPL"] == when


# ---------- a strategy whose only symbol was switched off and on ----------


def test_a_rebuilt_instance_gets_the_parked_ladder_state():
    """With no symbols the strategy has no instance; the ticks in between
    write zeros into the saved row, and the new instance used to read
    those: spent sell and stop rungs fired again."""
    old = _rsi("solo")
    old._positions["AAPL"] = 10
    old._entry_prices["AAPL"] = Decimal("100")
    old._buy_stages["AAPL"], old._sell_stages["AAPL"], old._sl_stages["AAPL"] = 3, 1, 1
    old._last_buy_time["AAPL"] = datetime(2026, 12, 1, 10, 0, 0)
    parked = snapshot_symbol_state(old, "AAPL")

    bot = TradingBot.__new__(TradingBot)
    bot._parked_symbol_state = {"AAPL": parked}
    bot.dashboard = SimpleNamespace(positions={"AAPL": SimpleNamespace(
        quantity=10, avg_price=100.0, market="NASDAQ", buy_stage=0, sell_stage=0,
    )})
    new = _rsi("solo")

    bot._carry_positions({}, [], [new])

    assert (new._buy_stages["AAPL"], new._sell_stages["AAPL"], new._sl_stages["AAPL"]) == (3, 1, 1)
    assert new._last_buy_time["AAPL"] == datetime(2026, 12, 1, 10, 0, 0)
    assert bot._parked_symbol_state == {}


def test_parked_ladder_state_is_dropped_when_the_holding_changed():
    old = _rsi("solo")
    old._positions["AAPL"] = 10
    old._entry_prices["AAPL"] = Decimal("100")
    old._buy_stages["AAPL"] = 3
    bot = TradingBot.__new__(TradingBot)
    bot._parked_symbol_state = {"AAPL": snapshot_symbol_state(old, "AAPL")}
    record = SimpleNamespace(quantity=4, avg_price=100.0, market="NASDAQ", buy_stage=0, sell_stage=0)
    bot.dashboard = SimpleNamespace(positions={"AAPL": record})
    new = _rsi("solo")

    bot._carry_positions({}, [], [new])

    assert new._positions["AAPL"] == 4 and new._buy_stages["AAPL"] == 1
    assert bot._parked_symbol_state == {}


@pytest.mark.asyncio
async def test_a_reload_that_worked_does_not_delay_the_next_one():
    """Off then on within five minutes: the second reload used to wait out
    the retry gap of the first, with the strategy trading nothing."""
    a = _rsi("a")
    a.initialize({"AAPL": _bars()})
    strategies = [a]
    bot = _sync_bot(strategies, [_cfg("a", [])])

    async def reload():
        configs = bot.storage.get_all_strategy_configs.return_value
        strategies[:] = [_rsi(c["name"]) for c in configs if c["symbols"]]
        for s in strategies:
            s.initialize({"AAPL": _bars()})

    bot.reload_strategies = AsyncMock(side_effect=reload)
    await _sync(bot)                       # off: the instance is dropped
    assert strategies == []
    bot.storage.get_all_strategy_configs.return_value = [_cfg("a", ["AAPL"])]

    await _sync(bot)                       # on again, seconds later

    assert [s.name_with_market for s in strategies] == ["a"]
    assert bot.reload_strategies.await_count == 2


@pytest.mark.asyncio
async def test_symbols_keep_the_order_of_the_symbols_page():
    """The first in line gets the cash; a set put them in a new order after
    every edit and restart."""
    names = [f"S{i:02d}" for i in range(20)]
    rsi = _rsi("rsi", names[3:7])
    await _sync(_sync_bot([rsi], [_cfg("rsi", names)]))
    assert rsi.symbols == names


@pytest.mark.asyncio
async def test_a_new_order_reaches_the_running_bot():
    rsi = _rsi("rsi", ["AAPL", "MSFT"])
    bot = _sync_bot([rsi], [_cfg("rsi", ["MSFT", "AAPL"])])
    await _sync(bot)
    assert rsi.symbols == ["MSFT", "AAPL"]
    bot.reload_strategies.assert_not_awaited()
