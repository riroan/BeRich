"""해외주식 양도소득세 개산.

국내주식(KRX)은 일반투자자 비과세라 과세 대상에서 뺀다. 매도 금액은 매도
결제일 환율로, 취득가액은 매수 결제일 환율(종목별 이동평균)로 원화 환산해
차익을 구한다. 주가가 그대로여도 환율이 오르면 차익이 생긴다. 결제일이 속한
해로 손익통산하고 기본공제 250만원을 뺀 뒤 22%(양도소득세 20% + 지방소득세 2%).

미국 결제는 매매일 다음 거래일(T+1)이라, 12월 마지막 거래일 매도는 다음 해
소득이다. 수수료는 기록하지 않으므로 반영하지 않는다(실제 세금은 조금 적다).

환율은 yfinance의 `KRW=X`(일별 USD/KRW)를 쓴다. 계산 자체는 순수 함수로
두고 환율 조회만 분리해서, 세금 로직은 네트워크 없이 테스트된다.
"""

import asyncio
import logging
import time
from bisect import bisect_right
from dataclasses import dataclass
from datetime import date, datetime, timedelta
from functools import lru_cache

import pandas as pd
import yfinance as yf

from src.utils.scheduler import is_us_market_holiday

logger = logging.getLogger(__name__)

TAX_RATE = 0.22
DEDUCTION_KRW = 2_500_000

# A good answer is kept for half a day; a failed one is not retried for a few
# minutes. No page waits long for it (see ``wait`` below).
RATES_TTL = 12 * 3600.0
RATES_RETRY = 300.0
FETCH_TIMEOUT = 15.0
_rates_cache: dict[tuple[int, int], tuple[float, dict]] = {}
# The fetch under way, by event loop and years: pages share it
_refreshing: dict[tuple[int, tuple[int, int]], asyncio.Task] = {}


def _fill_date(timestamp) -> date | None:
    """Date of a fill timestamp (isoformat str or datetime)."""
    if isinstance(timestamp, str):
        try:
            timestamp = datetime.fromisoformat(timestamp.replace("Z", "+00:00"))
        except ValueError:
            return None
    if not isinstance(timestamp, datetime):
        return None
    return timestamp.date()


def _fetch_usdkrw(start_year: int, end_year: int) -> dict[date, float]:
    """Daily USD/KRW, carried onto every calendar day in the range.

    Not cached here: usdkrw_rates() keeps the answer for RATES_TTL. A cache
    without an end on this function kept January's rate until a restart.
    """
    df = yf.download(
        "KRW=X",
        start=f"{start_year}-01-01",
        end=f"{end_year + 1}-01-01",
        progress=False,
        auto_adjust=True,
    )
    if df.empty:
        return {}

    close = df["Close"]
    if isinstance(close, pd.DataFrame):
        close = close.iloc[:, 0]

    # FX has no weekend or holiday quote but a fill can land on one, so carry
    # the previous session's rate onto every calendar day. Backfill covers a
    # range that opens before the first available quote.
    days = pd.date_range(f"{start_year}-01-01", f"{end_year}-12-31", freq="D")
    close = close.reindex(close.index.union(days)).ffill().bfill().reindex(days)
    return {d.date(): float(v) for d, v in close.items()}


async def _refresh_rates(span: tuple[int, int]) -> dict:
    """Ask Yahoo and keep the answer; a failed ask keeps the rates we had."""
    try:
        rates = await asyncio.wait_for(
            asyncio.to_thread(_fetch_usdkrw, *span),
            timeout=FETCH_TIMEOUT,
        )
    except Exception as e:
        logger.warning(f"USD/KRW fetch failed: {e!r}")
        rates = {}
    old = _rates_cache.get(span)
    now = time.monotonic()
    if rates:
        _rates_cache[span] = (now, rates)
    elif old is not None and old[1]:
        # Good for another RATES_RETRY, then asked for again
        _rates_cache[span] = (now - RATES_TTL + RATES_RETRY, old[1])
    else:
        _rates_cache[span] = (now, {})
    return _rates_cache[span][1]


async def usdkrw_rates(
    fills: list[dict], wait: float | None = None,
) -> dict[date, float] | None:
    """USD/KRW covering every year the fills touch.

    Returns an empty dict when the fetch fails — callers render "no rate"
    rather than a tax figure computed off a guessed rate. An answer past its
    time is given at once while a new one is fetched behind it. With nothing
    to give yet, ``wait`` is how long to hold the caller up (default: until
    the fetch is over); None means the answer is still on its way.
    """
    years = {datetime.now().year}
    for fill in fills:
        filled_on = _fill_date(fill.get("timestamp"))
        if filled_on:
            years.add(filled_on.year)

    span = (min(years), max(years))
    cached = _rates_cache.get(span)
    if cached is not None:
        age = time.monotonic() - cached[0]
        if age < (RATES_TTL if cached[1] else RATES_RETRY):
            return cached[1]

    loop = asyncio.get_running_loop()
    task = _refreshing.get((id(loop), span))
    if task is None or task.done():
        task = loop.create_task(_refresh_rates(span))
        _refreshing.clear()
        _refreshing[(id(loop), span)] = task
    if cached is not None and cached[1]:
        return cached[1]
    done, _ = await asyncio.wait({task}, timeout=wait)
    return task.result() if done else None


def settlement_date(timestamp) -> date | None:
    """When a US trade of this KST time settles: the next US session after
    the one it belongs to. Up to the after-hours close at 07:00 KST that is
    still the previous day's."""
    if isinstance(timestamp, str):
        try:
            timestamp = datetime.fromisoformat(timestamp.replace("Z", "+00:00"))
        except ValueError:
            return None
    if not isinstance(timestamp, datetime):
        return None
    return _session_after(
        timestamp.date() - timedelta(days=1 if timestamp.hour < 7 else 0)
    )


@lru_cache(maxsize=4096)
def _session_after(traded: date) -> date:
    day = traded + timedelta(days=1)
    for _ in range(10):
        if day.weekday() < 5 and not is_us_market_holiday(day):
            break
        day += timedelta(days=1)
    return day


@dataclass
class _Sale:
    year: int
    usd: float      # P&L in dollars, as the trades list shows it
    krw: float      # gain as the tax sees it
    rate: float     # of the day the sale settled


def _taxed_sales(fills: list[dict], rates: dict[date, float]) -> list[_Sale]:
    """Every overseas sale with its gain in KRW.

    The bot books P&L on the average cost, so the cost is brought back to
    KRW at the average rate the shares were bought at. Shares bought before
    the records begin have no such rate; theirs is taken from the sale.
    """
    days = sorted(rates)

    def rate_on(day: date) -> float:
        """The day's rate, or the last known one before it (a settlement
        still ahead)."""
        if (rate := rates.get(day)) is not None:
            return rate
        at = bisect_right(days, day)
        return rates[days[at - 1] if at else days[0]]

    # symbol -> what the shares still held cost, [USD, KRW]. Not their
    # number: that changes with a split, what was paid does not.
    bought: dict[str, list[float]] = {}
    sales = []
    for fill in sorted(fills, key=lambda f: str(f.get("timestamp"))):
        if (fill.get("market") or "").lower() == "krx":
            continue
        settles = settlement_date(fill.get("timestamp"))
        if settles is None:
            continue
        rate = rate_on(settles)
        shares = float(fill.get("quantity") or 0)
        amount = shares * float(fill.get("price") or 0)
        pool = bought.setdefault(str(fill.get("symbol")), [0.0, 0.0])
        if str(fill.get("side", "")).lower() == "buy":
            pool[0] += amount
            pool[1] += amount * rate
            continue
        if (pnl := fill.get("pnl")) is None:
            continue
        pnl = float(pnl)
        cost = amount - pnl
        if cost > 0 and pool[0] > 0:
            gain = amount * rate - cost * (pool[1] / pool[0])
        else:
            gain = pnl * rate
        sales.append(_Sale(settles.year, pnl, gain, rate))
        spent = max(cost, 0.0)
        kept = 1 - spent / pool[0] if pool[0] > spent else 0.0
        pool[:] = [v * kept for v in pool]
    return sales


def last_day_to_sell(now: datetime) -> date | None:
    """In December, the last US session whose sales still settle this year,
    until it is over. A sale on the 31st is already next year's income."""
    if now.month != 12:
        return None
    day = date(now.year, 12, 31)
    while day.weekday() > 4 or is_us_market_holiday(day) or (
        _session_after(day).year > now.year
    ):
        day -= timedelta(days=1)
    # Sold now, until the after-hours close at 07:00 KST of the next day
    today = now.date() - timedelta(days=1 if now.hour < 7 else 0)
    return day if today <= day else None


def capital_gains_tax(
    fills: list[dict], year: int, rates: dict[date, float]
) -> dict:
    """Estimate one calendar year's overseas capital-gains tax, in KRW.

    Losses net against gains (손익통산). A year that nets out below the
    deduction owes nothing, and `deduction_left` is how much more gain fits
    under it — the number that decides year-end 익절 timing. Every amount is
    None when `rates` is empty, meaning the FX lookup failed.
    """
    if not rates:
        return {
            "year": year,
            "realized_pnl": None,
            "realized_pnl_usd": None,
            "fx_rate": None,
            "deduction_left": None,
            "deduction_left_usd": None,
            "taxable": None,
            "tax": None,
            "tax_usd": None,
        }

    sales = [sale for sale in _taxed_sales(fills, rates) if sale.year == year]
    realized = sum(sale.krw for sale in sales)
    realized_usd = sum(sale.usd for sale in sales)
    # gains and losses alike, for the average rate
    turned_usd = sum(abs(sale.usd) for sale in sales)
    turned_krw = sum(abs(sale.usd) * sale.rate for sale in sales)

    taxable = max(realized - DEDUCTION_KRW, 0.0)
    # A losing year does not grow the allowance — the deduction is a fixed
    # annual cap with no carry-over, so only gains consume it.
    used = min(max(realized, 0.0), DEDUCTION_KRW)
    deduction_left = DEDUCTION_KRW - used

    # The rate applied, weighted by each fill's size, whichever way it went.
    # Dividing the net amounts instead gave no average once gains met losses:
    # +$5,000 at 1300 and -$4,900 at 1400 came to a rate of -3,600. A year
    # with no fills takes its closing rate. Only the USD display needs this;
    # the tax itself is settled in KRW.
    in_year = [rates[d] for d in sorted(rates) if d.year == year]
    fx_rate = (
        turned_krw / turned_usd if turned_usd
        else (in_year[-1] if in_year else rates[max(rates)])
    )

    return {
        "year": year,
        "realized_pnl": realized,
        "realized_pnl_usd": realized_usd,
        "fx_rate": fx_rate,
        "deduction_left": deduction_left,
        "deduction_left_usd": deduction_left / fx_rate,
        "taxable": taxable,
        "tax": taxable * TAX_RATE,
        "tax_usd": taxable * TAX_RATE / fx_rate,
    }


def capital_gains_tax_by_year(
    fills: list[dict], rates: dict[date, float]
) -> list[dict]:
    """Every year that has a taxable fill, newest first.

    The current year is always included so a fresh account still shows its
    untouched deduction rather than an empty table.
    """
    years = {datetime.now().year}
    if rates:
        years.update(sale.year for sale in _taxed_sales(fills, rates))
    else:
        for fill in fills:
            if (fill.get("market") or "").lower() == "krx" or fill.get("pnl") is None:
                continue
            if (settles := settlement_date(fill.get("timestamp"))) is not None:
                years.add(settles.year)
    return [capital_gains_tax(fills, year, rates) for year in sorted(years, reverse=True)]
