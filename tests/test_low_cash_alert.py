"""The message about too little left to buy with."""

from decimal import Decimal
from types import SimpleNamespace
from unittest.mock import AsyncMock

import pytest

from src.bot.core import TradingBot
from src.utils.notifier import DiscordNotifier


def _bot(throttle=None):
    bot = TradingBot.__new__(TradingBot)
    bot.dashboard = SimpleNamespace(balance_usd=Decimal("10000"), cash_usd=Decimal("14"),
                                    buying_power_usd=None)
    bot.notifier = DiscordNotifier(webhook_url="", enabled=False)
    bot.notifier._throttle.update(throttle or {})
    bot.notifier.send = AsyncMock(return_value=True)
    return bot


async def _at(bot, usable):
    bot.dashboard.buying_power_usd = None if usable is None else Decimal(usable)
    await bot._check_low_cash_alert()
    return bot.notifier.send.await_count


@pytest.mark.asyncio
async def test_what_sales_brought_in_counts_as_money_to_buy_with():
    bot = _bot()
    assert await _at(bot, "2100") == 0      # $14 settled, but a fifth is free
    assert await _at(bot, "900") == 1
    assert await _at(bot, "1050") == 1
    assert await _at(bot, "900") == 1       # around the line: one message
    assert await _at(bot, "1300") == 1
    assert await _at(bot, "900") == 2
    assert "9.0%" in bot.notifier.send.await_args.args[0]


@pytest.mark.asyncio
async def test_a_restart_does_not_say_it_again():
    before = _bot()
    await _at(before, "900")
    after = _bot(before.notifier._throttle)
    assert await _at(after, "900") == 0
    # No figure from KIS: the settled cash is all there is to go by
    assert await _at(_bot(), None) == 1
