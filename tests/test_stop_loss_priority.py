"""Cancels go through or are tried again, what filled before one is kept,
and a stop loss is never held up by another open sell."""

import asyncio
from datetime import datetime, timedelta
from decimal import Decimal
from types import SimpleNamespace
from unittest.mock import AsyncMock, MagicMock, patch

import pytest

from src.broker.kis.client import KISBroker
from src.core.events import Event, EventType
from src.core.types import (
    Market, Order, OrderSide, OrderStatus, OrderType, Signal, SignalType,
)
from src.execution import order_manager as om
from src.execution.order_manager import OrderManager

DASHBOARD = "src.execution.order_manager.get_dashboard_state"


def _order(oid="1", symbol="AAPL", side=OrderSide.SELL, reason="staged_sell_1",
           qty=20, filled=0, age=0.0):
    return Order(
        symbol=symbol, market=Market.NASDAQ, side=side, order_type=OrderType.MARKET,
        quantity=qty, price=Decimal("100"), order_id=oid,
        status=OrderStatus.PARTIAL_FILLED if filled else OrderStatus.SUBMITTED,
        filled_quantity=filled, metadata={"reason": reason},
        created_at=datetime.now() - timedelta(seconds=age),
    )


def _manager(orders=(), **broker):
    broker.setdefault("cancel_order", AsyncMock(return_value=True))
    manager = OrderManager(
        event_bus=MagicMock(publish=AsyncMock()), broker=SimpleNamespace(**broker),
        risk_manager=MagicMock(validate_order=MagicMock(return_value=(True, None))),
        storage=AsyncMock(),
    )
    for order in orders:
        manager._active_orders[order.order_id] = order
        manager._order_meta[order.order_id] = dict(order.metadata)
    return manager


async def _signal(manager, reason="stop_loss"):
    signal = Signal(
        signal_type=SignalType.EXIT_LONG, symbol="AAPL", market=Market.NASDAQ,
        strength=1.0, metadata={"reason": reason, "stage": 1},
    )
    with patch(DASHBOARD, return_value=MagicMock(trading_paused=False)):
        await manager._on_signal(Event(
            event_type=EventType.SIGNAL_GENERATED, timestamp=datetime.now(),
            data={"signal": signal, "strategy": "s"}, source="t",
        ))


# ---------- the stop comes first ----------


@pytest.mark.asyncio
@pytest.mark.parametrize("filled", [0, 3])
async def test_a_stop_takes_the_place_of_another_open_sell(filled):
    """A take-profit left open, or partly filled, kept every stop from going
    out until the session changed, however far the price fell."""
    manager = _manager([_order(reason="take_profit", filled=filled)])
    manager._recent_orders[("AAPL", "sell")] = datetime.now() - timedelta(seconds=61)

    await _signal(manager)

    manager.broker.cancel_order.assert_awaited_once()
    assert not manager._has_active_order("AAPL", "sell")
    assert ("AAPL", "sell") not in manager._recent_orders     # the next tick may send it


@pytest.mark.asyncio
async def test_only_a_stop_does_that():
    manager = _manager([_order(reason="take_profit")])
    await _signal(manager, reason="staged_sell_1")
    manager.broker.cancel_order.assert_not_awaited()


@pytest.mark.asyncio
@pytest.mark.parametrize("price, age, cancelled", [
    ("85", 61, True),        # fell through the $99 limit: it cannot fill
    ("85", 30, False),       # just sent
    ("99.5", 61, False),     # still at a price it can fill at
])
async def test_an_open_stop_is_priced_again_once_the_market_left_it(price, age, cancelled):
    manager = _manager(
        [_order(reason="stop_loss", age=age)],
        get_current_price=AsyncMock(return_value=Decimal(price)),
        order_limit_price=lambda order: order.price * Decimal("0.99"),
    )
    await _signal(manager)
    assert manager.broker.cancel_order.await_count == int(cancelled)


# ---------- cancels ----------


@pytest.mark.asyncio
async def test_one_failing_cancel_does_not_keep_the_others(monkeypatch):
    """The first request timing out used to leave every later order open, at
    the old session's prices, for the whole next session."""
    failing = {"1"}

    async def cancel(oid, market):
        if oid in failing:
            raise asyncio.TimeoutError
        return True

    manager = _manager([_order("1"), _order("2", "MSFT")], cancel_order=cancel)
    monkeypatch.setattr(om, "CANCEL_RETRY", timedelta(seconds=30))

    assert await manager.cancel_stale_unfilled_orders() == 1
    assert list(manager._active_orders) == ["1"]

    # and the one that failed is tried again, not before its time
    failing.clear()
    assert await manager.retry_failed_cancels() == 0
    attempts, _ = manager._cancel_retry["1"]
    manager._cancel_retry["1"] = (attempts, datetime.now())
    assert await manager.retry_failed_cancels() == 1
    assert manager._active_orders == {} and manager._cancel_retry == {}


@pytest.mark.asyncio
async def test_a_cancel_refused_all_day_keeps_being_tried():
    manager = _manager([_order("1")], cancel_order=AsyncMock(return_value=False))
    manager._cancel_retry["1"] = (5000, datetime.now())
    assert await manager.retry_failed_cancels() == 0
    assert manager._cancel_retry["1"][1] - datetime.now() <= om.CANCEL_RETRY_MAX


@pytest.mark.asyncio
async def test_a_hanging_cancel_does_not_hold_up_the_shutdown(monkeypatch):
    monkeypatch.setattr(om, "SHUTDOWN_CANCEL_SECONDS", 0.2)
    done = []

    async def cancel(oid, market):
        if oid == "1":
            await asyncio.sleep(60)
        done.append(oid)
        return True

    manager = _manager([_order("1"), _order("2", "MSFT")], cancel_order=cancel)
    await asyncio.wait_for(manager.stop(), timeout=2)
    assert done == ["2"]


# ---------- what filled before the cancel ----------


class _Resp:
    def __init__(self, data):
        self.data = data

    async def __aenter__(self):
        return self

    async def __aexit__(self, *exc):
        return False

    async def json(self):
        return self.data


def _kis(order, row):
    """A broker whose cancel is accepted and whose order query answers
    ``row`` (None: the query fails)."""
    broker = KISBroker(
        event_bus=MagicMock(publish=AsyncMock()), app_key="k", app_secret="s",
        account_no="12345678-01", paper_trading=False,
    )
    broker.CANCEL_CHECK_DELAYS = (0.0, 0.0)
    broker._auth = MagicMock(account_no="12345678-01", ensure_authenticated=AsyncMock())
    broker._session = MagicMock()
    broker._session.post = MagicMock(side_effect=lambda *a, **k: _Resp({"rt_cd": "0"}))
    broker._session.get = MagicMock(side_effect=lambda *a, **k: _Resp(
        {"rt_cd": "1", "msg1": "busy"} if row is None
        else {"rt_cd": "0", "output": [{"odno": order.order_id, **row}]}
    ))
    broker._check_after_notice = MagicMock()
    broker._orders[order.order_id] = order
    return broker


def _events(broker):
    return [c.args[0].event_type for c in broker.event_bus.publish.await_args_list]


@pytest.mark.asyncio
async def test_shares_filled_before_a_cancel_are_reported():
    order = _order(side=OrderSide.BUY, qty=9)
    broker = _kis(order, {"ft_ccld_qty": "4", "nccs_qty": "0", "ft_ccld_unpr3": "99.5"})

    assert await broker.cancel_order("1", Market.NASDAQ) is True

    # the strategy takes shares from fill events only, so one comes first
    assert _events(broker) == [EventType.ORDER_PARTIAL_FILLED, EventType.ORDER_CANCELLED]
    assert (order.filled_quantity, order.filled_avg_price) == (4, Decimal("99.5"))
    assert order.status == OrderStatus.CANCELLED


@pytest.mark.asyncio
async def test_an_order_that_filled_before_the_cancel_is_a_fill():
    order = _order(qty=9)
    broker = _kis(order, {"ft_ccld_qty": "9", "nccs_qty": "0", "ft_ccld_unpr3": "99.5"})

    assert await broker.cancel_order("1", Market.NASDAQ) is False
    assert _events(broker) == [EventType.ORDER_FILLED]


@pytest.mark.asyncio
async def test_a_cancel_is_not_final_until_the_fills_are_known():
    order = _order(qty=9)
    broker = _kis(order, None)

    assert await broker.cancel_order("1", Market.NASDAQ) is False
    assert _events(broker) == [] and order.status == OrderStatus.SUBMITTED
    broker._check_after_notice.assert_called_once()

    # KIS answers again: no second cancel request, just the missing count
    broker._session.post.reset_mock()
    broker._session.get = MagicMock(side_effect=lambda *a, **k: _Resp({
        "rt_cd": "0",
        "output": [{"odno": "1", "ft_ccld_qty": "2", "nccs_qty": "0", "ft_ccld_unpr3": "99"}],
    }))
    assert await broker.cancel_order("1", Market.NASDAQ) is True
    broker._session.post.assert_not_called()
    assert order.filled_quantity == 2


@pytest.mark.asyncio
async def test_a_partly_filled_order_that_is_cancelled_is_booked():
    order = _order(reason="take_profit", filled=3)
    order.filled_avg_price = Decimal("120")
    manager = _manager([order])
    order.status = OrderStatus.CANCELLED
    with patch(DASHBOARD, return_value=MagicMock()):
        await manager.cancel_order("1")
        await manager._on_order_closed(SimpleNamespace(data=order))
    assert manager.storage.save_fill.await_args.args[0].quantity == 3


# ---------- shutdown ----------


@pytest.mark.asyncio
async def test_stop_finishes_whatever_fails_on_the_way():
    from src.bot.core import TradingBot

    bot = TradingBot.__new__(TradingBot)
    bot._stopped = False
    bot.notifier = None
    bot.scheduler = SimpleNamespace(stop=AsyncMock())
    bot.order_manager = SimpleNamespace(stop=AsyncMock(side_effect=asyncio.TimeoutError))
    bot.strategy_engine = SimpleNamespace(stop=AsyncMock(), get_strategies=lambda: [])
    bot.event_bus = SimpleNamespace(stop=AsyncMock(side_effect=RuntimeError("x")))
    bot.persist_all_symbol_states = AsyncMock()
    bot.save_runtime_state = AsyncMock()
    bot.broker = SimpleNamespace(disconnect=AsyncMock())
    bot.storage = SimpleNamespace(close=AsyncMock())

    await bot.stop()

    bot.event_bus.stop.assert_awaited_once()
    bot.persist_all_symbol_states.assert_awaited_once()
    assert bot.save_runtime_state.await_count == 2
    bot.broker.disconnect.assert_awaited_once()
    bot.storage.close.assert_awaited_once()
