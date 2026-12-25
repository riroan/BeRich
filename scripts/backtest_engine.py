#!/usr/bin/env python3
"""Backtest engine — the strategy-agnostic half of a simulation.

Mirrors the live architecture (src/strategy/base.py + the order manager):

    live                          backtest
    ─────────────────────────     ────────────────────────────────
    BaseStrategy                  BacktestStrategy
      .initialize(bars)             .prepare(df)
      .calculate_signal()           .decide(date, row)
      .on_fill(fill)                .on_fill(signal, ...)
      Signal(strength=portion)      BacktestSignal(portion=...)
    OrderManager                  run_simulation()
      sizing / fills / logs         sizing / fills / trade records

A strategy decides *what* to do with the position; the engine owns the
money. `decide()` is a generator so a bar can produce several actions in
order — the engine applies each one before resuming it, which is why the
strategy sees the position its previous action produced (the live loop
gets the same thing from get_position()).
"""

import asyncio
import sys
from abc import ABC, abstractmethod
from dataclasses import dataclass
from datetime import datetime, timedelta
from decimal import Decimal
from pathlib import Path
from typing import TYPE_CHECKING, Iterator, Optional

import pandas as pd
import yfinance as yf

sys.path.insert(0, str(Path(__file__).parent.parent))

from src.core.types import Market

if TYPE_CHECKING:
    from src.data.storage import Storage

# Calendar days of history loaded BEFORE the requested start, so indicators
# are converged on the first tradable bar. The live RSI runs on its last 100
# daily bars (RSIMeanReversionStrategy.history_window); 200 calendar days is
# ~138 trading days, which covers that with room for holidays.
WARMUP_DAYS = 200


@dataclass
class Trade:
    """Trade record"""
    symbol: str
    buy_date: datetime
    buy_price: float
    buy_stage: int
    portion: float
    shares: int
    sell_date: datetime = None
    sell_price: float = None
    sell_reason: str = None
    pnl_pct: float = None


@dataclass
class Position:
    """The engine's live position. A strategy reads it, never writes it."""
    shares: int = 0
    cost: float = 0.0
    # When the current position was last added to, and at what stage. Trade
    # records carry these as the entry side, so they are engine facts rather
    # than strategy state.
    entry_date: datetime = None
    entry_stage: int = 0

    @property
    def avg_price(self) -> float:
        return self.cost / self.shares if self.shares else 0.0

    def pnl_pct(self, price: float) -> float:
        avg = self.avg_price
        return (price - avg) / avg * 100 if avg else 0.0


@dataclass
class BacktestSignal:
    """One action for the current bar — the backtest twin of Signal."""
    side: str                       # "buy" | "sell"
    portion: float                  # of remaining weight room / of holdings
    reason: str
    stage: int = 0
    # A PnL-ladder exit spends its rung even when the portion rounds down to
    # zero shares, so the trade is still recorded; a staged sell is not.
    # Preserved from the original loop rather than normalized.
    record_empty_fill: bool = False
    # Fill price before costs. None = the bar's close. An intraday exit
    # fills at its trigger price (or the open, on a gap through it); a
    # strategy that acts on the next session's first tick fills at the open.
    price: float | None = None


class BacktestStrategy(ABC):
    """Bar-by-bar decision maker. Subclass per strategy, register in
    scripts/backtest_registry.py."""

    #: stable id used by the API and the registry ("rsi", "ha", ...)
    key: str = ""

    #: whether the request's RSI ladder fields apply. The API validates them
    #: only for strategies that read them, so a strategy with nothing to tune
    #: is never rejected over settings it ignores. Inherited, so specialising
    #: an RSI strategy keeps the validation.
    uses_rsi_params: bool = False

    def __init__(self, params: dict | None = None):
        self.params = params or {}
        self.pos = Position()

    def bind(self, position: Position) -> None:
        """Engine hands over the position it will keep updating."""
        self.pos = position

    @classmethod
    def params_from_request(cls, body) -> dict:
        """Pull this strategy's params off an API request body.

        Each strategy owns which request fields it reads, so a strategy with
        nothing to tune (the default) never sees — or gets validated
        against — another one's settings.
        """
        return {}

    @property
    @abstractmethod
    def name(self) -> str:
        """Human-readable strategy name"""

    @abstractmethod
    def prepare(self, df: pd.DataFrame) -> pd.DataFrame:
        """Add indicator columns and drop warm-up rows. Called once."""

    @abstractmethod
    def decide(self, date, row) -> Iterator[BacktestSignal]:
        """Yield this bar's actions in order.

        The engine applies each yielded signal (and calls on_fill) before
        resuming the generator, so `self.pos` is current after every yield.
        """

    def on_fill(
        self,
        signal: BacktestSignal,
        date,
        price: float,
        filled: int,
        shares_before: int,
    ) -> None:
        """Advance strategy state on a fill (mirrors the live on_fill
        contract). Not called for a signal the engine dropped — a buy that
        could not afford one share, or a sell that rounded to zero shares
        without record_empty_fill."""

    def indicator_series(self, df: pd.DataFrame) -> list[float]:
        """Values for the chart's indicator panel. Empty = no panel."""
        return []


def _empty_result(symbol: str, initial_capital: float) -> dict:
    return {
        "symbol": symbol,
        "total_return_pct": 0.0,
        "buy_hold_return_pct": 0.0,
        "num_trades": 0,
        "num_buys": 0,
        "num_sells": 0,
        "win_rate_pct": 0.0,
        "max_drawdown_pct": 0.0,
        "num_stop_losses": 0,
        "total_fees": 0.0,
        "final_capital": initial_capital,
        "trades": [],
        "prices": [],
        "dates": [],
        "ohlc": [],
        "rsi_values": [],
        "buy_trades": [],
        "sell_trades": [],
    }


def _ohlc_payload(df: pd.DataFrame) -> list[list[float]]:
    """[open, high, low, close] per bar, or [] if the frame has no OHLC.

    Both data sources (KIS DB, yfinance) carry OHLC, but a caller can pass a
    close-only frame — the chart falls back to the line in that case.
    """
    cols = ("Open", "High", "Low", "Close")
    if not all(c in df.columns for c in cols):
        return []
    return [
        [round(float(v), 4) for v in row]
        for row in df[list(cols)].itertuples(index=False, name=None)
    ]


def _stage_from_reason(reason: str) -> int:
    if reason and reason.startswith("sell_stage_"):
        return int(reason.split("_")[-1])
    return 0  # stop_loss / take_profit / end_of_period — frontend reads `reason`


def _clean_prices(df: pd.DataFrame) -> pd.DataFrame:
    """Drop bars no strategy can trade on: a missing or non-positive close.

    A data glitch that prints a 0 close otherwise reads as a -100% move:
    the stop-loss "fills" at $0 and the whole run is wrecked.
    """
    close = pd.to_numeric(df["Close"], errors="coerce")
    return df[close.notna() & (close > 0)]


@dataclass
class _Account:
    """The money every symbol in a run shares."""
    capital: float
    total_fees: float = 0.0
    # The live daily loss limit, a fraction of the account; None: no limit
    loss_limit: float | None = None
    day: object = None
    day_pnl: float = 0.0        # realized so far on ``day``

    def halted(self, value: float) -> bool:
        """Whether the day's losses stop further buys, as they do live."""
        return self.loss_limit is not None and self.day_pnl < -self.loss_limit * value


class _Book:
    """One symbol inside a run: its strategy, position and records."""

    def __init__(
        self, symbol: str, strategy: BacktestStrategy, df: pd.DataFrame,
        max_weight: float = 1.0, position_cap: float = 1.0,
    ):
        self.symbol = symbol
        self.strategy = strategy
        self.df = df
        self.max_weight = max_weight
        self.position_cap = position_cap
        self.pos = Position()
        strategy.bind(self.pos)
        self.trades: list[Trade] = []
        self.buy_events: list[dict] = []   # every BUY at the moment it fires
        self.last_price: float = 0.0       # latest close seen, for marking

    @property
    def value(self) -> float:
        return self.pos.shares * self.last_price


def _prepare(
    df: pd.DataFrame, strategy: BacktestStrategy, start: datetime | None,
) -> pd.DataFrame:
    """Clean, add indicators, and keep only the tradable bars."""
    df = strategy.prepare(_clean_prices(df.copy()))
    if start is not None and not df.empty:
        df = df[df.index >= pd.Timestamp(start)]
    return df


def _apply_bar(
    book: _Book,
    account: _Account,
    date,
    row,
    account_value,
    fee: float,
    slip: float,
    verbose: bool = False,
) -> None:
    """Run one symbol's decisions for one bar against the shared account.

    ``account_value`` is a callable returning the whole account marked to
    market (cash + every position), which the live sizing reads as the
    balance.
    """
    pos, strategy = book.pos, book.strategy
    if account.day != date:
        account.day, account.day_pnl = date, 0.0
    price = row["Close"]
    book.last_price = float(price)

    for signal in strategy.decide(date, row):
        base_price = signal.price if signal.price is not None else price
        # Sized on what the account was worth at that moment of the day
        book.last_price = float(base_price)
        if signal.side == "buy":
            if account.halted(account_value()):
                continue
            fill_price = base_price * (1 + slip)
            # Match the live sizing (OrderManager._calculate_buy_quantity):
            # buy_amount = (account value × max_weight − held value) ×
            # portion, capped by cash.
            current_value = pos.shares * base_price
            remaining_room = max(
                account_value() * book.max_weight - current_value, 0,
            )
            # The live risk limit on one stock trims a buy, whatever its weight
            cap_room = max(account_value() * book.position_cap - current_value, 0)
            buy_amount = min(
                remaining_room * signal.portion, account.capital, cap_room,
            )
            shares_to_buy = int(buy_amount / (fill_price * (1 + fee)))
            if shares_to_buy <= 0:
                continue

            cost = shares_to_buy * fill_price
            commission = cost * fee
            shares_before = pos.shares
            account.capital -= cost + commission
            account.total_fees += commission
            pos.shares += shares_to_buy
            pos.cost += cost
            pos.entry_date = date
            pos.entry_stage = signal.stage
            book.buy_events.append({
                "date": date.strftime("%Y-%m-%d"),
                "price": float(fill_price),
                "stage": signal.stage,
            })
            if verbose:
                print(
                    f"[BUY{signal.stage}] {date.strftime('%Y-%m-%d')} | "
                    f"{fill_price:,.2f} | {signal.portion * 100:.0f}% | "
                    f"Shares:{shares_to_buy}"
                )
            strategy.on_fill(signal, date, fill_price, shares_to_buy, shares_before)
            continue

        # sell
        if pos.shares <= 0:
            continue
        fill_price = base_price * (1 - slip)
        avg_price = pos.avg_price
        pnl_pct = pos.pnl_pct(fill_price)
        # Exact, as the order manager does it: 90 x 0.7 in floats is 62.99...,
        # one share short
        shares_to_sell = int(pos.shares * Decimal(str(signal.portion)))
        if shares_to_sell == 0 and pos.shares > 0 and signal.portion > 0:
            shares_to_sell = 1
        if shares_to_sell <= 0 and not signal.record_empty_fill:
            continue

        shares_before = pos.shares
        proceeds = shares_to_sell * fill_price
        commission = proceeds * fee
        account.capital += proceeds - commission
        account.total_fees += commission
        account.day_pnl += float(fill_price - avg_price) * shares_to_sell
        pos.cost -= avg_price * shares_to_sell
        pos.shares -= shares_to_sell
        if pos.shares == 0:
            pos.cost = 0.0
        book.trades.append(Trade(
            symbol=book.symbol,
            buy_date=pos.entry_date,
            buy_price=avg_price,
            buy_stage=pos.entry_stage,
            portion=signal.portion,
            shares=shares_to_sell,
            sell_date=date,
            sell_price=fill_price,
            sell_reason=signal.reason,
            pnl_pct=pnl_pct,
        ))
        if verbose:
            print(
                f"[SELL {signal.reason}] {date.strftime('%Y-%m-%d')} | "
                f"{fill_price:,.2f} | {signal.portion * 100:.0f}% | "
                f"PnL:{pnl_pct:+.1f}%"
            )
        strategy.on_fill(signal, date, fill_price, shares_to_sell, shares_before)
    book.last_price = float(price)


def _close_out(
    book: _Book, account: _Account, date, fee: float, slip: float,
    verbose: bool = False,
) -> None:
    """Sell whatever is still held at the end of the period."""
    pos = book.pos
    if pos.shares <= 0:
        return
    last_price = book.last_price * (1 - slip)
    avg_price = pos.avg_price
    pnl_pct = pos.pnl_pct(last_price)
    proceeds = pos.shares * last_price
    commission = proceeds * fee
    account.capital += proceeds - commission
    account.total_fees += commission
    book.trades.append(Trade(
        symbol=book.symbol,
        buy_date=pos.entry_date,
        buy_price=avg_price,
        buy_stage=pos.entry_stage,
        portion=1.0,
        shares=pos.shares,
        sell_date=date,
        sell_price=last_price,
        sell_reason="end_of_period",
        pnl_pct=pnl_pct,
    ))
    if verbose:
        print(
            f"[CLOSE] {date.strftime('%Y-%m-%d')} | "
            f"{last_price:,.2f} | PnL:{pnl_pct:+.1f}%"
        )
    pos.shares = 0
    pos.cost = 0.0


def _win_rate(trades: list[Trade]) -> float:
    """Win rate over the exits the strategy chose. The forced close at the
    end of the period is bookkeeping, not a decision, so it only counts
    when it is the only exit there is."""
    decided = [t for t in trades if t.sell_reason != "end_of_period"] or trades
    winning = [t for t in decided if t.pnl_pct and t.pnl_pct > 0]
    return len(winning) / len(decided) * 100 if decided else 0.0


def run_simulation(
    df: pd.DataFrame,
    symbol: str,
    strategy: BacktestStrategy,
    initial_capital: float = 10_000_000,
    verbose: bool = False,
    start: datetime | None = None,
    commission_pct: float = 0.0,
    slippage_pct: float = 0.0,
    max_weight: float = 1.0,
) -> dict:
    """Run `strategy` over a price DataFrame and account for the money.

    df must have a `Close` column and a DatetimeIndex. Rows before ``start``
    only warm the indicators up: nothing trades on them and they are not in
    the returned series, so the first tradable bar already has converged
    values (see WARMUP_DAYS).

    ``commission_pct`` is charged on the notional of every fill;
    ``slippage_pct`` moves each fill against the trade (buys higher, sells
    lower). ``max_weight`` is the symbol's cap as a fraction of the account,
    the backtest twin of the live per-symbol max_weight.

    Returns the full result dict including timeseries for chart rendering.
    Pure function — no I/O, no prints unless verbose=True.
    """
    df = _prepare(df, strategy, start)
    if df.empty:
        return _empty_result(symbol, initial_capital)

    fee = commission_pct / 100.0
    slip = slippage_pct / 100.0
    account = _Account(capital=initial_capital)
    book = _Book(symbol, strategy, df, max_weight)
    # End-of-day account value high-water mark, for the max drawdown
    peak_value = float(initial_capital)
    max_drawdown = 0.0

    def account_value() -> float:
        return account.capital + book.value

    for date, row in df.iterrows():
        _apply_bar(book, account, date, row, account_value, fee, slip, verbose)
        value = float(account_value())
        peak_value = max(peak_value, value)
        if peak_value > 0:
            max_drawdown = max(max_drawdown, (peak_value - value) / peak_value * 100)

    _close_out(book, account, df.index[-1], fee, slip, verbose)

    capital = account.capital
    trades = book.trades
    total_return = (capital - initial_capital) / initial_capital * 100
    first_close, last_close = df.iloc[0]["Close"], df.iloc[-1]["Close"]
    buy_hold_return = (last_close - first_close) / first_close * 100

    sell_trades_payload = [
        {
            "date": t.sell_date.strftime("%Y-%m-%d"),
            "price": float(t.sell_price),
            "reason": t.sell_reason,
            "stage": _stage_from_reason(t.sell_reason),
        }
        for t in trades if t.sell_date is not None
    ]

    return {
        "symbol": symbol,
        "total_return_pct": round(total_return, 4),
        "buy_hold_return_pct": round(buy_hold_return, 4),
        "num_trades": len(trades),
        "num_buys": len(book.buy_events),
        "num_sells": len(sell_trades_payload),
        "win_rate_pct": round(_win_rate(trades), 2),
        "max_drawdown_pct": round(max_drawdown, 4),
        "num_stop_losses": sum(
            1 for t in trades if t.sell_reason == "stop_loss"
        ),
        "total_fees": round(account.total_fees, 4),
        "final_capital": capital,
        "trades": trades,
        "prices": [round(float(p), 4) for p in df["Close"].tolist()],
        "dates": df.index.strftime("%Y-%m-%d").tolist(),
        # [open, high, low, close] per bar, aligned with `dates`. Lets the
        # chart draw candles (and Heikin-Ashi) instead of just the close line.
        "ohlc": _ohlc_payload(df),
        # Indicator panel: RSI for the RSI strategy, empty for one that has
        # no oscillator (the frontend hides the panel then).
        "rsi_values": strategy.indicator_series(df),
        "buy_trades": book.buy_events,
        "sell_trades": sell_trades_payload,
    }


def run_portfolio_simulation(
    frames: dict[str, pd.DataFrame],
    strategies: dict[str, BacktestStrategy],
    weights: dict[str, float],
    initial_capital: float = 10_000_000,
    start: datetime | None = None,
    commission_pct: float = 0.0,
    slippage_pct: float = 0.0,
    position_cap: float = 1.0,
    daily_loss_limit: float | None = None,
) -> dict:
    """Run several symbols against ONE account, as the live bot does.

    Each symbol trades by its own strategy and is capped at its own
    ``weights[symbol]`` (a fraction of the account, the live max_weight).
    They share the cash: a buy is sized on the whole account's value and
    limited by what is left, so a crowded day runs out of money exactly as
    the bot does. ``position_cap`` is the live risk limit on any one stock
    (risk.max_position_pct), which holds even where a weight is set higher.
    ``daily_loss_limit`` is risk.max_daily_loss_pct: once a day's realized
    losses pass it, nothing more is bought that day.
    On each date the symbols are processed in the order
    given, which is the order the live tick loop walks them.

    The benchmark is equal-weight buy & hold of the same symbols: the
    capital split evenly, each slice buying its symbol on that symbol's
    first tradable bar (fractional shares, no costs).

    Returns account-level results, the equity and benchmark curves, and a
    per-symbol breakdown. Symbols with no tradable bars are left out and
    listed under ``skipped``.
    """
    fee = commission_pct / 100.0
    slip = slippage_pct / 100.0
    account = _Account(capital=initial_capital, loss_limit=daily_loss_limit)

    books: list[_Book] = []
    skipped: list[str] = []
    for symbol, df in frames.items():
        prepared = _prepare(df, strategies[symbol], start)
        if prepared.empty:
            skipped.append(symbol)
            continue
        books.append(_Book(
            symbol, strategies[symbol], prepared, weights[symbol], position_cap,
        ))

    if not books:
        return {
            "total_return_pct": 0.0, "benchmark_return_pct": 0.0,
            "alpha_pct": 0.0, "max_drawdown_pct": 0.0,
            "num_buys": 0, "num_sells": 0, "num_stop_losses": 0,
            "win_rate_pct": 0.0, "total_fees": 0.0, "avg_invested_pct": 0.0,
            "final_capital": initial_capital, "dates": [], "equity": [],
            "benchmark": [], "symbols": [], "skipped": skipped,
        }

    rows = {b.symbol: dict(b.df.iterrows()) for b in books}
    dates = sorted(set().union(*(b.df.index for b in books)))

    def account_value() -> float:
        return account.capital + sum(b.value for b in books)

    # Benchmark state: shares bought with each symbol's equal slice
    slice_cash = initial_capital / len(books)
    bench_shares: dict[str, float] = {}
    bench_price: dict[str, float] = {}

    equity: list[float] = []
    benchmark: list[float] = []
    invested: list[float] = []
    peak_value = float(initial_capital)
    max_drawdown = 0.0

    for date in dates:
        for book in books:
            row = rows[book.symbol].get(date)
            if row is None:
                continue
            _apply_bar(book, account, date, row, account_value, fee, slip)
            close = float(row["Close"])
            if book.symbol not in bench_shares:
                bench_shares[book.symbol] = slice_cash / close
            bench_price[book.symbol] = close

        value = float(account_value())
        equity.append(round(value, 2))
        invested.append((value - account.capital) / value * 100 if value > 0 else 0.0)
        peak_value = max(peak_value, value)
        if peak_value > 0:
            max_drawdown = max(max_drawdown, (peak_value - value) / peak_value * 100)
        # A slice not yet invested (its symbol has no bar so far) sits in cash
        benchmark.append(round(sum(
            bench_shares[b.symbol] * bench_price[b.symbol]
            if b.symbol in bench_shares else slice_cash
            for b in books
        ), 2))

    for book in books:
        _close_out(book, account, book.df.index[-1], fee, slip)

    capital = account.capital
    all_trades = [t for b in books for t in b.trades]
    total_return = (capital - initial_capital) / initial_capital * 100
    benchmark_return = (benchmark[-1] - initial_capital) / initial_capital * 100

    symbols_payload = []
    for book in books:
        pnl = sum((t.sell_price - t.buy_price) * t.shares for t in book.trades)
        first, last = book.df.iloc[0]["Close"], book.df.iloc[-1]["Close"]
        symbols_payload.append({
            "symbol": book.symbol,
            "weight_pct": round(book.max_weight * 100, 2),
            "strategy": book.strategy.key,
            "pnl": round(float(pnl), 2),
            "contribution_pct": round(float(pnl) / initial_capital * 100, 4),
            "buy_hold_return_pct": round(float((last - first) / first * 100), 4),
            "num_buys": len(book.buy_events),
            "num_sells": len(book.trades),
            "num_stop_losses": sum(
                1 for t in book.trades if t.sell_reason == "stop_loss"
            ),
            "win_rate_pct": round(_win_rate(book.trades), 2),
        })

    return {
        "total_return_pct": round(total_return, 4),
        "benchmark_return_pct": round(benchmark_return, 4),
        "alpha_pct": round(total_return - benchmark_return, 4),
        "max_drawdown_pct": round(max_drawdown, 4),
        "num_buys": sum(len(b.buy_events) for b in books),
        "num_sells": len(all_trades),
        "num_stop_losses": sum(
            1 for t in all_trades if t.sell_reason == "stop_loss"
        ),
        "win_rate_pct": round(_win_rate(all_trades), 2),
        "total_fees": round(account.total_fees, 4),
        "avg_invested_pct": round(sum(invested) / len(invested), 2),
        "final_capital": capital,
        "dates": [d.strftime("%Y-%m-%d") for d in dates],
        "equity": equity,
        "benchmark": benchmark,
        "symbols": symbols_payload,
        "skipped": skipped,
    }


def get_yfinance_symbol(symbol: str, market: str) -> str:
    """Convert symbol to yfinance format"""
    if market == "krx":
        return f"{symbol}.KS"
    return symbol


async def load_price_history(
    symbol: str,
    market: str,
    start_date: str,
    end_date: str,
    storage: "Storage",
) -> tuple[pd.DataFrame, str]:
    """Load OHLC daily history. KIS DB first, yfinance fallback (10s timeout).

    The frame starts WARMUP_DAYS before ``start_date``: those bars only warm
    the indicators up (run_simulation's ``start`` keeps them from trading).

    Returns (df, data_source) where data_source ∈ {"kis_db", "yfinance", "none", "timeout"}.
    """
    start = datetime.fromisoformat(start_date) - timedelta(days=WARMUP_DAYS)
    end = datetime.fromisoformat(end_date)
    mkt = Market.from_string(market)

    db_bars = await storage.get_bars(
        symbol=symbol, timeframe="1d", start=start, end=end, market=mkt,
    )

    # Coverage is judged on the requested range; warm-up bars are a bonus
    requested_start = datetime.fromisoformat(start_date)
    expected_days = max((end - requested_start).days * 5 // 7, 1)
    in_range = [b for b in db_bars or [] if b.timestamp >= requested_start]
    if db_bars and len(in_range) >= int(expected_days * 0.8):
        df = pd.DataFrame(
            [
                {
                    "Open": float(b.open),
                    "High": float(b.high),
                    "Low": float(b.low),
                    "Close": float(b.close),
                    "Volume": int(b.volume),
                }
                for b in db_bars
            ],
            index=pd.DatetimeIndex([b.timestamp for b in db_bars]),
        )
        return df, "kis_db"

    yf_symbol = get_yfinance_symbol(symbol, market)
    try:
        df = await asyncio.wait_for(
            asyncio.to_thread(
                yf.download, yf_symbol, start=start.strftime("%Y-%m-%d"),
                end=end_date, progress=False,
            ),
            timeout=10.0,
        )
    except asyncio.TimeoutError:
        return pd.DataFrame(), "timeout"

    if df.empty:
        return df, "none"
    if isinstance(df.columns, pd.MultiIndex):
        df.columns = df.columns.get_level_values(0)
    # Only warm-up bars came back: nothing in the requested range
    if df.index[-1] < pd.Timestamp(start_date):
        return df.iloc[0:0], "none"
    return df, "yfinance"


async def run_symbol_async(
    symbol: str,
    market: str,
    start_date: str,
    end_date: str,
    strategy: BacktestStrategy,
    storage: "Storage",
    initial_capital: float = 10_000_000,
    commission_pct: float = 0.0,
    slippage_pct: float = 0.0,
) -> tuple[Optional[dict], Optional[str]]:
    """Web async entry. KIS DB first, yfinance fallback. Quiet (no prints).

    Returns (result, error_code) where exactly one is non-None.
    error_code ∈ {"ticker_not_found", "data_source_timeout"} on failure.
    """
    df, source = await load_price_history(
        symbol, market, start_date, end_date, storage,
    )
    if source == "none":
        return None, "ticker_not_found"
    if source == "timeout":
        return None, "data_source_timeout"
    result = run_simulation(
        df, symbol, strategy, initial_capital, verbose=False,
        start=datetime.fromisoformat(start_date),
        commission_pct=commission_pct, slippage_pct=slippage_pct,
    )
    result["market"] = market
    result["data_source"] = source
    result["strategy"] = strategy.key
    return result, None
