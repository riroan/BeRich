"""What a deploy, a lost answer or a refused login must not do: cut the
shutdown off, send an order twice, or leave shares without a stop loss."""

import asyncio
import json
from datetime import date, datetime, timedelta
from decimal import Decimal
from types import SimpleNamespace
from unittest.mock import AsyncMock, MagicMock

import pytest

from src.bot import core
from src.bot.core import TradingBot
from src.bot.runtime_state import RUNTIME_STATE_KEY
from src.broker.kis import auth as kis_auth
from src.broker.kis import client as kis_client
from src.broker.kis.auth import KISAuth
from src.broker.kis.client import KISBroker
from src.broker.kis.websocket import KISWebSocket
from src.core.events import Event, EventBus, EventType
from src.core.exceptions import BrokerError, OrderError, OrderOutcomeUnknown
from src.core.types import (
    Bar, Market, Order, OrderSide, OrderStatus, OrderType, Position,
)
from src.data.storage import Storage
from src.execution.order_manager import OrderManager
from src.strategy.builtin.rsi_mean_reversion import RSIMeanReversionStrategy
from src.strategy.engine import StrategyEngine
from src.utils.scheduler import settled_bars


def _order(order_id=None, side=OrderSide.BUY, quantity=9, filled=0, **kw):
    return Order(
        symbol="AAPL", market=Market.NASDAQ, side=side, order_type=OrderType.LIMIT,
        quantity=quantity, price=Decimal("100"), order_id=order_id,
        status=OrderStatus.SUBMITTED if order_id else OrderStatus.PENDING,
        filled_quantity=filled, **kw,
    )


# ---------- shutting down ----------


@pytest.mark.asyncio
async def test_a_second_stop_waits_for_the_first():
    """The signal handler starts the stop, run_bot's finally calls it again.
    That one returned at once and the process ended with cancels in flight."""
    bot = TradingBot.__new__(TradingBot)
    finished = []

    async def shut_down():
        await asyncio.sleep(0.05)
        finished.append(True)

    bot._shut_down = shut_down
    asyncio.create_task(bot.stop())
    await asyncio.sleep(0)
    await bot.stop()
    assert finished == [True]


@pytest.mark.asyncio
async def test_a_bot_told_to_stop_does_not_start():
    bot = TradingBot.__new__(TradingBot)
    bot._stopped = True
    bot.strategy_engine = bot.order_manager = MagicMock()
    bot.scheduler = SimpleNamespace(start=AsyncMock())
    bot.broker = MagicMock()
    await bot.start()
    bot.scheduler.start.assert_not_awaited()


# ---------- what KIS answers to an order ----------


class _Resp:
    def __init__(self, body, headers=None):
        self.body, self.headers = body, headers or {}

    async def __aenter__(self):
        return self

    async def __aexit__(self, *_):
        return False

    async def json(self):
        return json.loads(self.body) if isinstance(self.body, str) else self.body


def _broker(answer=None):
    broker = KISBroker(
        event_bus=AsyncMock(), app_key="k", app_secret="s",
        account_no="12345678-01", paper_trading=False,
    )
    broker._session = MagicMock()
    broker._session.post = MagicMock(return_value=_Resp(answer))
    broker._auth.ensure_authenticated = AsyncMock()
    return broker


@pytest.mark.asyncio
@pytest.mark.parametrize("answer", [
    None,                                       # an empty body
    '{"rt_cd":"0","output":{"OD',               # cut off
    {"rt_cd": "0", "msg1": "ok"},               # accepted, no number
    {"rt_cd": "1", "msg_cd": "EGW00202", "msg1": "GW라우팅 중 오류가 발생했습니다."},
])
async def test_an_answer_that_says_nothing_is_not_a_refusal(answer, monkeypatch):
    monkeypatch.setattr(kis_client, "get_current_session", lambda *_: kis_client.Session.REGULAR)
    broker = _broker(answer)
    broker._recent_order_rows = AsyncMock(return_value=[])
    with pytest.raises(OrderOutcomeUnknown):
        await broker.submit_order(_order())
    broker._recent_order_rows.assert_awaited()      # and it was looked for


@pytest.mark.asyncio
async def test_a_refusal_stays_one(monkeypatch):
    monkeypatch.setattr(kis_client, "get_current_session", lambda *_: kis_client.Session.REGULAR)
    broker = _broker({"rt_cd": "1", "msg_cd": "APBK0919", "msg1": "주문가능금액을 초과"})
    order = _order()
    with pytest.raises(OrderError) as e:
        await broker.submit_order(order)
    assert not isinstance(e.value, OrderOutcomeUnknown)
    assert e.value.code == "APBK0919" and order.status == OrderStatus.REJECTED


@pytest.mark.asyncio
async def test_the_order_inquiry_reads_every_page():
    """KIS does not search by order number: the row can be on page two."""
    broker = _broker()
    asked = []

    def page(url, headers, params):
        asked.append((headers.get("tr_cont"), params["CTX_AREA_NK200"]))
        if len(asked) == 1:
            return _Resp({
                "rt_cd": "0", "output": [{"odno": "1"}], "ctx_area_nk200": "next",
            }, {"tr_cont": "M"})
        return _Resp({"rt_cd": "0", "output": [
            {"odno": "0000000002", "ord_dt": "20261224", "ft_ccld_qty": "1"},
            {"odno": "0000000002", "ord_dt": "20261225", "ft_ccld_qty": "9"},
        ]}, {"tr_cont": "D"})

    broker._session.get = page
    row = await broker._overseas_order_row(_order("2"))
    assert row["ft_ccld_qty"] == "9"                # the newer of the two days
    assert asked == [(None, ""), ("N", "next")]


# ---------- the login ----------


@pytest.mark.asyncio
@pytest.mark.parametrize("message", [
    "유효하지 않은 token 입니다.", "기간이 만료된 token 입니다.",
])
async def test_a_refused_token_is_replaced(message):
    broker = _broker()
    broker._auth._access_token = "old"
    calls = []

    async def authenticate(session):
        broker._auth._access_token = "new"

    async def price():
        calls.append(broker._auth.access_token)
        if calls[-1] == "old":
            raise BrokerError(f"Failed to get overseas price: {message}")
        return 1

    broker._auth.authenticate = authenticate
    assert await broker._retry_on_token_expiry(price) == 1
    assert calls == ["old", "new"]


@pytest.mark.asyncio
async def test_one_login_for_two_tasks(monkeypatch):
    """KIS gives one token a minute; the second request was refused."""
    auth = KISAuth("k", "s", "12345678-01", "http://kis")
    logins = []

    async def authenticate(session):
        logins.append(1)
        await asyncio.sleep(0.01)
        auth._access_token = f"t{len(logins)}"
        auth._login_at = datetime.now()
        auth._token_expires_at = datetime.now() + timedelta(hours=1)

    auth.authenticate = authenticate
    await asyncio.gather(*(auth.ensure_authenticated(None) for _ in range(3)))
    assert len(logins) == 1

    # Both were refused with t1; the second must not throw the new one away
    monkeypatch.setattr(kis_auth, "TOKEN_MIN_AGE", timedelta(0))
    await asyncio.gather(auth.renew(None, "t1"), auth.renew(None, "t1"))
    assert len(logins) == 2 and auth.access_token == "t2"


# ---------- fill notices ----------


def test_a_refused_overseas_subscription_ends_the_connection():
    ws = KISWebSocket(MagicMock(), MagicMock(), "", paper_trading=False)

    def ack(tr_id, msg):
        ws._handle_json_frame(json.dumps(
            {"header": {"tr_id": tr_id}, "body": {"rt_cd": "9", "msg1": msg}},
        ))

    with pytest.raises(ConnectionError):
        ack("H0GSCNI0", "invalid tr_key")
    with pytest.raises(ConnectionError):
        ack("H0STCNI0", "ALREADY IN USE appkey")
    ack("H0STCNI0", "invalid tr_key")       # domestic alone: overseas goes on


# ---------- an unanswered order and a restart ----------


def _manager(broker, storage=None):
    return OrderManager(
        event_bus=AsyncMock(), broker=broker, risk_manager=MagicMock(),
        storage=storage or SimpleNamespace(save_order=AsyncMock()), notifier=None,
    )


async def _restarted(tmp_path, found: bool):
    storage = Storage(f"sqlite+aiosqlite:///{tmp_path / 'bot.db'}")
    await storage.initialize()
    before = TradingBot.__new__(TradingBot)
    before.storage, before.strategy_engine, before.notifier = storage, None, None
    before.order_manager = _manager(MagicMock())
    placed = datetime.now() - timedelta(minutes=5)
    order = _order(created_at=placed, metadata={"stage": 1, "rsi": Decimal("28.5")})
    now = datetime.now()
    before.order_manager._unconfirmed[("AAPL", "buy")] = {
        "order": order, "meta": {"stage": 1}, "since": now, "checked": now,
    }
    await before.save_runtime_state()

    async def find(order, known_ids=(), placed_at=None):
        assert placed_at == placed.replace(microsecond=0)
        if not found:
            return None
        order.order_id, order.status = "777", OrderStatus.SUBMITTED
        return "777"

    after = TradingBot.__new__(TradingBot)
    after.storage = storage
    after.broker = SimpleNamespace(find_submitted_order=find)
    after.order_manager = _manager(after.broker, storage)
    await after.take_over_unanswered_orders()
    return after, storage


@pytest.mark.asyncio
async def test_an_unanswered_order_found_after_a_restart_is_an_open_order(tmp_path):
    bot, storage = await _restarted(tmp_path, found=True)
    [order] = await storage.get_open_orders()
    assert (order.order_id, order.quantity, order.metadata["stage"]) == ("777", 9, 1)
    assert bot.order_manager._unconfirmed == {}
    await storage.close()


@pytest.mark.asyncio
async def test_one_not_found_still_holds_its_side(tmp_path):
    bot, storage = await _restarted(tmp_path, found=False)
    pending = bot.order_manager._unconfirmed[("AAPL", "buy")]
    assert pending["order"].baseline_unknown
    assert await storage.get_open_orders() == []
    assert json.loads(await storage.get_bot_state(RUNTIME_STATE_KEY))["unanswered_orders"]
    await storage.close()


# ---------- a first fill that may be counted already ----------


async def _engine(held, at_broker, positions_fail=0):
    calls = []

    async def get_positions(market):
        calls.append(market)
        if len(calls) <= positions_fail:
            raise TimeoutError
        return [Position("AAPL", market, at_broker, Decimal("100"), Decimal("70"), Decimal("0"))]

    engine = StrategyEngine(EventBus(), SimpleNamespace(get_positions=get_positions))
    strategy = RSIMeanReversionStrategy(symbols=["AAPL"], market=Market.NASDAQ, params={
        "stop_loss_levels": [[-10, 0.5], [-20, 1.0]],
    })
    strategy.sync_position("AAPL", held, Decimal("100"))
    engine.register_strategy(strategy)
    return engine, strategy


def _fill(order):
    return Event(EventType.ORDER_FILLED, order, datetime.now(), "test")


@pytest.mark.asyncio
async def test_a_stop_already_in_the_balance_is_not_taken_off_twice():
    """5 of 10 sold while the bot was down, status unknown at the start: the
    bot ended on 0 with 5 in the account, and never sold those."""
    engine, strategy = await _engine(held=5, at_broker=5)
    order = _order("1", OrderSide.SELL, 5, 5, metadata={"reason": "stop_loss", "stage": 1})
    order.filled_avg_price = Decimal("90")
    order.baseline_unknown = True

    await engine._on_fill(_fill(order))

    assert strategy.get_position("AAPL") == 5
    assert strategy._sl_stages["AAPL"] == 1         # the rung is spent all the same


@pytest.mark.asyncio
async def test_a_fill_after_the_start_counts():
    engine, strategy = await _engine(held=9, at_broker=18, positions_fail=1)
    order = _order("1", OrderSide.BUY, 9, 9, metadata={"stage": 2})
    order.filled_avg_price = Decimal("90")
    order.baseline_unknown = True

    await engine._on_fill(_fill(order))
    assert strategy.get_position("AAPL") == 18

    await engine._on_fill(_fill(order))             # delivered twice
    assert strategy.get_position("AAPL") == 18


@pytest.mark.asyncio
async def test_the_start_asks_more_than_once_about_an_open_order():
    broker = _broker()
    broker.ASK_AGAIN_PAUSES = (0, 0)
    broker._query_overseas_fill = AsyncMock(side_effect=[TimeoutError(), True])
    order = _order("1")
    assert await broker.reconcile_open_orders([order]) == [order]
    assert order.baseline_unknown is False

    broker._query_overseas_fill = AsyncMock(side_effect=BrokerError("down"))
    assert await broker.reconcile_open_orders([order]) == []
    assert order.baseline_unknown is True


# ---------- bars and the briefing ----------


def _bar(day, market=Market.NASDAQ):
    p = Decimal("100")
    return Bar("AAPL", market, p, p, p, p, 1, datetime(day.year, day.month, day.day), "1d")


@pytest.mark.parametrize("now, kept", [
    (datetime(2026, 12, 23, 1, 0), 1),      # 22 Dec 11:00 in New York: still trading
    (datetime(2026, 12, 23, 6, 1), 2),      # 16:01: closed
    (datetime(2026, 12, 23, 12, 0), 2),
])
def test_todays_unfinished_bar_is_left_out(now, kept):
    bars = [_bar(date(2026, 12, 21)), _bar(date(2026, 12, 22))]
    assert len(settled_bars(bars, now)) == kept


def test_an_early_close_is_a_close():
    bars = [_bar(date(2026, 12, 24))]
    assert settled_bars(bars, datetime(2026, 12, 25, 2, 30)) == []      # 12:30
    assert settled_bars(bars, datetime(2026, 12, 25, 3, 30)) == bars    # 13:30


@pytest.mark.asyncio
async def test_a_briefing_missed_by_a_restart_follows_once():
    bot = TradingBot.__new__(TradingBot)
    saved = {}
    bot.storage = SimpleNamespace(
        get_bot_state=AsyncMock(side_effect=lambda k: saved.get(k)),
    )
    at = datetime(2026, 12, 24, 7, 25)
    assert not await bot._briefing_missed(at)               # first start ever
    saved[core.BRIEFING_KEY] = "2026-12-23"
    assert await bot._briefing_missed(at)
    assert not await bot._briefing_missed(at.replace(hour=5))   # not due yet
    assert not await bot._briefing_missed(at.replace(hour=15))  # too late
    saved[core.BRIEFING_KEY] = "2026-12-24"
    assert not await bot._briefing_missed(at)               # it went out


