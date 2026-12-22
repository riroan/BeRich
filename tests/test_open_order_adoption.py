"""Orders left open by a previous process are taken over at startup, and
orders that filled while nothing ran still get their consequences."""

from datetime import datetime
from decimal import Decimal
from types import SimpleNamespace
from unittest.mock import AsyncMock, MagicMock, patch

import pytest

from src.bot.core import TradingBot
from src.core.events import Event, EventType
from src.core.types import Market, Order, OrderSide, OrderStatus, OrderType
from src.data.storage import Storage
from src.execution.order_manager import OrderManager
from src.strategy.builtin.rsi_mean_reversion import RSIMeanReversionStrategy
from src.strategy.engine import StrategyEngine

PATCH_DASHBOARD = "src.execution.order_manager.get_dashboard_state"


def _order(status=OrderStatus.SUBMITTED, side=OrderSide.SELL, filled=0, qty=10, meta=None):
    return Order(
        symbol="AAPL", market=Market.NASDAQ, side=side,
        order_type=OrderType.MARKET, quantity=qty, price=Decimal("100"),
        order_id="777", status=status, filled_quantity=filled,
        filled_avg_price=Decimal("101") if filled else None,
        metadata=meta if meta is not None else {
            "reason": "staged_sell_1", "stage": 1, "avg_price": 90.0, "rsi": 71.0,
        },
    )


def _bot(open_orders, changed=()):
    bot = TradingBot.__new__(TradingBot)
    bot.storage = SimpleNamespace(
        get_open_orders=AsyncMock(return_value=open_orders),
        save_order=AsyncMock(), save_fill=AsyncMock(),
        update_current_position_state=AsyncMock(),
    )
    bot.broker = SimpleNamespace(reconcile_open_orders=AsyncMock(return_value=list(changed)))
    bot.order_manager = OrderManager(
        event_bus=MagicMock(), broker=MagicMock(),
        risk_manager=MagicMock(), storage=bot.storage,
    )
    bot.strategy = RSIMeanReversionStrategy(
        symbols=["AAPL"], market=Market.NASDAQ, params={}, config_name="rsi",
    )
    bot.strategy_engine = StrategyEngine(event_bus=MagicMock(), broker=MagicMock())
    bot.strategy_engine.register_strategy(bot.strategy)
    bot.dashboard = SimpleNamespace(positions={})
    return bot


@pytest.mark.asyncio
async def test_order_metadata_survives_a_restart(tmp_path):
    storage = Storage(f"sqlite+aiosqlite:///{tmp_path / 'o.db'}")
    await storage.initialize()
    await storage.save_order(_order(meta={"reason": "stop_loss", "stage": 2, "pnl": Decimal("-12.5")}))

    loaded = (await storage.get_open_orders())[0]
    await storage.close()

    assert loaded.metadata == {"reason": "stop_loss", "stage": 2, "pnl": -12.5}


@pytest.mark.asyncio
async def test_still_open_order_blocks_a_duplicate_after_restart():
    """The in-flight guard is memory-only: a restart used to forget the
    resting order and let the same rung go out a second time."""
    order = _order()
    bot = _bot([order])

    await bot._reconcile_open_orders()

    assert bot.order_manager._has_active_order("AAPL", "sell") is True
    assert bot.order_manager._has_active_order("AAPL", "buy") is False


@pytest.mark.asyncio
async def test_adopted_order_counts_only_shares_filled_after_the_restart():
    """4 of 10 had filled before the restart and are in the broker's
    position already; the next event (cumulative 10) must add 6, not 10."""
    order = _order(status=OrderStatus.PARTIAL_FILLED, side=OrderSide.BUY, filled=4,
                   meta={"reason": "avg_down_stage_2", "stage": 2})
    bot = _bot([order])
    bot.strategy._positions["AAPL"] = 24          # broker truth, incl. the 4
    bot.strategy._entry_prices["AAPL"] = Decimal("100")
    await bot._reconcile_open_orders()

    order.filled_quantity = 10
    order.status = OrderStatus.FILLED
    handler = next(
        getattr(bot.strategy_engine, n)
        for n in ("_on_order_filled", "_on_fill", "_on_order_fill")
        if hasattr(bot.strategy_engine, n)
    )
    await handler(SimpleNamespace(data=order))

    assert bot.strategy.get_position("AAPL") == 30
    assert bot.strategy._buy_stages["AAPL"] == 2


@pytest.mark.asyncio
async def test_adopted_order_is_accounted_when_it_fills():
    order = _order()
    bot = _bot([order])
    await bot._reconcile_open_orders()

    order.filled_quantity = 10
    order.filled_avg_price = Decimal("101")
    order.status = OrderStatus.FILLED
    with patch(PATCH_DASHBOARD, return_value=MagicMock()):
        await bot.order_manager._on_fill(Event(
            event_type=EventType.ORDER_FILLED, data=order,
            timestamp=datetime.now(), source="test",
        ))

    fill = bot.storage.save_fill.await_args.args[0]
    assert fill.reason == "staged_sell_1"
    assert fill.pnl == (Decimal("101") - Decimal("90.0")) * 10
    assert "777" not in bot.order_manager._active_orders


@pytest.mark.asyncio
async def test_order_filled_while_down_spends_its_rung_and_is_booked():
    """The saved stage is from before the fill: without this the same sell
    stage fires again on the first tick after the restart."""
    order = _order()
    bot = _bot([order])

    async def reconcile(orders):
        orders[0].filled_quantity = 10
        orders[0].filled_avg_price = Decimal("101")
        orders[0].status = OrderStatus.FILLED
        return orders

    bot.broker.reconcile_open_orders = reconcile
    await bot._reconcile_open_orders()
    assert "777" not in bot.order_manager._active_orders
    # the strategy state as restored: 20 shares left, sell stage still 0
    bot.strategy._positions["AAPL"] = 20
    bot.strategy._buy_stages["AAPL"] = 1
    bot.strategy._sell_stages["AAPL"] = 0

    with patch(PATCH_DASHBOARD, return_value=MagicMock()):
        await bot._apply_fills_missed_while_down()

    assert bot.strategy._sell_stages["AAPL"] == 1
    assert "AAPL" in bot.strategy._last_sell_time
    fill = bot.storage.save_fill.await_args.args[0]
    assert (fill.quantity, fill.reason) == (10, "staged_sell_1")
    # and only once
    with patch(PATCH_DASHBOARD, return_value=MagicMock()):
        await bot._apply_fills_missed_while_down()
    assert bot.storage.save_fill.await_count == 1


@pytest.mark.asyncio
async def test_order_cancelled_unfilled_while_down_changes_nothing():
    order = _order()
    bot = _bot([order])

    async def reconcile(orders):
        orders[0].status = OrderStatus.CANCELLED
        return orders

    bot.broker.reconcile_open_orders = reconcile
    await bot._reconcile_open_orders()
    await bot._apply_fills_missed_while_down()

    assert bot.order_manager._has_active_order("AAPL", "sell") is False
    bot.storage.save_fill.assert_not_awaited()



@pytest.mark.asyncio
async def test_orders_table_from_an_older_version_gains_the_metadata_column(tmp_path):
    import sqlite3

    path = tmp_path / "old.db"
    con = sqlite3.connect(path)
    con.execute(
        "CREATE TABLE orders (id INTEGER PRIMARY KEY, order_id VARCHAR(50) UNIQUE NOT NULL, "
        "symbol VARCHAR(20) NOT NULL, market VARCHAR(10) NOT NULL, side VARCHAR(10) NOT NULL, "
        "quantity INTEGER NOT NULL, price NUMERIC(20, 8), status VARCHAR(20) NOT NULL, "
        "filled_quantity INTEGER, filled_avg_price NUMERIC(20, 8), "
        "created_at DATETIME, updated_at DATETIME)"
    )
    con.commit()
    con.close()

    storage = Storage(f"sqlite+aiosqlite:///{path}")
    await storage.initialize()
    await storage.save_order(_order(meta={"stage": 3}))
    loaded = await storage.get_open_orders()
    await storage.close()

    assert loaded[0].metadata == {"stage": 3}
