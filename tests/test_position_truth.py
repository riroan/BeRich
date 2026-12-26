"""The strategies' share counts stay right while the bot runs: through a hot
reload, and when shares are bought or sold outside the bot."""

import json
from datetime import datetime, timedelta
from decimal import Decimal
from types import SimpleNamespace
from unittest.mock import AsyncMock, MagicMock

import pytest

from src.bot.core import TradingBot
from src.bot.data_loader import OUTSIDE_TRADE_AFTER
from src.bot.position_state import (
    known_states, reconcile_with_broker, snapshot_symbol_state, state_from_json,
    state_to_json,
)
from src.core.types import Market, Order, OrderSide, OrderType
from src.execution.order_manager import OrderManager
from src.strategy.builtin.rsi_mean_reversion import RSIMeanReversionStrategy


def _rsi(name="a", symbols=("AAPL",), qty=0):
    strategy = RSIMeanReversionStrategy(
        symbols=list(symbols), market=Market.NASDAQ, params={}, config_name=name,
    )
    if qty:
        strategy._positions["AAPL"] = qty
        strategy._entry_prices["AAPL"] = Decimal("100")
        strategy._buy_stages["AAPL"] = 2
        strategy._sell_stages["AAPL"] = 1
    return strategy


def _record(qty):
    return SimpleNamespace(
        quantity=qty, avg_price=90.0, market="NASDAQ", buy_stage=1, sell_stage=0,
    )


def _bot(strategies, dashboard=None):
    bot = TradingBot.__new__(TradingBot)
    bot.strategy_engine = SimpleNamespace(get_strategies=lambda: strategies)
    bot.dashboard = SimpleNamespace(positions=dashboard or {})
    bot.notifier = SimpleNamespace(send=AsyncMock())
    bot.risk_manager = None
    bot._parked_symbol_state = {}
    bot._position_mismatch = {}
    bot._broker_counts = {}
    bot._after_fill = AsyncMock()
    bot.broker = bot.storage = None
    bot.order_manager = OrderManager(
        event_bus=MagicMock(), broker=MagicMock(), risk_manager=MagicMock(),
        storage=AsyncMock(),
    )
    return bot


# ---------- hot reload ----------


@pytest.mark.parametrize("held, on_dashboard", [
    (9, None),     # first buy filled after the last balance query
    (9, 5),        # so did an averaging-down buy
    (0, 9),        # sold out since: the rows still show the shares
])
def test_a_reload_keeps_what_the_running_instance_knows(held, on_dashboard):
    old, new = _rsi(qty=held), _rsi()
    bot = _bot([old], {"AAPL": _record(on_dashboard)} if on_dashboard else {})

    bot._carry_positions(known_states([old]), [old], [new])

    assert new.get_position("AAPL") == held
    if held:
        assert (new._buy_stages["AAPL"], new._sell_stages["AAPL"]) == (2, 1)
        assert new._entry_prices["AAPL"] == Decimal("100")


def test_a_reload_leaves_unchanged_instances_alone():
    """Saving one strategy used to rewrite the share counts of all of them."""
    same = _rsi(qty=9)
    bot = _bot([same], {"AAPL": _record(4)})
    bot._carry_positions(known_states([same]), [same], [same])
    assert same.get_position("AAPL") == 9


def test_a_symbol_no_instance_knew_comes_from_the_dashboard():
    new = _rsi()
    _bot([], {"AAPL": _record(4)})._carry_positions({}, [], [new])
    assert new.get_position("AAPL") == 4


def test_a_symbol_dropped_by_a_reload_is_kept_for_its_return():
    old = _rsi(qty=9)
    bot = _bot([old])
    bot._carry_positions(known_states([old]), [old], [])
    assert bot._parked_symbol_state["AAPL"].sell_stage == 1


# ---------- switched off, restarted, switched on ----------


def test_parked_state_survives_a_restart():
    """The ladder state of a switched-off symbol was in memory only; after a
    deploy the used rungs fired again when it was switched back on."""
    old = _rsi(qty=9)
    old._last_exit_time["AAPL"] = datetime(2026, 12, 1, 9, 0)
    before = _bot([])
    before._parked_symbol_state = {"AAPL": snapshot_symbol_state(old, "AAPL")}
    saved = json.loads(json.dumps(before.collect_runtime_state()))

    # still off after the restart
    after = _bot([])
    after.apply_runtime_state(saved)
    assert after._parked_symbol_state["AAPL"] == before._parked_symbol_state["AAPL"]

    # switched on while the bot was down
    running = _rsi(qty=9)
    running._sell_stages["AAPL"] = 0
    bot = _bot([running])
    bot.apply_runtime_state(saved)
    assert running._sell_stages["AAPL"] == 1 and bot._parked_symbol_state == {}

    # ... and traded in between
    other = _rsi(qty=5)
    other._sell_stages["AAPL"] = 0
    _bot([other]).apply_runtime_state(saved)
    assert other._sell_stages["AAPL"] == 0


@pytest.mark.parametrize("junk", [{}, {"quantity": "x"}, {"quantity": 0}, {"quantity": 3, "timers": 5}])
def test_an_unreadable_snapshot_is_dropped(junk):
    assert state_from_json(junk) is None


def test_a_snapshot_without_a_cost_basis_round_trips():
    state = snapshot_symbol_state(_rsi(qty=9), "AAPL")
    state.avg_price = None
    assert state_from_json(json.loads(json.dumps(state_to_json(state)))) == state


# ---------- trades made outside the bot ----------


def _rows(qty):
    return [
        {"symbol": "AAPL", "quantity": qty, "avg_price": 95.0, "market": "NASDAQ"},
    ] if qty else []


async def _watch(bot, qty, start=None, ticks=(0, 60, 121)):
    start = start or datetime.now()
    for seconds in ticks:
        await bot.follow_outside_trades(_rows(qty), start + timedelta(seconds=seconds))


@pytest.mark.asyncio
@pytest.mark.parametrize("ours, theirs", [(20, 0), (20, 12), (0, 30), (-5, 0)])
async def test_shares_traded_by_hand_are_taken_over(ours, theirs):
    strategy = _rsi(qty=max(ours, 0))
    strategy._positions["AAPL"] = ours
    bot = _bot([strategy])

    await _watch(bot, theirs, ticks=(0, 60))
    assert strategy.get_position("AAPL") == ours             # not on the first sight of it

    await bot.follow_outside_trades(
        _rows(theirs), datetime.now() + OUTSIDE_TRADE_AFTER + timedelta(seconds=1),
    )
    assert strategy.get_position("AAPL") == theirs
    if theirs and not ours:
        assert strategy._entry_prices["AAPL"] == Decimal("95.0")   # the stop has a basis
    bot.notifier.send.assert_awaited_once()
    bot._after_fill.assert_awaited_once()


@pytest.mark.asyncio
async def test_a_difference_that_goes_away_is_not_a_trade():
    strategy = _rsi(qty=20)
    bot = _bot([strategy])
    now = datetime.now()
    for seconds, qty in ((0, 0), (60, 20), (125, 0), (180, 20), (250, 0)):
        await bot.follow_outside_trades(_rows(qty), now + timedelta(seconds=seconds))
    assert strategy.get_position("AAPL") == 20


@pytest.mark.asyncio
async def test_our_own_open_order_is_not_an_outside_trade():
    """Its fill shows in the balance before the order poll reports it; taking
    the count over first would have the fill counted twice."""
    strategy = _rsi()
    bot = _bot([strategy])
    order = Order(
        symbol="AAPL", market=Market.NASDAQ, side=OrderSide.BUY,
        order_type=OrderType.MARKET, quantity=9, price=Decimal("100"), order_id="1",
    )
    bot.order_manager._active_orders["1"] = order
    await _watch(bot, 9, ticks=(0, 60, 121, 300))
    assert strategy.get_position("AAPL") == 0


@pytest.mark.asyncio
async def test_a_fill_seen_a_moment_ago_starts_the_wait_over():
    strategy = _rsi(qty=9)
    bot = _bot([strategy])
    start = datetime.now() - timedelta(seconds=30)
    await bot.follow_outside_trades([], start)
    bot.order_manager._touch("AAPL")                 # filled after that query
    await bot.follow_outside_trades([], start + timedelta(seconds=121))
    assert strategy.get_position("AAPL") == 9


@pytest.mark.asyncio
async def test_a_balance_that_has_not_caught_up_with_our_sale_is_not_believed():
    """Should KIS keep listing sold shares for a while, they must not come
    back as "bought by hand" — the bot would try to sell them again."""
    strategy = _rsi(qty=0)
    bot = _bot([strategy])
    start = datetime.now()
    await bot.follow_outside_trades(_rows(20), start - timedelta(seconds=60))
    bot.order_manager.last_fill_at["AAPL"] = start - timedelta(seconds=30)
    await _watch(bot, 20, start, ticks=(0, 60, 121, 600))
    assert strategy.get_position("AAPL") == 0

    # a count that moves afterwards is news again
    await _watch(bot, 35, start, ticks=(700, 760, 821))
    assert strategy.get_position("AAPL") == 35


@pytest.mark.asyncio
async def test_a_sale_by_hand_just_before_we_hear_of_ours_is_not_missed():
    """55 held, 16 sold by the bot and 23 by hand before its order poll came
    round. The count never moved again, and the bot stayed on 39 for good."""
    strategy = _rsi(qty=39)
    bot = _bot([strategy])
    start = datetime.now()
    await bot.follow_outside_trades(_rows(16), start - timedelta(seconds=60))
    bot.order_manager.last_fill_at["AAPL"] = start
    await _watch(bot, 16, start, ticks=(0, 60, 121, 600))
    assert strategy.get_position("AAPL") == 39              # may still be on its way
    await _watch(bot, 16, start, ticks=(901,))
    assert strategy.get_position("AAPL") == 16


def test_a_symbol_sold_by_hand_is_not_bought_straight_back():
    strategy = _rsi(qty=20)
    reconcile_with_broker(strategy, "AAPL", None)
    assert strategy._last_stop_exit_time["AAPL"] and strategy._last_exit_time["AAPL"]


# ---------- ... and their place in the trade history ----------


def _order_row(number, side, quantity, price, minutes_ago, **kw):
    at = datetime.now() - timedelta(minutes=minutes_ago)
    return {
        "odno": number, "pdno": "AAPL", "sll_buy_dvsn_cd": {"sell": "01", "buy": "02"}[side],
        "ft_ccld_qty": str(quantity), "nccs_qty": "0", "ft_ccld_unpr3": str(price),
        "dmst_ord_dt": at.strftime("%Y%m%d"), "thco_ord_tmd": at.strftime("%H%M%S"), **kw,
    }


async def _booking_bot(tmp_path, strategy, rows):
    from src.broker.kis.client import KISBroker
    from src.data.storage import Storage

    storage = Storage(f"sqlite+aiosqlite:///{tmp_path / 'b.db'}")
    await storage.initialize()
    bot = _bot([strategy])
    bot.storage = storage
    bot.dashboard.add_trade_log = MagicMock()
    bot.broker = KISBroker.__new__(KISBroker)
    bot.broker._orders = {"0000000050": object()}
    bot.broker._recent_order_rows = AsyncMock(return_value=rows)
    return bot


@pytest.mark.asyncio
async def test_a_sale_in_the_kis_app_is_in_the_history_with_its_profit(tmp_path):
    strategy = _rsi(qty=39)
    rows = [
        _order_row("50", "sell", 16, 120, 5),               # the bot's own
        _order_row("51", "sell", 3, 110, 9),
        _order_row("52", "sell", 20, 111.5, 4),
        _order_row("40", "buy", 7, 90, 3000),               # days ago, known by then
        _order_row("53", "sell", 0, 0, 2),                  # not filled
    ]
    bot = await _booking_bot(tmp_path, strategy, rows)
    await _watch(bot, 16)
    assert strategy.get_position("AAPL") == 16

    fills = await bot.storage.get_all_fills()
    assert [(f.order_id, f.quantity, float(f.pnl), f.reason) for f in fills] == [
        ("51", 3, 30.0, "manual"), ("52", 20, 230.0, "manual"),
    ]
    said = bot.notifier.send.await_args.args[0]
    assert "39주 → 16주" in said and "매도 20주 @ $111.50, 손익 +$230.00" in said

    # The rest of an order seen half filled is booked as the rest
    rows[2]["ft_ccld_qty"] = "25"
    await _watch(bot, 11, datetime.now() + timedelta(minutes=5))
    assert [(f.order_id, f.quantity) for f in await bot.storage.get_all_fills()][-1] == ("52", 5)
    await bot.storage.close()


@pytest.mark.asyncio
async def test_orders_that_do_not_explain_the_change_are_not_booked(tmp_path):
    strategy = _rsi(qty=10)
    bot = await _booking_bot(tmp_path, strategy, [_order_row("51", "sell", 3, 110, 9)])
    await _watch(bot, 40)                                   # a transfer, or a split
    assert strategy.get_position("AAPL") == 40
    assert await bot.storage.get_all_fills() == []
    # Nor does a failing lookup stop the count from being right
    rows = [_order_row("51", "sell", 3, 110, 9)]
    bot.broker._recent_order_rows = AsyncMock(side_effect=[TimeoutError, TimeoutError, rows])
    await _watch(bot, 37, datetime.now() + timedelta(minutes=5))
    assert strategy.get_position("AAPL") == 37
    assert await bot.storage.get_all_fills() == []
    await _watch(bot, 37, datetime.now() + timedelta(minutes=9), ticks=(0, 30, 60))
    assert [f.order_id for f in await bot.storage.get_all_fills()] == ["51"]     # once asked
    await bot.storage.close()


@pytest.mark.asyncio
async def test_bought_and_sold_by_hand_uses_the_new_average(tmp_path):
    strategy = _rsi(qty=10)                                 # at 100
    rows = [_order_row("60", "buy", 10, 80, 20), _order_row("61", "sell", 5, 95, 10)]
    bot = await _booking_bot(tmp_path, strategy, rows)
    await _watch(bot, 15)
    buy, sale = await bot.storage.get_all_fills()
    assert (buy.pnl, float(sale.pnl)) == (None, 25.0)       # 95 against 90
    await bot.storage.close()


def test_a_time_kis_cannot_mean_is_not_used():
    from src.broker.kis.client import _placed_at

    assert _placed_at({"dmst_ord_dt": "20200101", "thco_ord_tmd": "101010"}) is None
    assert _placed_at({}) is None
    now = datetime.now().replace(microsecond=0)
    row = {"dmst_ord_dt": now.strftime("%Y%m%d"), "thco_ord_tmd": now.strftime("%H%M%S")}
    assert _placed_at(row) == now


@pytest.mark.asyncio
async def test_a_holding_switched_off_and_sold_by_hand_is_booked(tmp_path):
    """Nothing counts the shares of a symbol no strategy trades, and those
    are the ones most likely sold by hand."""
    bot = await _booking_bot(tmp_path, _rsi(symbols=("MSFT",)), [
        _order_row("71", "sell", 12, 105, 3),
    ])

    def rows(quantity):
        return [{"symbol": "AAPL", "quantity": quantity, "avg_price": 95.0,
                 "market": "NASDAQ"}] if quantity else []

    now = datetime.now()
    await bot.follow_outside_trades(rows(12), now)
    saved = json.loads(json.dumps(bot.collect_runtime_state()))
    after = await _booking_bot(tmp_path, _rsi(symbols=("MSFT",)), [
        _order_row("71", "sell", 12, 105, 3),
    ])
    after.apply_runtime_state({"untraded": saved["untraded"]})      # restarted meanwhile
    await after.follow_outside_trades(rows(0), now + timedelta(seconds=60))
    assert await after.storage.get_all_fills() == []
    for seconds in (181, 240, 300):
        await after.follow_outside_trades(rows(0), now + timedelta(seconds=seconds))
    (sale,) = await after.storage.get_all_fills()
    assert (sale.quantity, float(sale.pnl), sale.reason) == (12, 120.0, "manual")
    assert after._untraded == {}
    # A symbol new in the account was bought by hand as well
    after.broker._recent_order_rows.return_value = [_order_row("72", "buy", 4, 90, 1)]
    for seconds in (400, 530):
        await after.follow_outside_trades(rows(4), now + timedelta(seconds=seconds))
    assert [f.order_id for f in await after.storage.get_all_fills()] == ["72", "71"][::-1]
    assert after._untraded["AAPL"][0] == 4
    # Sold, and the symbol switched on before that was noticed
    after.broker._recent_order_rows.return_value = [_order_row("73", "sell", 1, 99, 1)]
    after.strategy_engine = SimpleNamespace(get_strategies=lambda: [_rsi(qty=3)])
    for seconds in (600, 660):
        await after.follow_outside_trades(rows(3), now + timedelta(seconds=seconds))
    assert [f.order_id for f in await after.storage.get_all_fills()].count("73") == 1
    await bot.storage.close()
    await after.storage.close()


def test_which_orders_explain_a_change():
    from src.bot.data_loader import _adding_up_to

    orders = [
        {"order_id": n, "side": side, "quantity": q}
        for n, side, q in (("d", "buy", 3), ("c", "sell", 7), ("b", "buy", 5), ("a", "sell", 7))
    ]
    def names(change):
        return [o["order_id"] for o in _adding_up_to(change, orders)]
    assert names(3) == ["d"]
    assert names(-4) == ["d", "c"]
    assert names(-7) == ["c"]           # "d" came after it, and is told by its own change
    assert names(-9) == ["c", "b", "a"]
    assert names(50) == []
