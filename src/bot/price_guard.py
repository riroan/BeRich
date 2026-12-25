"""A price that jumps from one tick to the next: a split, a bad quote or a crash.

After a 4:1 split the quote reads 25 where the cost basis and the daily bars
still say 100. The strategy saw a 75% loss and an RSI near zero: it sold the
whole holding at its stop, or bought every rung. So a jump holds that one
symbol until KIS shows what it was:

- the next tick is back where it was: a bad quote, nothing happened;
- KIS's daily bars or its share count changed scale: a split. The strategy
  moves to the new scale (bars, quantity, cost basis) and trades on;
- neither, and the size is not one a split has: a real move. The signals go
  through as soon as a second tick confirms the price;
- neither, but the size is a split's: KIS can be behind. The symbol waits,
  and Discord says so, since no stop loss goes out meanwhile.
"""

from __future__ import annotations

import asyncio
import logging
from dataclasses import dataclass
from datetime import datetime, timedelta
from typing import Any

from src.bot.position_state import reconcile_with_broker
from src.core import decisions
from src.utils.scheduler import settled_bars

logger = logging.getLogger(__name__)

# From one tick to the next, up or down
JUMP = 1.3
# How far a price may be from the exact split ratio on its first day
SPLIT_TOLERANCE = 0.06
# Whole ratios are a split until shown otherwise; 3:2 is also what an
# ordinary bad day of a leveraged ETF looks like
SPLIT_RATIOS = (2, 3, 4, 5, 6, 7, 8, 10, 12, 15, 20, 25, 30, 40, 50, 100)
SMALL_SPLIT = 1.5
ASK_AGAIN = timedelta(seconds=60)
WAIT_SPLIT = timedelta(hours=24)
WAIT_SMALL_SPLIT = timedelta(minutes=30)
CONFIRMING_TICKS = 2


@dataclass
class _Jump:
    price: float
    since: datetime
    ticks: int = 1
    asked: datetime | None = None
    told: bool = False


def _near(a: float, b: float, within: float) -> bool:
    return a > 0 and b > 0 and max(a / b, b / a) <= 1 + within


def _exact(ratio: float) -> float:
    """The split ratio a measured one stands for: 3.98 is 4, 0.1003 is 1/10."""
    size = max(ratio, 1 / ratio)
    for k in (SMALL_SPLIT, *SPLIT_RATIOS):
        if _near(size, k, 0.02):
            return k if ratio > 1 else 1 / k
    return ratio


def _wait_for(ratio: float) -> timedelta | None:
    """How long a jump of this size may be a split KIS has not shown yet."""
    size = max(ratio, 1 / ratio)
    if any(_near(size, k, SPLIT_TOLERANCE) for k in SPLIT_RATIOS):
        return WAIT_SPLIT
    return WAIT_SMALL_SPLIT if _near(size, SMALL_SPLIT, SPLIT_TOLERANCE) else None


def _daily_frame(strategy: Any, symbol: str) -> Any:
    """The closed days the strategy calculates from, None without any."""
    frame = getattr(strategy, "_daily_bars", {}).get(symbol)
    if frame is None:
        frame = getattr(strategy, "get_dataframe", lambda _: None)(symbol)
    return frame if frame is not None and len(frame) and "close" in frame else None


def bars_rescaled(strategy: Any, symbol: str, bars: list) -> float | None:
    """By what the broker's bars differ from the ones in memory: 4.0 after a
    4:1 split, None when they are on the same scale. The newest day in memory
    is left out: its close can still be corrected."""
    known = _daily_frame(strategy, symbol)
    if known is None or len(known) < 2:
        return None
    ours = {
        (at.date() if hasattr(at, "date") else at): float(close)
        for at, close in known["close"].iloc[:-1].items()
    }
    for bar in reversed(bars):
        old, new = ours.get(bar.timestamp.date()), float(bar.close)
        if old and new > 0:
            return None if _near(old, new, 0.005) else old / new
    return None


class PriceGuardMixin:
    """Holds a symbol whose price jumped until the jump is explained."""

    # Provided by TradingBot
    broker: Any
    storage: Any
    dashboard: Any
    notifier: Any
    strategy_engine: Any

    def _guard_state(self) -> tuple[dict[str, float], dict[str, _Jump]]:
        state = self.__dict__.get("_price_guard")
        if state is None:
            state = self.__dict__["_price_guard"] = ({}, {})
        return state

    def note_count_change(
        self, symbol: str, before: int, after: int, at: datetime,
    ) -> None:
        """The broker's share count changed without a trade of ours."""
        self.__dict__.setdefault("_count_changes", {})[symbol] = (after / before, at)

    async def price_is_plausible(
        self, strategy: Any, symbol: str, price: float, now: datetime | None = None,
    ) -> bool:
        """Whether the strategy may see this price."""
        last_good, jumps = self._guard_state()
        now = now or datetime.now()
        last = last_good.get(symbol)
        if last is None:
            known = _daily_frame(strategy, symbol)
            if known is not None:
                last = float(known["close"].iloc[-1])
        if not last or last <= 0 or _near(price, last, JUMP - 1):
            if jumps.pop(symbol, None):
                logger.warning(f"[{symbol}] Price is back at {price:g}: that quote was wrong")
            last_good[symbol] = price
            return True

        jump = jumps.get(symbol)
        if jump is None or not _near(price, jump.price, JUMP - 1):
            jump = jumps[symbol] = _Jump(price, now)
            logger.warning(f"[{symbol}] Price jumped from {last:g} to {price:g}: held")
        else:
            jump.ticks += 1

        if jump.asked is None or now - jump.asked >= ASK_AGAIN:
            jump.asked = now
            try:
                if await self._took_over_split(strategy, symbol, last, price):
                    del jumps[symbol]
                    last_good[symbol] = price
                    return True
            except Exception as e:
                logger.warning(f"[{symbol}] Could not check for a split: {e!r}")

        wait = _wait_for(price / last)
        if wait is None and jump.ticks >= CONFIRMING_TICKS or (
            wait is not None and now - jump.since >= wait
        ):
            logger.warning(f"[{symbol}] {last:g} → {price:g} is a real move: trading on")
            del jumps[symbol]
            last_good[symbol] = price
            return True

        decisions.record(
            symbol, decisions.BLOCKED, "sell",
            "시세가 한 번에 크게 바뀜 — 분할인지 확인할 때까지 매매 보류"
            if wait else "시세가 한 번에 크게 바뀜 — 다음 시세로 확인 중",
        )
        if wait and not jump.told and self.notifier:
            jump.told = True
            await self.notifier.send(
                f"⚠️ **[{symbol}] 주식 분할(병합)로 보입니다**\n```\n"
                f"시세: ${last:,.2f} → ${price:,.2f}\n"
                f"KIS의 일봉이나 잔고에 반영될 때까지 이 종목은 손절을 포함해 "
                f"주문하지 않습니다. 실제 급락이라면 직접 판단해 주세요.\n```",
            )
        return False

    async def _took_over_split(
        self, strategy: Any, symbol: str, last: float, price: float,
    ) -> bool:
        """Move the strategy to the new scale if KIS shows a split. True when
        everything it knows about the symbol is on that scale."""
        market = strategy.market_for(symbol)
        held = int(strategy.get_position(symbol) or 0)
        basis = getattr(strategy, "_entry_prices", {}).get(symbol)
        await asyncio.sleep(0.5)
        bars = settled_bars(await self.broker.get_historical_bars(
            symbol=symbol, market=market, days=strategy.history_window + 1,
        ))
        by_bars = bars_rescaled(strategy, symbol, bars)
        if by_bars and not _near(float(bars[-1].close), price, JUMP - 1):
            by_bars = None      # some other correction: does not explain this

        by_count, position = None, None
        if held > 0:
            await asyncio.sleep(0.5)
            position = next((
                p for p in await self.broker.get_positions(market) if p.symbol == symbol
            ), None)
            if position is None:
                return False
            # A split changes the count and the average, not what was paid
            if (
                position.quantity != held and basis and position.avg_entry_price > 0
                and _near(position.quantity / held, last / price, 0.25)
                and _near(float(basis) / float(position.avg_entry_price),
                          position.quantity / held, 0.1)
            ):
                by_count = position.quantity / held
            elif position.quantity == held:
                # Taken over already, as shares changed outside the bot,
                # when the balance was split before the price was
                ratio, at = self.__dict__.get("_count_changes", {}).get(
                    symbol, (0.0, datetime.min),
                )
                if _near(ratio, last / price, 0.25) and datetime.now() - at < WAIT_SPLIT * 3:
                    by_count = ratio

        if by_bars is None and by_count is None:
            return False
        if held > 0 and by_count is None:
            logger.info(f"[{symbol}] Bars are split, the balance is not yet: waiting")
            return False

        if by_bars is not None:
            strategy.initialize({symbol: bars})
        else:
            # The balance is ahead of the bars: put ours on its scale
            for attr in ("_bars", "_daily_bars"):
                frame = getattr(strategy, attr, {}).get(symbol)
                if frame is not None:
                    cols = [c for c in ("open", "high", "low", "close") if c in frame]
                    scaled = frame.copy()
                    scaled[cols] = scaled[cols] / by_count
                    getattr(strategy, attr)[symbol] = scaled
        self.__dict__.get("_count_changes", {}).pop(symbol, None)
        what = reconcile_with_broker(strategy, symbol, position) if position else None
        logger.warning(f"[{symbol}] Split taken over: {last:g} → {price:g}; {what}")
        await self._after_fill(strategy, symbol)  # type: ignore[attr-defined]
        charts = await self._rescale_history(symbol, _exact(by_count or by_bars or 1.0))
        if self.notifier:
            shares = (
                f"보유: {held}주 @ ${float(basis or 0):,.2f} → {position.quantity}주 "
                f"@ ${float(position.avg_entry_price):,.2f}\n" if position else ""
            )
            await self.notifier.send(
                f"ℹ️ **[{symbol}] 주식 분할(병합)을 반영했습니다**\n```\n"
                f"시세: ${last:,.2f} → ${price:,.2f}\n{shares}"
                f"RSI와 평단이 새 기준으로 바뀌었고 매매를 계속합니다. {charts}\n```",
            )
        return True

    async def _rescale_history(self, symbol: str, ratio: float) -> str:
        """Put the stored prices, which the charts draw, on the new scale."""
        try:
            await self.storage.rescale_prices(symbol, ratio)
        except Exception as e:
            logger.warning(f"[{symbol}] Stored prices not rescaled: {e!r}")
            return "차트의 과거 가격은 바꾸지 못했습니다(scripts/adjust_split.py)."
        for name in ("price_history", "rsi_history"):
            getattr(self.dashboard, name, {}).pop(symbol, None)
        logger.warning(f"[{symbol}] Stored prices divided by {ratio:g}")
        return "차트의 과거 가격도 함께 환산했습니다."
