"""A price that jumps from one tick to the next: a split, a bad quote or a crash.

After a 4:1 split the quote reads 25 where the cost basis and the daily bars
still say 100. The strategy saw a 75% loss and an RSI near zero: it sold the
whole holding at its stop, or bought every rung. So a jump holds that one
symbol until it is explained:

- the next tick is back where it was: a bad quote, nothing happened;
- the symbol was already trading in this session: a split takes effect between
  sessions, so this is a real move. It goes through on the second tick;
- it is the first move of the session, and KIS shows a split: past bars or the
  balance on another scale than when the last ordinary price was seen. Once
  both are, the strategy moves over (bars, quantity, cost basis) and trades on;
- it is the first move of the session and nothing says so: five minutes, or a
  day when the size is close to a usual split ratio, since KIS can be behind.
  Discord says so, because no stop loss goes out meanwhile. Switching the
  symbol off and on again on the Symbols page ends that wait.

What KIS says is always compared with what was noted along with the last
ordinary price (_Seen): the holding, and the close of one past day. A crash
changes neither. What the strategy knows is no reference: a restart or a
trade in the KIS app changes it at any moment.

Bars or a balance that change before the price hold the symbol the same way:
the new cost basis against the old price is a 90% loss or a triple.

All of it is kept in the saved runtime state. A restart in between would
otherwise compare new prices with new bars, find nothing odd, and stop out
the old cost basis.
"""

from __future__ import annotations

import asyncio
import logging
from dataclasses import dataclass, replace
from datetime import date, datetime, timedelta
from math import ceil, floor, log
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
# ... when KIS shows a split and it is only to be matched with the price
SPLIT_AND_MOVE = 0.6
ASK_AGAIN = timedelta(seconds=60)
WAIT_SPLIT = timedelta(hours=24)
WAIT_OTHER = timedelta(minutes=5)
# With nothing held only a purchase waits, and an RSI over a split is wrong
WAIT_FLAT = timedelta(days=4)
# Bars split, but the balance does not look it: then it is taken as it is
WAIT_BALANCE = timedelta(days=4)
# Bars or balance split, but the price never followed
WAIT_PRICE = timedelta(days=5)
CONFIRMING_TICKS = 2
# Price changes that make a session one that trades. The first ones may be
# the quote moving between the closing price and the last trade after hours
MOVES = 3
# A split taken over before KIS adjusted its bars is applied to them until then
SPLIT_KEPT = timedelta(days=200)
# How long a move that passed as real explains bars that change scale by it
SCALE_KEPT = timedelta(days=30)


@dataclass
class _Seen:
    """The last ordinary price, and what was known along with it."""
    price: float
    day: date               # the US trading date it was seen on
    night: bool = False     # in the overnight session of that date
    moves: int = 0          # price changes in that session, up to MOVES
    held: int = 0           # what was held, at what cost
    basis: float | None = None
    bar: tuple[date, float] | None = None       # a past day and its close
    real: tuple[date, float] | None = None      # the last jump that passed as real
    ahead: datetime | None = None   # since when KIS is split and the price is not
    told: datetime | None = None


@dataclass
class _Jump:
    price: float
    since: datetime
    day: date               # the US trading date it came on
    ticks: int = 1
    wait: timedelta = WAIT_OTHER
    split: bool = False     # KIS's bars have shown it: not a real move
    asked: datetime | None = None
    told: datetime | None = None


@dataclass
class _Split:
    """One taken over from the balance, to be put into KIS's bars."""
    ratio: float
    day: date               # the first one on the new scale
    bar: tuple[date, float]     # the last day before it, as KIS had it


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


def _closer(value: float, to: float, than: float) -> bool:
    return abs(log(value / to)) < abs(log(value / than))


def _exact(ratio: float) -> float:
    """The split ratio a measured one stands for: 3.98 is 4, 0.1003 is 1/10."""
    size = max(ratio, 1 / ratio)
    for k in SPLIT_RATIOS:
        if _near(size, k, 0.02):
            return k if ratio > 1 else 1 / k
    return ratio


def _explains(ratio: float, moved: float, known: bool = False) -> bool:
    """Whether a split KIS shows is behind a price that moved by ``moved``.
    The stock can have risen or fallen by a good deal on top of it, and by
    any amount once the split is ``known`` and only its balance is late."""
    return (ratio > 1) == (moved > 1) and (known or _near(ratio, moved, SPLIT_AND_MOVE))


def _wait_for(ratio: float) -> timedelta:
    """How long a first move of this size may be a split KIS does not show."""
    size = max(ratio, 1 / ratio)
    # 3:2 is left out: it is also what a bad night of a leveraged ETF is
    if any(_near(size, k, SPLIT_TOLERANCE) for k in SPLIT_RATIOS if k >= 2):
        return WAIT_SPLIT
    return WAIT_OTHER


def _day(at: Any) -> date:
    return at.date() if hasattr(at, "date") else at


def _daily_frame(strategy: Any, symbol: str) -> Any:
    """The closed days the strategy calculates from, None without any."""
    frame = getattr(strategy, "_daily_bars", {}).get(symbol)
    if frame is None:
        frame = getattr(strategy, "get_dataframe", lambda _: None)(symbol)
    return frame if frame is not None and len(frame) and "close" in frame else None


def _past_day(frame: Any) -> tuple[date, float] | None:
    """A day to recognise the scale of the bars by: the last but one."""
    if frame is None or len(frame) < 2:
        return None
    return _day(frame.index[-2]), float(frame["close"].iloc[-2])


def _closes(frame: Any) -> list[tuple[date, float]]:
    if frame is None:
        return []
    return [(_day(at), float(close)) for at, close in frame["close"].items()]


def _scale_change(bar: tuple[date, float] | None, closes: Any) -> float | None:
    """By what the close of that day differs from the one noted: 4.0 after a
    4:1 split, None for no difference to speak of."""
    if bar is None:
        return None
    for at, close in closes:
        if at == bar[0] and close > 0:
            return None if _near(bar[1], close, JUMP - 1) else bar[1] / close
    return None


def bars_rescaled(strategy: Any, symbol: str, bars: list) -> float | None:
    """By what the broker's bars differ from the ones in memory: 4.0 after a
    4:1 split, None when they are on the same scale. Told by the oldest day
    both have: an adjustment that comes late leaves the newest alike."""
    known = _daily_frame(strategy, symbol)
    if known is None or len(known) < 2:
        return None
    ours = {_day(at): float(close) for at, close in known["close"].iloc[:-1].items()}
    for bar in sorted(bars, key=lambda b: b.timestamp):
        old, new = ours.get(bar.timestamp.date()), float(bar.close)
        if old and new > 0:
            return None if _near(old, new, 0.005) else old / new
    return None


def split_ratio_of(
    held: int, basis: float | None, quantity: int, average: float,
    moved: float | None = None,
) -> float | None:
    """By what a split changed a holding, None if something else did.

    A split changes the count and the average, not what was paid. The ratio
    is read off the average. After a merger that is not exact: 8 shares in a
    1:5 one leave 1, and whether its average carries the cost of the fraction
    is up to KIS. There the price, which ``moved`` by about the ratio, decides
    between the ratios that leave this count. More shares than the ratio
    gives were bought.
    """
    if held <= 0 or quantity <= 0 or quantity == held or average <= 0 or not basis:
        return None
    ratio = float(basis) / average
    if _near(ratio, 1, JUMP - 1) or (ratio > 1) != (quantity > held):
        return None
    if ratio > 1:
        return ratio if -1 < quantity - held * ratio < 0.02 * quantity else None
    fitting = [
        1 / k for k in (1 / ratio, *SPLIT_RATIOS)
        if quantity in (floor(held / k + 0.02), ceil(held / k - 0.02))
        and _near(ratio, 1 / k, 0.8)
    ]
    target = moved if moved and moved < 1 else ratio
    return min(fitting, key=lambda r: abs(log(r / target)), default=None)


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
        """seen: symbol -> _Seen, jumps: symbol -> _Jump, splits: symbol ->
        _Split, accepted: symbols whose next price passes whatever it is."""
        state = self.__dict__.get("_price_guard")
        if state is None:
            state = self.__dict__["_price_guard"] = {
                "seen": {}, "jumps": {}, "splits": {}, "accepted": {}, "saved": {},
            }
        return state

    def last_price_seen(self, symbol: str) -> float | None:
        seen = self._guard()["seen"].get(symbol)
        return seen.price if seen else None

    def price_is_held(self, symbol: str) -> bool:
        return symbol in self._guard()["jumps"]

    def forget_price(self, symbol: str) -> None:
        """The owner switched the symbol off: whatever its price is when it
        is switched on again is the price. Not while KIS shows a split:
        accepting the price would send the stop loss of the old cost basis."""
        guard = self._guard()
        jump, seen = guard["jumps"].get(symbol), guard["seen"].get(symbol)
        if (jump and jump.split) or (seen and seen.ahead):
            return
        for part in ("seen", "jumps", "saved"):
            guard[part].pop(symbol, None)
        guard["accepted"][symbol] = True
        self._show_hold(symbol, False)

    def _holding(self, strategy: Any, symbol: str) -> tuple[int, float | None]:
        held = int(getattr(strategy, "_positions", {}).get(symbol) or 0)
        if not held:
            return 0, None
        if hasattr(strategy, "_entry_prices"):
            basis = strategy._entry_prices.get(symbol)
            return held, float(basis) if basis else None
        # Heikin-Ashi keeps no cost. Count and average both from the account:
        # the strategy's own count follows minutes later.
        positions = getattr(self.dashboard, "positions", None)
        shown = positions.get(symbol) if isinstance(positions, dict) else None
        if shown is not None and shown.quantity and shown.avg_price:
            return int(shown.quantity), float(shown.avg_price)
        return held, None

    def export_price_guard(self) -> dict:
        guard, today = self._guard(), us_trading_date(datetime.now())

        def time(at: datetime | None) -> str | None:
            return at.isoformat(timespec="seconds") if at else None

        def dated(pair: tuple[date, float] | None) -> list | None:
            return [pair[0].isoformat(), pair[1]] if pair else None

        for symbol, seen in list(guard["seen"].items()):
            kept = guard["saved"].get(symbol)
            row = {
                "price": seen.price, "day": seen.day.isoformat(), "night": seen.night,
                "moves": seen.moves, "held": seen.held, "basis": seen.basis,
                "bar": dated(seen.bar), "real": dated(seen.real),
                "ahead": time(seen.ahead), "told": time(seen.told),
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
                    "price": j.price, "since": time(j.since),
                    "day": j.day.isoformat(), "told": time(j.told),
                    "wait": j.wait.total_seconds(), "split": j.split,
                }
                for symbol, j in list(guard["jumps"].items())
            },
            "splits": {
                symbol: [split.ratio, split.day.isoformat(), dated(split.bar)]
                for symbol, split in list(guard["splits"].items())
                if today - split.day < SPLIT_KEPT
            },
            "accepted": sorted(guard["accepted"]),
        }

    def restore_price_guard(self, saved: Any) -> None:
        if not isinstance(saved, dict):
            return
        guard = self._guard()

        def time(text: str | None) -> datetime | None:
            return datetime.fromisoformat(text) if text else None

        def dated(pair: list | None) -> tuple[date, float] | None:
            return (date.fromisoformat(pair[0]), float(pair[1])) if pair else None

        try:
            for symbol, s in (saved.get("seen") or {}).items():
                guard["seen"].setdefault(symbol, _Seen(
                    float(s["price"]), date.fromisoformat(s["day"]), bool(s["night"]),
                    int(s["moves"]), int(s["held"]), s["basis"], dated(s["bar"]),
                    dated(s["real"]), time(s["ahead"]), time(s["told"]),
                ))
            for symbol, j in (saved.get("jumps") or {}).items():
                guard["jumps"].setdefault(symbol, _Jump(
                    float(j["price"]), datetime.fromisoformat(j["since"]),
                    date.fromisoformat(j["day"]), wait=timedelta(seconds=j["wait"]),
                    split=bool(j["split"]), told=time(j["told"]),
                ))
            for symbol, (ratio, day, bar) in (saved.get("splits") or {}).items():
                guard["splits"].setdefault(symbol, _Split(
                    float(ratio), date.fromisoformat(day), dated(bar),   # type: ignore[arg-type]
                ))
            for symbol in saved.get("accepted") or []:
                guard["accepted"].setdefault(symbol, True)
        except (TypeError, ValueError, KeyError, AttributeError) as e:
            logger.warning(f"Price guard state not restored: {e!r}")

    # ---------- daily bars ----------

    def split_adjusted(self, symbol: str, bars: list) -> list:
        """KIS's bars with a split it has not put into them yet."""
        split = self._guard()["splits"].get(symbol)
        if split is None:
            return bars
        day, close = split.bar
        now = next((float(b.close) for b in bars if b.timestamp.date() == day), 0.0)
        if now <= 0 or not _closer(now, close, close / split.ratio):
            return bars         # too long ago, or adjusted by now
        by = type(bars[0].close)(str(split.ratio))
        return [
            replace(b, **{k: getattr(b, k) / by for k in ("open", "high", "low", "close")})
            if b.timestamp.date() < split.day else b
            for b in bars
        ]

    def _note_split(
        self, symbol: str, bars: list, seen: _Seen, ratio: float, day: date, price: float,
    ) -> None:
        """Remember a split KIS's bars do not have yet. Its first day is the
        one whose close is off by the ratio. Without one yet it is ``day``,
        when its first price came."""
        before = None
        for bar in sorted(bars, key=lambda b: b.timestamp):
            at, close = bar.timestamp.date(), float(bar.close)
            if before and (seen.bar is None or at > seen.bar[0]) and (
                _closer(before[1] / close, ratio, 1)
            ):
                day = at
                break
            before = (at, close)
        else:
            if before and _closer(before[1], price, seen.price):
                return          # KIS has done it already
            if before:
                day = max(day, before[0] + timedelta(days=1))
        if before:
            self._guard()["splits"][symbol] = _Split(ratio, day, before)

    # ---------- the price of a tick ----------

    async def price_is_plausible(
        self, strategy: Any, symbol: str, price: float, now: datetime | None = None,
    ) -> bool:
        """Whether the strategy may see this price."""
        guard, now = self._guard(), now or datetime.now()
        jumps, today, night = guard["jumps"], us_trading_date(now), _is_night(now)
        frame, holding = _daily_frame(strategy, symbol), self._holding(strategy, symbol)
        seen = guard["seen"].get(symbol)
        if seen is None and symbol not in guard["accepted"] and frame is not None:
            seen = _Seen(
                float(frame["close"].iloc[-1]), date.min,
                held=holding[0], basis=holding[1], bar=_past_day(frame),
            )
        if seen is None or seen.price <= 0 or _near(price, seen.price, JUMP - 1):
            if jumps.pop(symbol, None):
                logger.warning(f"[{symbol}] Price is back at {price:g}: that quote was wrong")
            guard["accepted"].pop(symbol, None)
            return await self._passed(symbol, seen, price, now, holding, frame)

        jump = jumps.get(symbol)
        if jump is None or (jump.price > seen.price) != (price > seen.price):
            jump = jumps[symbol] = _Jump(price, now, today)
            logger.warning(f"[{symbol}] Price jumped from {seen.price:g} to {price:g}: held")
        else:
            jump.price = price
            jump.ticks += 1

        # Trading in this session already: no split can do this, unless KIS
        # showed one before the price did
        trading = (
            (seen.day, seen.night) == (today, night) and seen.moves >= MOVES
            and seen.ahead is None
        )
        if trading and jump.ticks < CONFIRMING_TICKS:
            self._note_held(symbol, "다음 시세로 확인 중")
            return False

        # The longest any price since asks for: a split that then moves by
        # another 12% is still one
        jump.wait = max(jump.wait, _wait_for(price / seen.price))
        wait = jump.wait
        if jump.split:
            wait = WAIT_PRICE       # never for ever, whatever KIS says
        elif wait == WAIT_SPLIT and not holding[0]:
            wait = WAIT_FLAT

        if jump.asked is None or now - jump.asked >= ASK_AGAIN:
            jump.asked = now
            try:
                if await self._took_over_split(strategy, symbol, seen, price, jump, now):
                    return True
            except Exception as e:
                logger.warning(f"[{symbol}] Could not check for a split: {e!r}")

        if (trading and not jump.split) or now - jump.since >= wait:
            logger.warning(f"[{symbol}] {seen.price:g} → {price:g} is a real move: trading on")
            jumps.pop(symbol, None)
            self._show_hold(symbol, False)
            guard["seen"][symbol] = _Seen(
                price, today, night, MOVES, *holding, bar=_past_day(frame) or seen.bar,
                real=(today, seen.price / price),
            )
            return True

        self._note_held(symbol, "분할인지 확인할 때까지 매매 보류")
        self._show_hold(symbol, True)
        if jump.split or jump.wait > WAIT_OTHER:
            way_out = (
                "잔고에도 반영되면 새 기준으로 매매를 계속합니다." if jump.split else
                "실제 급등락이라면 Symbols에서 이 종목을 껐다가 다시 켜면 바로 매매를 "
                "재개합니다."
            )
            jump.told = await self._say_held(
                symbol, jump.told, now,
                f"시세: ${seen.price:,.2f} → ${price:,.2f}\n"
                f"KIS의 일봉과 잔고에 모두 반영될 때까지 이 종목은 손절을 포함해 "
                f"주문하지 않습니다.\n{way_out}",
            )
        return False

    async def _passed(
        self, symbol: str, seen: _Seen | None, price: float, now: datetime,
        holding: tuple[int, float | None], frame: Any,
    ) -> bool:
        """Note an ordinary price. False when KIS's balance or bars are split
        already and this is still the price from before."""
        all_seen, session = self._guard()["seen"], (us_trading_date(now), _is_night(now))
        self._show_hold(symbol, False)
        if seen is None:
            all_seen[symbol] = _Seen(price, *session, 0, *holding, bar=_past_day(frame))
            return True
        moves = seen.moves if (seen.day, seen.night) == session else 0
        moves = min(moves + (price != seen.price), MOVES)
        real = seen.real if seen.real and session[0] - seen.real[0] < SCALE_KEPT else None
        ratio = split_ratio_of(seen.held, seen.basis, holding[0], holding[1] or 0) or (
            _scale_change(seen.bar, _closes(frame))
        )
        if ratio and seen.bar and _closer(price, seen.bar[1] / ratio, seen.bar[1]):
            ratio = None    # the price did follow, by less than a jump (3:2, up 16%)
        since = seen.ahead or now
        if ratio and not (real and _explains(ratio, real[1])) and now - since < WAIT_PRICE:
            self._note_held(symbol, "KIS에는 분할됐고 시세는 아직이라 매매 보류")
            self._show_hold(symbol, True)
            told = await self._say_held(
                symbol, seen.told, now,
                f"KIS의 잔고나 일봉은 새 기준인데 시세(${price:,.2f})는 아직입니다.\n"
                f"시세가 따라올 때까지 이 종목은 손절을 포함해 주문하지 않습니다.",
            )
            all_seen[symbol] = replace(
                seen, price=price, day=session[0], night=session[1],
                moves=moves, ahead=since, told=told,
            )
            return False
        all_seen[symbol] = _Seen(
            price, *session, moves, *holding, bar=_past_day(frame) or seen.bar, real=real,
        )
        return True

    async def _say_held(
        self, symbol: str, told: datetime | None, now: datetime, text: str,
    ) -> datetime | None:
        """Tell Discord once a day. Returns when it was told last."""
        if not self.notifier or (told and now - told < timedelta(hours=24)):
            return told
        try:
            sent = await self.notifier.send(
                f"⚠️ **[{symbol}] 주식 분할(병합)로 보입니다**\n```\n{text}\n```",
            )
        except Exception as e:
            logger.warning(f"[{symbol}] Hold not announced: {e!r}")
            return told
        return told if sent is False else now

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
        jump: _Jump, now: datetime,
    ) -> bool:
        """Move the strategy to the new scale if KIS shows a split. True when
        everything it knows about the symbol is on that scale."""
        market = strategy.market_for(symbol)
        last, moved = seen.price, seen.price / price

        await asyncio.sleep(0.5)
        bars = settled_bars(await self.broker.get_historical_bars(
            symbol=symbol, market=market, days=strategy.history_window + 1,
        ))
        if not bars:
            raise ValueError("no daily bars")
        # On the scale the noted day is on, if a split before this one is
        # not in them yet
        bars = self.split_adjusted(symbol, bars)
        by_bars = _scale_change(
            seen.bar, [(b.timestamp.date(), float(b.close)) for b in bars],
        )
        if by_bars and not _explains(by_bars, moved, jump.split):
            by_bars = None
        jump.split = jump.split or by_bars is not None

        held, basis = self._holding(strategy, symbol)
        position = by_count = None
        if held > 0:
            await asyncio.sleep(0.5)
            position = next((
                p for p in await self.broker.get_positions(market) if p.symbol == symbol
            ), None)
            if position is None:
                return False
            quantity, average = position.quantity, float(position.avg_entry_price)
            # Compared with the holding at the last ordinary price. Ours can
            # be on the new scale already, or have changed since by a fill.
            if seen.held:
                before = (seen.held, seen.basis)
            else:
                before = (held, basis)
            for was in (before, (held, basis)):
                ratio = split_ratio_of(*was, quantity, average, moved)
                if ratio and _explains(ratio, moved, jump.split):
                    by_count, before = ratio, was
                    break
            if by_count is None:
                if not by_bars:
                    return False
                # Traded by hand as well, or a merger's rest paid out: which
                # scale is the balance nearer to?
                was_held, was_basis = before
                if not seen.held:
                    changed = True      # bought since, at the new price
                elif was_basis and average > 0:
                    changed = _closer(average, was_basis / by_bars, was_basis)
                else:
                    changed = _closer(quantity, was_held * by_bars, was_held)
                if not changed and now - jump.since < WAIT_BALANCE:
                    logger.info(f"[{symbol}] The bars are split, the balance is not yet: waiting")
                    return False
            held, basis = before
        elif not by_bars:
            return False

        # A hot reload can have replaced the strategy while KIS answered
        running: Any = getattr(
            getattr(self, "strategy_engine", None), "get_strategies", list,
        )()
        if isinstance(running, list) and running and all(s is not strategy for s in running):
            return False

        ratio = _exact(by_bars or by_count or moved)
        if by_bars:
            self._guard()["splits"].pop(symbol, None)
        else:
            self._note_split(symbol, bars, seen, ratio, jump.day, price)
        strategy.initialize({symbol: self.split_adjusted(symbol, bars)})
        what = reconcile_with_broker(strategy, symbol, position) if position else None
        logger.warning(f"[{symbol}] Split taken over: {last:g} → {price:g}; {what}")

        # Everything is on the new scale now, and nothing below may undo that
        # by failing: the next look would find nothing left to explain the jump
        self._guard()["jumps"].pop(symbol, None)
        self._guard()["seen"][symbol] = _Seen(
            price, us_trading_date(now), _is_night(now),
            held=position.quantity if position else 0,
            basis=float(position.avg_entry_price) if position else None,
            bar=_past_day(_daily_frame(strategy, symbol)),
        )
        self._show_hold(symbol, False)
        try:
            await self._after_fill(strategy, symbol)  # type: ignore[attr-defined]
            # Before the stored prices: a stop in between would divide them again
            await self.save_runtime_state()  # type: ignore[attr-defined]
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
