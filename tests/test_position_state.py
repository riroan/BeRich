"""A held symbol's state follows it: across restarts, reloads and moves
between strategies — and gives way to the broker where the two disagree."""

from datetime import datetime, timedelta
from decimal import Decimal
from types import SimpleNamespace
from unittest.mock import AsyncMock, MagicMock, patch

import pytest

from src.bot.core import TradingBot
from src.bot.position_state import (
    apply_position_record, clear_symbol_state, reconcile_with_broker,
    snapshot_symbol_state, stage_fields,
)
from src.core.types import Market
from src.data.storage import Storage
from src.strategy.builtin.rsi_mean_reversion import RSIMeanReversionStrategy


def _strategy(name, symbols=("AAPL",)):
    return RSIMeanReversionStrategy(
        symbols=list(symbols), market=Market.NASDAQ, params={}, config_name=name,
    )


def _hold(strategy, symbol="AAPL", qty=10, avg="100"):
    strategy._positions[symbol] = qty
    strategy._entry_prices[symbol] = Decimal(avg)
    strategy._buy_stages[symbol] = 2
    strategy._sell_stages[symbol] = 1
    strategy._sl_stages[symbol] = 1
    strategy._tp_stages[symbol] = 0
    strategy._last_buy_time[symbol] = datetime(2026, 12, 1, 10, 0, 0)
    strategy._last_sl_time[symbol] = datetime(2026, 12, 2, 11, 0, 0)


def _bars(n=30):
    return [
        SimpleNamespace(
            timestamp=datetime(2026, 11, 1) + timedelta(days=i),
            open=Decimal("100"), high=Decimal("101"), low=Decimal("99"),
            close=Decimal("100"), volume=1000,
        )
        for i in range(n)
    ]


# ---------- the helpers ----------


def test_snapshot_then_apply_moves_everything():
    source, target = _strategy("a"), _strategy("b")
    _hold(source)

    assert apply_position_record(target, "AAPL", snapshot_symbol_state(source, "AAPL"))

    assert target._positions["AAPL"] == 10
    assert target._entry_prices["AAPL"] == Decimal("100")
    assert (target._buy_stages["AAPL"], target._sell_stages["AAPL"]) == (2, 1)
    assert target._sl_stages["AAPL"] == 1
    assert target._last_buy_time["AAPL"] == datetime(2026, 12, 1, 10, 0, 0)
    assert target._last_sl_time["AAPL"] == datetime(2026, 12, 2, 11, 0, 0)


def test_nothing_held_gives_no_snapshot():
    assert snapshot_symbol_state(_strategy("a"), "AAPL") is None
    assert stage_fields(_strategy("a"), "AAPL") is None


def test_a_record_for_another_market_is_not_applied():
    target = _strategy("b")
    record = SimpleNamespace(quantity=5, avg_price=10, market="NYSE")
    assert apply_position_record(target, "AAPL", record) is False
    assert "AAPL" not in target._positions


def test_clear_forgets_the_symbol():
    strategy = _strategy("a")
    _hold(strategy)
    clear_symbol_state(strategy, "AAPL")
    assert strategy.get_position("AAPL") == 0
    assert "AAPL" not in strategy._buy_stages
    assert "AAPL" not in strategy._entry_prices


def test_reconcile_clears_shares_the_broker_no_longer_has():
    """A resting stop-loss filled while the bot was down."""
    strategy = _strategy("a")
    _hold(strategy)

    what = reconcile_with_broker(strategy, "AAPL", None)

    assert "cleared" in what
    assert strategy.get_position("AAPL") == 0
    assert "AAPL" not in strategy._entry_prices
    assert "AAPL" not in strategy._sell_stages


def test_reconcile_takes_quantity_and_cost_from_the_broker_and_keeps_stages():
    strategy = _strategy("a")
    _hold(strategy, qty=10, avg="100")
    broker = SimpleNamespace(quantity=7, avg_entry_price=Decimal("98.5"))

    assert reconcile_with_broker(strategy, "AAPL", broker)

    assert strategy._positions["AAPL"] == 7
    assert strategy._entry_prices["AAPL"] == Decimal("98.5")
    assert (strategy._buy_stages["AAPL"], strategy._sell_stages["AAPL"]) == (2, 1)


def test_reconcile_leaves_a_matching_position_alone():
    strategy = _strategy("a")
    _hold(strategy)
    broker = SimpleNamespace(quantity=10, avg_entry_price=Decimal("100"))
    assert reconcile_with_broker(strategy, "AAPL", broker) is None


# ---------- startup: the broker wins over the saved rows ----------


def _startup_bot(strategy, synced_positions, synced_markets):
    bot = TradingBot.__new__(TradingBot)
    bot.strategy_engine = SimpleNamespace(
        get_strategies=lambda: [strategy],
        synced_positions=synced_positions, synced_markets=synced_markets,
    )
    return bot


def test_startup_reconcile_drops_a_phantom_position():
    strategy = _strategy("a")
    _hold(strategy)  # restored from rows saved before the shutdown
    bot = _startup_bot(strategy, {}, {Market.NASDAQ})

    assert len(bot.reconcile_strategies_with_broker()) == 1
    assert strategy.get_position("AAPL") == 0


def test_startup_reconcile_does_nothing_when_the_broker_did_not_answer():
    strategy = _strategy("a")
    _hold(strategy)
    bot = _startup_bot(strategy, {}, set())  # the positions request failed

    assert bot.reconcile_strategies_with_broker() == []
    assert strategy.get_position("AAPL") == 10


# ---------- a fill's stage is saved at once ----------


@pytest.mark.asyncio
async def test_stage_is_persisted_right_after_a_fill(tmp_path):
    storage = Storage(f"sqlite+aiosqlite:///{tmp_path / 'p.db'}")
    await storage.initialize()
    await storage.replace_current_positions_for_market(Market.NASDAQ, [{
        "symbol": "AAPL", "quantity": 10, "avg_price": 100.0,
        "buy_stage": 1, "sell_stage": 0,
    }])
    strategy = _strategy("a")
    _hold(strategy, qty=7)
    bot = TradingBot.__new__(TradingBot)
    bot.storage = storage
    bot.dashboard = SimpleNamespace(positions={})

    await bot.persist_symbol_state(strategy, "AAPL")

    row = (await storage.get_current_positions())[0]
    await storage.close()
    assert row["quantity"] == 7
    assert (row["buy_stage"], row["sell_stage"], row["sl_stage"]) == (2, 1, 1)
    assert row["last_buy_date"] == "2026-12-01T10:00:00"


@pytest.mark.asyncio
async def test_engine_calls_the_hook_after_applying_a_fill():
    from src.core.types import OrderSide
    from src.strategy.engine import StrategyEngine

    strategy = _strategy("a")
    engine = StrategyEngine(event_bus=MagicMock(), broker=MagicMock())
    engine.register_strategy(strategy)
    seen = []

    async def hook(strat, symbol):
        seen.append((strat.config_name, symbol, strat.get_position(symbol)))

    engine.on_position_changed = hook
    order = SimpleNamespace(
        order_id="1", symbol="AAPL", market=Market.NASDAQ, side=OrderSide.BUY,
        quantity=5, filled_quantity=5, filled_avg_price=Decimal("100"),
        metadata={"stage": 1, "reason": "avg_down_stage_1"},
    )
    handler = next(
        getattr(engine, n) for n in ("_on_order_filled", "_on_fill", "_on_order_fill")
        if hasattr(engine, n)
    )
    await handler(SimpleNamespace(data=order))

    assert seen == [("a", "AAPL", 5)]


# ---------- the config sync loop ----------


def _sync_bot(strategies, configs, positions=None, broker=None):
    bot = TradingBot.__new__(TradingBot)
    bot.storage = SimpleNamespace(get_all_strategy_configs=AsyncMock(return_value=configs))
    bot.strategy_engine = SimpleNamespace(get_strategies=lambda: strategies)
    bot.broker = broker or SimpleNamespace(
        get_historical_bars=AsyncMock(return_value=_bars()),
    )
    bot.dashboard = SimpleNamespace(positions=positions or {}, rsi_values={}, rsi_prices={}, rsi_bases={})
    bot.notifier = None
    bot._parked_symbol_state = {}
    bot._history_retry = {}
    bot._reload_retry_pending = False
    bot._reload_not_before = datetime.min
    bot.reload_strategies = AsyncMock()
    return bot


def _cfg(name, symbols, enabled=True):
    return {
        "name": name, "enabled": enabled, "market": "nasdaq",
        "symbols": [{"symbol": s, "market": "nasdaq"} for s in symbols],
    }


async def _sync(bot):
    with patch("src.bot.tick_handler.asyncio.sleep", new=AsyncMock()):
        await bot._sync_enabled_symbols()


@pytest.mark.asyncio
async def test_a_held_symbol_moved_to_another_strategy_takes_its_state():
    """The target used to see no position: no stop loss, no sells, and a
    fresh stage-1 buy on top of the shares."""
    a, b = _strategy("a", ["AAPL"]), _strategy("b", ["MSFT"])
    for s in (a, b):
        s.initialize({sym: _bars() for sym in s.symbols})
    _hold(a)
    bot = _sync_bot([a, b], [_cfg("a", []), _cfg("b", ["MSFT", "AAPL"])])

    await _sync(bot)

    assert b.get_position("AAPL") == 10
    assert b._entry_prices["AAPL"] == Decimal("100")
    assert (b._buy_stages["AAPL"], b._sell_stages["AAPL"], b._sl_stages["AAPL"]) == (2, 1, 1)
    assert b.has_history("AAPL")
    # and the source no longer thinks it holds it
    assert a.get_position("AAPL") == 0


@pytest.mark.asyncio
async def test_a_symbol_switched_off_and_on_keeps_its_stages():
    a = _strategy("a", ["AAPL"])
    a.initialize({"AAPL": _bars()})
    _hold(a)
    record = SimpleNamespace(
        quantity=10, avg_price=100.0, market="NASDAQ", buy_stage=0, sell_stage=0,
    )
    bot = _sync_bot([a], [_cfg("a", [])], positions={"AAPL": record})
    bot.reload_strategies = AsyncMock()

    await _sync(bot)                      # switched off
    assert a.get_position("AAPL") == 0
    bot.storage.get_all_strategy_configs.return_value = [_cfg("a", ["AAPL"])]
    await _sync(bot)                      # and on again

    assert a.get_position("AAPL") == 10
    assert (a._buy_stages["AAPL"], a._sell_stages["AAPL"]) == (2, 1)


@pytest.mark.asyncio
async def test_parked_state_is_not_reused_once_the_holding_changed():
    a = _strategy("a", ["AAPL"])
    a.initialize({"AAPL": _bars()})
    _hold(a)
    bot = _sync_bot([a], [_cfg("a", [])])
    await _sync(bot)
    # sold some by hand while it was off: the broker now shows 4
    bot.dashboard.positions["AAPL"] = SimpleNamespace(
        quantity=4, avg_price=100.0, market="NASDAQ", buy_stage=0, sell_stage=0,
    )
    bot.storage.get_all_strategy_configs.return_value = [_cfg("a", ["AAPL"])]

    await _sync(bot)

    assert a.get_position("AAPL") == 4
    assert (a._buy_stages["AAPL"], a._sell_stages["AAPL"]) == (1, 0)


@pytest.mark.asyncio
async def test_a_strategy_without_an_instance_triggers_a_reload():
    """Created empty, symbols added later: it used to show as active and
    trade nothing until a restart."""
    a = _strategy("a", ["AAPL"])
    a.initialize({"AAPL": _bars()})
    bot = _sync_bot([a], [_cfg("a", ["AAPL"]), _cfg("new", ["NVDA"])])

    await _sync(bot)
    await _sync(bot)   # the second pass is inside the retry gap

    bot.reload_strategies.assert_awaited_once()


@pytest.mark.asyncio
async def test_matching_strategies_do_not_reload():
    a = _strategy("a", ["AAPL"])
    a.initialize({"AAPL": _bars()})
    bot = _sync_bot([a], [_cfg("a", ["AAPL"]), _cfg("empty", []), _cfg("off", ["X"], enabled=False)])

    await _sync(bot)

    bot.reload_strategies.assert_not_awaited()


@pytest.mark.asyncio
async def test_a_failed_reload_is_tried_again():
    a = _strategy("a", ["AAPL"])
    a.initialize({"AAPL": _bars()})
    bot = _sync_bot([a], [_cfg("a", ["AAPL"])])
    bot._reload_retry_pending = True

    await _sync(bot)

    bot.reload_strategies.assert_awaited_once()


@pytest.mark.asyncio
async def test_missing_history_is_retried_until_it_loads():
    """One failed request used to leave the symbol without signals — stop
    loss included — for the life of the process."""
    a = _strategy("a", ["AAPL"])   # never initialized: no bars
    broker = SimpleNamespace(get_historical_bars=AsyncMock(side_effect=RuntimeError("KIS 500")))
    bot = _sync_bot([a], [_cfg("a", ["AAPL"])], broker=broker)

    await _sync(bot)
    assert not a.has_history("AAPL")
    await _sync(bot)                       # inside the backoff: no second call
    assert broker.get_historical_bars.await_count == 1

    key = ("a", "AAPL")
    bot._history_retry[key] = (bot._history_retry[key][0], datetime.min)
    broker.get_historical_bars = AsyncMock(return_value=_bars())
    await _sync(bot)

    assert a.has_history("AAPL")
    assert key not in bot._history_retry
