"""Rule-based daily briefing: gathered from what the bot already records."""

from __future__ import annotations

import asyncio
from datetime import datetime, timedelta
from decimal import Decimal
from types import SimpleNamespace
from unittest.mock import AsyncMock, MagicMock

import pytest

from src.bot import daily_briefing
from src.bot.daily_briefing import Briefing, collect_briefing, format_briefing
from src.core import decisions
from src.core.types import Fill, Market, OrderSide
from src.data.models import EquitySnapshot
from src.data.storage import Storage

# Today's run time, not a fixed date: storage reads equity snapshots relative
# to the real clock, so a hard-coded day started failing once it was two
# days in the past.
NOW = datetime.now().replace(hour=7, minute=10, second=0, microsecond=0)


@pytest.fixture(autouse=True)
def _clean_feed():
    decisions.clear()
    yield
    decisions.clear()


@pytest.fixture
def storage(tmp_path):
    s = Storage(f"sqlite+aiosqlite:///{tmp_path / 'b.db'}")
    asyncio.run(s.initialize())
    yield s
    asyncio.run(s.close())


def _fill(symbol, side, qty, price, hours_ago, pnl=None, reason=None):
    return Fill(
        order_id=f"{symbol}-{hours_ago}", symbol=symbol, market=Market.NASDAQ,
        side=side, quantity=qty, price=Decimal(str(price)),
        commission=Decimal("0"), timestamp=NOW - timedelta(hours=hours_ago),
        pnl=Decimal(str(pnl)) if pnl is not None else None, reason=reason,
    )


async def _seed(storage):
    await storage.save_fill(_fill("AAPL", OrderSide.BUY, 2, 190.5, 10))
    await storage.save_fill(_fill("NVDA", OrderSide.SELL, 1, 140, 8, pnl=12.5,
                                  reason="staged_sell_1"))
    await storage.save_fill(_fill("RAM", OrderSide.SELL, 7, 6.87, 5, pnl=-19.75,
                                  reason="stop_loss"))
    await storage.save_fill(_fill("OLD", OrderSide.BUY, 1, 10, 30))  # outside
    async with storage.async_session() as session:
        for hours_ago, total in ((20, 10000), (12, 10600), (2, 10550)):
            session.add(EquitySnapshot(
                timestamp=NOW - timedelta(hours=hours_ago),
                total_krw=0, total_usd=total, cash_krw=0, cash_usd=0,
                position_value_krw=0, position_value_usd=total,
            ))
        await session.commit()
    # A $500 deposit inside the window is not P&L
    await storage.save_cash_flow(
        Decimal("500"), "adjustment", timestamp=NOW - timedelta(hours=11),
    )


def _dashboard():
    positions = {
        "RAM": SimpleNamespace(current_price=6.7, stop_price=6.9, rsi=34.0,
                               next_buy_rsi=25.0, next_sell_rsi=60.0),
        "AAPL": SimpleNamespace(current_price=190.0, stop_price=152.0, rsi=31.5,
                                next_buy_rsi=30.0, next_sell_rsi=70.0),
        "NVDA": SimpleNamespace(current_price=140.0, stop_price=None, rsi=68.0,
                                next_buy_rsi=None, next_sell_rsi=70.0),
    }
    return SimpleNamespace(positions=positions, apply_position_plans=MagicMock())


def _notifier():
    n = MagicMock()
    n._throttle = {
        ("order_failed", "AAPL", "buy", "code:APBK0952"): {
            "sent_at": NOW - timedelta(hours=3), "suppressed": 4,
            "last_seen": NOW - timedelta(hours=1),
        },
        ("data_fetch", "TSLA", "MCI"): {  # last seen before the window
            "sent_at": NOW - timedelta(days=2), "suppressed": 9,
            "last_seen": NOW - timedelta(days=2),
        },
    }
    return n


def test_collect_gathers_the_window(storage):
    async def run():
        await _seed(storage)
        decisions.record("RAM", decisions.BLOCKED, "buy", "손절 구간이라 물타기 보류",
                         now=NOW - timedelta(hours=4))
        decisions.record("MSFT", decisions.REJECTED, "buy", "주문가능금액 부족",
                         now=NOW - timedelta(hours=6))
        decisions.record("MSFT", decisions.REJECTED, "buy", "주문가능금액 부족",
                         now=NOW - timedelta(hours=3))
        decisions.record("X", decisions.ORDER, "buy", "단계 매수 1주 주문",
                         now=NOW - timedelta(hours=2))
        return await collect_briefing(storage, _dashboard(), _notifier(), now=NOW)

    b = asyncio.run(run())

    assert [f.symbol for f in b.fills] == ["AAPL", "NVDA", "RAM"]
    assert (b.equity_start, b.equity_end, b.net_flows) == (10000.0, 10550.0, 500.0)
    assert b.held_back[(decisions.REJECTED, "주문가능금액 부족")] == 2
    assert all(outcome != decisions.ORDER for outcome, _ in b.held_back)
    assert b.repeated_alerts == {"주문 실패 AAPL 매수": 5}
    assert [s for s, *_ in b.near_stop] == ["RAM"]          # already below
    assert [s for s, *_ in b.near_buy] == ["AAPL"]          # 31.5 vs 30
    assert [s for s, *_ in b.near_sell] == ["NVDA"]         # 68 vs 70


def test_format_reports_exact_figures(storage):
    async def run():
        await _seed(storage)
        return await collect_briefing(storage, _dashboard(), _notifier(), now=NOW)

    text = format_briefing(asyncio.run(run()))

    # 10,550 - 10,000 - 500 deposit = +$50
    assert "변화   : +$50.00 (+0.50%)" in text
    assert "입출금 : +$500.00" in text
    assert "매수 1 · 매도 2 (손절 1) · 실현손익 -$7.25" in text
    assert "RAM    매도(손절) 7주 @ $6.87  -$19.75" in text
    assert "RAM    손절선 $6.90 아래 2.9%" in text
    assert "AAPL   RSI 31.5 → 다음 매수 30" in text
    assert "주문 실패 AAPL 매수 ×5" in text
    assert text.count("```") % 2 == 0


def test_the_watch_list_gives_prices_and_includes_symbols_not_held():
    from src.strategy.rsi_rules import RSIBase
    from src.web.app import DashboardState

    state = DashboardState()
    state.strategy_instances = [SimpleNamespace(
        symbols=["BAC", "PG", "SPY"], get_rsi_base=None,
        params={"avg_down_levels": [[35, 1.0]], "sell_levels": [[65, 1.0]]},
    )]
    for symbol, rsi in (("BAC", 37.0), ("PG", 45.0), ("SPY", 20.0)):
        gains = 13.0 * rsi / (100 - rsi)
        state.update_rsi(symbol, rsi, price=50.0, market="NYSE",
                         base=RSIBase(50.0, gains, 13.0))

    b = asyncio.run(collect_briefing(None, state, None, now=NOW))
    [near] = b.near_buy             # PG is far away, SPY is past it already
    assert near.symbol == "BAC"
    text = format_briefing(b)
    # losses must grow from 13 to 13 * (37/63) * (65/35) = 14.18
    assert "BAC    $48.82 이하면 매수 (-2.4%, RSI 35)" in text


def test_a_quiet_window_is_not_sent():
    b = Briefing(start=NOW - timedelta(days=1), end=NOW)
    assert b.is_empty


def test_long_briefings_stay_under_the_discord_limit():
    fills = [
        SimpleNamespace(symbol=f"S{i}", side=OrderSide.SELL, quantity=1,
                        price=Decimal("10"), pnl=Decimal("1"), reason="x",
                        timestamp=NOW)
        for i in range(200)
    ]
    b = Briefing(start=NOW - timedelta(days=1), end=NOW, fills=fills)
    b.held_back.update({(decisions.BLOCKED, "사유 " + "가" * 200 + str(i)): 1
                        for i in range(50)})

    text = format_briefing(b)

    assert len(text) <= daily_briefing.MAX_LEN + 10
    assert text.count("```") % 2 == 0
    assert "… 외 188건" in text


def test_bot_skips_an_empty_briefing():
    from src.bot.core import TradingBot

    bot = TradingBot.__new__(TradingBot)
    bot.notifier = MagicMock(send=AsyncMock(return_value=True))
    bot.storage = MagicMock(
        get_fills=AsyncMock(return_value=[]),
        get_equity_history=AsyncMock(return_value=[]),
        get_cash_flows=AsyncMock(return_value=[]),
    )
    bot.dashboard = SimpleNamespace(positions={}, apply_position_plans=MagicMock())

    assert asyncio.run(bot.send_daily_briefing()) is False
    bot.notifier.send.assert_not_awaited()
