"""The account against the S&P 500 over the same days.

The account side is the deposit-neutral return index the Performance page
already uses; the market side is SPY with its dividends reinvested (Yahoo's
adjusted close). Both are read at the close of US sessions: a Korean calendar
day ends in the middle of one, and comparing it with that session's close
would set the account against a day it had not finished.
"""

import asyncio
import logging
import time
from bisect import bisect_right
from collections.abc import Iterable
from datetime import date, datetime, timedelta
from typing import Any

import pandas as pd
import yfinance as yf

logger = logging.getLogger(__name__)

SYMBOL = "SPY"
TTL = 6 * 3600.0
RETRY = 300.0
FETCH_TIMEOUT = 15.0
# The US close is 05:00 or 06:00 in Korea; what comes later is the next day's
US_DAY_ENDS = timedelta(hours=6, minutes=30)

# first day asked for -> (when, closes)
_cache: dict[date, tuple[float, dict[date, float]]] = {}
_fetching: dict[tuple[int, date], asyncio.Task] = {}


def _fetch(start: date) -> dict[date, float]:
    df = yf.download(
        SYMBOL, start=(start - timedelta(days=7)).isoformat(),
        progress=False, auto_adjust=True,
    )
    if df.empty:
        return {}
    close = df["Close"]
    if isinstance(close, pd.DataFrame):
        close = close.iloc[:, 0]
    return {day.date(): float(v) for day, v in close.dropna().items()}


async def _refresh(start: date) -> dict[date, float]:
    try:
        closes = await asyncio.wait_for(
            asyncio.to_thread(_fetch, start), timeout=FETCH_TIMEOUT,
        )
    except Exception as e:
        logger.warning(f"{SYMBOL} fetch failed: {e!r}")
        closes = {}
    old = _cache.get(start)
    if not closes and old is not None and old[1]:
        # Yesterday's answer beats none; asked again in a few minutes
        _cache[start] = (time.monotonic() - TTL + RETRY, old[1])
    else:
        _cache.clear()
        _cache[start] = (time.monotonic(), closes)
    return _cache[start][1]


async def benchmark_closes(start: date) -> dict[date, float]:
    """SPY closes from a week before ``start``. Empty when Yahoo has none."""
    cached = _cache.get(start)
    if cached and time.monotonic() - cached[0] < (TTL if cached[1] else RETRY):
        return cached[1]
    key = (id(asyncio.get_running_loop()), start)
    task = _fetching.get(key)
    if task is None or task.done():
        _fetching.clear()
        task = _fetching[key] = asyncio.create_task(_refresh(start))
    return await asyncio.shield(task)


def index_by_us_day(series: Iterable[dict[str, Any]]) -> dict[date, float]:
    """The return index as each US day ended, from the flow-adjusted series
    (naive Korean timestamps, oldest first)."""
    days: dict[date, float] = {}
    for point in series:
        value = point.get("twr_index")
        stamp = point.get("timestamp")
        if not value or value <= 0 or stamp is None:
            continue
        at = stamp if isinstance(stamp, datetime) else datetime.fromisoformat(str(stamp))
        days[(at.replace(tzinfo=None) - US_DAY_ENDS).date()] = float(value)
    return days


def _months_back(day: date, months: int) -> date:
    return (pd.Timestamp(day) - pd.DateOffset(months=months)).date()


def compare(
    account: dict[date, float], market: dict[date, float],
) -> list[dict[str, Any]]:
    """Both returns over the last month, three months, year to date and the
    whole record, in percent. A period the record does not cover is left out."""
    if len(account) < 2 or not market:
        return []
    ours, theirs = sorted(account), sorted(market)
    end = min(ours[-1], theirs[-1])

    def at(days: list[date], values: dict[date, float], day: date) -> float | None:
        i = bisect_right(days, day)
        return values[days[i - 1]] if i else None

    rows = []
    for label, start in (
        ("1 month", _months_back(end, 1)), ("3 months", _months_back(end, 3)),
        ("This year", date(end.year - 1, 12, 31)), ("All", ours[0]),
    ):
        if start < ours[0] or start >= end:
            continue
        a0, a1 = at(ours, account, start), at(ours, account, end)
        m0, m1 = at(theirs, market, start), at(theirs, market, end)
        if not (a0 and a1 and m0 and m1):
            continue
        mine, spy = (a1 / a0 - 1) * 100, (m1 / m0 - 1) * 100
        rows.append({
            "label": label, "from": start.isoformat(), "to": end.isoformat(),
            "account": mine, "market": spy, "diff": mine - spy,
        })
    return rows
