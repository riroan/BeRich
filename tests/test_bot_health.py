"""System Status has to say when the broker does not answer."""

from decimal import Decimal
from unittest.mock import AsyncMock, MagicMock

import pytest

from src.bot.dashboard_sync import DashboardSyncMixin
from src.bot.health import FAULT_AFTER, OUTAGE_REQUESTS, BotHealth
from src.bot.price_guard import PriceGuardMixin
from src.bot.tick_handler import TickHandlerMixin
from src.core.types import Market
from src.web.app import DashboardState


class Bot(TickHandlerMixin, PriceGuardMixin, DashboardSyncMixin):
    pass


@pytest.fixture
def bot(monkeypatch):
    monkeypatch.setattr("src.bot.tick_handler.asyncio.sleep", AsyncMock())
    bot = Bot()
    bot.dashboard = DashboardState()
    bot.broker = MagicMock()
    bot.broker.get_current_price = AsyncMock(return_value=Decimal("10"))
    bot.broker.get_positions = AsyncMock(return_value=[])
    bot.storage = MagicMock(save_price_rsi=AsyncMock())
    bot.event_bus = MagicMock(publish=AsyncMock())
    bot.notifier = MagicMock(
        notify_data_fetch_failed=AsyncMock(),
        notify_broker_outage=AsyncMock(return_value=True),
        notify_broker_recovered=AsyncMock(), notify_account_error=AsyncMock(),
    )
    bot._last_session = None
    return bot


def _strategy(symbols=("AAPL",)):
    strategy = MagicMock(spec=["symbols", "market_for", "get_current_rsi"])
    strategy.symbols = list(symbols)
    strategy.market_for = lambda s: Market.NASDAQ if s in strategy.symbols else None
    strategy.get_current_rsi = lambda s: 40.0
    return strategy


def test_all_well_by_default():
    assert BotHealth().summary() == {
        "api_connected": True, "account_tradable": True, "data_ok": True,
        "error": None,
    }


def test_a_silent_tick_is_an_outage_and_an_answer_ends_it():
    health = BotHealth()
    for _ in range(OUTAGE_REQUESTS):
        health.note_price("AAPL", False)
    health.end_tick()
    summary = health.summary()
    assert not summary["api_connected"] and "has not answered" in summary["error"]
    health.note_price("AAPL", True)
    health.end_tick()
    assert health.summary()["error"] is None


def test_a_few_failures_need_a_second_silent_tick():
    health = BotHealth()
    health.note_price("AAPL", False)
    health.end_tick()
    assert health.summary()["api_connected"]
    health.note_price("AAPL", False)
    health.end_tick()
    assert not health.summary()["api_connected"]


def test_symbols_without_a_quote_are_not_an_outage():
    """Six in a row used to read "KIS has not answered" though three others
    had been priced a moment earlier."""
    health = BotHealth()
    for _ in range(FAULT_AFTER):
        for i in range(10):
            health.note_price(f"S{i}", i < 3)
        health.end_tick()
    summary = health.summary()
    assert summary["api_connected"] and not summary["data_ok"]
    assert "No price for S3, S4, S5, S6 and 3 more" in summary["error"]


def test_a_balance_of_zero_is_a_fault_but_an_answer():
    health = BotHealth()
    for _ in range(FAULT_AFTER):
        health.note_balance(False, answered=True)
        health.end_tick()
    summary = health.summary()
    assert summary["api_connected"] and not summary["account_tradable"]


@pytest.mark.asyncio
async def test_a_symbol_without_a_price_is_named(bot):
    bot.broker.get_current_price = AsyncMock(side_effect=RuntimeError("no quote"))
    for _ in range(FAULT_AFTER):
        await bot._process_symbol_tick(_strategy(), "AAPL")
        bot.health.note_price("MSFT", True)       # the rest went through
        bot.health.end_tick()
    summary = bot.health.summary()
    assert summary["api_connected"] and not summary["data_ok"]
    assert "No price for AAPL since" in summary["error"]

    bot.health.forget_others({"MSFT"})
    assert bot.health.summary()["error"] is None


@pytest.mark.asyncio
async def test_holdings_that_cannot_be_read_are_not_ok(bot):
    """A sell is sized on them, so no stop loss goes out; a good quote in
    between must not hide that."""
    bot.broker.get_positions = AsyncMock(side_effect=TimeoutError())
    for _ in range(FAULT_AFTER):
        assert await bot._update_market_positions(Market.NASDAQ, {}) is None
        await bot._process_symbol_tick(_strategy(), "AAPL")
        bot.health.end_tick()
    summary = bot.health.summary()
    assert summary["api_connected"] and not summary["account_tradable"]
    assert "Holdings on NASDAQ cannot be read" in summary["error"]
    await bot._report_broker_faults()
    assert "손절" in bot.notifier.notify_account_error.await_args.kwargs["error"]


@pytest.mark.asyncio
async def test_a_symbol_switched_off_while_its_quote_is_fetched(bot):
    """It has no market any more; that went to Discord as an SQL error."""
    strategy = _strategy()

    async def quote(symbol, market):
        strategy.symbols = []
        return Decimal("10")

    bot.broker.get_current_price = quote
    await bot._process_symbol_tick(strategy, "AAPL")
    bot.storage.save_price_rsi.assert_not_awaited()
    bot.notifier.notify_data_fetch_failed.assert_not_awaited()


@pytest.mark.asyncio
async def test_a_price_that_cannot_be_stored_still_reaches_the_dashboard(bot):
    bot.storage.save_price_rsi = AsyncMock(side_effect=OSError("disk full"))
    await bot._process_symbol_tick(_strategy(), "AAPL")
    assert bot.dashboard.rsi_values["AAPL"] == 40.0
    assert "저장 실패" in bot.notifier.notify_data_fetch_failed.await_args.kwargs["error"]
    assert bot.health.summary()["data_ok"]


@pytest.mark.asyncio
async def test_a_database_error_is_cut_to_its_first_line(monkeypatch):
    from src.utils.notifier import DiscordNotifier

    notifier = DiscordNotifier.__new__(DiscordNotifier)
    notifier.send_throttled = AsyncMock(return_value=True)
    await notifier.notify_data_fetch_failed(
        symbol="AAPL", error="NOT NULL failed\n[SQL: INSERT INTO price_rsi ...]",
    )
    message = notifier.send_throttled.await_args.args[1]
    assert "NOT NULL failed" in message and "INSERT" not in message


def test_a_fault_is_dropped_once_the_market_closes(monkeypatch):
    import src.web.app as web_app

    state = DashboardState()
    state.update_system_status(api_connected=False, data_ok=False, error="down")
    monkeypatch.setattr(web_app, "dashboard_state", state)
    state.market_open_check = lambda: True
    assert web_app._system_status()["error_message"] == "down"
    state.market_open_check = lambda: False
    assert web_app._system_status()["error_message"] is None
    assert web_app._system_status()["api_connected"]


@pytest.mark.asyncio
async def test_an_outage_is_one_message_and_its_end_another(bot):
    symbols = [f"S{i}" for i in range(20)]
    strategy = _strategy(symbols)
    good = bot.broker.get_current_price
    bad = AsyncMock(side_effect=TimeoutError())

    async def tick():
        for symbol in symbols:
            await bot._process_symbol_tick(strategy, symbol)
        bot.health.end_tick()
        await bot._report_broker_faults()

    bot.broker.get_current_price = bad
    bot.notifier.notify_broker_outage.side_effect = [False, False, True]
    for _ in range(5):
        await tick()
    # The network was down for Discord as well: tried until it arrived
    assert bot.notifier.notify_broker_outage.await_count == 3
    bot.notifier.notify_data_fetch_failed.assert_not_awaited()

    bot.broker.get_current_price = good
    for _ in range(2):
        await tick()
    bot.notifier.notify_broker_recovered.assert_awaited_once()


@pytest.mark.asyncio
async def test_one_symbol_that_fails_is_still_reported_by_name(bot):
    strategy = _strategy(("AAPL", "MSFT"))

    async def quote(symbol, market):
        if symbol == "AAPL":
            raise RuntimeError("unknown ticker")
        return Decimal("10")

    bot.broker.get_current_price = quote
    for symbol in ("AAPL", "MSFT"):
        await bot._process_symbol_tick(strategy, symbol)
    await bot._report_broker_faults()
    kwargs = bot.notifier.notify_data_fetch_failed.await_args.kwargs
    assert kwargs == {"symbol": "AAPL", "error": "unknown ticker"}
    bot.notifier.notify_broker_outage.assert_not_awaited()
