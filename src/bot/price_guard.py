"""A price that jumps from one tick to the next: a split, a bad quote or a crash.

After a 4:1 split the quote reads 25 where the cost basis and the daily bars
still say 100. The strategy saw a 75% loss and an RSI near zero: it sold the
whole holding at its stop, or bought every rung. So a jump holds that one
symbol until it is explained:

- the next tick is back where it was: a bad quote, nothing happened;
- the symbol was already trading in this session: a split takes effect between
  sessions, so this is a real move. It goes through on the second tick;
- it is the first move of the session, and KIS's daily bars or its balance
  changed scale: a split. Once both have, the strategy moves to the new scale
  (bars, quantity, cost basis) and trades on, however long that takes;
- it is the first move of the session and nothing says so: five minutes, or a
  day when the size is close to a usual split ratio, since KIS can be behind.
  Discord says so, because no stop loss goes out meanwhile. Switching the
  symbol off and on again on the Symbols page ends the wait.

A balance that is split before the price holds the symbol the same way: the
new cost basis against the old price is a 90% loss or a triple.

All of it is kept in the saved runtime state. A restart in between would
otherwise compare new prices with new bars, find nothing odd, and stop out
the old cost basis.
"""

from __future__ import annotations

import asyncio
import logging
from dataclasses import dataclass, replace
from datetime import date, datetime, timedelta
from typing import Any
from zoneinfo import ZoneInfo

from src.bot.position_state import reconcile_with_broker
from src.core import decisions
from src.utils.scheduler import settled_bars

logger = logging.getLogger(__name__)

# From one tick to the next, up or down
JUMP = 1.3
SPLIT_RATIOS = (1.5, 2, 3, 4, 5, 6, 7, 8, 10, 12, 15, 20, 25, 30, 40, 50, 100)
# How far the first trade after a split is from the exact ratio, at most
SPLIT_TOLERANCE = 0.12
ASK_AGAIN = timedelta(seconds=60)
WAIT_SPLIT = timedelta(hours=24)
WAIT_OTHER = timedelta(minutes=5)
CONFIRMING_TICKS = 2
# Price changes that make a session one that trades. The first ones may be
# the quote moving between the closing price and the last trade after hours
MOVES = 3
# A split taken over before KIS adjusted its bars is applied to them until then
SPLIT_KEPT = timedelta(days=200)


@dataclass
class _Seen:
    """The last price that passed."""
    price: float
    day: date               # the US trading date it was seen on
    night: bool = False     # in the overnight session of that date
    moves: int = 0          # price changes in that session, up to MOVES
    held: int = 0           # what the strategy held, at what cost
    basis: float | None = None
    scale: float | None = None      # the last jump that passed as a real move
    ahead: datetime | None = None   # since when the balance is split already


@dataclass
class _Jump:
    price: float
    since: datetime
    ticks: int = 1
    asked: datetime | None = None
    told: datetime | None = None
    split: bool = False     # KIS has shown part of it: never timed out


def us_trading_date(now: datetime) -> date:
    """The US date a Korean time trades for. The overnight session, from
    20:00 in New York, already belongs to the next one."""
    new_york = now.replace(tzinfo=ZoneInfo("Asia/Seoul")).astimezone(
        ZoneInfo("America/New_York"),
    )
    return (new_york + timedelta(hours=4)).date()


def _is_night(now: datetime) -> bool:
    hour = now.replace(tzinfo=ZoneInfo("Asia/Seoul")).astimezone(
        ZoneInfo("America/New_York"),
    ).hour
    return hour >= 20 or hour < 4


def _near(a: float, b: float, within: float) -> bool:
    return a > 0 and b > 0 and max(a / b, b / a) <= 1 + within


def _exact(ratio: float) -> float:
    """The split ratio a measured one stands for: 3.98 is 4, 0.1003 is 1/10."""
    size = max(ratio, 1 / ratio)
    for k in SPLIT_RATIOS:
        if _near(size, k, 0.02):
            return k if ratio > 1 else 1 / k
    return ratio


def _wait_for(ratio: float) -> timedelta:
    """How long a first move of this size may be a split KIS does not show."""
    size = max(ratio, 1 / ratio)
    # 3:2 is left out: it is also what a bad night of a leveraged ETF is
    if any(_near(size, k, SPLIT_TOLERANCE) for k in SPLIT_RATIOS if k >= 2):
        return WAIT_SPLIT
    return WAIT_OTHER


def _daily_frame(strategy: Any, symbol: str) -> Any:
    """The closed days the strategy calculates from, None without any."""
    frame = getattr(strategy, "_daily_bars", {}).get(symbol)
    if frame is None:
        frame = getattr(strategy, "get_dataframe", lambda _: None)(symbol)
    return frame if frame is not None and len(frame) and "close" in frame else None


def bars_rescaled(strategy: Any, symbol: str, bars: list) -> float | None:
    """By what the broker's bars differ from the ones in memory: 4.0 after a
    4:1 split, None when they are on the same scale. Told by the oldest day
    both have: an adjustment that comes late leaves the newest alike."""
    known = _daily_frame(strategy, symbol)
    if known is None or len(known) < 2:
        return None
    ours = {
        (at.date() if hasattr(at, "date") else at): float(close)
        for at, close in known["close"].iloc[:-1].items()
    }
    for bar in sorted(bars, key=lambda b: b.timestamp):
        old, new = ours.get(bar.timestamp.date()), float(bar.close)
        if old and new > 0:
            return None if _near(old, new, 0.005) else old / new
    return None


def split_ratio_of(
    held: int, basis: float | None, quantity: int, average: float,
) -> float | None:
    """By what a split changed a holding, None if something else did.

    A split changes the count and the average, not what was paid. The ratio
    is read off the average, which is exact; the count is rounded (8 shares
    in a 1:5 merger leave 1). More shares than the ratio gives were bought.
    """
    if held <= 0 or quantity <= 0 or quantity == held or average <= 0:
        return None
    ratio = float(basis) / average if basis else quantity / held
    if _near(ratio, 1, JUMP - 1) or (ratio > 1) != (quantity > held):
        return None
    over = quantity - held * ratio
    return ratio if -1 < over < (1 if ratio < 1 else 0.02 * quantity) else None


def _holding(strategy: Any, symbol: str) -> tuple[int, float | None]:
    held = int(getattr(strategy, "_positions", {}).get(symbol) or 0)
    basis = getattr(strategy, "_entry_prices", {}).get(symbol)
    return held, float(basis) if held and basis else None


def _contradicts(frame: Any, seen: _Seen) -> bool:
    """Whether our bars were loaded after KIS adjusted them: the day the last
    price was seen on never traded near that price, according to them."""
    if frame is None or not {"high", "low"} <= set(frame.columns):
        return False
    for at, row in frame.iterrows():
        if (at.date() if hasattr(at, "date") else at) == seen.day:
            return bool(
                seen.price > JUMP * float(row["high"])
                or seen.price * JUMP < float(row["low"])
            )
    return False


class PriceGuardMixin:
    """Holds a symbol whose price jumped until the jump is explained."""

    # Provided by TradingBot
    broker: Any
    storage: Any
    dashboard: Any
    notifier: Any
    strategy_engine: Any

    # ---------- state ----------

    def _guard(self) -> dict[str, dict]:
        """seen: symbol -> _Seen, jumps: symbol -> _Jump,
        splits: symbol -> (ratio, first US date on the new scale)."""
        state = self.__dict__.get("_price_guard")
        if state is None:
            state = self.__dict__["_price_guard"] = {
                "seen": {}, "jumps": {}, "splits": {}, "saved": {},
            }
        return state

    def last_price_seen(self, symbol: str) -> float | None:
        seen = self._guard()["seen"].get(symbol)
        return seen.price if seen else None

    def price_is_held(self, symbol: str) -> bool:
        return symbol in self._guard()["jumps"]

    def forget_price(self, symbol: str) -> None:
        """The owner switched the symbol off: whatever its price is when it
        is switched on again is the price."""
        for part in ("seen", "jumps", "saved"):
            self._guard()[part].pop(symbol, None)
        self._show_hold(symbol, False)
        self.__dict__.setdefault("_price_accepted", set()).add(symbol)

    def export_price_guard(self) -> dict:
        guard, today = self._guard(), us_trading_date(datetime.now())
        for symbol, seen in list(guard["seen"].items()):
            kept = guard["saved"].get(symbol)
            row = {
                "price": seen.price, "day": seen.day.isoformat(), "night": seen.night,
                "moves": seen.moves, "held": seen.held, "basis": seen.basis,
                "scale": seen.scale,
                "ahead": seen.ahead.isoformat(timespec="seconds") if seen.ahead else None,
            }
            # A few percent do not matter here, and a document that changes
            # with every tick would be written with every tick
            if kept is None or {**row, "price": 0} != {**kept, "price": 0} or (
                not _near(kept["price"], seen.price, 0.05)
            ):
                guard["saved"][symbol] = row
        return {
            "seen": dict(guard["saved"]),
            "jumps": {
                symbol: {
                    "price": j.price, "since": j.since.isoformat(timespec="seconds"),
                    "told": j.told.isoformat(timespec="seconds") if j.told else None,
                    "split": j.split,
                }
                for symbol, j in guard["jumps"].items()
            },
            "splits": {
                symbol: [ratio, day.isoformat()]
                for symbol, (ratio, day) in guard["splits"].items()
                if today - day < SPLIT_KEPT
            },
        }

    def restore_price_guard(self, saved: Any) -> None:
        if not isinstance(saved, dict):
            return
        guard = self._guard()
        try:
            for symbol, s in (saved.get("seen") or {}).items():
                guard["seen"].setdefault(symbol, _Seen(
                    float(s["price"]), date.fromisoformat(s["day"]), bool(s["night"]),
                    int(s["moves"]), int(s["held"]), s["basis"], s["scale"],
                    datetime.fromisoformat(s["ahead"]) if s["ahead"] else None,
                ))
            for symbol, j in (saved.get("jumps") or {}).items():
                guard["jumps"].setdefault(symbol, _Jump(
                    float(j["price"]), datetime.fromisoformat(j["since"]),
                    told=datetime.fromisoformat(j["told"]) if j.get("told") else None,
                    split=bool(j.get("split")),
                ))
            for symbol, (ratio, day) in (saved.get("splits") or {}).items():
                guard["splits"].setdefault(
                    symbol, (float(ratio), date.fromisoformat(day)),
                )
        except (TypeError, ValueError, KeyError, AttributeError) as e:
            logger.warning(f"Price guard state not restored: {e!r}")

    # ---------- daily bars ----------

    def split_adjusted(self, symbol: str, bars: list) -> list:
        """KIS's bars with a split it has not put into them yet."""
        ratio, day = self._guard()["splits"].get(symbol, (None, None))
        bars = sorted(bars, key=lambda b: b.timestamp) if day else bars
        before = [b for b in bars if day and b.timestamp.date() < day]
        if not before:
            return bars
        # What the first bar on the new scale, or else the price, compares with
        after = next((float(b.close) for b in bars if b.timestamp.date() >= day), None)
        now = after or self.last_price_seen(symbol)
        if not now or not _near(float(before[-1].close) / now, ratio, 0.3) or (
            _near(float(before[-1].close), now, JUMP - 1)
        ):
            return bars         # adjusted by now
        by = type(before[0].close)(str(ratio))
        return [
            replace(b, **{k: getattr(b, k) / by for k in ("open", "high", "low", "close")})
            if b.timestamp.date() < day else b
            for b in bars
        ]

    # ---------- the price of a tick ----------

    async def price_is_plausible(
        self, strategy: Any, symbol: str, price: float, now: datetime | None = None,
    ) -> bool:
        """Whether the strategy may see this price."""
        guard, now = self._guard(), now or datetime.now()
        jumps, today, night = guard["jumps"], us_trading_date(now), _is_night(now)
        holding = _holding(strategy, symbol)
        seen = guard["seen"].get(symbol)
        if seen is None and symbol not in self.__dict__.get("_price_accepted", ()):
            known = _daily_frame(strategy, symbol)
            if known is not None:
                seen = _Seen(
                    float(known["close"].iloc[-1]), date.min,
                    held=holding[0], basis=holding[1],
                )
        if seen is None or seen.price <= 0 or _near(price, seen.price, JUMP - 1):
            if jumps.pop(symbol, None):
                logger.warning(f"[{symbol}] Price is back at {price:g}: that quote was wrong")
            return self._passed(symbol, price, now, holding)

        jump = jumps.get(symbol)
        if jump is None or not _near(price, jump.price, JUMP - 1):
            jump = jumps[symbol] = _Jump(price, now)
            logger.warning(f"[{symbol}] Price jumped from {seen.price:g} to {price:g}: held")
        else:
            jump.ticks += 1

        # Trading in this session already: no split can do this
        trading = (seen.day, seen.night) == (today, night) and seen.moves >= MOVES
        if trading and jump.ticks < CONFIRMING_TICKS:
            self._note_held(symbol, "다음 시세로 확인 중")
            return False

        if jump.asked is None or now - jump.asked >= ASK_AGAIN:
            jump.asked = now
            try:
                if await self._took_over_split(strategy, symbol, seen, price, jump, today):
                    del jumps[symbol]
                    self._show_hold(symbol, False)
                    guard["seen"][symbol] = _Seen(
                        price, today, night, 0, *_holding(strategy, symbol),
                    )
                    return True
            except Exception as e:
                logger.warning(f"[{symbol}] Could not check for a split: {e!r}")

        wait = _wait_for(price / seen.price)
        if not jump.split and (trading or now - jump.since >= wait):
            logger.warning(f"[{symbol}] {seen.price:g} → {price:g} is a real move: trading on")
            del jumps[symbol]
            self._show_hold(symbol, False)
            guard["seen"][symbol] = _Seen(
                price, today, night, MOVES, *holding, scale=seen.price / price,
            )
            return True

        self._note_held(symbol, "분할인지 확인할 때까지 매매 보류")
        self._show_hold(symbol, True)
        if (jump.split or wait == WAIT_SPLIT) and self.notifier and (
            jump.told is None or now - jump.told >= WAIT_SPLIT
        ):
            jump.told = now
            await self.notifier.send(
                f"⚠️ **[{symbol}] 주식 분할(병합)로 보입니다**\n```\n"
                f"시세: ${seen.price:,.2f} → ${price:,.2f}\n"
                f"KIS의 일봉과 잔고에 모두 반영될 때까지 이 종목은 손절을 포함해 "
                f"주문하지 않습니다.\n실제 급등락이라면 Symbols에서 이 종목을 껐다가 "
                f"다시 켜면 바로 매매를 재개합니다.\n```",
            )
        return False

    def _passed(
        self, symbol: str, price: float, now: datetime, holding: tuple[int, float | None],
    ) -> bool:
        """Note an ordinary price. False when the balance is split already
        and this is still the price from before."""
        self.__dict__.get("_price_accepted", set()).discard(symbol)
        self._show_hold(symbol, False)
        all_seen, session = self._guard()["seen"], (us_trading_date(now), _is_night(now))
        seen = all_seen.get(symbol)
        if seen is None:
            all_seen[symbol] = _Seen(price, *session, 0, *holding)
            return True
        moves = seen.moves if (seen.day, seen.night) == session else 0
        moves = min(moves + (price != seen.price), MOVES)
        ratio = split_ratio_of(seen.held, seen.basis, holding[0], holding[1] or 0)
        if ratio and not (seen.scale and _near(ratio, seen.scale, JUMP - 1)):
            since = seen.ahead or now
            if now - since < WAIT_SPLIT:
                all_seen[symbol] = replace(
                    seen, price=price, day=session[0], night=session[1],
                    moves=moves, ahead=since,
                )
                self._note_held(symbol, "잔고는 분할됐고 시세는 아직이라 매매 보류")
                self._show_hold(symbol, True)
                return False
        all_seen[symbol] = _Seen(price, *session, moves, *holding, scale=seen.scale)
        return True

    def _show_hold(self, symbol: str, held: bool) -> None:
        shown = getattr(self.dashboard, "on_hold", None)
        if isinstance(shown, set):
            (shown.add if held else shown.discard)(symbol)

    @staticmethod
    def _note_held(symbol: str, why: str) -> None:
        decisions.record(
            symbol, decisions.BLOCKED, "sell", f"시세가 한 번에 크게 바뀜 — {why}",
        )

    # ---------- a split ----------

    async def _took_over_split(
        self, strategy: Any, symbol: str, seen: _Seen, price: float,
        jump: _Jump, today: date,
    ) -> bool:
        """Move the strategy to the new scale if KIS shows a split. True when
        everything it knows about the symbol is on that scale."""
        market = strategy.market_for(symbol)
        held, basis = _holding(strategy, symbol)
        last = seen.price

        # The bars: KIS has adjusted them, or ours were loaded since it did
        await asyncio.sleep(0.5)
        bars = settled_bars(await self.broker.get_historical_bars(
            symbol=symbol, market=market, days=strategy.history_window + 1,
        ))
        by_bars = bars_rescaled(strategy, symbol, bars) if bars else None
        if by_bars and not (
            _near(float(bars[-1].close), price, JUMP - 1)
            and _near(by_bars, last / price, JUMP - 1)
        ):
            by_bars = None      # some other correction: does not explain this
        frame = _daily_frame(strategy, symbol)
        proven = by_bars is None and _contradicts(frame, seen)
        close = float(frame["close"].iloc[-1]) if frame is not None else 0
        ours_new = proven or (
            by_bars is None and close > 0 and _near(close, price, JUMP - 1)
            and not _near(close, last, JUMP - 1)
        )

        # The balance
        position = by_count = None
        if held > 0:
            await asyncio.sleep(0.5)
            position = next((
                p for p in await self.broker.get_positions(market) if p.symbol == symbol
            ), None)
            if position is None:
                return False
            # What we hold may be on the new scale already, taken over from
            # the balance before the price followed or by a restart
            for was in ((held, basis), (seen.held, seen.basis)):
                ratio = split_ratio_of(
                    *was, position.quantity, float(position.avg_entry_price),
                )
                if ratio and _near(ratio, last / price, JUMP - 1):
                    by_count, (held, basis) = ratio, was
                    break

        if by_bars or by_count or proven:
            jump.split = True
        elif ours_new and held == 0:
            return True         # nothing at stake, and the RSI is right
        if not jump.split:
            return False
        if held > 0 and by_count is None:
            logger.info(f"[{symbol}] The bars are split, the balance is not yet: waiting")
            return False

        ratio = _exact(by_bars or by_count or last / price)
        if by_bars is not None:
            strategy.initialize({symbol: bars})
        elif not ours_new:
            # The balance is ahead of KIS's bars: put ours on its scale, and
            # remember to do the same to the ones loaded from now on
            self._guard()["splits"][symbol] = (ratio, today)
            for attr in ("_bars", "_daily_bars"):
                own = getattr(strategy, attr, {}).get(symbol)
                if own is not None and len(own):
                    cols = [c for c in ("open", "high", "low", "close") if c in own]
                    scaled = own.copy()
                    scaled[cols] = scaled[cols] / ratio
                    getattr(strategy, attr)[symbol] = scaled
        what = reconcile_with_broker(strategy, symbol, position) if position else None
        logger.warning(f"[{symbol}] Split taken over: {last:g} → {price:g}; {what}")

        # Everything is on the new scale now. Nothing below may undo that by
        # failing: the next look would find nothing left to explain the jump
        try:
            await self._after_fill(strategy, symbol)  # type: ignore[attr-defined]
        except Exception as e:
            logger.warning(f"[{symbol}] Split state not saved yet: {e!r}")
        charts = await self._rescale_history(symbol, ratio)
        if self.notifier:
            shares = (
                f"보유: {held}주 @ ${float(basis or 0):,.2f} → {position.quantity}주 "
                f"@ ${float(position.avg_entry_price):,.2f}\n" if position else ""
            )
            try:
                await self.notifier.send(
                    f"ℹ️ **[{symbol}] 주식 분할(병합)을 반영했습니다**\n```\n"
                    f"시세: ${last:,.2f} → ${price:,.2f}\n{shares}"
                    f"RSI와 평단이 새 기준으로 바뀌었고 매매를 계속합니다. {charts}\n```",
                )
            except Exception as e:
                logger.warning(f"[{symbol}] Split not announced: {e!r}")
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
