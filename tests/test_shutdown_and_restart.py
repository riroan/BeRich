"""Stopping and starting with orders in play: what was filled gets booked,
what is still open stays watched, and nothing new slips out on the way down."""

import asyncio
from datetime import datetime, timedelta
from decimal import Decimal
from types import SimpleNamespace
from unittest.mock import AsyncMock, MagicMock

import pytest

from src.bot.core import TradingBot
from src.broker.kis.client import KISBroker
from src.core.events import Event, EventBus, EventType
from src.core.types import (
    Fill, Market, Order, OrderSide, OrderStatus, OrderType, Signal, SignalType,
)
from src.data.storage import Storage
from src.execution.order_manager import OrderManager
from src.utils.scheduler import Session


def _order(order_id="1", side=OrderSide.BUY, filled=0, created_at=None):
    order = Order(
        symbol="AAPL", market=Market.NASDAQ, side=side, order_type=OrderType.LIMIT,
        quantity=10, price=Decimal("100"), order_id=order_id,
        status=OrderStatus.SUBMITTED, filled_quantity=filled,
        metadata={"reason": "avg_down_stage_1", "stage": 1},
    )
    if created_at is not None:
        order.created_at = created_at
    return order


def _event(kind, data=None):
    return Event(event_type=kind, data=data, timestamp=datetime.now(), source="test")


# ---------- the event bus on the way down ----------


@pytest.mark.asyncio
async def test_stop_lets_the_running_handler_finish_and_delivers_order_events():
    """The bus used to be cancelled mid-handler: an order partly filled at
    shutdown was cancelled for the rest and its shares never got a fill row."""
    bus = EventBus()
    done, seen = [], []

    async def slow(event):
        await asyncio.sleep(0.05)
        done.append(event.data)

    async def note(event):
        seen.append(event.event_type)

    bus.subscribe(EventType.ORDER_CANCELLED, slow)
    bus.subscribe(EventType.ORDER_FILLED, slow)
    bus.subscribe(EventType.BAR_UPDATE, note)
    await bus.start()
    await bus.publish(_event(EventType.ORDER_CANCELLED, "first"))
    await asyncio.sleep(0.01)                       # its handler is now running
    await bus.publish(_event(EventType.BAR_UPDATE))
    await bus.publish(_event(EventType.ORDER_FILLED, "second"))

    await bus.stop(drain={EventType.ORDER_CANCELLED, EventType.ORDER_FILLED})

    assert done == ["first", "second"]
    assert seen == []                                # a bar must not trade on the way down


@pytest.mark.asyncio
async def test_plain_stop_still_stops_at_once():
    bus = EventBus()
    done = []

    async def slow(event):
        await asyncio.sleep(5)
        done.append(1)

    bus.subscribe(EventType.ORDER_FILLED, slow)
    await bus.start()
    await bus.publish(_event(EventType.ORDER_FILLED))
    await asyncio.sleep(0.01)

    await asyncio.wait_for(bus.stop(), timeout=1)

    assert done == []


# ---------- the order manager ----------


def _manager(broker=None):
    return OrderManager(
        event_bus=MagicMock(), broker=broker or MagicMock(),
        risk_manager=MagicMock(), storage=SimpleNamespace(save_order=AsyncMock()),
    )


@pytest.mark.asyncio
async def test_no_order_goes_out_once_the_manager_is_stopping():
    manager = _manager()
    manager._signal_to_order = AsyncMock()
    await manager.stop()

    signal = Signal(
        signal_type=SignalType.ENTRY_LONG, symbol="AAPL", market=Market.NASDAQ,
        strength=1.0, metadata={},
    )
    await manager._on_signal(_event(EventType.SIGNAL_GENERATED, {"signal": signal, "strategy": "s"}))

    manager._signal_to_order.assert_not_awaited()


@pytest.mark.asyncio
async def test_stale_cancel_can_be_narrowed():
    broker = SimpleNamespace(cancel_order=AsyncMock(return_value=True))
    manager = _manager(broker)
    manager._active_orders = {"1": _order("1"), "2": _order("2")}

    cancelled = await manager.cancel_stale_unfilled_orders(only=lambda o: o.order_id == "2")

    assert cancelled == 1
    assert list(manager._active_orders) == ["1"]


# ---------- first tick after a restart ----------


def _tick_bot(orders, session=Session.PRE):
    bot = TradingBot.__new__(TradingBot)
    bot._last_session = None
    bot._confirm_poll_task = None
    bot._confirm_poll_date = None
    bot.order_manager = _manager(SimpleNamespace(cancel_order=AsyncMock(return_value=True)))
    bot.order_manager._active_orders = {o.order_id: o for o in orders}
    return bot


@pytest.mark.asyncio
async def test_orders_taken_over_from_an_earlier_session_are_repriced(monkeypatch):
    """A restart across a session change: the first tick is no "transition"
    to this process, so the old order kept its stale limit price."""
    from src.bot import core
    now = datetime.now()
    monkeypatch.setattr(
        core, "get_current_session",
        lambda ts, dst=None: Session.PRE if ts >= now - timedelta(minutes=1) else Session.DAY_MARKET,
    )
    old = _order("old", created_at=now - timedelta(hours=2))
    fresh = _order("fresh", created_at=now)
    bot = _tick_bot([old, fresh])

    await bot._handle_session_transition()

    assert list(bot.order_manager._active_orders) == ["fresh"]
    assert bot._last_session == Session.PRE


@pytest.mark.asyncio
async def test_first_tick_leaves_orders_alone_when_the_market_is_closed(monkeypatch):
    from src.bot import core
    monkeypatch.setattr(core, "get_current_session", lambda ts, dst=None: Session.CLOSED)
    bot = _tick_bot([_order("old", created_at=datetime.now() - timedelta(days=1))])

    await bot._handle_session_transition()

    assert list(bot.order_manager._active_orders) == ["old"]


# ---------- the broker client ----------


@pytest.mark.asyncio
async def test_an_expired_order_is_closed_even_when_the_query_keeps_failing():
    broker = KISBroker(
        event_bus=AsyncMock(), app_key="k", app_secret="s",
        account_no="12345678-01", paper_trading=True,
    )
    broker._query_overseas_fill = AsyncMock(side_effect=TimeoutError("kis"))
    order = _order("9", created_at=datetime.now() - timedelta(days=2))

    await broker._poll_overseas_order(order)

    assert order.status == OrderStatus.CANCELLED


@pytest.mark.asyncio
async def test_a_failing_query_on_a_live_order_is_still_an_error():
    broker = KISBroker(
        event_bus=AsyncMock(), app_key="k", app_secret="s",
        account_no="12345678-01", paper_trading=True,
    )
    broker._query_overseas_fill = AsyncMock(side_effect=TimeoutError("kis"))
    order = _order("9", created_at=datetime.now())

    with pytest.raises(TimeoutError):
        await broker._poll_overseas_order(order)
    assert order.status == OrderStatus.SUBMITTED


# ---------- after a fill ----------


@pytest.mark.asyncio
async def test_timers_are_saved_with_the_fill_not_half_a_minute_later():
    """A stop-out starts the re-entry wait; a crash before the next periodic
    save came back free to buy the symbol again."""
    bot = TradingBot.__new__(TradingBot)
    bot.persist_symbol_state = AsyncMock()
    bot.save_runtime_state = AsyncMock()

    await bot._after_fill("strategy", "AAPL")

    bot.persist_symbol_state.assert_awaited_once_with("strategy", "AAPL")
    bot.save_runtime_state.assert_awaited_once()


# ---------- the fills fingerprint ----------


@pytest.mark.asyncio
async def test_fills_signature_sees_a_row_edited_in_place(tmp_path):
    storage = Storage(f"sqlite+aiosqlite:///{tmp_path / 'f.db'}")
    await storage.initialize()
    await storage.save_fill(Fill(
        order_id="1", symbol="AAPL", market=Market.NASDAQ, side=OrderSide.SELL,
        quantity=3, price=Decimal("10"), commission=Decimal("0"),
        timestamp=datetime.now(), pnl=Decimal("5"),
    ))
    before = await storage.get_fills_signature()

    from sqlalchemy import text
    async with storage.async_session() as session:
        await session.execute(text("update fills set pnl = 7"))
        await session.commit()
    after = await storage.get_fills_signature()
    await storage.close()

    assert before != after
    assert before[:2] == after[:2]        # same count, same newest id
