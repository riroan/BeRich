"""Tests for OrderManager execution module"""

import pytest
from decimal import Decimal
from datetime import datetime
from unittest.mock import AsyncMock, MagicMock, patch

from src.core.types import (
    Signal,
    SignalType,
    Market,
    Order,
    OrderSide,
    OrderType,
)
from src.core.events import EventBus, Event, EventType
from src.execution.order_manager import OrderManager

PATCH_DASHBOARD = "src.execution.order_manager.get_dashboard_state"


@pytest.fixture
def event_bus():
    return MagicMock(spec=EventBus)


@pytest.fixture
def broker():
    mock = AsyncMock()
    mock.get_current_price = AsyncMock(
        return_value=Decimal("100"),
    )
    mock.get_positions = AsyncMock(return_value=[])
    mock.submit_order = AsyncMock(return_value="order-123")
    mock.cancel_order = AsyncMock(return_value=True)
    return mock


@pytest.fixture
def risk_manager():
    mock = MagicMock()
    mock.validate_order = MagicMock(return_value=(True, None))
    return mock


@pytest.fixture
def storage():
    mock = AsyncMock()
    mock.save_order = AsyncMock()
    return mock


@pytest.fixture
def order_manager(event_bus, broker, risk_manager, storage):
    return OrderManager(
        event_bus=event_bus,
        broker=broker,
        risk_manager=risk_manager,
        storage=storage,
    )


def _make_signal(
    signal_type=SignalType.ENTRY_LONG,
    symbol="AAPL",
    market=Market.NASDAQ,
    strength=0.5,
    metadata=None,
):
    return Signal(
        signal_type=signal_type,
        symbol=symbol,
        market=market,
        strength=strength,
        metadata=metadata or {},
    )


def _make_event(signal, strategy="test"):
    return Event(
        event_type=EventType.SIGNAL_GENERATED,
        data={"signal": signal, "strategy": strategy},
        timestamp=datetime.now(),
        source="test",
    )


class TestOrderManagerInit:
    """Test OrderManager initialization"""

    def test_init_stores_dependencies(
        self, event_bus, broker, risk_manager, storage,
    ):
        om = OrderManager(
            event_bus=event_bus,
            broker=broker,
            risk_manager=risk_manager,
            storage=storage,
        )
        assert om.event_bus is event_bus
        assert om.broker is broker
        assert om.risk_manager is risk_manager
        assert om.storage is storage

    def test_init_empty_order_dicts(self, order_manager):
        assert order_manager._pending_orders == {}
        assert order_manager._active_orders == {}

    @pytest.mark.asyncio
    async def test_init_default_trading_enabled(self, order_manager):
        assert await order_manager._is_trading_enabled() is True

    @pytest.mark.asyncio
    async def test_init_custom_trading_enabled(
        self, event_bus, broker, risk_manager, storage,
    ):
        om = OrderManager(
            event_bus=event_bus,
            broker=broker,
            risk_manager=risk_manager,
            storage=storage,
            is_trading_enabled=AsyncMock(return_value=False),
        )
        assert await om._is_trading_enabled() is False

    def test_init_notifier_none_by_default(self, order_manager):
        assert order_manager.notifier is None

    def test_init_with_notifier(
        self, event_bus, broker, risk_manager, storage,
    ):
        notifier = MagicMock()
        om = OrderManager(
            event_bus=event_bus,
            broker=broker,
            risk_manager=risk_manager,
            storage=storage,
            notifier=notifier,
        )
        assert om.notifier is notifier


class TestSignalToOrder:
    """Test _signal_to_order conversion"""

    @pytest.mark.asyncio
    async def test_entry_long_creates_buy(
        self, order_manager, broker,
    ):
        """ENTRY_LONG signal should produce a BUY order"""
        broker.get_current_price.return_value = Decimal("50")
        signal = _make_signal(
            signal_type=SignalType.ENTRY_LONG,
            strength=0.5,
        )

        with patch.object(
            order_manager,
            "_calculate_buy_quantity",
            new_callable=AsyncMock,
            return_value=10,
        ):
            order = await order_manager._signal_to_order(signal)

        assert order is not None
        assert order.side == OrderSide.BUY
        assert order.symbol == "AAPL"
        assert order.market == Market.NASDAQ
        assert order.order_type == OrderType.MARKET
        assert order.quantity == 10
        assert order.price == Decimal("50")

    @pytest.mark.asyncio
    async def test_exit_long_creates_sell(
        self, order_manager, broker,
    ):
        """EXIT_LONG signal should produce a SELL order"""
        broker.get_current_price.return_value = Decimal("120")

        position = MagicMock()
        position.symbol = "AAPL"
        position.quantity = Decimal("100")
        broker.get_positions.return_value = [position]

        signal = _make_signal(
            signal_type=SignalType.EXIT_LONG,
            strength=1.0,
        )
        order = await order_manager._signal_to_order(signal)

        assert order is not None
        assert order.side == OrderSide.SELL
        assert order.symbol == "AAPL"
        assert order.quantity == 100
        assert order.price == Decimal("120")

    @pytest.mark.asyncio
    async def test_exit_long_partial_sell(
        self, order_manager, broker,
    ):
        """EXIT_LONG with strength < 1.0 sells partial"""
        broker.get_current_price.return_value = Decimal("100")

        position = MagicMock()
        position.symbol = "AAPL"
        position.quantity = Decimal("100")
        broker.get_positions.return_value = [position]

        signal = _make_signal(
            signal_type=SignalType.EXIT_LONG,
            strength=0.3,
        )
        order = await order_manager._signal_to_order(signal)

        assert order is not None
        assert order.side == OrderSide.SELL
        assert order.quantity == 30  # 100 * 0.3

    @pytest.mark.asyncio
    async def test_staged_sell_rounding_to_zero_sells_minimum_one(
        self, order_manager, broker,
    ):
        """A staged sell keeps the configured minimum sell quantity of 1 share."""
        broker.get_current_price.return_value = Decimal("100")

        position = MagicMock()
        position.symbol = "AAPL"
        position.quantity = Decimal("1")
        broker.get_positions.return_value = [position]

        signal = _make_signal(
            signal_type=SignalType.EXIT_LONG,
            strength=0.5,
            metadata={"reason": "staged_sell_1"},
        )
        order = await order_manager._signal_to_order(signal)

        assert order is not None
        assert order.side == OrderSide.SELL
        assert order.quantity == 1

    @pytest.mark.asyncio
    async def test_exit_long_no_position_returns_none(
        self, order_manager, broker,
    ):
        """EXIT_LONG with no position should return None"""
        broker.get_current_price.return_value = Decimal("100")
        broker.get_positions.return_value = []

        signal = _make_signal(
            signal_type=SignalType.EXIT_LONG,
            strength=1.0,
        )
        order = await order_manager._signal_to_order(signal)
        assert order is None

    @pytest.mark.asyncio
    async def test_hold_signal_returns_none(self, order_manager):
        """HOLD signal should return None"""
        signal = _make_signal(
            signal_type=SignalType.HOLD,
            strength=0.0,
        )
        order = await order_manager._signal_to_order(signal)
        assert order is None

    @pytest.mark.asyncio
    async def test_entry_long_zero_qty_returns_none(
        self, order_manager, broker,
    ):
        """ENTRY_LONG with zero calculated quantity returns None"""
        broker.get_current_price.return_value = Decimal("50")
        signal = _make_signal(strength=0.5)

        with patch.object(
            order_manager,
            "_calculate_buy_quantity",
            new_callable=AsyncMock,
            return_value=0,
        ):
            order = await order_manager._signal_to_order(signal)

        assert order is None

    @pytest.mark.asyncio
    async def test_price_fetch_failure_returns_none(
        self, order_manager, broker,
    ):
        """If broker.get_current_price raises, return None"""
        broker.get_current_price.side_effect = Exception(
            "connection error",
        )
        signal = _make_signal()

        order = await order_manager._signal_to_order(signal)
        assert order is None


class TestCalculateBuyQuantity:
    """Test market-currency-specific buy sizing."""

    @pytest.mark.asyncio
    async def test_us_signal_uses_usd_cash_not_krw_cash(self, order_manager):
        dashboard_mock = MagicMock()
        dashboard_mock.balance_krw = Decimal("100000000")
        dashboard_mock.cash_krw = Decimal("100000000")
        dashboard_mock.balance_usd = Decimal("10000")
        dashboard_mock.cash_usd = Decimal("300")
        dashboard_mock.buying_power_usd = None
        dashboard_mock.positions = {}
        dashboard_mock.storage = AsyncMock()
        dashboard_mock.storage.get_all_strategy_configs = AsyncMock(
            return_value=[{"symbols": [{"symbol": "AAPL", "max_weight": 20.0}]}]
        )

        with patch(PATCH_DASHBOARD, return_value=dashboard_mock):
            quantity = await order_manager._calculate_buy_quantity(
                "AAPL", Market.NASDAQ, Decimal("100"), 1.0
            )

        assert quantity == 3

    @pytest.mark.asyncio
    async def test_us_signal_caps_on_kis_buying_power_not_settled_cash(
        self, order_manager,
    ):
        # Right after a sell: the 예수금 is near zero, but KIS lets the
        # unsettled sale proceeds be reused, so the orderable amount isn't.
        dashboard_mock = MagicMock()
        dashboard_mock.balance_usd = Decimal("10000")
        dashboard_mock.cash_usd = Decimal("14.20")
        dashboard_mock.buying_power_usd = Decimal("1445.60")
        dashboard_mock.positions = {}
        dashboard_mock.storage = AsyncMock()
        dashboard_mock.storage.get_all_strategy_configs = AsyncMock(
            return_value=[{"symbols": [{"symbol": "NVDA", "max_weight": 20.0}]}]
        )

        with patch(PATCH_DASHBOARD, return_value=dashboard_mock):
            quantity = await order_manager._calculate_buy_quantity(
                "NVDA", Market.NASDAQ, Decimal("100"), 1.0
            )

        assert quantity == 14

    @pytest.mark.asyncio
    async def test_krx_signal_uses_krw_cash_not_usd_cash(self, order_manager):
        dashboard_mock = MagicMock()
        dashboard_mock.balance_krw = Decimal("1000000")
        dashboard_mock.cash_krw = Decimal("50000")
        dashboard_mock.balance_usd = Decimal("1000000")
        dashboard_mock.cash_usd = Decimal("1000000")
        dashboard_mock.buying_power_usd = None
        dashboard_mock.positions = {}
        dashboard_mock.storage = AsyncMock()
        dashboard_mock.storage.get_all_strategy_configs = AsyncMock(
            return_value=[{"symbols": [{"symbol": "005930", "max_weight": 20.0}]}]
        )

        with patch(PATCH_DASHBOARD, return_value=dashboard_mock):
            quantity = await order_manager._calculate_buy_quantity(
                "005930", Market.KRX, Decimal("10000"), 1.0
            )

        assert quantity == 5


class TestTradingPauseCheck:
    """Test _on_signal respects dashboard.trading_paused"""

    @pytest.mark.asyncio
    async def test_signal_ignored_when_paused(
        self, order_manager,
    ):
        """Signals ignored when trading is paused"""
        dashboard_mock = MagicMock()
        dashboard_mock.trading_paused = True

        signal = _make_signal()
        event = _make_event(signal)

        with patch(PATCH_DASHBOARD, return_value=dashboard_mock):
            await order_manager._on_signal(event)

        order_manager.broker.get_current_price.assert_not_called()

    @pytest.mark.asyncio
    async def test_signal_processed_when_not_paused(
        self, order_manager,
    ):
        """Signals processed when trading is not paused"""
        dashboard_mock = MagicMock()
        dashboard_mock.trading_paused = False

        signal = _make_signal()
        event = _make_event(signal)

        with patch(
            PATCH_DASHBOARD, return_value=dashboard_mock,
        ), patch.object(
            order_manager,
            "_signal_to_order",
            new_callable=AsyncMock,
            return_value=None,
        ) as mock_sto:
            await order_manager._on_signal(event)
            mock_sto.assert_awaited_once_with(signal)


class TestWarmupCheck:
    """Test _on_signal respects is_trading_enabled"""

    @pytest.mark.asyncio
    async def test_signal_ignored_during_warmup(
        self, event_bus, broker, risk_manager, storage,
    ):
        """Signals ignored when is_trading_enabled is False"""
        om = OrderManager(
            event_bus=event_bus,
            broker=broker,
            risk_manager=risk_manager,
            storage=storage,
            is_trading_enabled=AsyncMock(return_value=False),
        )

        signal = _make_signal()
        event = _make_event(signal)

        await om._on_signal(event)

        broker.get_current_price.assert_not_called()

    @pytest.mark.asyncio
    async def test_signal_processed_after_warmup(
        self, event_bus, broker, risk_manager, storage,
    ):
        """Signals processed when is_trading_enabled is True"""
        om = OrderManager(
            event_bus=event_bus,
            broker=broker,
            risk_manager=risk_manager,
            storage=storage,
            is_trading_enabled=AsyncMock(return_value=True),
        )

        dashboard_mock = MagicMock()
        dashboard_mock.trading_paused = False

        signal = _make_signal()
        event = _make_event(signal)

        with patch(
            PATCH_DASHBOARD, return_value=dashboard_mock,
        ), patch.object(
            om,
            "_signal_to_order",
            new_callable=AsyncMock,
            return_value=None,
        ) as mock_sto:
            await om._on_signal(event)
            mock_sto.assert_awaited_once_with(signal)


class TestStart:
    """Test OrderManager.start subscribes to events"""

    @pytest.mark.asyncio
    async def test_start_subscribes_events(
        self, order_manager, event_bus,
    ):
        await order_manager.start()

        assert event_bus.subscribe.call_count == 5
        subscribed = [
            c.args[0]
            for c in event_bus.subscribe.call_args_list
        ]
        assert EventType.SIGNAL_GENERATED in subscribed
        assert EventType.ORDER_FILLED in subscribed
        assert EventType.ORDER_PARTIAL_FILLED in subscribed
        assert EventType.ORDER_CANCELLED in subscribed
        assert EventType.ORDER_REJECTED in subscribed


def _make_order(
    symbol="BAC",
    market=Market.NYSE,
    side=OrderSide.BUY,
    quantity=3,
    price=Decimal("49.50"),
    order_id=None,
):
    return Order(
        symbol=symbol,
        market=market,
        side=side,
        order_type=OrderType.MARKET,
        quantity=quantity,
        price=price,
        order_id=order_id,
    )


class TestTradeLogFollowsFills:
    """The trade log lists trades. It used to get an entry for every order
    sent — and every one refused — and none for the fill, so an open page was
    told of a "new trade" that did not exist and never of the real one."""

    @pytest.mark.asyncio
    async def test_an_order_is_not_a_trade_yet(self, order_manager):
        dashboard = MagicMock()
        with patch(PATCH_DASHBOARD, return_value=dashboard):
            await order_manager._submit_order(
                _make_order(side=OrderSide.SELL), signal_metadata={"reason": "stop_loss"},
            )
        dashboard.add_trade_log.assert_not_called()

    @pytest.mark.asyncio
    async def test_a_refused_order_is_not_a_trade(self, order_manager, broker):
        broker.submit_order.side_effect = RuntimeError("refused")
        dashboard = MagicMock()
        with patch(PATCH_DASHBOARD, return_value=dashboard):
            await order_manager._submit_order(_make_order(), signal_metadata={})
        dashboard.add_trade_log.assert_not_called()

    @pytest.mark.asyncio
    async def test_the_fill_is_logged_with_what_it_made(self, order_manager, storage):
        order = _make_order(side=OrderSide.SELL, order_id="f1")
        order.filled_quantity, order.filled_avg_price = 10, Decimal("80")
        order_manager._order_meta["f1"] = {"reason": "stop_loss", "avg_price": 100.0}
        dashboard = MagicMock()
        with patch(PATCH_DASHBOARD, return_value=dashboard):
            await order_manager._on_fill(Event(
                event_type=EventType.ORDER_FILLED, data=order,
                timestamp=datetime.now(), source="t",
            ))
        logged = dashboard.add_trade_log.call_args.kwargs
        assert (logged["action"], logged["quantity"], logged["price"]) == ("stop_loss", 10, 80.0)
        assert logged["pnl"] == -200.0
        assert logged["pnl_pct"] == -20.0          # of the cost, not of the proceeds
        # the page reads the row back from the DB: same second, or the key differs
        assert logged["timestamp"] == storage.save_fill.await_args.args[0].timestamp
        assert logged["timestamp"].microsecond == 0


class TestInFlightGuard:
    """Phase 5 #8: an outstanding same-side order suppresses new signals
    (so a fill-driven stage counter can't spawn duplicate orders)."""

    def test_has_active_order_matches_symbol_and_side(self, order_manager):
        order_manager._active_orders["o1"] = _make_order(
            symbol="AAPL", side=OrderSide.BUY, order_id="o1",
        )
        assert order_manager._has_active_order("AAPL", "buy") is True
        assert order_manager._has_active_order("AAPL", "sell") is False
        assert order_manager._has_active_order("MSFT", "buy") is False

    @pytest.mark.asyncio
    async def test_signal_suppressed_when_order_in_flight(self, order_manager):
        dashboard_mock = MagicMock()
        dashboard_mock.trading_paused = False
        order_manager._active_orders["o1"] = _make_order(
            symbol="AAPL", side=OrderSide.BUY, order_id="o1",
        )

        signal = _make_signal(signal_type=SignalType.ENTRY_LONG, symbol="AAPL")
        event = _make_event(signal)

        with patch(PATCH_DASHBOARD, return_value=dashboard_mock), \
             patch.object(
                 order_manager, "_signal_to_order",
                 new_callable=AsyncMock, return_value=None,
             ) as mock_sto:
            await order_manager._on_signal(event)
            mock_sto.assert_not_called()  # suppressed before order creation

    @pytest.mark.asyncio
    async def test_signal_passes_when_no_in_flight_order(self, order_manager):
        dashboard_mock = MagicMock()
        dashboard_mock.trading_paused = False

        signal = _make_signal(signal_type=SignalType.ENTRY_LONG, symbol="AAPL")
        event = _make_event(signal)

        with patch(PATCH_DASHBOARD, return_value=dashboard_mock), \
             patch.object(
                 order_manager, "_signal_to_order",
                 new_callable=AsyncMock, return_value=None,
             ) as mock_sto:
            await order_manager._on_signal(event)
            mock_sto.assert_awaited_once_with(signal)


class TestCancelStaleUnfilledOrders:
    """Phase 4 #7 (extended): cancel ALL unfilled orders at session
    transitions, not just stop-losses. Regression for the XLE lockup:
    a stale staged-sell limit held the in-flight guard and suppressed
    every new sell signal."""

    @pytest.mark.asyncio
    async def test_cancels_unfilled_stop_loss(self, order_manager, broker):
        order = _make_order(symbol="AAPL", side=OrderSide.SELL, order_id="sl1")
        order.metadata = {"reason": "stop_loss"}
        order.filled_quantity = 0
        order_manager._active_orders["sl1"] = order

        n = await order_manager.cancel_stale_unfilled_orders()

        assert n == 1
        broker.cancel_order.assert_awaited_once_with("sl1", order.market)
        assert "sl1" not in order_manager._active_orders

    @pytest.mark.asyncio
    async def test_skips_partially_filled_order(self, order_manager, broker):
        order = _make_order(symbol="AAPL", side=OrderSide.SELL, order_id="sl2")
        order.metadata = {"reason": "stop_loss"}
        order.filled_quantity = 5  # partial — leave it alone
        order_manager._active_orders["sl2"] = order

        n = await order_manager.cancel_stale_unfilled_orders()

        assert n == 0
        broker.cancel_order.assert_not_called()
        assert "sl2" in order_manager._active_orders

    @pytest.mark.asyncio
    async def test_cancels_unfilled_staged_sell_and_buy(
        self, order_manager, broker,
    ):
        sell = _make_order(symbol="XLE", side=OrderSide.SELL, order_id="s1")
        sell.metadata = {"reason": "staged_sell_2"}
        sell.filled_quantity = 0
        buy = _make_order(symbol="XLI", side=OrderSide.BUY, order_id="b1")
        buy.metadata = {"reason": "avg_down_stage_1"}
        buy.filled_quantity = 0
        order_manager._active_orders["s1"] = sell
        order_manager._active_orders["b1"] = buy

        n = await order_manager.cancel_stale_unfilled_orders()

        assert n == 2
        assert "s1" not in order_manager._active_orders
        assert "b1" not in order_manager._active_orders


class TestSignalMetadataPropagation:
    """Phase 5 #8: signal metadata rides on the Order to the fill."""

    @pytest.mark.asyncio
    async def test_order_carries_signal_metadata(self, order_manager, broker):
        broker.get_current_price.return_value = Decimal("50")
        signal = _make_signal(signal_type=SignalType.ENTRY_LONG, strength=0.5)
        signal.metadata = {"stage": 2, "reason": "avg_down_stage_2", "rsi": 24.0}

        with patch.object(
            order_manager, "_calculate_buy_quantity",
            new_callable=AsyncMock, return_value=10,
        ):
            order = await order_manager._signal_to_order(signal)

        assert order.metadata == {"stage": 2, "reason": "avg_down_stage_2", "rsi": 24.0}
        # Must be a copy, not the same dict object.
        assert order.metadata is not signal.metadata


class TestTradeNotification:
    """Submit-time vs fill-time notification semantics"""

    @pytest.fixture
    def om_with_notifier(self, event_bus, broker, risk_manager, storage):
        notifier = AsyncMock()
        # the one synchronous notifier method
        notifier.reset_order_failures = MagicMock()
        om = OrderManager(
            event_bus=event_bus,
            broker=broker,
            risk_manager=risk_manager,
            storage=storage,
            notifier=notifier,
        )
        return om, notifier

    @pytest.mark.asyncio
    async def test_submit_notifies_submitted_with_estimated_price(
        self, om_with_notifier,
    ):
        """_submit_order fires submitted=True with the order's est. price"""
        om, notifier = om_with_notifier
        order = _make_order(price=Decimal("49.50"), quantity=3)
        meta = {
            "reason": "avg_down_stage_1",
            "rsi": 33.5, "stage": 1, "total_stages": 3,
        }

        with patch(PATCH_DASHBOARD, return_value=MagicMock()):
            await om._submit_order(order, signal_metadata=meta)

        notifier.notify_buy_executed.assert_awaited_once()
        kw = notifier.notify_buy_executed.call_args.kwargs
        assert kw["submitted"] is True
        assert kw["price"] == Decimal("49.50")
        assert kw["quantity"] == 3
        # metadata retained for the eventual fill notification
        assert om._order_meta["order-123"]["rsi"] == 33.5

    @pytest.mark.asyncio
    async def test_fill_notifies_with_real_price_and_is_idempotent(
        self, om_with_notifier,
    ):
        """_on_fill fires submitted=False with the actual fill price/qty,
        once only even if ORDER_FILLED is delivered twice."""
        om, notifier = om_with_notifier
        order = _make_order(
            price=Decimal("49.50"), quantity=3, order_id="order-123",
        )
        order.filled_avg_price = Decimal("49.48")
        order.filled_quantity = 3
        om._order_meta["order-123"] = {
            "reason": "avg_down_stage_1",
            "rsi": 33.5, "stage": 1, "total_stages": 3,
        }
        event = Event(
            event_type=EventType.ORDER_FILLED,
            data=order,
            timestamp=datetime.now(),
            source="test",
        )

        await om._on_fill(event)
        await om._on_fill(event)  # duplicate delivery

        notifier.notify_buy_executed.assert_awaited_once()
        kw = notifier.notify_buy_executed.call_args.kwargs
        assert kw["submitted"] is False
        assert kw["price"] == Decimal("49.48")  # real fill, not 49.50
        assert kw["quantity"] == 3
        assert "order-123" not in om._order_meta

    @pytest.mark.asyncio
    async def test_fill_for_unknown_order_does_not_notify(
        self, om_with_notifier,
    ):
        """Orders not submitted by us (no meta) get no fill notification"""
        om, notifier = om_with_notifier
        order = _make_order(order_id="external-999")
        order.filled_avg_price = Decimal("10")
        order.filled_quantity = 1
        event = Event(
            event_type=EventType.ORDER_FILLED,
            data=order,
            timestamp=datetime.now(),
            source="test",
        )

        await om._on_fill(event)

        notifier.notify_buy_executed.assert_not_awaited()

    @pytest.mark.asyncio
    async def test_stop_loss_submit_routes_to_stop_loss_notifier(
        self, om_with_notifier,
    ):
        """reason=stop_loss on a SELL routes to notify_stop_loss_executed"""
        om, notifier = om_with_notifier
        order = _make_order(
            side=OrderSide.SELL, quantity=10, price=Decimal("45"),
        )
        meta = {"reason": "stop_loss", "pnl": Decimal("-50"), "pnl_pct": -10}

        with patch(PATCH_DASHBOARD, return_value=MagicMock()):
            await om._submit_order(order, signal_metadata=meta)

        notifier.notify_stop_loss_executed.assert_awaited_once()
        assert (
            notifier.notify_stop_loss_executed.call_args.kwargs["submitted"]
            is True
        )
        notifier.notify_buy_executed.assert_not_awaited()


class TestFillAccounting:
    """B2.4/B2.5/B2.2 — fill persisted, PnL from fill price, idempotent."""

    @pytest.fixture
    def om(self, event_bus, broker, risk_manager, storage):
        return OrderManager(
            event_bus=event_bus, broker=broker,
            risk_manager=risk_manager, storage=storage,
            notifier=AsyncMock(),
        )

    @pytest.mark.asyncio
    async def test_sell_pnl_from_actual_fill_price(self, om):
        order = _make_order(side=OrderSide.SELL, quantity=10,
                            price=Decimal("100"), order_id="order-123")
        order.filled_avg_price = Decimal("104")
        order.filled_quantity = 10
        om._order_meta["order-123"] = {
            "reason": "staged_sell_1", "avg_price": 100.0, "rsi": 72.0,
        }
        ev = Event(event_type=EventType.ORDER_FILLED, data=order,
                   timestamp=datetime.now(), source="t")

        await om._on_fill(ev)

        # realized = (104 - 100) × 10 = 40, from the REAL fill price
        om.risk_manager.record_trade.assert_called_once_with(Decimal("40"))
        om.storage.save_fill.assert_awaited_once()
        saved = om.storage.save_fill.call_args.args[0]
        assert saved.price == Decimal("104")
        assert saved.quantity == 10
        assert saved.pnl == Decimal("40")

    @pytest.mark.asyncio
    async def test_fill_notification_reports_realized_pnl(self, om):
        # A 30% sell of 2 shares: the strategy's estimate floored to 0
        # shares (pnl 0), the broker sold 1. The message shows the real PnL.
        order = _make_order(side=OrderSide.SELL, quantity=1,
                            price=Decimal("110"), order_id="o-small")
        order.filled_avg_price = Decimal("110")
        order.filled_quantity = 1
        om._order_meta["o-small"] = {
            "reason": "staged_sell_1", "avg_price": 100.0, "rsi": 72.0,
            "pnl": Decimal("0"), "pnl_pct": 9.0, "sell_portion": 0.3,
        }
        ev = Event(event_type=EventType.ORDER_FILLED, data=order,
                   timestamp=datetime.now(), source="t")

        await om._on_fill(ev)

        kwargs = om.notifier.notify_sell_executed.call_args.kwargs
        assert kwargs["submitted"] is False
        assert kwargs["pnl"] == Decimal("10")
        assert kwargs["pnl_pct"] == pytest.approx(10.0)

    @pytest.mark.asyncio
    async def test_duplicate_fill_no_double_pnl_or_fill(self, om):
        order = _make_order(side=OrderSide.SELL, quantity=5,
                            price=Decimal("50"), order_id="o1")
        order.filled_avg_price = Decimal("60")
        order.filled_quantity = 5
        om._order_meta["o1"] = {"reason": "staged_sell_1", "avg_price": 50.0}
        ev = Event(event_type=EventType.ORDER_FILLED, data=order,
                   timestamp=datetime.now(), source="t")

        await om._on_fill(ev)
        await om._on_fill(ev)  # redelivered

        assert om.risk_manager.record_trade.call_count == 1
        assert om.storage.save_fill.await_count == 1

    @pytest.mark.asyncio
    async def test_sell_pnl_falls_back_to_estimate(self, om):
        order = _make_order(side=OrderSide.SELL, quantity=4,
                            price=Decimal("10"), order_id="o2")
        order.filled_avg_price = Decimal("11")
        order.filled_quantity = 4
        order.realized_pnl = Decimal("7")  # signal-time estimate
        om._order_meta["o2"] = {"reason": "staged_sell_1"}  # no avg_price
        ev = Event(event_type=EventType.ORDER_FILLED, data=order,
                   timestamp=datetime.now(), source="t")

        await om._on_fill(ev)

        om.risk_manager.record_trade.assert_called_once_with(Decimal("7"))

    @pytest.mark.asyncio
    async def test_cancelled_order_frees_state(self, om):
        order = _make_order(order_id="c1")
        om._active_orders["c1"] = order
        om._order_meta["c1"] = {"reason": "x"}
        ev = Event(event_type=EventType.ORDER_CANCELLED, data=order,
                   timestamp=datetime.now(), source="t")

        await om._on_order_closed(ev)

        assert "c1" not in om._active_orders
        assert "c1" not in om._order_meta
        om.storage.save_order.assert_awaited()


class TestPartialCancelAccounting:
    """A/B — accounting must survive the cancel handler clearing meta."""

    @pytest.fixture
    def om(self, event_bus, broker, risk_manager, storage):
        return OrderManager(
            event_bus=event_bus, broker=broker,
            risk_manager=risk_manager, storage=storage,
            notifier=AsyncMock(),
        )

    @pytest.mark.asyncio
    async def test_partial_then_cancel_books_filled_portion_once(self, om):
        order = _make_order(side=OrderSide.SELL, quantity=100,
                            price=Decimal("100"), order_id="pc1")
        order.filled_avg_price = Decimal("92")   # 60 sold @ 92
        order.filled_quantity = 60
        om._order_meta["pc1"] = {
            "reason": "staged_sell_1", "avg_price": 100.0, "rsi": 70.0,
        }
        cancelled = Event(event_type=EventType.ORDER_CANCELLED, data=order,
                          timestamp=datetime.now(), source="t")

        await om._on_order_closed(cancelled)
        await om._on_order_closed(cancelled)  # idempotent

        # realized = (92 - 100) * 60 = -480, booked exactly once
        om.risk_manager.record_trade.assert_called_once_with(Decimal("-480"))
        assert om.storage.save_fill.await_count == 1
        assert "pc1" not in om._order_meta

    @pytest.mark.asyncio
    async def test_full_fill_then_late_cancel_not_double_booked(self, om):
        order = _make_order(side=OrderSide.SELL, quantity=10,
                            price=Decimal("50"), order_id="fc1")
        order.filled_avg_price = Decimal("55")
        order.filled_quantity = 10
        om._order_meta["fc1"] = {"reason": "staged_sell_1", "avg_price": 50.0}
        filled = Event(event_type=EventType.ORDER_FILLED, data=order,
                       timestamp=datetime.now(), source="t")
        cancelled = Event(event_type=EventType.ORDER_CANCELLED, data=order,
                          timestamp=datetime.now(), source="t")

        await om._on_fill(filled)        # accounts once
        await om._on_order_closed(cancelled)  # late cancel → no re-book

        om.risk_manager.record_trade.assert_called_once_with(Decimal("50"))
        assert om.storage.save_fill.await_count == 1

    @pytest.mark.asyncio
    async def test_cancel_with_no_fill_books_nothing(self, om):
        order = _make_order(order_id="z1")  # filled_quantity defaults 0
        om._order_meta["z1"] = {"reason": "x"}
        ev = Event(event_type=EventType.ORDER_CANCELLED, data=order,
                   timestamp=datetime.now(), source="t")

        await om._on_order_closed(ev)

        om.risk_manager.record_trade.assert_not_called()
        om.storage.save_fill.assert_not_awaited()
        assert "z1" not in om._order_meta


class TestCashBoundBuySizing:
    """A buy capped by cash is sized at what the order will actually cost."""

    def _dashboard(self, buying_power):
        dashboard_mock = MagicMock()
        dashboard_mock.balance_usd = Decimal("100000")
        dashboard_mock.cash_usd = Decimal("0")
        dashboard_mock.buying_power_usd = Decimal(str(buying_power))
        dashboard_mock.positions = {}
        dashboard_mock.storage = AsyncMock()
        dashboard_mock.storage.get_all_strategy_configs = AsyncMock(
            return_value=[{"symbols": [{"symbol": "AAPL", "max_weight": 20.0}]}]
        )
        return dashboard_mock

    @pytest.mark.asyncio
    async def test_quantity_fits_the_limit_price_and_fee(self, order_manager):
        # $5,020 at a $100 quote used to size 50 shares; the order goes out
        # at $101, so 50 needs $5,050 and KIS rejected it for lack of funds
        order_manager.broker.buy_cost_factor = 1.01 * 1.003
        with patch(PATCH_DASHBOARD, return_value=self._dashboard(5020)):
            quantity = await order_manager._calculate_buy_quantity(
                "AAPL", Market.NASDAQ, Decimal("100"), 1.0,
            )

        assert quantity == 49
        assert quantity * 100 * 1.01 * 1.003 <= 5020

    @pytest.mark.asyncio
    async def test_weight_room_is_still_measured_at_the_quote(self, order_manager):
        # Plenty of cash: the cap is 20% of $100,000 = $20,000 at the quote
        order_manager.broker.buy_cost_factor = 1.01 * 1.003
        with patch(PATCH_DASHBOARD, return_value=self._dashboard(90000)):
            quantity = await order_manager._calculate_buy_quantity(
                "AAPL", Market.NASDAQ, Decimal("100"), 1.0,
            )

        assert quantity == 200

    @pytest.mark.asyncio
    async def test_a_weight_above_the_risk_limit_buys_up_to_the_limit(self, order_manager):
        # Sent whole, the risk check refused the order every time: a symbol
        # with a 60% weight never bought anything
        from src.risk.limits import RiskLimits
        from src.risk.manager import RiskManager
        order_manager.risk_manager = RiskManager(
            RiskLimits(max_position_pct=0.25), account_value=Decimal("100000"),
        )
        dashboard = self._dashboard(90000)
        dashboard.storage.get_all_strategy_configs.return_value = [
            {"symbols": [{"symbol": "AAPL", "max_weight": 60.0}]},
        ]
        with patch(PATCH_DASHBOARD, return_value=dashboard):
            quantity = await order_manager._calculate_buy_quantity(
                "AAPL", Market.NASDAQ, Decimal("100"), 1.0,
            )
        assert quantity == 250

    @pytest.mark.asyncio
    async def test_broker_without_a_cost_factor_sizes_at_the_quote(self, order_manager):
        with patch(PATCH_DASHBOARD, return_value=self._dashboard(5020)):
            quantity = await order_manager._calculate_buy_quantity(
                "AAPL", Market.NASDAQ, Decimal("100"), 1.0,
            )

        assert quantity == 50


class TestZeroPortionSell:
    @pytest.mark.asyncio
    async def test_zero_portion_sells_nothing(self, order_manager, broker):
        """A 0% rung used to fall through `or 1.0` and sell everything."""
        broker.get_current_price = AsyncMock(return_value=Decimal("100"))
        broker.get_positions = AsyncMock(return_value=[
            MagicMock(symbol="AAPL", quantity=40),
        ])
        signal = _make_signal(signal_type=SignalType.EXIT_LONG, strength=0.0)

        assert await order_manager._signal_to_order(signal) is None

    @pytest.mark.asyncio
    async def test_a_real_portion_still_sells_that_share(self, order_manager, broker):
        broker.get_current_price = AsyncMock(return_value=Decimal("100"))
        broker.get_positions = AsyncMock(return_value=[
            MagicMock(symbol="AAPL", quantity=40),
        ])
        signal = _make_signal(signal_type=SignalType.EXIT_LONG, strength=0.3)

        order = await order_manager._signal_to_order(signal)

        assert order.quantity == 12


class TestBuySizingWithoutAllTheFacts:
    """A query that failed must not make a buy bigger."""

    def _dashboard(self, configs):
        dashboard = MagicMock()
        dashboard.balance_usd = dashboard.cash_usd = dashboard.buying_power_usd = Decimal("10000")
        dashboard.positions = {}
        dashboard.storage = AsyncMock()
        dashboard.storage.get_all_strategy_configs = configs
        return dashboard

    @pytest.mark.asyncio
    async def test_an_unread_weight_buys_nothing(self, order_manager):
        dashboard = self._dashboard(AsyncMock(side_effect=OSError("MySQL has gone away")))
        with patch(PATCH_DASHBOARD, return_value=dashboard):
            quantity = await order_manager._calculate_buy_quantity(
                "AAPL", Market.NASDAQ, Decimal("100"), 1.0,
            )
        assert quantity == 0
        assert "비중" in order_manager._no_order_note

    @pytest.mark.asyncio
    async def test_shares_the_dashboard_does_not_show_still_count(self, order_manager):
        dashboard = self._dashboard(AsyncMock(
            return_value=[{"symbols": [{"symbol": "AAPL", "max_weight": 20.0}]}],
        ))
        with patch(PATCH_DASHBOARD, return_value=dashboard):
            sizes = [
                await order_manager._calculate_buy_quantity(
                    "AAPL", Market.NASDAQ, Decimal("100"), 1.0, held=held,
                )
                for held in (0, 15, 20)
            ]
        assert sizes == [20, 5, 0]
