"""Rule-based daily briefing, sent to Discord once a day.

Everything in it is already recorded somewhere: fills and realized PnL
(fills table), account value (equity snapshots, net of deposits and
withdrawals), why signals did not become orders (the activity feed),
repeated failure alerts (the notifier's throttle), and how close each
position is to its next rung (the dashboard positions and their plans).
This module only gathers and formats them; no model is involved, so the
numbers are exact and the format is the same every day.

``collect_briefing`` reads, ``format_briefing`` writes the message, and
the bot's ``_briefing_loop`` sends it at ``RUN_AT`` (after the US
after-hours session closes at 07:00 KST and before retention at 07:30).
"""

from __future__ import annotations

from collections import Counter
from dataclasses import dataclass, field
from datetime import datetime, time, timedelta
from decimal import Decimal
from typing import Any, NamedTuple

from src.analytics.cash_flows import date_flows_by_equity
from src.core import decisions
from src.core.types import OrderSide
from src.strategy.plan import position_plan

RUN_AT = time(7, 10)
WINDOW = timedelta(hours=24)

# Watch list thresholds
NEAR_STOP_PCT = 5.0      # price within 5% above the stop price
NEAR_RSI_POINTS = 3.0    # RSI within 3 points of the next rung

# Discord embed descriptions hold 4096 characters; leave room for the frame
MAX_LEN = 3800
MAX_FILL_LINES = 12
MAX_GROUP_LINES = 6

_REASON_LABEL = {
    "stop_loss": "손절",
    "take_profit": "익절",
}
# Notifier throttle key kinds / sides -> how the other alerts word them
_ALERT_KIND = {
    "order_failed": "주문 실패",
    "data_fetch": "데이터 조회 실패",
    "account_error": "계좌 오류",
}
_SIDE = {"buy": "매수", "sell": "매도"}


class NearRung(NamedTuple):
    symbol: str
    rsi: float
    target: float                   # the RSI that fires the rung
    at: float | None = None         # the price that would be today
    price: float | None = None      # the price now


@dataclass
class Briefing:
    start: datetime
    end: datetime
    fills: list[Any] = field(default_factory=list)
    equity_start: float | None = None
    equity_end: float | None = None
    net_flows: float = 0.0
    # (outcome, detail) -> count, for blocked / rejected entries
    held_back: Counter = field(default_factory=Counter)
    # "kind symbol side" -> times seen in the window
    repeated_alerts: Counter = field(default_factory=Counter)
    # (symbol, percent above the stop, stop price)
    near_stop: list[tuple[str, float, float]] = field(default_factory=list)
    near_buy: list[NearRung] = field(default_factory=list)
    near_sell: list[NearRung] = field(default_factory=list)
    equity_snapshots: int = 0

    @property
    def is_empty(self) -> bool:
        """Nothing traded and the account was not even valued: a weekend
        or holiday window, which is not worth a message."""
        return not self.fills and self.equity_snapshots == 0


def _parse_time(value: Any) -> datetime | None:
    if isinstance(value, datetime):
        return value
    try:
        return datetime.fromisoformat(str(value))
    except ValueError:
        return None


def _in(start: datetime, end: datetime, value: Any) -> bool:
    ts = _parse_time(value)
    return ts is not None and start <= ts <= end


async def collect_briefing(
    storage: Any,
    dashboard: Any,
    notifier: Any = None,
    now: datetime | None = None,
) -> Briefing:
    end = now or datetime.now()
    start = end - WINDOW
    b = Briefing(start=start, end=end)

    if storage is not None:
        b.fills = await storage.get_fills(start, end)

        # Further back than the window, to see when a deposit's money arrived
        history = await storage.get_equity_history(days=9)
        # (a balance the broker answered with zero is not a value)
        history = [p for p in history if float(p.get("total_usd") or 0) > 0]
        window = [p for p in history if _in(start, end, p.get("timestamp"))]
        b.equity_snapshots = len(window)
        if window:
            # From where the last briefing left off: the first snapshot after
            # a weekend is already past Monday's gap, which no briefing told
            before = [
                p for p in history
                if (at := _parse_time(p.get("timestamp"))) is not None and at < start
            ]
            window = before[-1:] + window
            b.equity_start = float(window[0]["total_usd"])
            b.equity_end = float(window[-1]["total_usd"])
            first_ts = _parse_time(window[0]["timestamp"])
            last_ts = _parse_time(window[-1]["timestamp"])
            # Deposits/withdrawals between the two snapshots are not P&L
            flows = date_flows_by_equity(history, await storage.get_cash_flows())
            b.net_flows = sum(
                f["amount_usd"] for f in flows
                if f.get("flow_type") != "initial"
                and first_ts is not None and last_ts is not None
                and _in(first_ts, last_ts, f.get("timestamp"))
                # one that landed with the first snapshot is in its value
                and _parse_time(f.get("timestamp")) != first_ts
            )

    for entry in decisions.export():
        if entry.get("outcome") == decisions.ORDER:
            continue
        if _in(start, end, entry.get("time")):
            b.held_back[(entry["outcome"], entry.get("detail", ""))] += 1

    throttle = getattr(notifier, "_throttle", None)
    if isinstance(throttle, dict):
        for key, state in throttle.items():
            seen = state.get("last_seen")
            if not _in(start, end, seen) or key[0] == "low_cash":
                continue        # the last one is no failure
            kind = _ALERT_KIND.get(str(key[0]), str(key[0]))
            parts = [str(k) for k in key[1:] if k and not str(k).startswith("code:")]
            # order_failed keys are (kind, symbol, side, signature);
            # data_fetch (kind, symbol, signature); account_error (kind, sig)
            if key[0] == "order_failed" and len(key) >= 3:
                parts = [str(key[1]), _SIDE.get(str(key[2]), str(key[2]))]
            elif key[0] == "data_fetch" and len(key) >= 2:
                parts = [str(key[1])]
            elif key[0] == "account_error":
                parts = []
            name = " ".join([kind, *parts])
            # The sent alert plus the repeats held back after it
            b.repeated_alerts[name] += 1 + int(state.get("suppressed", 0))

    if dashboard is not None:
        try:
            dashboard.apply_position_plans()
        except Exception:
            pass
        for symbol, pos in sorted(getattr(dashboard, "positions", {}).items()):
            price = float(getattr(pos, "current_price", 0) or 0)
            stop = getattr(pos, "stop_price", None)
            if stop and price > 0:
                gap = (price / stop - 1) * 100
                if gap <= NEAR_STOP_PCT:
                    b.near_stop.append((symbol, gap, float(stop)))
            rsi = getattr(pos, "rsi", None)
            if rsi is None:
                continue
            buy_rsi = getattr(pos, "next_buy_rsi", None)
            if buy_rsi is not None and 0 <= rsi - buy_rsi <= NEAR_RSI_POINTS:
                b.near_buy.append(NearRung(
                    symbol, rsi, buy_rsi, getattr(pos, "next_buy_price", None), price,
                ))
            sell_rsi = getattr(pos, "next_sell_rsi", None)
            if sell_rsi is not None and 0 <= sell_rsi - rsi <= NEAR_RSI_POINTS:
                b.near_sell.append(NearRung(
                    symbol, rsi, sell_rsi, getattr(pos, "next_sell_price", None), price,
                ))
        b.near_buy += _near_first_buy(dashboard)

    return b


def _near_first_buy(dashboard: Any) -> list[NearRung]:
    """Symbols on the list but not held, about to reach their first rung."""
    params_of = {
        symbol: getattr(strategy, "params", None) or {}
        for strategy in getattr(dashboard, "strategy_instances", None) or []
        if hasattr(strategy, "get_rsi_base")        # one that buys on an RSI
        for symbol in getattr(strategy, "symbols", [])
    }
    held = getattr(dashboard, "positions", {})
    near = []
    for symbol, params in sorted(params_of.items()):
        rsi = getattr(dashboard, "rsi_values", {}).get(symbol)
        if symbol in held or rsi is None:
            continue
        target = position_plan(params, 0, 0, 0, 0)["next_buy_rsi"]
        if target is None or not 0 <= rsi - target <= NEAR_RSI_POINTS:
            continue
        price = (getattr(dashboard, "rsi_prices", {}).get(symbol) or {}).get("price")
        near.append(NearRung(
            symbol, rsi, target, dashboard.price_at_rsi(symbol, target),
            float(price) if price else None,
        ))
    return near


def _rung_line(near: NearRung, side: str) -> str:
    if near.at is None or not near.price:
        return f"{near.symbol:<6} RSI {near.rsi:.1f} → 다음 {side} {near.target:g}"
    where = "이하" if side == "매수" else "이상"
    return (
        f"{near.symbol:<6} {_usd(near.at)} {where}면 {side} "
        f"({(near.at / near.price - 1) * 100:+.1f}%, RSI {near.target:g})"
    )


def _usd(value: float | Decimal, signed: bool = False) -> str:
    v = float(value)
    if signed:
        return f"{'+' if v >= 0 else '-'}${abs(v):,.2f}"
    return f"${v:,.2f}"


def _fill_line(fill: Any) -> str:
    side = "매수" if fill.side == OrderSide.BUY else "매도"
    reason = _REASON_LABEL.get(str(fill.reason or ""), "")
    label = f"{side}({reason})" if reason else side
    line = (
        f"{fill.timestamp:%H:%M} {fill.symbol:<6} {label} "
        f"{fill.quantity}주 @ {_usd(fill.price)}"
    )
    if fill.side == OrderSide.SELL and fill.pnl is not None:
        line += f"  {_usd(fill.pnl, signed=True)}"
    return line


def format_briefing(b: Briefing) -> str:
    lines = [f"**📋 일일 브리핑 ({b.start:%m/%d %H:%M} ~ {b.end:%m/%d %H:%M})**"]

    # Account
    if b.equity_start is not None and b.equity_end is not None:
        change = b.equity_end - b.equity_start - b.net_flows
        pct = change / b.equity_start * 100 if b.equity_start else 0.0
        account = (
            f"자산   : {_usd(b.equity_start)} → {_usd(b.equity_end)}\n"
            f"변화   : {_usd(change, signed=True)} ({pct:+.2f}%)"
        )
        if b.net_flows:
            account += f"\n입출금 : {_usd(b.net_flows, signed=True)} (변화에서 제외)"
        lines.append(f"```\n{account}\n```")

    # Fills
    buys = [f for f in b.fills if f.side == OrderSide.BUY]
    sells = [f for f in b.fills if f.side == OrderSide.SELL]
    realized = sum((f.pnl for f in sells if f.pnl is not None), Decimal("0"))
    stops = sum(1 for f in sells if f.reason == "stop_loss")
    head = f"**체결** 매수 {len(buys)} · 매도 {len(sells)}"
    if stops:
        head += f" (손절 {stops})"
    if sells:
        head += f" · 실현손익 {_usd(realized, signed=True)}"
    lines.append(head)
    if b.fills:
        shown = [_fill_line(f) for f in b.fills[:MAX_FILL_LINES]]
        if len(b.fills) > MAX_FILL_LINES:
            shown.append(f"… 외 {len(b.fills) - MAX_FILL_LINES}건")
        lines.append("```\n" + "\n".join(shown) + "\n```")
    else:
        lines.append("체결 없음")

    # Signals held back
    if b.held_back:
        lines.append("**보류·거절된 신호**")
        top = b.held_back.most_common(MAX_GROUP_LINES)
        body = [
            f"{'거절' if outcome == decisions.REJECTED else '보류'} {n}회 · {detail}"
            for (outcome, detail), n in top
        ]
        if len(b.held_back) > MAX_GROUP_LINES:
            body.append(f"… 외 {len(b.held_back) - MAX_GROUP_LINES}종류")
        lines.append("```\n" + "\n".join(body) + "\n```")

    # Repeated failure alerts
    if b.repeated_alerts:
        lines.append("**반복된 오류 알림**")
        body = [
            f"{name} ×{n}" for name, n in b.repeated_alerts.most_common(MAX_GROUP_LINES)
        ]
        lines.append("```\n" + "\n".join(body) + "\n```")

    # Watch list
    watch = (
        [
            f"{s:<6} {_usd(stop)}에 손절 ({gap:.1f}% 남음)" if gap >= 0
            else f"{s:<6} 손절선 {_usd(stop)} 아래 {-gap:.1f}%"
            for s, gap, stop in b.near_stop
        ]
        + [_rung_line(n, "매수") for n in b.near_buy]
        + [_rung_line(n, "매도") for n in b.near_sell]
    )
    if watch:
        lines.append("**오늘 볼 종목**")
        lines.append("```\n" + "\n".join(watch[:MAX_GROUP_LINES * 2]) + "\n```")

    message = "\n".join(lines)
    if len(message) > MAX_LEN:
        message = message[:MAX_LEN].rsplit("\n", 1)[0] + "\n…"
        if message.count("```") % 2:
            message += "\n```"
    return message
