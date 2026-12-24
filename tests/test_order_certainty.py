"""Knowing what happened to an order: one whose submission got no answer is
looked for instead of sent again, and an execution notice is a reason to
check with the broker rather than a fact in itself."""

import asyncio
from datetime import datetime, timedelta
from decimal import Decimal
from types import SimpleNamespace
from unittest.mock import AsyncMock, MagicMock

import aiohttp
import pytest

from src.broker.kis import client as kis_client
from src.broker.kis.client import KISBroker, _placed_just_now
from src.broker.kis.websocket import ExecutionNotice
from src.core.exceptions import OrderError, OrderOutcomeUnknown
from src.core.types import (
    Market, Order, OrderSide, OrderStatus, OrderType, Signal, SignalType,
)
from src.execution import order_manager as om
from src.execution.order_manager import OrderManager
from src.strategy.plan import position_plan
from src.strategy.rsi_rules import resolve_buy_stage, resolve_sell_stage
from src.utils.notifier import DiscordNotifier

PATCH_DASHBOARD = "src.execution.order_manager.get_dashboard_state"


def _broker():
    broker = KISBroker(
        event_bus=AsyncMock(), app_key="k", app_secret="s",
        account_no="12345678-01", paper_trading=False,
    )
    broker._session = MagicMock()
    broker._auth.ensure_authenticated = AsyncMock()
    return broker


def _order(order_id=None, side=OrderSide.BUY, quantity=9, price="100", created_at=None):
    order = Order(
        symbol="AAPL", market=Market.NASDAQ, side=side, order_type=OrderType.LIMIT,
        quantity=quantity, price=Decimal(price), order_id=order_id,
        status=OrderStatus.SUBMITTED if order_id else OrderStatus.PENDING,
    )
    if created_at is not None:
        order.created_at = created_at
    return order


def _row(odno="0000000777", side="02", qty="9", price="101.0000", when=None, **extra):
    when = when or datetime.now()
    return {
        "odno": odno, "pdno": "AAPL", "sll_buy_dvsn_cd": side, "ft_ord_qty": qty,
        "ft_ord_unpr3": price, "thco_ord_tmd": when.strftime("%H%M%S"),
        "ft_ccld_qty": "0", "nccs_qty": qty, "prcs_stat_name": "접수", "rjct_rson": "",
        **extra,
    }


# ---------- execution notices ----------


def _notice(order_no="777", rctf="0", qty="9", rfus="0", cntg="2", acpt="1"):
    fields = ["hts", "12345678", order_no, "", "02", rctf, "00", "AAPL", qty,
              "101.50", "101500", rfus, cntg, acpt] + [""] * 11
    return ExecutionNotice.parse("H0GSCNI0", "^".join(fields))


def test_notice_flags_are_digits_not_y_n():
    """RFUS_YN 0/1, CNTG_YN 1/2, ACPT_YN 1/2/3. Compared with "Y", no
    notice was ever a fill or a rejection: fills waited for the 5-minute
    poll."""
    fill = _notice(cntg="2")
    assert fill.is_filled and not fill.is_rejected and fill.is_accepted
    accepted = _notice(cntg="1", qty="0")
    assert not accepted.is_filled and not accepted.is_rejected
    refused = _notice(cntg="1", rfus="1", qty="0")
    assert refused.is_rejected and not refused.is_filled
    assert _notice(rctf="2", cntg="1").revise_cancel == "2"


@pytest.mark.asyncio
async def test_a_fill_notice_is_confirmed_with_the_broker_before_it_counts(monkeypatch):
    monkeypatch.setattr(KISBroker, "NOTICE_CHECK_DELAYS", (0.0, 0.01))
    broker = _broker()
    order = _order("777")
    broker._orders["777"] = order

    async def filled(o, notified_closed=False):
        o.filled_quantity, o.filled_avg_price = 9, Decimal("101.2")
        o.status = OrderStatus.FILLED
        return True

    broker._query_overseas_fill = filled

    await broker._apply_execution_notice(_notice())
    await asyncio.gather(*broker._notice_checks.values())

    # quantity and price are the API's, not the frame's 101.50
    assert order.status == OrderStatus.FILLED
    assert order.filled_avg_price == Decimal("101.2")
    broker.event_bus.publish.assert_awaited_once()


@pytest.mark.asyncio
async def test_a_notice_the_broker_does_not_back_changes_nothing(monkeypatch):
    """The socket is plain ws://: a frame alone must not move an order."""
    monkeypatch.setattr(KISBroker, "NOTICE_CHECK_DELAYS", (0.0, 0.01, 0.01))
    broker = _broker()
    order = _order("777")
    broker._orders["777"] = order
    broker._query_overseas_fill = AsyncMock(return_value=False)

    for notice in (_notice(), _notice(rctf="2", cntg="1"), _notice(rfus="1", cntg="1")):
        await broker._apply_execution_notice(notice)
        await asyncio.gather(*broker._notice_checks.values())

    assert order.status == OrderStatus.SUBMITTED and not order.filled_quantity
    broker.event_bus.publish.assert_not_awaited()
    assert broker._query_overseas_fill.await_count >= 3
    assert broker._notice_checks == {}


@pytest.mark.asyncio
async def test_a_second_notice_extends_the_running_check(monkeypatch):
    monkeypatch.setattr(KISBroker, "NOTICE_CHECK_DELAYS", (0.0, 0.01))
    broker = _broker()
    order = _order("777")
    broker._orders["777"] = order
    broker._query_overseas_fill = AsyncMock(return_value=False)

    await broker._apply_execution_notice(_notice())
    first = broker._notice_checks["777"]
    await broker._apply_execution_notice(_notice(rctf="2", cntg="1"))

    assert broker._notice_checks["777"] is first        # not a second task
    await first
    closing_flags = [c.kwargs["notified_closed"] for c in broker._query_overseas_fill.await_args_list]
    assert closing_flags[0] is False and closing_flags[-1] is True


def test_a_cancel_notice_and_a_cancelled_row_close_a_fresh_order():
    """Cancelled in the KIS app seconds after it was placed: the row alone
    is not believed that early, the row plus the notice is."""
    broker = _broker()
    order = _order("777", created_at=datetime.now())
    row = _row(nccs_qty="0", prcs_stat_name="취소")

    assert broker._dead_at_broker(order, row) is False
    assert broker._dead_at_broker(order, row, notified_closed=True) is True
    # ... but a notice with a row that still shows the order open is not
    assert broker._dead_at_broker(order, _row(), notified_closed=True) is False


# ---------- a submission that got no answer ----------


def test_only_orders_placed_just_now_qualify():
    now = datetime(2026, 12, 24, 23, 40, 0)
    assert _placed_just_now({"thco_ord_tmd": "233800"}, now)
    assert not _placed_just_now({"thco_ord_tmd": "221000"}, now)
    # New York time of day is accepted too (KIS does not say which it is)
    assert _placed_just_now({"ord_tmd": "093800"}, now)
    # across midnight
    assert _placed_just_now({"thco_ord_tmd": "235900"}, datetime(2026, 12, 25, 0, 3, 0))
    assert _placed_just_now({}, now)                     # no time: not ruled out


@pytest.mark.asyncio
async def test_the_unanswered_order_is_found_and_taken_over():
    broker = _broker()
    broker._orders["0000000700"] = _order("0000000700")       # one it already knows
    broker._recent_order_rows = AsyncMock(return_value=[
        _row(odno="0000000700"),                               # known
        _row(odno="0000000701", side="01"),                    # a sell
        _row(odno="0000000702", qty="5"),                      # another size
        _row(odno="0000000703", price="99.0000"),              # another price
        _row(odno="0000000704", when=datetime.now() - timedelta(hours=3)),
        _row(odno="0000000777"),
    ])
    order = _order()

    found = await broker.find_submitted_order(order)

    assert found == "0000000777"
    assert order.order_id == "0000000777" and order.status == OrderStatus.SUBMITTED
    assert broker._orders["0000000777"] is order
    broker.event_bus.publish.assert_awaited_once()


@pytest.mark.asyncio
async def test_nothing_matching_means_not_found():
    broker = _broker()
    broker._recent_order_rows = AsyncMock(return_value=[_row(qty="5")])
    assert await broker.find_submitted_order(_order()) is None


@pytest.mark.asyncio
async def test_a_timed_out_submission_returns_the_order_when_kis_has_it(monkeypatch):
    monkeypatch.setattr(kis_client, "get_current_session", lambda ts, dst=None: kis_client.Session.REGULAR)
    broker = _broker()
    broker._submit_overseas_order = AsyncMock(side_effect=asyncio.TimeoutError())
    broker._recent_order_rows = AsyncMock(return_value=[_row()])

    assert await broker.submit_order(_order()) == "0000000777"


@pytest.mark.asyncio
async def test_a_timed_out_submission_that_cannot_be_found_is_unknown_not_failed(monkeypatch):
    monkeypatch.setattr(kis_client, "get_current_session", lambda ts, dst=None: kis_client.Session.REGULAR)
    broker = _broker()
    broker._submit_overseas_order = AsyncMock(side_effect=aiohttp.ServerDisconnectedError())
    broker._recent_order_rows = AsyncMock(return_value=[])

    with pytest.raises(OrderOutcomeUnknown):
        await broker.submit_order(_order())


@pytest.mark.asyncio
async def test_a_request_that_never_left_is_a_plain_failure(monkeypatch):
    monkeypatch.setattr(kis_client, "get_current_session", lambda ts, dst=None: kis_client.Session.REGULAR)
    broker = _broker()
    error = aiohttp.ClientConnectorError(MagicMock(), OSError("refused"))
    broker._submit_overseas_order = AsyncMock(side_effect=error)
    broker._recent_order_rows = AsyncMock()

    with pytest.raises(aiohttp.ClientConnectorError):
        await broker.submit_order(_order())
    broker._recent_order_rows.assert_not_awaited()


# ---------- the order manager while the outcome is unknown ----------


def _manager(broker):
    return OrderManager(
        event_bus=AsyncMock(), broker=broker, risk_manager=MagicMock(),
        storage=SimpleNamespace(save_order=AsyncMock()),
        notifier=SimpleNamespace(
            notify_account_error=AsyncMock(), notify_order_failed=AsyncMock(),
            notify_buy_executed=AsyncMock(), reset_order_failures=MagicMock(),
        ),
    )


def _dashboard():
    return SimpleNamespace(
        trading_paused=False, add_trade_log=MagicMock(), add_signal=MagicMock(),
        add_order=MagicMock(),
    )


def _signal_event():
    signal = Signal(
        signal_type=SignalType.ENTRY_LONG, symbol="AAPL", market=Market.NASDAQ,
        strength=1.0, metadata={"reason": "avg_down_stage_1", "stage": 1},
    )
    return SimpleNamespace(data={"signal": signal, "strategy": "rsi"})


@pytest.mark.asyncio
async def test_an_unknown_outcome_holds_the_side_instead_of_resending(monkeypatch):
    """Treated as a failure, the same order went out again a minute later —
    and KIS had taken the first one."""
    monkeypatch.setattr(PATCH_DASHBOARD, _dashboard)
    broker = SimpleNamespace(
        submit_order=AsyncMock(side_effect=OrderOutcomeUnknown("no answer")),
        find_submitted_order=AsyncMock(return_value=None),
    )
    manager = _manager(broker)
    manager._signal_to_order = AsyncMock(side_effect=lambda s: _order())
    manager.risk_manager.validate_order.return_value = (True, None)

    await manager._on_signal(_signal_event())
    assert ("AAPL", "buy") in manager._unconfirmed
    manager.notifier.notify_order_failed.assert_not_awaited()
    manager.notifier.notify_account_error.assert_awaited_once()

    manager._recent_orders.clear()                      # a minute later
    await manager._on_signal(_signal_event())

    assert broker.submit_order.await_count == 1


@pytest.mark.asyncio
async def test_the_held_order_is_taken_over_when_it_turns_up(monkeypatch):
    monkeypatch.setattr(PATCH_DASHBOARD, _dashboard)
    monkeypatch.setattr(om, "UNCONFIRMED_RECHECK", timedelta(0))
    order = _order()

    async def find(o):
        o.order_id, o.status = "777", OrderStatus.SUBMITTED
        return "777"

    broker = SimpleNamespace(find_submitted_order=find)
    manager = _manager(broker)
    now = datetime.now()
    manager._unconfirmed[("AAPL", "buy")] = {
        "order": order, "meta": {"stage": 1}, "since": now, "checked": now,
    }

    await manager.resolve_unconfirmed()

    assert manager._unconfirmed == {}
    assert manager._active_orders["777"] is order
    assert manager._order_meta["777"] == {"stage": 1}
    manager.storage.save_order.assert_awaited_once()


@pytest.mark.asyncio
async def test_the_hold_ends_when_the_order_never_shows_up(monkeypatch):
    monkeypatch.setattr(om, "UNCONFIRMED_RECHECK", timedelta(0))
    broker = SimpleNamespace(find_submitted_order=AsyncMock(return_value=None))
    manager = _manager(broker)
    start = datetime.now() - om.UNCONFIRMED_HOLD + timedelta(seconds=30)
    manager._unconfirmed[("AAPL", "buy")] = {
        "order": _order(), "meta": {}, "since": start, "checked": start,
    }

    await manager.resolve_unconfirmed()
    assert ("AAPL", "buy") in manager._unconfirmed          # still inside the hold

    manager._unconfirmed[("AAPL", "buy")]["since"] = datetime.now() - om.UNCONFIRMED_HOLD
    await manager.resolve_unconfirmed()
    assert manager._unconfirmed == {}


@pytest.mark.asyncio
async def test_a_failed_lookup_does_not_count_towards_the_hold(monkeypatch):
    """Not being able to ask is not the same as the order not being there."""
    monkeypatch.setattr(om, "UNCONFIRMED_RECHECK", timedelta(0))
    broker = SimpleNamespace(find_submitted_order=AsyncMock(side_effect=TimeoutError()))
    manager = _manager(broker)
    old = datetime.now() - om.UNCONFIRMED_HOLD - timedelta(minutes=1)
    manager._unconfirmed[("AAPL", "buy")] = {
        "order": _order(), "meta": {}, "since": old, "checked": old,
    }

    await manager.resolve_unconfirmed()

    assert ("AAPL", "buy") in manager._unconfirmed


@pytest.mark.asyncio
async def test_a_refusal_is_still_a_failure(monkeypatch):
    monkeypatch.setattr(PATCH_DASHBOARD, _dashboard)
    broker = SimpleNamespace(submit_order=AsyncMock(side_effect=OrderError("거부", code="X")))
    manager = _manager(broker)

    await manager._submit_order(_order(), {"reason": "avg_down_stage_1"})

    assert manager._unconfirmed == {}
    manager.notifier.notify_order_failed.assert_awaited_once()


@pytest.mark.asyncio
async def test_bookkeeping_trouble_after_a_submission_is_not_an_order_failure(monkeypatch):
    """The order is at the broker; reporting "주문 실패" invited a second."""
    monkeypatch.setattr(PATCH_DASHBOARD, _dashboard)
    order = _order()

    async def submit(o):
        o.order_id = "777"
        return "777"

    manager = _manager(SimpleNamespace(submit_order=submit))
    manager.storage.save_order.side_effect = RuntimeError("database is away")

    await manager._submit_order(order, {"reason": "avg_down_stage_1"})

    assert manager._active_orders["777"] is order           # still guarded
    manager.notifier.notify_order_failed.assert_not_awaited()


# ---------- a ladder with no rows ----------


@pytest.mark.parametrize("resolve", [resolve_buy_stage, resolve_sell_stage])
@pytest.mark.parametrize("stage, ready", [(0, False), (1, False), (1, True), (3, True)])
def test_an_empty_ladder_never_fires_and_never_raises(resolve, stage, ready):
    """It raised IndexError on every tick once the stage was past zero."""
    assert resolve(10.0, stage, [], ready) == (None, None)
    assert resolve(90.0, stage, [], ready) == (None, None)


def test_the_plan_shows_an_emptied_ladder_as_off_not_as_the_defaults():
    plan = position_plan({"avg_down_levels": [], "sell_levels": []}, 0, 0, 0, 100.0)
    assert plan["next_buy_rsi"] is None and plan["next_sell_rsi"] is None

    default = position_plan({}, 0, 0, 0, 100.0)
    assert default["next_buy_rsi"] == 30.0 and default["next_sell_rsi"] == 70.0


@pytest.mark.asyncio
async def test_a_repeating_strategy_error_is_one_alert():
    notifier = DiscordNotifier(webhook_url="https://discord.invalid/hook")
    notifier.send = AsyncMock(return_value=True)

    for _ in range(5):
        await notifier.notify_strategy_error("rsi", "list index out of range")
    await notifier.notify_strategy_error("rsi", "something else")

    assert notifier.send.await_count == 2
