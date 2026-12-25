"""Several buys in one tick have to share the cash, not each count all of it."""

from datetime import datetime, timedelta
from decimal import Decimal
from unittest.mock import AsyncMock, MagicMock, patch

import pytest

from src.broker.kis.client import OrderOutcomeUnknown
from src.core import decisions
from src.core.events import Event, EventType
from src.core.types import Market, OrderStatus, Signal, SignalType
from src.execution.order_manager import UNCONFIRMED_HOLD, OrderManager
from src.risk.limits import RiskLimits
from src.risk.manager import RiskManager
from src.web.app import DashboardState

PRICES = {"AAA": 100, "BBB": 50, "CCC": 20, "DDD": 10}


class Broker:
    buy_cost_factor = 1.013

    def __init__(self):
        self.orders, self.fail, self.cancelled = [], {}, []

    async def get_current_price(self, symbol, market):
        return Decimal(PRICES[symbol])

    async def submit_order(self, order):
        if (error := self.fail.pop(order.symbol, None)):
            raise error
        self.orders.append(order)
        order.order_id = f"o{len(self.orders)}"
        order.status = OrderStatus.SUBMITTED
        return order.order_id

    async def cancel_order(self, order_id, market):
        next(o for o in self.orders if o.order_id == order_id).status = OrderStatus.CANCELLED
        return True

    async def find_submitted_order(self, order):
        return None

    def cost(self):
        return float(sum(o.quantity * o.price for o in self.orders)) * self.buy_cost_factor


@pytest.fixture
def rig():
    decisions._entries.clear()
    decisions._last_seen.clear()
    state = DashboardState()
    state.balance_usd = Decimal("5000")
    state.cash_usd = Decimal("0")
    state.buying_power_usd = Decimal("1200")
    state.cash_asked_at = {"usd": datetime.now()}
    state.storage = MagicMock()
    state.storage.get_all_strategy_configs = AsyncMock(return_value=[
        {"symbols": [{"symbol": s, "max_weight": 20.0} for s in PRICES]},
    ])
    broker = Broker()
    om = OrderManager(
        event_bus=AsyncMock(), broker=broker,
        risk_manager=RiskManager(
            RiskLimits(max_position_pct=0.5, max_total_exposure_pct=1.0),
            account_value=Decimal("5000"),
        ),
        storage=AsyncMock(),
    )
    with patch("src.execution.order_manager.get_dashboard_state", return_value=state):
        yield om, broker, state


async def _buy(om, symbol, portion=1.0):
    await om._on_signal(Event(
        event_type=EventType.SIGNAL_GENERATED, timestamp=datetime.now(), source="t",
        data={"strategy": "s", "signal": Signal(
            symbol=symbol, market=Market.NASDAQ, signal_type=SignalType.ENTRY_LONG,
            strength=portion, timestamp=datetime.now(),
            metadata={"reason": "avg_down_stage_1", "stage": 1},
        )},
    ))


@pytest.mark.asyncio
async def test_orders_of_one_tick_fit_the_cash(rig):
    om, broker, _ = rig
    for symbol in PRICES:
        await _buy(om, symbol)
    # $1,000 each wanted: the first gets it, the next what is left
    assert [(o.symbol, o.quantity) for o in broker.orders] == [
        ("AAA", 10), ("BBB", 3), ("CCC", 1), ("DDD", 1),
    ]
    assert broker.cost() <= 1200


@pytest.mark.asyncio
async def test_what_does_not_fit_waits_and_says_why(rig):
    om, broker, state = rig
    state.buying_power_usd = Decimal("1020")
    await _buy(om, "AAA")
    await _buy(om, "BBB")
    assert [o.symbol for o in broker.orders] == ["AAA"]
    assert "먼저 나간 매수" in decisions.recent(1)[0]["detail"]


@pytest.mark.asyncio
async def test_the_next_reading_already_has_the_order_in_it(rig):
    om, broker, state = rig
    await _buy(om, "AAA")
    # KIS now reports what is left with that order set aside
    state.buying_power_usd = Decimal("187")
    state.cash_asked_at["usd"] = datetime.now()
    await _buy(om, "BBB")
    assert broker.orders[-1].quantity == 3      # not taken off twice


@pytest.mark.asyncio
async def test_a_reading_asked_for_before_the_order_does_not_count(rig):
    om, broker, state = rig
    asked = datetime.now()
    await _buy(om, "AAA")
    state.cash_asked_at["usd"] = asked          # its answer came in after
    await _buy(om, "BBB")
    assert broker.orders[-1].quantity == 3


@pytest.mark.asyncio
async def test_settled_cash_does_not_set_open_orders_aside(rig):
    """The 예수금 used when the 주문가능금액 query fails."""
    om, broker, state = rig
    state.buying_power_usd, state.cash_usd = None, Decimal("1200")
    await _buy(om, "AAA")
    state.cash_asked_at["usd"] = datetime.now()
    await _buy(om, "BBB")
    assert broker.orders[-1].symbol == "BBB" and broker.orders[-1].quantity == 3


@pytest.mark.asyncio
async def test_a_refused_order_gives_its_cash_back(rig):
    om, broker, _ = rig
    broker.fail["AAA"] = RuntimeError("refused")
    await _buy(om, "AAA")
    await _buy(om, "BBB")
    assert [(o.symbol, o.quantity) for o in broker.orders] == [("BBB", 20)]


@pytest.mark.asyncio
async def test_a_cancelled_order_gives_back_what_did_not_fill(rig):
    om, broker, _ = rig
    await _buy(om, "AAA")
    broker.orders[0].filled_quantity = 4
    await om.cancel_order("o1")
    assert om._cash_promised(False, None, with_open=False) == pytest.approx(
        Decimal("405.2"),
    )


@pytest.mark.asyncio
async def test_an_unanswered_order_holds_its_cash_until_it_is_known(rig):
    om, broker, state = rig
    broker.fail["AAA"] = OrderOutcomeUnknown("no answer")
    await _buy(om, "AAA")
    state.cash_asked_at["usd"] = datetime.now()
    await _buy(om, "BBB")
    assert broker.orders[-1].quantity == 3      # AAA may be at the broker

    for pending in om._unconfirmed.values():    # it turns out it is not
        pending["since"] = pending["checked"] = datetime.now() - UNCONFIRMED_HOLD * 2
    with patch.object(broker, "find_submitted_order", AsyncMock(return_value=None)):
        await om.resolve_unconfirmed()
    assert [e[0].symbol for e in om._buys_sent] == ["BBB"]


@pytest.mark.asyncio
async def test_the_total_exposure_limit_counts_them_too(rig):
    om, broker, state = rig
    state.buying_power_usd = Decimal("90000")
    om.risk_manager.limits.max_total_exposure_pct = 0.3     # $1,500
    for symbol in ("AAA", "BBB", "CCC"):
        await _buy(om, symbol)
    assert float(sum(o.quantity * o.price for o in broker.orders)) <= 1500


@pytest.mark.asyncio
async def test_won_and_dollar_cash_are_separate(rig):
    om, _, _ = rig
    await _buy(om, "AAA")
    old = datetime.now() - timedelta(days=1)
    assert om._cash_promised(True, old, with_open=True) == 0
    assert om._cash_promised(False, old, with_open=True) > 1000


@pytest.mark.asyncio
async def test_a_balance_reading_is_dated_from_when_it_was_asked():
    from src.bot.dashboard_sync import DashboardSyncMixin

    bot = DashboardSyncMixin()
    bot.dashboard = DashboardState()
    answered = []

    async def balance(market):
        answered.append(datetime.now())
        return {"total_eval": Decimal("1"), "cash": Decimal("1")}

    bot.broker = MagicMock(get_account_balance=balance)
    await bot._fetch_and_apply_balance(Market.NASDAQ)
    assert bot.dashboard.cash_asked_at["usd"] <= answered[0]
    assert "krw" not in bot.dashboard.cash_asked_at


@pytest.mark.asyncio
async def test_filled_shares_are_not_counted_on_top_of_the_position(rig):
    """The balance could not be read, the positions could: the filled buy
    was in both, and the exposure limit stopped the next one."""
    from src.core.types import Position

    om, broker, state = rig
    state.buying_power_usd = Decimal("90000")
    await _buy(om, "AAA")
    order = broker.orders[0]
    order.status, order.filled_quantity = OrderStatus.FILLED, order.quantity
    om.last_fill_at["AAA"] = datetime.now()
    om._active_orders.clear()
    om.risk_manager.update_positions([Position(
        symbol="AAA", market=Market.NASDAQ, quantity=10,
        avg_entry_price=Decimal("100"), current_price=Decimal("100"),
        unrealized_pnl=Decimal("0"),
    )], datetime.now() + timedelta(seconds=1))
    om.risk_manager.limits.max_total_exposure_pct = 0.4     # $2,000, half held
    await _buy(om, "BBB")
    assert broker.orders[-1].symbol == "BBB" and broker.orders[-1].quantity == 20


@pytest.mark.asyncio
async def test_a_refused_paper_order_reserves_nothing(rig):
    om, broker, _ = rig
    await _buy(om, "AAA")
    broker.orders[0].status = OrderStatus.REJECTED
    later = datetime.now() + timedelta(days=9)
    assert om._cash_promised(False, later, with_open=True) == 0


@pytest.mark.asyncio
async def test_settled_cash_leaves_out_what_is_not_paid_for(rig):
    om, broker, state = rig
    state.buying_power_usd, state.cash_usd = None, Decimal("1200")
    state.unsettled_buys_usd = Decimal("1000")
    await _buy(om, "BBB")
    assert broker.orders[-1].quantity == 3
