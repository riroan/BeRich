"""System Status has to say when the broker does not answer."""

from decimal import Decimal
from unittest.mock import AsyncMock, MagicMock

import pytest

from src.bot.dashboard_sync import DashboardSyncMixin
from src.bot.health import API_FAULT_AFTER, FAULT_AFTER, BotHealth
from src.bot.tick_handler import TickHandlerMixin
from src.core.types import Market
from src.web.app import DashboardState


class Bot(TickHandlerMixin, DashboardSyncMixin):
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
        notify_broker_outage=AsyncMock(), notify_broker_recovered=AsyncMock(),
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


def test_one_failure_is_not_a_fault():
    health = BotHealth()
    for _ in range(API_FAULT_AFTER - 1):
        health.note_api(False)
    assert health.summary()["error"] is None
    health.note_api(False)
    summary = health.summary()
    assert not summary["api_connected"] and "has not answered" in summary["error"]
    health.note_api(True)
    assert health.summary()["error"] is None


@pytest.mark.asyncio
async def test_a_symbol_without_a_price_is_named(bot):
    bot.broker.get_current_price = AsyncMock(side_effect=RuntimeError("no quote"))
    for _ in range(FAULT_AFTER):
        await bot._process_symbol_tick(_strategy(), "AAPL")
        bot.health.note_api(True)       # the rest of the tick went through
    summary = bot.health.summary()
    assert summary["api_connected"] and not summary["data_ok"]
    assert "No price for AAPL since" in summary["error"]

    bot.health.forget_others({"MSFT"})
    assert bot.health.summary()["error"] is None


@pytest.mark.asyncio
async def test_positions_that_fail_are_an_api_fault(bot):
    bot.broker.get_positions = AsyncMock(side_effect=TimeoutError())
    for market in (Market.NASDAQ, Market.NYSE, Market.AMEX) * 2:
        assert await bot._update_market_positions(market, {}) is None
    assert not bot.health.summary()["api_connected"]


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
        await bot._report_price_errors()

    bot.broker.get_current_price = bad
    for _ in range(3):
        await tick()
    bot.notifier.notify_broker_outage.assert_awaited_once()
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
    await bot._report_price_errors()
    kwargs = bot.notifier.notify_data_fetch_failed.await_args.kwargs
    assert kwargs == {"symbol": "AAPL", "error": "unknown ticker"}
    bot.notifier.notify_broker_outage.assert_not_awaited()
