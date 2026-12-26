"""Web dashboard for trading bot monitoring"""

import asyncio
import functools
import math
import time
import weakref
import os
from collections.abc import Awaitable, Callable
from datetime import date, datetime, time as dtime, timedelta
from decimal import Decimal, ROUND_DOWN
from typing import Any
from pathlib import Path

from fastapi import Depends, FastAPI, Request, HTTPException, WebSocket, WebSocketDisconnect
from fastapi.responses import (
    FileResponse, HTMLResponse, JSONResponse, RedirectResponse, Response,
)
from fastapi.exception_handlers import http_exception_handler
from fastapi.exceptions import RequestValidationError
from fastapi.middleware.gzip import GZipMiddleware
from starlette.exceptions import HTTPException as StarletteHTTPException
from fastapi.staticfiles import StaticFiles
from fastapi.templating import Jinja2Templates
from pydantic import BaseModel, Field, model_validator
from sqlalchemy.exc import IntegrityError
from slowapi import Limiter
from slowapi.util import get_remote_address
from slowapi.errors import RateLimitExceeded
from slowapi.middleware import SlowAPIMiddleware
import secure
from markupsafe import Markup, escape
import logging
import json
import re

from src.analytics.cash_flows import date_flows_by_equity, parse_time
from src.analytics.tax import capital_gains_tax_by_year, last_day_to_sell, usdkrw_rates
from src.utils.scheduler import Session, upcoming_sessions
from src.web import security

logger = logging.getLogger(__name__)

# Base directory for templates and static files
BASE_DIR = Path(__file__).parent


def _finite(value: Any) -> Any:
    """The same data with NaN and infinities as None."""
    if isinstance(value, float):
        return value if math.isfinite(value) else None
    if isinstance(value, dict):
        return {k: _finite(v) for k, v in value.items()}
    if isinstance(value, (list, tuple)):
        return [_finite(v) for v in value]
    return value


def _ws_json(message: dict) -> str:
    """JSON a browser can read. Python writes NaN as a bare word, and one of
    them (the RSI of a symbol with too little history) made the page throw
    away every live update that carried it."""
    try:
        return json.dumps(message, default=str, allow_nan=False)
    except ValueError:
        return json.dumps(_finite(message), default=str)


class ConnectionManager:
    """WebSocket connection manager"""

    def __init__(self):
        self.active_connections: list[WebSocket] = []
        self.loop: asyncio.AbstractEventLoop | None = None

    async def connect(self, websocket: WebSocket):
        await websocket.accept()
        self.active_connections.append(websocket)
        if self.loop is None:
            self.loop = asyncio.get_running_loop()
        logger.info(f"WebSocket connected. Total: {len(self.active_connections)}")

    def disconnect(self, websocket: WebSocket):
        if websocket in self.active_connections:
            self.active_connections.remove(websocket)
        logger.info(f"WebSocket disconnected. Total: {len(self.active_connections)}")

    async def broadcast(self, message: dict):
        """Broadcast message to all connected clients.

        run_bot.py runs the web server in its own thread with its own
        event loop, separate from the bot's loop that calls this via
        broadcast_update(). WebSocket sends are bound to the loop that
        accepted the connection, so awaiting them directly from the bot's
        loop raises "Future attached to a different loop" — silently
        caught below, which prunes every connection as "disconnected"
        after the first tick and the dashboard never updates again. Hop
        the actual send over to the connections' own loop.
        """
        if not self.active_connections:
            return

        if self.loop is not None and self.loop is not asyncio.get_running_loop():
            fut = asyncio.run_coroutine_threadsafe(self._broadcast(message), self.loop)
            await asyncio.wrap_future(fut)
            return

        await self._broadcast(message)

    async def _broadcast(self, message: dict):
        message_json = _ws_json(message)
        disconnected = []

        for connection in self.active_connections:
            try:
                await connection.send_text(message_json)
            except Exception:
                disconnected.append(connection)

        # Clean up disconnected clients
        for conn in disconnected:
            self.disconnect(conn)


# Global WebSocket manager
ws_manager = ConnectionManager()


class SignalCandidate(BaseModel):
    """Signal candidate for upcoming trades"""
    symbol: str
    market: str
    signal_type: str  # buy_candidate, sell_candidate, stop_loss_alert
    rsi: float
    threshold: float
    distance: float  # how far from threshold
    current_price: float
    reason: str


class PositionInfo(BaseModel):
    symbol: str
    market: str
    quantity: int
    avg_price: float
    current_price: float
    pnl: float
    pnl_pct: float
    rsi: float | None = None
    # Strategy-specific info
    buy_stage: int = 0
    sell_stage: int = 0
    tp_stage: int = 0
    sl_stage: int = 0
    max_buy_stages: int = 3
    max_sell_stages: int = 3
    stage_cooldown_days: int = 0
    last_buy_date: str | None = None
    last_sell_date: str | None = None
    buy_stage_reset_remaining: str | None = None
    sell_stage_reset_remaining: str | None = None
    stop_loss_pct: float = -10.0
    stop_loss_distance: float = 0.0  # how far from stop loss

    @property
    def stop_armed(self) -> bool:
        """False with an empty stop ladder, or one whose rungs are all used."""
        return self.stop_loss_pct > NO_STOP_PCT
    # Next rung of each ladder (see src.strategy.plan); None = spent/unknown
    # False when no running strategy lists it: nothing buys, sells or stops it
    traded: bool = True
    # The bot leaves it alone for now (DashboardState.on_hold)
    on_hold: bool = False

    next_buy_rsi: float | None = None
    next_buy_stage: int | None = None
    next_sell_rsi: float | None = None
    next_sell_stage: int | None = None
    next_sell_portion: float | None = None
    # Where today's price would have to be for those (see price_at_rsi)
    next_buy_price: float | None = None
    next_sell_price: float | None = None
    stop_price: float | None = None


class TradeLog(BaseModel):
    """Trade/order log entry"""
    timestamp: str
    symbol: str
    market: str
    action: str  # buy, sell, partial_sell, stop_loss
    price: float
    quantity: int
    rsi: float | None = None
    trigger_rule: str  # what triggered this trade
    result: str  # success, failed, pending
    pnl: float | None = None
    pnl_pct: float | None = None


class SystemStatus(BaseModel):
    """System status info"""
    auto_trading_enabled: bool = True
    last_strategy_run: str | None = None
    last_price_update: str | None = None
    api_connected: bool = True
    account_tradable: bool = True
    data_collection_ok: bool = True
    error_message: str | None = None


class PerformanceMetrics(BaseModel):
    """Performance analysis metrics"""
    total_return_pct: float = 0.0
    total_return_usd: float = 0.0
    cagr: float = 0.0
    mdd: float = 0.0
    win_rate: float = 0.0
    total_trades: int = 0
    winning_trades: int = 0
    losing_trades: int = 0
    avg_profit: float = 0.0
    avg_loss: float = 0.0
    profit_factor: float | None = None
    sharpe_ratio: float = 0.0
    # Daily returns behind the Sharpe ratio; below SHARPE_MIN_DAYS it is noise
    sharpe_days: int = 0
    # See daily_extremes; None until there are enough days
    daily_extremes: dict[str, Any] | None = None
    total_pnl: float = 0.0
    best_trade: float = 0.0
    worst_trade: float = 0.0


class MarketStatus(BaseModel):
    """Market overview status"""
    market_rsi: float | None = None
    oversold_count: int = 0
    overbought_count: int = 0
    total_symbols: int = 0
    market_state: str = "neutral"  # oversold, neutral, overbought


class BotStatus(BaseModel):
    running: bool
    paper_trading: bool
    warmup_remaining: str | None = None
    strategies: list[str]
    uptime: str


class PricePoint(BaseModel):
    time: str  # ISO format or timestamp
    open: float
    high: float
    low: float
    close: float
    volume: int = 0


# Far above any real account; a typo such as 1e12 stops here
MAX_PRINCIPAL_USD = 1_000_000_000.0

# Tickers as the brokers write them: AAPL, BRK.B, 005930, 0001A0
SYMBOL_RE = re.compile(r"[A-Z0-9](?:[A-Z0-9.\-]{0,10}[A-Z0-9])?")


class BacktestRequest(BaseModel):
    """Backtest parameters. The RSI fields are ignored when strategy='ha',
    which takes none — the flip rule has nothing to tune."""
    strategy: str = Field("rsi", pattern="^(rsi|ha|rsi_ha)$")
    symbol: str = Field(..., min_length=1, max_length=20)
    market: str = "krx"
    start_date: str  # "YYYY-MM-DD"
    end_date: str    # "YYYY-MM-DD"
    # Range-checked below, only when strategy == "rsi" — a Field-level bound
    # would reject HA requests for values HA never reads.
    rsi_period: int = 14
    rsi_method: str = "wilder"
    stop_loss: float = -10.0
    take_profit: float | None = None
    # PnL ladders [[pnl_pct, portion], ...], as the live strategy stores
    # them. When sent they replace the scalar above; [] means no exit on
    # that side. None = not sent, use the scalar.
    stop_loss_levels: list[list[float]] | None = None
    take_profit_levels: list[list[float]] | None = None
    cooldown_days: int = 1
    # Days any full exit blocks re-entry (0 = re-enter right away)
    reentry_cooldown_days: int = 0
    # Days a stop-loss exit blocks re-entry (0 = re-enter right away)
    stop_loss_reentry_days: int = 3
    reset_requires_recovery: bool = False
    recovery_rsi: float = 50.0
    initial_capital: float = Field(10_000_000, gt=0, le=1e12)
    # [[rsi_threshold, portion], ...]; [] turns that side's RSI ladder off.
    # Defaults match RSIMeanReversionStrategy.
    buy_levels: list[list[float]] = [[30, 0.5], [25, 0.3], [20, 0.2]]
    sell_levels: list[list[float]] = [[70, 0.3], [75, 0.4], [80, 0.5]]
    # Trade when a stop, a target or an RSI rung is touched between a day's
    # low and high, as the live bot does on every tick, instead of on the
    # close only
    intrabar_exits: bool = True
    # Costs, in percent of each fill's notional
    commission_pct: float = Field(0.0, ge=0, le=5)
    slippage_pct: float = Field(0.0, ge=0, le=5)

    @model_validator(mode="after")
    def _validate(self):
        try:
            start = datetime.fromisoformat(self.start_date)
            end = datetime.fromisoformat(self.end_date)
        except ValueError as e:
            raise ValueError(f"date_range_invalid: {e}")
        if end <= start:
            raise ValueError("date_range_invalid: end_date must be after start_date")
        if (end - start).days > 365 * 5:
            raise ValueError("date_range_invalid: range exceeds 5 years")
        # Everything below is an RSI setting. A strategy that does not read
        # them must not be rejected for their shape — the HA flip rule has
        # nothing to tune. The flag is inherited, so a strategy specialising
        # the RSI one keeps the checks.
        from scripts.backtest_registry import backtest_class

        if not backtest_class(self.strategy).uses_rsi_params:
            return self
        if not (5 <= self.rsi_period <= 30):
            raise ValueError("rsi_period must be between 5 and 30")
        if self.rsi_method not in ("wilder", "cutler"):
            raise ValueError("rsi_method must be 'wilder' or 'cutler'")
        if not (-100.0 <= self.stop_loss <= -1.0):
            raise ValueError("stop_loss must be between -100 and -1")
        if self.take_profit is not None and not (1.0 <= self.take_profit <= 1000.0):
            raise ValueError("take_profit must be between 1 and 1000")
        if not (0 <= self.cooldown_days <= 365):
            raise ValueError("cooldown_days must be between 0 and 365")
        if not (0 <= self.reentry_cooldown_days <= 60):
            raise ValueError("reentry_cooldown_days must be between 0 and 60")
        if not (0 <= self.stop_loss_reentry_days <= 60):
            raise ValueError("stop_loss_reentry_days must be between 0 and 60")
        if not (0.0 <= self.recovery_rsi <= 100.0):
            raise ValueError("recovery_rsi must be between 0 and 100")
        # Each ladder: [threshold, portion] pairs whose thresholds deepen as
        # the stages progress (a later rung that is shallower can never
        # fire), within the range that side can take. An empty ladder is
        # allowed everywhere: the live strategy reads it as "off".
        for name, levels, deeper, low, high in (
            ("buy_levels", self.buy_levels, "lower", 0.0, 100.0),
            ("sell_levels", self.sell_levels, "higher", 0.0, 100.0),
            ("stop_loss_levels", self.stop_loss_levels, "lower", -100.0, -0.01),
            ("take_profit_levels", self.take_profit_levels, "higher", 0.01, 1000.0),
        ):
            previous = None
            for lvl in levels or []:
                if len(lvl) != 2:
                    raise ValueError(
                        f"level_invalid: {name} entries must be [threshold, portion]"
                    )
                threshold, portion = lvl
                if not (low <= threshold <= high):
                    raise ValueError(
                        f"level_invalid: {name} threshold {threshold:g} "
                        f"must be in [{low:g}, {high:g}]"
                    )
                if not (0 <= portion <= 1.001):
                    raise ValueError(
                        f"level_invalid: {name} portion {portion:.3f} must be in [0, 1]"
                    )
                if previous is not None and (
                    threshold >= previous if deeper == "lower"
                    else threshold <= previous
                ):
                    raise ValueError(
                        f"level_invalid: {name} thresholds must get {deeper} "
                        f"stage by stage"
                    )
                previous = threshold
        return self


class PortfolioBacktestItem(BaseModel):
    symbol: str = Field(..., min_length=1, max_length=20)
    market: str = "nasdaq"
    # The symbol's cap as a percent of the account (the live max_weight)
    weight: float = Field(20.0, gt=0, le=100)
    # Name of a saved strategy; its class and params are read from the DB
    strategy: str = Field(..., min_length=1, max_length=100)


class PortfolioBacktestRequest(BaseModel):
    """Several symbols on one account, each trading by a saved strategy."""
    start_date: str
    end_date: str
    initial_capital: float = Field(10_000_000, gt=0, le=1e12)
    commission_pct: float = Field(0.0, ge=0, le=5)
    slippage_pct: float = Field(0.0, ge=0, le=5)
    intrabar_exits: bool = True
    items: list[PortfolioBacktestItem] = Field(..., min_length=1, max_length=60)

    @model_validator(mode="after")
    def _validate(self):
        try:
            start = datetime.fromisoformat(self.start_date)
            end = datetime.fromisoformat(self.end_date)
        except ValueError as e:
            raise ValueError(f"date_range_invalid: {e}")
        if end <= start:
            raise ValueError("date_range_invalid: end_date must be after start_date")
        if (end - start).days > 365 * 5:
            raise ValueError("date_range_invalid: range exceeds 5 years")
        symbols = [i.symbol.strip().upper() for i in self.items]
        if len(set(symbols)) != len(symbols):
            raise ValueError("items_invalid: a symbol is listed more than once")
        # One account holds one currency: KRX trades in KRW, the US
        # markets in USD, and the simulator does no FX.
        if len({i.market.lower() == "krx" for i in self.items}) > 1:
            raise ValueError(
                "items_invalid: KRX and US symbols cannot share one account"
            )
        return self


def _equity_usd_value(point: dict[str, Any]) -> float:
    from src.analytics.drawdown import equity_usd_value
    return equity_usd_value(point)


_parse_flow_ts = parse_time


# The dashboard's "today" starts at midnight KST: it shows the calendar
# day's profit and loss. It used to start at 07:00 (the after-hours close),
# which wiped last night's session from the figure for the whole daytime.
# The daily briefing keeps its own 07:10 window; this is only "today".
DAY_ROLLOVER = dtime(0, 0)


def day_boundary(now: datetime | None = None) -> datetime:
    """The start of the current day for the dashboard's "today" figure."""
    now = now or datetime.now()
    boundary = datetime.combine(now.date(), DAY_ROLLOVER)
    if now < boundary:
        boundary -= timedelta(days=1)
    return boundary


def day_start_equity(
    history: list[dict[str, Any]],
    flows: list[dict[str, Any]],
    now: datetime | None = None,
) -> float | None:
    """Account value at the start of the current trading day.

    The last equity snapshot at or before the day's start (midnight KST,
    see DAY_ROLLOVER), plus any deposits/withdrawals made since, so that
    "today's change" is P&L only. None when no snapshot is old enough to
    serve as the baseline.
    """
    boundary = day_boundary(now)

    base: float | None = None
    base_ts: datetime | None = None
    for point in history:
        ts = _parse_flow_ts(point.get("timestamp"))
        if ts is None or ts > boundary:
            continue
        if base_ts is None or ts >= base_ts:
            base, base_ts = float(_equity_usd_value(point)), ts
    if base is None or base_ts is None or base <= 0:
        return None

    for flow in date_flows_by_equity(history, flows):
        if flow.get("flow_type") == "initial":
            continue
        ts = _parse_flow_ts(flow.get("timestamp"))
        if ts is not None and ts > base_ts:
            base += float(flow.get("amount_usd") or 0)
    return base if base > 0 else None


def flow_adjusted_series(
    points: list[dict[str, Any]],
    flows: list[dict[str, Any]] | None,
) -> tuple[list[dict[str, Any]], list[float]]:
    """Augment equity points with deposit-neutral values and a TWR index.

    Deposits/withdrawals recorded as 'adjustment' cash flows are stripped from
    the interval returns (time-weighted return), so external money movement
    never shows up as performance. 'initial' flows only register the starting
    principal, which is already baked into the equity values, so they never
    adjust returns. Each returned point gains ``deposit_adjusted_usd`` (USD
    value minus in-window net deposits) and ``twr_index`` (chained return
    index starting at 100). Also returns the list of interval returns.

    A flow counts in the interval where the equity jumped by its amount, not
    at the minute it was written down (see date_flows_by_equity).
    """
    series = []
    for point in points:
        value = _equity_usd_value(point)
        ts = _parse_flow_ts(point.get("timestamp"))
        if value > 0 and ts is not None:
            series.append((ts, value, point))

    events = []
    for flow in date_flows_by_equity(points, flows):
        if flow.get("flow_type") != "adjustment":
            continue
        ts = _parse_flow_ts(flow.get("timestamp"))
        amount = float(flow.get("amount_usd") or 0)
        if ts is not None and amount:
            events.append((ts, amount))
    events.sort(key=lambda e: e[0])

    augmented: list[dict[str, Any]] = []
    returns: list[float] = []
    index = 100.0
    cum_flow = 0.0
    prev_value: float | None = None
    ei = 0
    for ts, value, point in series:
        interval_flow = 0.0
        while ei < len(events) and events[ei][0] <= ts:
            interval_flow += events[ei][1]
            ei += 1
        if prev_value is not None:
            # Flows at/before the first point are already part of its value.
            r = (value - interval_flow - prev_value) / prev_value
            returns.append(r)
            index *= 1 + r
            cum_flow += interval_flow
        augmented.append({
            **point,
            "deposit_adjusted_usd": value - cum_flow,
            "twr_index": index,
        })
        prev_value = value

    return augmented, returns


# One lock per event loop for the config-rewriting endpoints
_config_write_locks: "weakref.WeakKeyDictionary[asyncio.AbstractEventLoop, asyncio.Lock]" = (
    weakref.WeakKeyDictionary()
)

# The dashboard's day-start baseline for the current (database, rollover,
# cash flows); see _day_start_equity_for_web
_day_start_cache: dict[str, Any] = {}

# What _load_fills_for_web built last, keyed by database and the fills
# table's (row count, newest id)
_fills_cache: dict[str, Any] = {}

# How long the web keeps the built equity series; see _equity_bundle
EQUITY_TTL = 60.0
# The cached window keeps one snapshot per this many seconds (the cadence
# the bot writes at); older stretches of the table are several times denser
EQUITY_THIN_SECONDS = 300
# Further back than any account of this bot goes
EQUITY_ALL_DAYS = 365 * 30

# The dashboard's small curve
TREND_DAYS = 30
_trend_cache: dict[str, Any] = {}


def _trend_line(by_day: dict[str, float]) -> dict[str, Any] | None:
    """An SVG path over a 100 x 28 box, the change from first to last, and the
    calendar days between them. ``by_day`` maps ISO dates to index values."""
    dates, values = list(by_day), list(by_day.values())
    if len(values) < 3 or values[0] <= 0:
        return None
    low, high = min(values), max(values)
    span = (high - low) or 1.0
    points = [
        f"{i / (len(values) - 1) * 100:.2f} {26 - (v - low) / span * 24:.2f}"
        for i, v in enumerate(values)
    ]
    return {
        "path": "M" + " L".join(points),
        "change": (values[-1] / values[0] - 1) * 100,
        "days": (date.fromisoformat(dates[-1]) - date.fromisoformat(dates[0])).days,
    }
_equity_cache: "weakref.WeakKeyDictionary[asyncio.AbstractEventLoop, dict]" = (
    weakref.WeakKeyDictionary()
)

# One Storage per (event loop, database) for the web; see _get_web_storage
_web_storages: "weakref.WeakKeyDictionary[asyncio.AbstractEventLoop, dict]" = (
    weakref.WeakKeyDictionary()
)
_web_storage_locks: "weakref.WeakKeyDictionary[asyncio.AbstractEventLoop, asyncio.Lock]" = (
    weakref.WeakKeyDictionary()
)


async def _shared_storage(db_url: str):
    from src.data.storage import Storage

    loop = asyncio.get_running_loop()
    per_loop = _web_storages.setdefault(loop, {})
    if (storage := per_loop.get(db_url)) is not None:
        return storage
    lock = _web_storage_locks.setdefault(loop, asyncio.Lock())
    async with lock:
        if (storage := per_loop.get(db_url)) is None:
            storage = Storage(db_url)
            await storage.initialize()
            per_loop[db_url] = storage
    return storage


async def dispose_web_storages() -> None:
    """Dispose of this loop's shared engines (app shutdown)."""
    loop = asyncio.get_running_loop()
    for storage in (_web_storages.pop(loop, None) or {}).values():
        await storage.close()


class _SharedStorage:
    """A borrowed Storage: everything but close() goes to the shared one."""

    def __init__(self, storage):
        self._storage = storage

    def __getattr__(self, name):
        return getattr(self._storage, name)

    async def close(self) -> None:
        pass


def daily_equity_rows(series: list[dict[str, Any]]) -> list[dict[str, Any]]:
    """Fold a flow_adjusted_series into one row per calendar day.

    ``open/high/low/close`` are the day's equity values (execution basis, as
    the equity curve plots them); ``twr_open``/``twr_index`` are the day's
    first and last TWR index, which Monthly Returns chains. 90 days of
    5-minute snapshots shrink from megabytes to ~90 rows.
    """
    days: dict[str, dict[str, Any]] = {}
    for point in series:
        value = _equity_usd_value(point)
        if value <= 0:
            continue
        day = str(point.get("timestamp", ""))[:10]
        twr = point.get("twr_index")
        row = days.get(day)
        if row is None:
            days[day] = {
                "time": day, "open": value, "high": value, "low": value,
                "close": value, "twr_open": twr, "twr_index": twr,
            }
        else:
            row["high"] = max(row["high"], value)
            row["low"] = min(row["low"], value)
            row["close"] = value
            row["twr_index"] = twr
    return [days[d] for d in sorted(days)]


SHARPE_MIN_DAYS = 5


def daily_twr_returns(series: list[dict[str, Any]]) -> tuple[list[str], list[float]]:
    """Day-over-day returns of the TWR index, one per recorded calendar day
    after the first. Returns (days, returns), with returns[i] being the
    return of days[i + 1]."""
    closes: dict[str, float] = {}
    for point in series:
        twr = point.get("twr_index")
        if twr is None or twr <= 0:
            continue
        closes[str(point.get("timestamp", ""))[:10]] = float(twr)
    days = sorted(closes)
    returns = [
        closes[day] / closes[prev] - 1.0 for prev, day in zip(days, days[1:])
    ]
    return days, returns


def daily_sharpe(series: list[dict[str, Any]]) -> tuple[float | None, int]:
    """Annualized Sharpe ratio (risk-free rate 0) from daily TWR returns.

    Returns (ratio, number of daily returns); the ratio is None when there
    are fewer than SHARPE_MIN_DAYS of them or the account never moved.

    It used to be taken over every snapshot-to-snapshot return — one per
    minute or so — and scaled by sqrt(252) as if each were a day, which is
    off by the square root of the snapshots in a day.

    The days are calendar days as recorded, closed days included, so the
    scale factor is the observed number of returns per year rather than a
    fixed 252: a closed day adds a zero return and one more period, and the
    two cancel.
    """
    days, returns = daily_twr_returns(series)
    if len(returns) < SHARPE_MIN_DAYS:
        return None, len(returns)
    try:
        span_days = (date.fromisoformat(days[-1]) - date.fromisoformat(days[0])).days
    except ValueError:
        return None, len(returns)
    mean = sum(returns) / len(returns)
    variance = sum((r - mean) ** 2 for r in returns) / (len(returns) - 1)
    if variance <= 0 or span_days <= 0:
        return None, len(returns)
    per_year = len(returns) / (span_days / 365.25)
    return mean / math.sqrt(variance) * math.sqrt(per_year), len(returns)


def daily_extremes(series: list[dict[str, Any]]) -> dict[str, Any] | None:
    """Best day, worst day and how many days moved each way, from the same
    daily returns as the Sharpe ratio. Days on which nothing moved (the
    market was closed) count as neither up nor down. None below
    SHARPE_MIN_DAYS."""
    days, returns = daily_twr_returns(series)
    if len(returns) < SHARPE_MIN_DAYS:
        return None
    best = max(range(len(returns)), key=returns.__getitem__)
    worst = min(range(len(returns)), key=returns.__getitem__)
    up = sum(1 for r in returns if r > 1e-9)
    down = sum(1 for r in returns if r < -1e-9)
    return {
        "best_pct": returns[best] * 100, "best_day": days[best + 1],
        "worst_pct": returns[worst] * 100, "worst_day": days[worst + 1],
        "up_days": up, "down_days": down,
    }


class DashboardState:
    """Shared state for dashboard data"""

    def __init__(self):
        # Core data
        self.positions: dict[str, PositionInfo] = {}
        self.rsi_values: dict[str, float] = {}
        self.rsi_prices: dict[str, dict[str, Any]] = {}  # symbol -> {price, market}
        self.recent_signals: list[dict[str, Any]] = []
        self.recent_orders: list[dict[str, Any]] = []
        self.bot_status: BotStatus | None = None

        # Balance info - separate by currency
        self.account_value: Decimal = Decimal("0")
        self.balance_krw: Decimal = Decimal("0")
        self.balance_usd: Decimal = Decimal("0")
        self.cash_krw: Decimal = Decimal("0")
        self.cash_usd: Decimal = Decimal("0")
        # Bought but not paid for yet; still inside cash_usd until T+1
        self.unsettled_buys_usd: Decimal = Decimal("0")
        # When the broker was asked for the cash figures in use, by currency.
        # Orders sent since then are not in them (see OrderManager).
        self.cash_asked_at: dict[str, datetime] = {}
        # USD an order can spend now (KIS 주문가능금액). cash_usd is the
        # settlement-basis 예수금, which lags buys and sells until T+1. None
        # when the broker can't report it; the dashboard then shows a dash.
        self.buying_power_usd: Decimal | None = None
        # Its two parts as KIS reports them: orderable 외화 예수금
        # (ord_psbl_frcr_amt) and reusable unsettled sale proceeds
        # (sll_ruse_psbl_amt). Display only; None when unknown.
        self.buying_power_cash_usd: Decimal | None = None
        self.buying_power_proceeds_usd: Decimal | None = None
        # pnl_krw and pnl_usd are derived from the position rows — see the
        # properties below.
        self.daily_pnl: Decimal = Decimal("0")
        self.total_pnl: Decimal = Decimal("0")

        # Timestamps
        self.last_update: datetime | None = None
        self.last_strategy_run: datetime | None = None
        self.last_price_update: datetime | None = None

        # Price/RSI history for charts
        self.price_history: dict[str, list[PricePoint]] = {}
        self.rsi_history: dict[str, list[dict[str, Any]]] = {}

        # Trade logs (extended from recent_orders)
        self.trade_logs: list[TradeLog] = []
        # The risk limit on one stock, as a percent of the account. Set by
        # the bot; None when no bot runs in this process.
        self.position_cap_pct: float | None = None
        # Realized losses of a day after which the bot buys nothing more
        self.daily_loss_limit_pct: float | None = None

        # Signal candidates
        self.signal_candidates: list[SignalCandidate] = []
        # symbol -> {"buy_1", "buy_2", "sell_1"}: the live RSI strategy's
        # ladder levels, pushed by the bot. Empty until the bot syncs, so
        # update_signal_candidates() falls back to the code defaults.
        self.rsi_thresholds: dict[str, dict[str, float]] = {}

        # System status
        self.system_status: SystemStatus = SystemStatus()

        # Performance metrics
        self.performance: PerformanceMetrics = PerformanceMetrics()

        # Market status
        self.market_status_krx: MarketStatus = MarketStatus()
        self.market_status_us: MarketStatus = MarketStatus()

        # Risk alerts
        self.risk_alerts: list[dict[str, Any]] = []

        # Strategy internal state (synced from strategy)
        self.strategy_state: dict[str, dict[str, Any]] = {}

        # Trade points for chart markers
        self.trade_points: dict[str, list[dict[str, Any]]] = {}

        # Equity history for equity curve chart
        self.equity_history: list[dict[str, Any]] = []

        # Fills for performance calculation
        self.fills: list[dict[str, Any]] = []

        # External cash flows (principal ledger) for deposit-neutral metrics
        self.cash_flows: list[dict[str, Any]] = []

        # Storage reference (set by bot on init - NOT usable from web thread)
        self.storage = None

        # Database URL for web-local storage
        self.db_url: str | None = None

        # Strategy names from config
        self.strategy_names: list[str] = []

        # KIS API config for symbol validation
        self.kis_config: dict[str, Any] | None = None

        # KIS auth object (shared from bot's broker). A live reference, NOT a
        # token snapshot — KIS tokens expire in 24h and the broker refreshes
        # its own; a copied string goes stale and never recovers.
        self.kis_auth: Any | None = None

        # Live strategy instances (set by bot)
        self.strategy_instances: list[Any] | None = None
        # symbol -> its strategy's params, for the positions' next-action
        # plan. Filled from the DB by the web routes; the live strategy
        # instances are used when the bot runs in-process.
        self.symbol_params: dict[str, dict] = {}
        # symbol -> what its RSI starts from today, kept by the bot
        self.rsi_bases: dict[str, Any] = {}
        # Symbols switched on in a strategy that is on; None until read
        self.traded_symbols: set[str] | None = None
        # Not traded for now, stop loss included: the price jumped and may be
        # a split (src/bot/price_guard.py)
        self.on_hold: set[str] = set()
        # Optional display names (KRX codes say little: 005930 → 삼성전자)
        self.symbol_names: dict[str, str] = {}

        # Hot reload callback, and the bot loop it has to run on (set by bot)
        self.reload_callback: Any | None = None
        self.bot_loop: asyncio.AbstractEventLoop | None = None
        # Scheduler's market-hours check, set by the bot; /readyz only
        # expects fresh ticks while it says the market is open
        self.market_open_check: Any | None = None

        # Trading pause flag (data collection continues)
        self.trading_paused: bool = False
        self.debug_freeze: bool = False

    def _unrealized_pnl(self, krx: bool) -> Decimal:
        """Unrealized P&L summed from the position rows of one currency.

        Deliberately not the balance API's ``profit_loss``. That number is
        priced off the API's own evaluation price, which lags, while the
        Positions table right below it is priced off the tick (see the note
        in replace_positions_from_records about why the tick wins). Header
        and rows were computing the same quantity two ways and disagreeing.
        Summing the rows keeps them equal by construction.

        It also gives standalone web mode a real number: nothing calls the
        balance API there, so the stored fields this replaces were always 0.
        """
        return sum(
            (
                Decimal(str(position.pnl))
                for position in list(self.positions.values())
                if (position.market.upper() == "KRX") is krx
            ),
            Decimal("0"),
        )

    @property
    def pnl_usd(self) -> Decimal:
        """Unrealized P&L on the USD holdings. See _unrealized_pnl."""
        # Each row's pnl is a float, so the sum carries its noise (+$340.00
        # arrived as 340.00000000000057). Templates round it away, the JSON
        # APIs do not — and this is money.
        return self._unrealized_pnl(krx=False).quantize(Decimal("0.01"))

    @property
    def pnl_krw(self) -> Decimal:
        """Unrealized P&L on the KRW holdings. See _unrealized_pnl."""
        # The won has no subunit, so it rounds to whole, not to cents.
        return self._unrealized_pnl(krx=True).quantize(Decimal("1"))

    def update_position(
        self,
        symbol: str,
        market: str,
        quantity: int,
        avg_price: float,
        current_price: float,
        rsi: float | None = None,
        buy_stage: int = 0,
        sell_stage: int = 0,
        tp_stage: int = 0,
        sl_stage: int = 0,
        max_buy_stages: int = 3,
        max_sell_stages: int = 3,
        stage_cooldown_days: int = 0,
        last_buy_date: str | None = None,
        last_sell_date: str | None = None,
        stop_loss_pct: float = -10.0,
    ):
        pnl = (current_price - avg_price) * quantity
        pnl_pct = ((current_price - avg_price) / avg_price * 100) if avg_price else 0
        stop_loss_distance = pnl_pct - stop_loss_pct  # how far from stop loss

        self.positions[symbol] = PositionInfo(
            symbol=symbol,
            market=market,
            quantity=quantity,
            avg_price=avg_price,
            current_price=current_price,
            pnl=pnl,
            pnl_pct=pnl_pct,
            rsi=rsi,
            buy_stage=buy_stage,
            sell_stage=sell_stage,
            tp_stage=tp_stage,
            sl_stage=sl_stage,
            max_buy_stages=max_buy_stages,
            max_sell_stages=max_sell_stages,
            stage_cooldown_days=stage_cooldown_days,
            last_buy_date=last_buy_date,
            last_sell_date=last_sell_date,
            buy_stage_reset_remaining=self._stage_reset_remaining(
                buy_stage, last_buy_date, stage_cooldown_days,
            ),
            sell_stage_reset_remaining=self._stage_reset_remaining(
                sell_stage, last_sell_date, stage_cooldown_days,
            ),
            stop_loss_pct=stop_loss_pct,
            stop_loss_distance=stop_loss_distance,
        )
        self.last_update = datetime.now()

    @staticmethod
    def _stage_reset_remaining(
        stage: int,
        last_date: str | None,
        cooldown_days: int,
    ) -> str | None:
        if stage <= 0:
            return None
        if not last_date or cooldown_days <= 0:
            return "Ready"
        try:
            started = datetime.fromisoformat(last_date.replace("Z", "+00:00"))
        except ValueError:
            return None

        now = datetime.now(started.tzinfo) if started.tzinfo else datetime.now()
        remaining = started + timedelta(days=cooldown_days) - now
        if remaining.total_seconds() <= 0:
            return "Ready"

        total_minutes = int((remaining.total_seconds() + 59) // 60)
        days, minutes = divmod(total_minutes, 24 * 60)
        hours, minutes = divmod(minutes, 60)
        if days > 0:
            return f"{days}d {hours}h"
        if hours > 0:
            return f"{hours}h {minutes}m"
        return f"{minutes}m"

    @staticmethod
    def _cooldown_passed(
        last_date: str | None, cooldown_days: int, *, unknown: bool,
    ) -> bool:
        """Whether a ladder starts over, by the strategy's own rule: at least
        a day after its last fill. ``unknown`` is the answer when no fill
        time is on record — ready for buys, not for sells."""
        if not last_date:
            return unknown
        try:
            started = datetime.fromisoformat(last_date.replace("Z", "+00:00"))
        except ValueError:
            return unknown
        return datetime.now(started.tzinfo) - started >= timedelta(
            days=max(cooldown_days, 1),
        )

    @staticmethod
    def _position_from_record(record: dict[str, Any] | PositionInfo) -> PositionInfo:
        if isinstance(record, PositionInfo):
            return record

        avg_price = float(record["avg_price"])
        current_price = float(record.get("current_price", avg_price))
        pnl = float(
            record.get(
                "pnl",
                (current_price - avg_price) * int(record["quantity"]),
            )
        )
        pnl_pct = float(
            record.get(
                "pnl_pct",
                ((current_price - avg_price) / avg_price * 100)
                if avg_price else 0,
            )
        )
        stop_loss_pct = float(record.get("stop_loss_pct", -10.0))
        buy_stage = int(record.get("buy_stage", 0))
        sell_stage = int(record.get("sell_stage", 0))
        stage_cooldown_days = int(record.get("stage_cooldown_days", 0))
        last_buy_date = record.get("last_buy_date")
        last_sell_date = record.get("last_sell_date")

        return PositionInfo(
            symbol=str(record["symbol"]).upper(),
            market=str(record["market"]).upper(),
            quantity=int(record["quantity"]),
            avg_price=avg_price,
            current_price=current_price,
            pnl=pnl,
            pnl_pct=pnl_pct,
            rsi=(
                float(record["rsi"])
                if record.get("rsi") is not None else None
            ),
            buy_stage=buy_stage,
            sell_stage=sell_stage,
            tp_stage=int(record.get("tp_stage", 0)),
            sl_stage=int(record.get("sl_stage", 0)),
            max_buy_stages=int(record.get("max_buy_stages", 3)),
            max_sell_stages=int(record.get("max_sell_stages", 3)),
            stage_cooldown_days=stage_cooldown_days,
            last_buy_date=last_buy_date,
            last_sell_date=last_sell_date,
            buy_stage_reset_remaining=DashboardState._stage_reset_remaining(
                buy_stage, last_buy_date, stage_cooldown_days,
            ),
            sell_stage_reset_remaining=DashboardState._stage_reset_remaining(
                sell_stage, last_sell_date, stage_cooldown_days,
            ),
            stop_loss_pct=stop_loss_pct,
            stop_loss_distance=float(
                record.get("stop_loss_distance", pnl_pct - stop_loss_pct)
            ),
        )

    def apply_position_plans(self) -> None:
        """Attach each position's next buy/sell trigger and stop price."""
        from src.strategy.plan import position_plan

        params_by_symbol = dict(self.symbol_params)
        for strategy in self.strategy_instances or []:
            for symbol in getattr(strategy, "symbols", []):
                params_by_symbol.setdefault(
                    symbol, getattr(strategy, "params", {}) or {},
                )
        for symbol, pos in list(self.positions.items()):
            if pos.on_hold != (symbol in self.on_hold):
                pos = pos.model_copy(update={"on_hold": not pos.on_hold})
                self.positions[symbol] = pos
            if self.traded_symbols is not None and symbol not in self.traded_symbols:
                # Held, but switched off or on no list. It has no next rung
                # and no stop, whatever its old strategy's settings say.
                self.positions[symbol] = pos.model_copy(update={
                    "traded": False,
                    "next_buy_rsi": None, "next_buy_stage": None,
                    "next_sell_rsi": None, "next_sell_stage": None,
                    "next_sell_portion": None,
                    "next_buy_price": None, "next_sell_price": None,
                    "stop_price": None,
                    "stop_loss_pct": NO_STOP_PCT,
                    "stop_loss_distance": pos.pnl_pct - NO_STOP_PCT,
                })
                continue
            params = params_by_symbol.get(symbol)
            if params is None:
                continue
            plan = position_plan(
                params, pos.buy_stage, pos.sell_stage, pos.sl_stage,
                pos.avg_price,
                buy_ready=self._cooldown_passed(
                    pos.last_buy_date, pos.stage_cooldown_days, unknown=True,
                ),
                sell_ready=self._cooldown_passed(
                    pos.last_sell_date, pos.stage_cooldown_days, unknown=False,
                ),
            )
            # The stop line everything else measures from is this rung, not
            # the first one: after that one has fired the next is what counts
            stop_pct = plan["stop_pct"]
            plan["stop_loss_pct"] = NO_STOP_PCT if stop_pct is None else stop_pct
            plan["stop_loss_distance"] = pos.pnl_pct - plan["stop_loss_pct"]
            plan["next_buy_price"] = self.price_at_rsi(symbol, plan["next_buy_rsi"])
            plan["next_sell_price"] = self.price_at_rsi(symbol, plan["next_sell_rsi"])
            self.positions[symbol] = pos.model_copy(update=plan)

    def price_at_rsi(self, symbol: str, rsi: float | None) -> float | None:
        """The price at which a symbol's RSI would be ``rsi`` today."""
        from src.strategy.rsi_rules import price_at_rsi

        base = self.rsi_bases.get(symbol)
        return None if base is None or rsi is None else price_at_rsi(base, rsi)

    def replace_positions_from_records(
        self,
        records: list[dict[str, Any] | PositionInfo],
        market: str | None = None,
    ) -> None:
        positions = {
            position.symbol: position
            for position in (self._position_from_record(record) for record in records)
        }

        # `current_positions` is a holding-only table — it has no rsi column,
        # so records read back from it always carry rsi=None. Without this,
        # every /api/positions request replaced the tick's in-memory RSI with
        # nothing and the Positions table showed "-" while the RSI Monitor,
        # reading the same rsi_values, showed the number.
        for symbol, position in positions.items():
            if position.rsi is None and symbol in self.rsi_values:
                positions[symbol] = position.model_copy(
                    update={"rsi": self.rsi_values[symbol]},
                )

        # Same story for price, and for the same reason: the tick path is the
        # single source of truth for it (see the note in
        # dashboard_sync._update_market_positions about not mixing the balance
        # API's evaluation price into price_rsi). The page render rebuilds
        # price/PnL from the latest price_rsi row, while the bot's position
        # sweep carries the KIS balance API's evaluation price — which lags.
        # Both fed this dict, so the WebSocket pushed the lagging number over
        # the freshly rendered one and the P&L-sorted table reshuffled ~60s
        # after every refresh.
        for symbol, position in positions.items():
            tick = self.rsi_prices.get(symbol, {}).get("price")
            if tick is None or position.avg_price <= 0:
                continue
            tick = float(tick)
            if tick == position.current_price:
                continue
            pnl_pct = (tick - position.avg_price) / position.avg_price * 100
            positions[symbol] = position.model_copy(update={
                "current_price": tick,
                "pnl": (tick - position.avg_price) * position.quantity,
                "pnl_pct": pnl_pct,
                # Derived from pnl_pct, so it has to move with it.
                "stop_loss_distance": pnl_pct - position.stop_loss_pct,
            })

        if market is None:
            self.positions = positions
        else:
            market_upper = market.upper()
            self.positions = {
                symbol: position
                for symbol, position in list(self.positions.items())
                if position.market.upper() != market_upper
            }
            self.positions.update(positions)

        for position in positions.values():
            if position.rsi is not None:
                self.rsi_values[position.symbol] = position.rsi
            self.rsi_prices[position.symbol] = {
                "price": position.current_price,
                "market": position.market,
            }

        self.last_update = datetime.now()

    def update_rsi(
        self, symbol: str, rsi: float, price: float = None, market: str = None,
        base: Any = None,
    ):
        self.rsi_values[symbol] = rsi
        if base is not None:
            self.rsi_bases[symbol] = base
        if price is not None:
            self.rsi_prices[symbol] = {"price": price, "market": market}
        if symbol in self.positions:
            self.positions[symbol].rsi = rsi
        self.last_update = datetime.now()

    def set_rsi_thresholds(self, strategy_states: dict):
        """Cache each symbol's RSI ladder levels from the bot's strategy sync.

        Covers every symbol a strategy watches, not just held ones — buy
        candidates are mostly symbols with no position yet.
        """
        self.rsi_thresholds = {
            symbol: {
                k: state[k]
                for k in ("buy_1", "buy_2", "sell_1", "sell_2")
                if state.get(k) is not None
            }
            for symbol, state in strategy_states.items()
        }

    def rsi_levels(self, symbol: str) -> tuple[float, float, float, float]:
        """(buy_1, buy_2, sell_1, sell_2) for a symbol.

        Single source for both the candidate lists and the RSI colouring, so
        a symbol cannot be listed as a candidate without being coloured. The
        defaults match the bands that were hardcoded before the ladder became
        configurable — they apply until the bot syncs.
        """
        levels = self.rsi_thresholds.get(symbol, {})
        return (
            levels.get("buy_1", 30.0),
            levels.get("buy_2", 25.0),
            levels.get("sell_1", 70.0),
            levels.get("sell_2", 75.0),
        )

    def add_price_point(
        self,
        symbol: str,
        time: datetime,
        open_: float,
        high: float,
        low: float,
        close: float,
        volume: int = 0,
    ):
        """Add a price point to history"""
        if symbol not in self.price_history:
            self.price_history[symbol] = []

        point = PricePoint(
            time=f"{time:%Y-%m-%d %H:%M}",
            open=open_,
            high=high,
            low=low,
            close=close,
            volume=volume,
        )
        self.price_history[symbol].append(point)

        # Keep only last 500 points
        if len(self.price_history[symbol]) > 500:
            self.price_history[symbol] = self.price_history[symbol][-500:]

    def add_rsi_point(self, symbol: str, time: datetime, rsi: float):
        """Add RSI point to history"""
        if symbol not in self.rsi_history:
            self.rsi_history[symbol] = []

        self.rsi_history[symbol].append({
            "time": f"{time:%Y-%m-%d %H:%M}",
            "value": rsi,
        })

        # Keep only last 500 points
        if len(self.rsi_history[symbol]) > 500:
            self.rsi_history[symbol] = self.rsi_history[symbol][-500:]

    def add_signal(self, signal_data: dict[str, Any]):
        self.recent_signals.insert(0, {
            **signal_data,
            "timestamp": f"{datetime.now():%Y-%m-%d %H:%M:%S}",
        })
        # Keep only last 50 signals
        self.recent_signals = self.recent_signals[:50]

    def add_order(self, order_data: dict[str, Any]):
        self.recent_orders.insert(0, {
            **order_data,
            "timestamp": f"{datetime.now():%Y-%m-%d %H:%M:%S}",
        })
        # Keep only last 50 orders
        self.recent_orders = self.recent_orders[:50]

    def add_trade_log(
        self,
        symbol: str,
        market: str,
        action: str,
        price: float,
        quantity: int,
        trigger_rule: str,
        result: str = "success",
        rsi: float | None = None,
        pnl: float | None = None,
        pnl_pct: float | None = None,
        timestamp: datetime | str | None = None,
    ):
        """Add detailed trade log"""
        timestamp_value = timestamp or datetime.now()
        log_time = self._format_trade_timestamp(timestamp_value, "%Y-%m-%d %H:%M:%S")
        marker_time = self._format_trade_timestamp(timestamp_value, "%Y-%m-%d %H:%M")
        log = TradeLog(
            timestamp=log_time,
            symbol=symbol,
            market=market,
            action=action,
            price=price,
            quantity=quantity,
            rsi=rsi,
            trigger_rule=trigger_rule,
            result=result,
            pnl=pnl,
            pnl_pct=pnl_pct,
        )
        self.trade_logs.insert(0, log)

        # Also add to trade points for chart markers
        if symbol not in self.trade_points:
            self.trade_points[symbol] = []
        self.trade_points[symbol].append({
            "time": marker_time,
            "action": action,
            "price": price,
            "rsi": rsi,
        })
        # Keep only last 50 points per symbol
        if len(self.trade_points[symbol]) > 50:
            self.trade_points[symbol] = self.trade_points[symbol][-50:]

    @staticmethod
    def _format_trade_timestamp(timestamp: datetime | str, fmt: str) -> str:
        if isinstance(timestamp, datetime):
            return timestamp.strftime(fmt)

        value = timestamp.strip()
        if not value:
            return datetime.now().strftime(fmt)

        try:
            return datetime.fromisoformat(value.replace("Z", "+00:00")).strftime(fmt)
        except ValueError:
            if fmt == "%Y-%m-%d %H:%M" and len(value) >= 16:
                return value[:16]
            return value

    def update_signal_candidates(self):
        """Update list of signal candidates based on RSI values.

        Here and below the dicts are copied before looping: the bot's thread
        adds and drops symbols while a page or an update walks them.
        """
        candidates = []

        for symbol, rsi in list(self.rsi_values.items()):
            position = self.positions.get(symbol)
            market = position.market if position else "Unknown"
            current_price = position.current_price if position else 0

            buy_1, buy_2, sell_1, _ = self.rsi_levels(symbol)

            # Buy candidates by oversold severity. Bands are mutually
            # exclusive so a symbol appears at most once: RSI <= buy_1 used to
            # match BOTH the <=buy_1+5 and <=buy_1 branches, and the render
            # filter (`"buy" in signal_type`) caught both → duplicate rows in
            # the Buy Candidate list. Deep oversold takes precedence.
            if rsi <= buy_1:
                threshold = buy_2
                distance = rsi - threshold
                candidates.append(SignalCandidate(
                    symbol=symbol,
                    market=market,
                    signal_type="buy_candidate_2",
                    rsi=rsi,
                    threshold=threshold,
                    distance=distance,
                    current_price=current_price,
                    reason=f"RSI {rsi:.1f} deep oversold candidate",
                ))
            elif rsi <= buy_1 + 5:
                threshold = buy_1
                distance = rsi - threshold
                candidates.append(SignalCandidate(
                    symbol=symbol,
                    market=market,
                    signal_type="buy_candidate",
                    rsi=rsi,
                    threshold=threshold,
                    distance=distance,
                    current_price=current_price,
                    reason=f"RSI {rsi:.1f} approaching oversold",
                ))

            # Sell candidates: RSI approaching the first sell rung
            if rsi >= sell_1 - 5 and position and position.quantity > 0:
                threshold = sell_1
                distance = rsi - threshold
                candidates.append(SignalCandidate(
                    symbol=symbol,
                    market=market,
                    signal_type="sell_candidate",
                    rsi=rsi,
                    threshold=threshold,
                    distance=distance,
                    current_price=current_price,
                    reason=f"RSI {rsi:.1f} approaching overbought",
                ))

            # Stop loss alert
            if position and position.quantity > 0:
                if position.stop_loss_distance <= 2:  # within 2% of stop loss
                    candidates.append(SignalCandidate(
                        symbol=symbol,
                        market=market,
                        signal_type="stop_loss_alert",
                        rsi=rsi,
                        threshold=position.stop_loss_pct,
                        distance=position.stop_loss_distance,
                        current_price=current_price,
                        reason=f"PnL {position.pnl_pct:.1f}% near stop loss {position.stop_loss_pct}%",
                    ))

        self.signal_candidates = sorted(candidates, key=lambda x: abs(x.distance))

    def update_market_status(self):
        """Update market status overview"""
        krx_rsis = []
        us_rsis = []

        for symbol, rsi in list(self.rsi_values.items()):
            if (position := self.positions.get(symbol)):
                if position.market == "KRX":
                    krx_rsis.append(rsi)
                else:
                    us_rsis.append(rsi)

        # KRX market
        if krx_rsis:
            avg_rsi = sum(krx_rsis) / len(krx_rsis)
            oversold = sum(1 for r in krx_rsis if r <= 30)
            overbought = sum(1 for r in krx_rsis if r >= 70)
            state = "oversold" if avg_rsi < 40 else ("overbought" if avg_rsi > 60 else "neutral")
            self.market_status_krx = MarketStatus(
                market_rsi=avg_rsi,
                oversold_count=oversold,
                overbought_count=overbought,
                total_symbols=len(krx_rsis),
                market_state=state,
            )

        # US market
        if us_rsis:
            avg_rsi = sum(us_rsis) / len(us_rsis)
            oversold = sum(1 for r in us_rsis if r <= 30)
            overbought = sum(1 for r in us_rsis if r >= 70)
            state = "oversold" if avg_rsi < 40 else ("overbought" if avg_rsi > 60 else "neutral")
            self.market_status_us = MarketStatus(
                market_rsi=avg_rsi,
                oversold_count=oversold,
                overbought_count=overbought,
                total_symbols=len(us_rsis),
                market_state=state,
            )

    def update_risk_alerts(self):
        """Update risk alerts"""
        alerts = []

        for symbol, position in list(self.positions.items()):
            # Stop loss imminent
            if position.stop_loss_distance <= 2:
                alerts.append({
                    "type": "stop_loss_imminent",
                    "symbol": symbol,
                    "message": f"{symbol}: {position.pnl_pct:.1f}% (stop loss at {position.stop_loss_pct}%)",
                    "severity": "high",
                    "pnl_pct": position.pnl_pct,
                    "stop_loss_pct": position.stop_loss_pct,
                    # <= 0 once the position is at or past its stop line
                    "distance": position.stop_loss_distance,
                })
        alerts.sort(key=lambda a: a["distance"])

            # Large position warning (if position value > 20% of total)
            # This would need total portfolio value calculation

            # Consecutive losses would need trade history analysis

        self.risk_alerts = alerts

    def set_bot_status(
        self,
        running: bool,
        paper_trading: bool,
        strategies: list[str],
        uptime: str,
        warmup_remaining: str | None = None,
    ):
        self.bot_status = BotStatus(
            running=running,
            paper_trading=paper_trading,
            strategies=strategies,
            uptime=uptime,
            warmup_remaining=warmup_remaining,
        )
        self.strategy_names = strategies

    def update_system_status(
        self,
        auto_trading: bool = True,
        api_connected: bool = True,
        account_tradable: bool = True,
        data_ok: bool = True,
        error: str | None = None,
    ):
        self.system_status = SystemStatus(
            auto_trading_enabled=auto_trading,
            last_strategy_run=f"{self.last_strategy_run:%Y-%m-%d %H:%M:%S}" if self.last_strategy_run else None,
            last_price_update=f"{self.last_price_update:%Y-%m-%d %H:%M:%S}" if self.last_price_update else None,
            api_connected=api_connected,
            account_tradable=account_tradable,
            data_collection_ok=data_ok,
            error_message=error,
        )

    def calculate_performance(
        self,
        equity: tuple[list[dict[str, Any]], list[float]] | None = None,
    ):
        """Calculate performance metrics from equity history and fills.

        ``equity`` is an already-built ``flow_adjusted_series`` result, so a
        caller that has one (the web's shared, cached series) does not pay to
        build it again.
        """

        self.performance = PerformanceMetrics()

        # Calculate from equity history (deposit-neutral TWR series)
        series, returns = equity if equity is not None else flow_adjusted_series(
            self.equity_history, self.cash_flows
        )
        if len(series) >= 2:
            initial = series[0]
            current = series[-1]
            final_index = current["twr_index"]

            # Total return is measured against principal, not the TWR index.
            # TWR only strips a deposit out if the deposit's date is known,
            # and deposits are registered by editing 원금 — which records the
            # new total, not when the money arrived. Against principal only
            # the total matters, so this stays correct with undated deposits.
            principal = sum(f["amount_usd"] for f in self.cash_flows)
            if principal > 0:
                gain = _equity_usd_value(current) - principal
                self.performance.total_return_usd = gain
                self.performance.total_return_pct = gain / principal * 100.0

            # Calculate MDD (Maximum Drawdown) on the TWR index
            peak = 0
            max_drawdown = 0
            for point in series:
                value = point["twr_index"]
                if value > peak:
                    peak = value
                if peak > 0:
                    drawdown = (peak - value) / peak * 100
                    if drawdown > max_drawdown:
                        max_drawdown = drawdown
            self.performance.mdd = max_drawdown

            # Calculate CAGR
            first_time = datetime.fromisoformat(initial.get("timestamp", ""))
            last_time = datetime.fromisoformat(current.get("timestamp", ""))
            days = (last_time - first_time).days
            if days > 0:
                years = days / 365.0
                if years >= 0.01 and final_index > 0:
                    cagr = (
                        (pow(final_index / 100.0, 1 / years) - 1) * 100
                    )
                    self.performance.cagr = max(min(cagr, 9999.99), -9999.99)

            sharpe, sharpe_days = daily_sharpe(series)
            self.performance.sharpe_days = sharpe_days
            self.performance.daily_extremes = daily_extremes(series)
            if sharpe is not None:
                self.performance.sharpe_ratio = max(min(sharpe, 99.99), -99.99)

        # Calculate from fills/trades
        if self.fills:
            sell_trades = [
                f for f in self.fills
                if str(f.get("side") or "").lower() == "sell"
            ]
            pnls = [f.get("pnl", 0) or 0 for f in sell_trades if f.get("pnl") is not None]

            if pnls:
                self.performance.total_trades = len(pnls)
                self.performance.total_pnl = sum(pnls)

                winning = [p for p in pnls if p > 0]
                losing = [p for p in pnls if p < 0]

                self.performance.winning_trades = len(winning)
                self.performance.losing_trades = len(losing)

                if self.performance.total_trades > 0:
                    self.performance.win_rate = (
                        len(winning) / self.performance.total_trades * 100
                    )

                if winning:
                    self.performance.avg_profit = sum(winning) / len(winning)
                    self.performance.best_trade = max(winning)

                if losing:
                    self.performance.avg_loss = sum(losing) / len(losing)
                    self.performance.worst_trade = min(losing)

                # Profit Factor
                gross_profit = sum(winning) if winning else 0
                gross_loss = abs(sum(losing)) if losing else 0
                if gross_loss > 0:
                    self.performance.profit_factor = gross_profit / gross_loss


# Global dashboard state
dashboard_state = DashboardState()


def _trigger_bot_reload() -> bool:
    """Hot-reload the bot's strategies. Returns whether the bot was reachable.

    The reload has to run on the BOT's event loop. This web app lives in its
    own thread with its own loop, and reloading refetches daily bars through
    the broker, whose aiohttp session is bound to the bot's loop — driving it
    from here fails mid-fetch ("attached to a different loop"), leaving every
    strategy with an empty RSI base and the bot silently unable to trade.
    """
    cb = dashboard_state.reload_callback
    loop = dashboard_state.bot_loop
    if cb is None or loop is None:
        return False

    async def _reload():
        try:
            await cb()
        except Exception as e:
            logger.error(f"Strategy reload failed: {e}")

    asyncio.run_coroutine_threadsafe(_reload(), loop)
    return True


# Readiness: how long the bot may go without a strategy run while the market
# is open (ticks come every ~10s), and how long its loop may take to answer.
READY_TICK_STALE_AFTER = timedelta(minutes=10)
READY_LOOP_TIMEOUT = 5.0


async def _bot_loop_responds(loop: asyncio.AbstractEventLoop) -> bool:
    """True when the bot's event loop runs a no-op within the timeout."""
    if loop.is_closed() or not loop.is_running():
        return False
    try:
        future = asyncio.run_coroutine_threadsafe(asyncio.sleep(0), loop)
        await asyncio.wait_for(asyncio.wrap_future(future), READY_LOOP_TIMEOUT)
        return True
    except Exception:
        return False


async def readiness_checks(
    state: "DashboardState", now: datetime | None = None,
) -> dict[str, str]:
    """Named checks for /readyz, each "ok" or a short failure reason.

    Without a bot (dashboard-only mode) only the web app itself is checked.
    """
    checks: dict[str, str] = {}
    loop = state.bot_loop
    if loop is None:
        return checks
    checks["bot_loop"] = "ok" if await _bot_loop_responds(loop) else "unresponsive"

    market_open = False
    if state.market_open_check is not None:
        try:
            market_open = bool(state.market_open_check())
        except Exception:
            market_open = False
    if market_open:
        now = now or datetime.now()
        last = state.last_strategy_run
        if last is None or now - last > READY_TICK_STALE_AFTER:
            checks["ticks"] = "stale"
        else:
            checks["ticks"] = "ok"
    else:
        checks["ticks"] = "market closed"
    return checks


def _check_failed(value: str) -> bool:
    return value not in ("ok", "market closed")


# Global templates (created once)
templates = Jinja2Templates(directory=str(BASE_DIR / "templates"))


def _usd_signed(
    value: float | None, decimals: int = 2, truncate: bool = False,
) -> str:
    """Signed USD with the sign outside the symbol: +$1,234.56 / -$1,234.56.

    Writing this inline as ``${{ "{:+,.2f}".format(x) }}`` puts the sign
    INSIDE, rendering "$-1,234.56". Six templates had drifted into that,
    each disagreeing with the live WebSocket update that overwrote it a
    second later. Registered as a filter so there is one copy to be wrong.

    truncate=True cuts the magnitude at `decimals` places instead of
    rounding (main-page P&L wants the raw digits, not a rounded one).
    Goes through Decimal(str(...)) rather than float math so a value
    that's conceptually exact at the cut point (e.g. 743.50) can't drop
    a cent from float representation error (743.499999999...).
    """
    if value is None:
        return "-"
    sign = "+" if value > 0 else ("-" if value < 0 else "")
    magnitude = abs(value)
    if truncate:
        quantum = Decimal(1).scaleb(-decimals)
        magnitude = float(
            Decimal(str(magnitude)).quantize(quantum, rounding=ROUND_DOWN)
        )
    return f"{sign}${magnitude:,.{decimals}f}"


templates.env.filters["usd_signed"] = _usd_signed


def _usd(value: float | None) -> str:
    """A balance: $1,234.56, and -$1,234.56 when it is below zero."""
    if value is None:
        return "—"
    return f"{'-' if value < 0 else ''}${abs(value):,.2f}"


templates.env.filters["usd"] = _usd


def _tone(value: float | None) -> str:
    """CSS class for a P&L figure: a gain, a loss, or neither.

    Zero used to count as a gain, so a flat account showed a red $0.00.
    Anything that prints as 0.00 is neutral.
    """
    if value is None or abs(value) < 0.005:
        return ""
    return "positive" if value > 0 else "negative"


templates.env.filters["tone"] = _tone


def _plural(count: int | None, noun: str, plural: str | None = None) -> str:
    """"1 symbol", "22 symbols" — a count with its noun in the right number."""
    n = int(count or 0)
    return f"{n:,} {noun if n == 1 else (plural or noun + 's')}"


templates.env.filters["plural"] = _plural


def _compact_number(value: float, prefix: str = "", signed: bool = False) -> str:
    """Short form of a large figure: $123.5K, -$2.14M, 6.70B.

    Mirrors compactNumber() in script.js.
    """
    magnitude = abs(value)
    body = f"{magnitude:,.0f}"
    for limit, unit, digits in (
        (1e3, "K", 1), (1e6, "M", 2), (1e9, "B", 2), (1e12, "T", 2),
    ):
        # 999,960 is 1.00M, not 1000.0K: step up where the unit below
        # would round to a thousand
        if magnitude >= limit * 0.9995:
            body = f"{magnitude / limit:.{digits}f}{unit}"
    sign = "-" if value < 0 else ("+" if signed and value > 0 else "")
    return f"{sign}{prefix}{body}"


def _fit(
    full: str, value: float | None, max_chars: int,
    prefix: str = "", signed: bool = False,
) -> Markup:
    """A figure for a slot that holds max_chars on a 320px phone.

    Short enough: printed as is. Longer: the full figure for desktop and a
    compact one for phones, swapped by CSS (.n-full / .n-short), because a
    figure that does not fit was being broken in the middle of its digits.
    """
    text = str(full).strip()
    if value is None or len(text) <= max_chars:
        return Markup(escape(text))
    short = _compact_number(float(value), prefix, signed)
    if len(short) >= len(text):
        return Markup(escape(text))
    return Markup(
        f'<span class="n-full">{escape(text)}</span>'
        f'<span class="n-short">{escape(short)}</span>'
    )


templates.env.filters["fit"] = _fit


def _rsi_text(value: float | None) -> str:
    """RSI to one decimal; exactly 100 drops it so the column fits 4 chars."""
    if value is None:
        return "-"
    return "100" if value >= 99.95 else f"{value:.1f}"


templates.env.filters["rsi_text"] = _rsi_text


def _asset_version(name: str) -> int:
    """Cache-buster derived from the file's mtime.

    Hand-bumping ?v= in base.html was forgotten on style.css edits, so the
    service worker (cache-first on /static/) kept serving stale CSS until a
    manual reload. Deriving it from mtime makes that impossible to forget.
    """
    try:
        return int((BASE_DIR / "static" / name).stat().st_mtime)
    except OSError:
        return 0


templates.env.globals["asset_v"] = _asset_version
_ACTION_LABELS = {
    "buy": "BUY", "sell": "SELL", "partial_sell": "PARTIAL",
    "stop_loss": "STOP", "take_profit": "TP",
}
templates.env.globals["action_labels"] = _ACTION_LABELS
templates.env.globals["action_label"] = (
    lambda action: _ACTION_LABELS.get(str(action), str(action).upper())
)
templates.env.globals["sym_name"] = (
    lambda symbol: dashboard_state.symbol_names.get(str(symbol).upper(), "")
)


def _avg_rsi() -> float | None:
    """Simple average of the live RSI values, for the header badge.

    Registered as a Jinja global (not passed per-route) so it shows up in
    _header.html on every page without every route wiring it through.
    """
    values = list(dashboard_state.rsi_values.values())
    return sum(values) / len(values) if values else None


templates.env.globals["avg_rsi"] = _avg_rsi
templates.env.globals["on_hold"] = lambda symbol: symbol in dashboard_state.on_hold
# When a page was made: a page shown from the phone's own copy while the
# server is out of reach tells how old its numbers are (script.js)
templates.env.globals["drawn_at"] = lambda: int(time.time() * 1000)


def _rsi_class(symbol: str, rsi: float | None) -> str:
    """CSS class for an RSI readout, on the same bands as the candidate lists.

    Which side it is nearing decides the colour, as everywhere else: buying
    red, selling blue. "deep" is past the first rung and at the second. An
    unknown symbol (the portfolio's average) gets the default ladder.
    Registered as a Jinja global for the same reason as avg_rsi().
    """
    if rsi is None:
        return ""
    buy_1, buy_2, sell_1, sell_2 = dashboard_state.rsi_levels(symbol)
    if rsi <= buy_1 + 5:
        return "rsi-low rsi-deep" if rsi <= buy_2 else "rsi-low"
    if rsi >= sell_1 - 5:
        return "rsi-high rsi-deep" if rsi >= sell_2 else "rsi-high"
    return "rsi-neutral"


templates.env.globals["rsi_class"] = _rsi_class


def _near_buy(symbol: str, rsi: float | None) -> bool:
    """True while RSI sits within 5 of the symbol's first buy rung.

    Same band that puts a symbol in the Buy Candidates list, so the RSI
    Monitor cannot highlight something the candidate list ignores.
    """
    if rsi is None:
        return False
    buy_1, _, _, _ = dashboard_state.rsi_levels(symbol)
    return rsi <= buy_1 + 5


def _near_sell(symbol: str, rsi: float | None) -> bool:
    """The sell-side mirror of near_buy(): within 5 of the first sell rung."""
    if rsi is None:
        return False
    _, _, sell_1, _ = dashboard_state.rsi_levels(symbol)
    return rsi >= sell_1 - 5


# The 11 GICS sectors. Kept in GICS order rather than sorted, so the list
# reads the way sector tables normally do.
SECTOR_CHOICES = (
    "정보기술",
    "커뮤니케이션 서비스",
    "경기소비재",
    "필수소비재",
    "에너지",
    "금융",
    "헬스케어",
    "산업재",
    "소재",
    "부동산",
    "유틸리티",
)


def aggregate_by_sector(
    symbols: list[dict],
    positions: list[dict],
    fills: list[dict],
    total_value: float,
) -> list[dict]:
    """Group monitored symbols by sector, with both weight readings.

    planned_pct is each sector's share of the summed max_weight caps, not a
    share of the account — the caps deliberately over-subscribe (17 symbols
    at 20% each is 340%), so only the normalized shape is comparable against
    actual_pct, which is real market value over account equity.

    Symbols with no sector stored land in "미지정" rather than being
    dropped, so the page shows what still needs filling in.
    """
    held = {p["symbol"]: p["quantity"] * p["current_price"] for p in positions}
    realized: dict[str, float] = {}
    trades: dict[str, int] = {}
    for f in fills:
        if f.get("pnl") is None:
            continue
        realized[f["symbol"]] = realized.get(f["symbol"], 0.0) + f["pnl"]
        trades[f["symbol"]] = trades.get(f["symbol"], 0) + 1

    buckets: dict[str, dict] = {}
    for s in symbols:
        sector = (s.get("sector") or "").strip() or "미지정"
        b = buckets.setdefault(sector, {
            "sector": sector, "symbols": [], "cap_sum": 0.0,
            "value": 0.0, "realized_pnl": 0.0, "trades": 0,
        })
        b["symbols"].append(s["symbol"])
        b["cap_sum"] += s.get("max_weight", 20.0)
        b["value"] += held.get(s["symbol"], 0.0)
        b["realized_pnl"] += realized.get(s["symbol"], 0.0)
        b["trades"] += trades.get(s["symbol"], 0)

    total_caps = sum(b["cap_sum"] for b in buckets.values())
    rows = []
    for b in buckets.values():
        b["planned_pct"] = (
            b["cap_sum"] / total_caps * 100 if total_caps > 0 else 0.0
        )
        b["actual_pct"] = (
            b["value"] / total_value * 100 if total_value > 0 else 0.0
        )
        rows.append(b)

    # 미지정 sinks to the bottom; it is a to-do, not a real sector.
    rows.sort(key=lambda r: (r["sector"] == "미지정", -r["planned_pct"]))
    return rows


templates.env.globals["near_buy"] = _near_buy
templates.env.globals["near_sell"] = _near_sell


# Mock mode: skip authentication entirely. DASHBOARD_NO_AUTH=1 for local runs, which
# have no Google gate in front. With live trading it takes a second switch
# (DASHBOARD_NO_AUTH_LIVE=1): an open dashboard there moves real money.
MOCK_MODE: bool = security.auth_bypass_allowed()
if os.getenv("DASHBOARD_NO_AUTH") == "1" and not MOCK_MODE:
    logger.critical(
        "DASHBOARD_NO_AUTH=1 is ignored with TRADING_MODE=live: the dashboard "
        "requires the login gate. Set DASHBOARD_NO_AUTH_LIVE=1 as well only if "
        "nothing but you can reach this port."
    )

# Rate limiter
limiter = Limiter(key_func=get_remote_address)

# Security headers
_csp = (
    secure.ContentSecurityPolicy()
    .default_src("'self'")
    .script_src("'self'", "'unsafe-inline'")
    .style_src("'self'", "'unsafe-inline'")
    .font_src("'self'")
    .img_src("'self'", "data:")
    # 'self' covers the dashboard's own WebSocket. The former "ws: wss:"
    # allowed a connection to any host — a way out for data if a script
    # were ever injected.
    .connect_src("'self'")
    .object_src("'none'")
    .base_uri("'self'")
    .form_action("'self'")
    .frame_ancestors("'none'")
)
secure_headers = secure.Secure(csp=_csp)


_SESSION_LABELS = {
    "day_market": "Day market", "pre": "Pre-market", "regular": "Regular",
    "after": "After-hours", "closed": "Closed",
}
_WEEKDAYS = ("Mon", "Tue", "Wed", "Thu", "Fri", "Sat", "Sun")
_session_cache: dict[str, Any] = {}


def market_sessions() -> list[dict[str, Any]]:
    """The US session now and the next few, for the dashboard's market line.

    ``from`` is epoch milliseconds: the page moves on to the next entry by
    itself, since no update is sent while the market is closed. ``note`` says
    when the session ends ("until 06:00") or, closed, when it opens.
    """
    now = datetime.now()
    cached = _session_cache.get("rows")
    if cached is None or now >= _session_cache["until"]:
        found = upcoming_sessions(now)
        cached = []
        for (at, session), (end, _) in zip(found, found[1:]):
            closed = session is Session.CLOSED
            day = "" if end - at < timedelta(hours=20) else f"{_WEEKDAYS[end.weekday()]} "
            cached.append({
                "from": int(at.timestamp() * 1000),
                "session": session.value,
                "label": _SESSION_LABELS[session.value],
                "note": f"{'opens' if closed else 'until'} {day}{end:%H:%M}",
            })
        _session_cache.update(rows=cached, until=found[1][0] if len(found) > 1 else now)
    return cached


templates.env.globals["market_sessions"] = market_sessions


def _with_security_headers(request: Request, response):
    """The headers every answer carries, whichever way it was made."""
    secure_headers.set_headers(response)
    https = (
        request.url.scheme == "https"
        or request.headers.get("x-forwarded-proto", "").split(",")[0].strip() == "https"
    )
    for name, value in security.security_headers(https=https).items():
        response.headers.setdefault(name, value)
    return response


# stop_loss_pct of a position with no stop armed. No real P&L reaches it.
NO_STOP_PCT = -1000.0

# Days two holdings must share before their correlation means anything
CORRELATION_MIN_DAYS = 20


def _rate_limit_handler(request: Request, exc: RateLimitExceeded) -> JSONResponse:
    return JSONResponse(status_code=429, content={"detail": "Too many requests"})


# Login is done in front of the app by oauth2-proxy (Google login, allowed accounts
# only). Traefik adds this header to requests that passed it and overwrites any
# client-sent value, so its presence means "logged in". See environment/auth/.
AUTH_EMAIL_HEADER = security.AUTH_EMAIL_HEADER


def verify_session(request: Request) -> bool:
    """Check the request came through the Google login gate.

    The header's presence is the gate's word. Two optional settings stop
    the app from taking anyone else's word for it: AUTH_ALLOWED_EMAILS (the
    accounts accepted here) and AUTH_PROXY_SECRET (a value the gate adds to
    every request it forwards). See src/web/security.py.
    """
    return MOCK_MODE or security.gate_passed(request.headers) is not None


def _signed_in_as(request: Request) -> str:
    return (request.headers.get(AUTH_EMAIL_HEADER) or "").strip() or (
        "no-auth mode" if MOCK_MODE else "-"
    )


def require_auth(request: Request):
    """Dependency to require authentication"""
    if not verify_session(request):
        raise HTTPException(status_code=401, detail="Not authenticated")


def symbol_neighbours(
    symbol: str, held: list[str], watched: list[str],
) -> tuple[str | None, str | None]:
    """Previous and next ticker for the arrows on the symbol page.

    A held symbol pages through the holdings, anything else through the
    rest of the watch list, both in alphabetical order and wrapping round.
    """
    held_set = set(held)
    ring = sorted(held_set) if symbol in held_set else sorted(set(watched) - held_set)
    if symbol not in ring or len(ring) < 2:
        return None, None
    i = ring.index(symbol)
    return ring[i - 1], ring[(i + 1) % len(ring)]


# Shown when a request arrives without the Google gate's identity (an expired
# sign-in that the gate did not catch, or an address that is not allowed).
# Self-contained: it must render even when nothing else can be fetched.
_SIGN_IN_PAGE = """<!DOCTYPE html>
<html lang="en">
<head>
<meta charset="UTF-8">
<meta name="viewport" content="width=device-width, initial-scale=1.0, viewport-fit=cover">
<meta name="robots" content="noindex">
<title>Sign in - BeRich</title>
<style>
  :root { color-scheme: dark light; --bg: #0f172a; --card: #1e293b; --text: #f8fafc; --dim: #a6b3c6; --blue: #60a5fa; }
  @media (prefers-color-scheme: light) {
    :root { --bg: #f8fafc; --card: #ffffff; --text: #0f172a; --dim: #56657a; --blue: #1d4ed8; }
  }
  * { box-sizing: border-box; margin: 0; }
  body { min-height: 100vh; min-height: 100dvh; display: flex; align-items: center; justify-content: center;
         padding: 24px; background: var(--bg); color: var(--text);
         font-family: -apple-system, BlinkMacSystemFont, 'Segoe UI', sans-serif; text-align: center; }
  main { max-width: 360px; width: 100%; background: var(--card); border-radius: 12px; padding: 32px 24px; }
  h1 { font-size: 28px; margin-bottom: 12px; }
  h1 span { color: var(--blue); }
  p { color: var(--dim); line-height: 1.5; margin-bottom: 20px; }
  a { display: inline-flex; align-items: center; justify-content: center; min-height: 44px; padding: 0 24px;
      border-radius: 8px; background: #2563eb; color: #fff; font-size: 15px; font-weight: 600; text-decoration: none; }
</style>
</head>
<body>
<main>
  <h1>Be<span>Rich</span></h1>
  <p>Sign in with the Google account that has access to this dashboard.</p>
  <a href="/oauth2/start?rd=/">Sign in</a>
</main>
</body>
</html>
"""

# A page whose handler failed. Self-contained for the same reason, and
# because the templates may be what failed.
_SERVER_ERROR_PAGE = _SIGN_IN_PAGE.replace(
    "<title>Sign in - BeRich</title>", "<title>Error - BeRich</title>",
).replace(
    "<p>Sign in with the Google account that has access to this dashboard.</p>",
    "<p>This page could not be put together. The server log has the reason.</p>",
).replace(
    '<a href="/oauth2/start?rd=/">Sign in</a>',
    '<a href="" onclick="location.reload();return false;">Try again</a>'
    '<p style="margin:16px 0 0"><a href="/" style="background:none;color:var(--blue);'
    'min-height:0;padding:0;font-weight:500">Dashboard</a></p>',
)


def _ticker_or_404(symbol: str) -> str:
    """A ticker from a URL, upper-cased; anything that is not shaped like
    one is simply not found (it also ends up in page scripts and queries)."""
    ticker = symbol.strip().upper()
    if not SYMBOL_RE.fullmatch(ticker):
        raise HTTPException(status_code=404, detail="Not found")
    return ticker


def _debug_endpoints_enabled() -> bool:
    """The /api/debug/* seeders overwrite what the dashboard shows and one
    of them freezes the bot's tick loop. DEBUG=true alone used to enable
    them — on a live account too."""
    return (
        os.getenv("DEBUG") == "true"
        and os.getenv("TRADING_MODE", "paper").strip().lower() != "live"
    )


def create_app() -> FastAPI:
    """Create FastAPI application"""
    _debug = os.getenv("DEBUG") == "true"
    app = FastAPI(
        title="BeRich Dashboard",
        version="1.0.0",
        docs_url="/docs" if _debug else None,
        redoc_url="/redoc" if _debug else None,
        openapi_url="/openapi.json" if _debug else None,
    )
    app.router.add_event_handler("shutdown", dispose_web_storages)

    # Rate limiter + security headers
    app.state.limiter = limiter
    app.add_exception_handler(RateLimitExceeded, _rate_limit_handler)

    # A page address that leads nowhere gets a page, not {"detail": "Not
    # Found"}: the installed app has no address bar to escape from it.
    # Everything else (the API, files, requests without a sign-in) keeps
    # the plain answer.
    # The same for a page whose handler fails: "Internal Server Error" in
    # plain text is as much of a dead end. The error is still raised to the
    # server log after this answer is sent.
    @app.exception_handler(Exception)
    async def _page_failed(request: Request, exc: Exception):
        path = request.url.path
        if (
            request.method == "GET"
            and not path.startswith(("/api/", "/static/", "/ws", "/oauth2/"))
            and "text/html" in request.headers.get("accept", "")
        ):
            response = HTMLResponse(_SERVER_ERROR_PAGE, status_code=500)
        else:
            response = JSONResponse(
                {"detail": "Internal Server Error"}, status_code=500,
            )
        # This answer is made outside the security middleware
        return _with_security_headers(request, response)

    @app.exception_handler(RequestValidationError)
    async def _refused(request: Request, exc: RequestValidationError):
        """What was wrong and where. The default answer repeats what was
        sent, and fails itself over a number JSON has no form for."""
        return JSONResponse({"detail": [
            {"type": e.get("type"), "loc": list(e.get("loc") or ()), "msg": str(e.get("msg"))}
            for e in exc.errors()
        ]}, status_code=422)

    @app.exception_handler(StarletteHTTPException)
    async def _page_not_found(request: Request, exc: StarletteHTTPException):
        path = request.url.path
        wants_page = (
            exc.status_code == 404
            and request.method == "GET"
            and not path.startswith(("/api/", "/static/", "/ws", "/oauth2/"))
            and "text/html" in request.headers.get("accept", "")
        )
        if not wants_page or not verify_session(request):
            return await http_exception_handler(request, exc)
        return templates.TemplateResponse(
            request=request,
            name="not_found.html",
            context={
                "request": request,
                "active_page": "",
                "bot_status": dashboard_state.bot_status,
                "trading_paused": dashboard_state.trading_paused,
                "last_update": dashboard_state.last_update,
                "pnl_usd": float(dashboard_state.pnl_usd),
            },
            status_code=404,
        )
    app.add_middleware(SlowAPIMiddleware)
    # Pages and JSON compress about tenfold (the Trades page is megabytes of
    # markup on a long-running account), and this is read on a phone.
    app.add_middleware(GZipMiddleware, minimum_size=1024)

    # Mount static files
    static_dir = BASE_DIR / "static"
    if static_dir.exists():
        app.mount("/static", StaticFiles(directory=str(static_dir)), name="static")

    # PWA: serve service worker from root scope so it can control the whole site.
    # StaticFiles mounts at /static would scope the SW to /static/ only.
    @app.get("/sw.js", include_in_schema=False)
    async def service_worker():
        sw_path = static_dir / "sw.js"
        if not sw_path.exists():
            raise HTTPException(status_code=404)
        return FileResponse(
            sw_path,
            media_type="application/javascript",
            headers={
                "Service-Worker-Allowed": "/",
                "Cache-Control": "no-cache",
            },
        )

    @app.get("/manifest.webmanifest", include_in_schema=False)
    async def manifest():
        m_path = static_dir / "manifest.webmanifest"
        if not m_path.exists():
            raise HTTPException(status_code=404)
        return FileResponse(m_path, media_type="application/manifest+json")

    # Kubernetes probes: unauthenticated, cheap, no account data.
    @app.get("/healthz", include_in_schema=False)
    @limiter.exempt
    async def healthz():
        return {"status": "ok"}

    @app.get("/readyz", include_in_schema=False)
    @limiter.exempt
    async def readyz():
        checks = await readiness_checks(dashboard_state)
        ready = not any(_check_failed(v) for v in checks.values())
        return JSONResponse(
            status_code=200 if ready else 503,
            content={"status": "ok" if ready else "unavailable", "checks": checks},
            headers={"Cache-Control": "no-store"},
        )

    @app.middleware("http")
    async def security_middleware(request: Request, call_next):
        """Auth check for /api/ routes, cross-site refusal, security headers."""
        path = request.url.path
        changes_state = request.method not in security.SAFE_METHODS
        response = None
        if changes_state and security.is_cross_site(request.headers):
            # Another site made the owner's browser send this. The login
            # cookie would ride along and the request would arrive signed
            # in: pausing trading or deleting a symbol took one hidden form.
            logger.warning(
                f"[SECURITY] cross-site {request.method} {path} refused "
                f"(origin {request.headers.get('origin')!r})"
            )
            response = JSONResponse(
                status_code=403, content={"detail": "Cross-site request refused"},
            )
        elif path.startswith("/api/") and not verify_session(request):
            response = JSONResponse(
                status_code=401,
                content={"detail": "Not authenticated"},
            )
        if response is None:
            response = await call_next(request)
            if changes_state and path.startswith("/api/"):
                # Who changed what: the only record of it besides the data
                logger.info(
                    f"[AUDIT] {_signed_in_as(request)} {request.method} {path} "
                    f"-> {response.status_code}"
                )
                if (
                    path.startswith(("/api/symbols", "/api/strategies"))
                    and response.status_code < 400
                ):
                    # Open dashboards say what is traded without a reload
                    await _refresh_symbol_configs()
        _with_security_headers(request, response)
        if path.startswith("/static/") and response.status_code == 200:
            # A URL carrying ?v= changes whenever the file does, so it can
            # be kept for good; the rest are revalidated after a day.
            response.headers["Cache-Control"] = (
                "public, max-age=31536000, immutable"
                if "v" in request.query_params
                else "public, max-age=86400"
            )
        elif "cache-control" not in response.headers:
            # Account data: never in a shared cache. API answers are not
            # kept at all; pages may be kept by this browser only and are
            # checked with the server before being shown again.
            response.headers["Cache-Control"] = (
                "private, no-store" if path.startswith("/api/")
                else "private, no-cache"
            )
        return response

    @app.get("/login")
    async def login_page():
        """Only reached by requests that skipped the Google gate (pages redirect here)"""
        return HTMLResponse(_SIGN_IN_PAGE, status_code=401)

    @app.get("/logout")
    async def logout():
        """Sign out of the Google gate; it then sends the browser back to log in"""
        return RedirectResponse(
            url="/oauth2/sign_out?rd=/", status_code=302,
            # The service worker keeps the last pages for offline use, and
            # those hold account data: signing out removes them
            headers={"Clear-Site-Data": '"cache", "storage"'},
        )

    @app.get("/", response_class=HTMLResponse)
    async def index(request: Request):
        """Main dashboard page"""
        if not verify_session(request):
            return RedirectResponse(url="/login", status_code=302)

        await _load_fills_for_web()
        positions = await _get_current_positions_for_web()
        # Default order: P&L ascending (client can re-sort by rsi/price/symbol)
        positions.sort(key=lambda p: p.pnl_pct)
        from src.core import decisions

        # Update derived states
        dashboard_state.update_signal_candidates()
        dashboard_state.update_market_status()
        dashboard_state.update_risk_alerts()

        # Calculate portfolio summary
        krw_positions = [p for p in positions if p.market == "KRX"]
        us_positions = [p for p in positions if p.market != "KRX"]

        total_krw_value = float(dashboard_state.balance_krw)
        total_usd_value = float(dashboard_state.balance_usd)
        cash_ratio_krw = (float(dashboard_state.cash_krw) / total_krw_value * 100) if total_krw_value > 0 else 0
        cash_ratio_usd = (float(dashboard_state.cash_usd) / total_usd_value * 100) if total_usd_value > 0 else 0
        buying_power_usd = _buying_power_usd()
        day_base = await _day_start_equity_for_web()
        trend = await _month_trend()

        buy_candidates, sell_candidates = _candidates()
        stop_loss_alerts = [c for c in dashboard_state.signal_candidates if c.signal_type == "stop_loss_alert"]

        context = {
            "request": request,
            "active_page": "dashboard",
            "decisions": decisions.recent(10),
            # Portfolio summary
            "positions": positions,
            "krw_positions": krw_positions,
            "us_positions": us_positions,
            "position_count": len(positions),
            # Balance
            "balance_krw": float(dashboard_state.balance_krw),
            "balance_usd": float(dashboard_state.balance_usd),
            "cash_krw": float(dashboard_state.cash_krw),
            "cash_usd": float(dashboard_state.cash_usd),
            "cash_ratio_krw": cash_ratio_krw,
            "cash_ratio_usd": cash_ratio_usd,
            "buying_power_usd": buying_power_usd,
            "buying_power_cash_usd": _usd_or_none(dashboard_state.buying_power_cash_usd),
            "buying_power_proceeds_usd": _usd_or_none(
                dashboard_state.buying_power_proceeds_usd
            ),
            "pnl_krw": float(dashboard_state.pnl_krw),
            "pnl_usd": float(dashboard_state.pnl_usd),
            "daily_pnl": float(dashboard_state.daily_pnl),
            "total_pnl": float(dashboard_state.total_pnl),
            # Account value at the start of the trading day (None if unknown)
            "day_base_usd": day_base,
            "trend": trend,
            "day_key": day_boundary().date().isoformat(),
            # RSI with price info
            "rsi_values": dict(dashboard_state.rsi_values),
            "rsi_with_prices": {
                symbol: {
                    "rsi": rsi,
                    "price": dashboard_state.rsi_prices.get(symbol, {}).get("price"),
                    "market": dashboard_state.rsi_prices.get(symbol, {}).get("market"),
                }
                # Default order: RSI ascending (client can re-sort by name/price)
                for symbol, rsi in sorted(
                    dashboard_state.rsi_values.items(), key=lambda kv: kv[1]
                )
            },
            # Signals and orders
            "recent_signals": list(dashboard_state.recent_signals[:20]),
            "recent_orders": list(dashboard_state.recent_orders[:20]),
            "trade_logs": [log.model_dump() for log in dashboard_state.trade_logs[:20]],
            # Signal candidates
            "buy_candidates": buy_candidates,
            "sell_candidates": sell_candidates,
            "stop_loss_alerts": [c.model_dump() for c in stop_loss_alerts],
            # Status
            "bot_status": dashboard_state.bot_status,
            "trading_paused": dashboard_state.trading_paused,
            "system_status": _system_status(),
            "last_update": dashboard_state.last_update,
            # Market status
            "market_status_krx": dashboard_state.market_status_krx.model_dump(),
            "market_status_us": dashboard_state.market_status_us.model_dump(),
            # Risk
            "risk_alerts": dashboard_state.risk_alerts,
            # Performance
            "performance": dashboard_state.performance.model_dump(),
        }
        return templates.TemplateResponse(
            request=request,
            name="index.html",
            context=context,
        )

    @app.get("/trades", response_class=HTMLResponse)
    async def trades_page(request: Request):
        """Trade log page"""
        if not verify_session(request):
            return RedirectResponse(url="/login", status_code=302)

        await _load_fills_for_web()
        logs = dashboard_state.trade_logs
        context = {
            "request": request,
            "active_page": "trades",
            "trade_logs": [log.model_dump() for log in logs],
            # The rows the page's script draws from, as one list serialised
            # once. Built field by field in the template it took a tojson
            # call per cell — fifteen thousand for 1,500 trades.
            "trade_rows": [
                [
                    log.timestamp, log.symbol, log.market, log.action,
                    log.price, log.quantity, log.rsi, log.result,
                    log.pnl, log.pnl_pct,
                ]
                for log in logs
            ],
            "bot_status": dashboard_state.bot_status,
            "trading_paused": dashboard_state.trading_paused,
            "last_update": dashboard_state.last_update,
            "pnl_usd": float(dashboard_state.pnl_usd),
        }
        return templates.TemplateResponse(
            request=request,
            name="trades.html",
            context=context,
        )

    @app.get("/trades.csv")
    async def trades_file(request: Request):
        """Every fill, as a file for a spreadsheet"""
        if not verify_session(request):
            return RedirectResponse(url="/login", status_code=302)
        from src.analytics.export import trades_csv

        await _load_fills_for_web()
        name = f"berich-trades-{datetime.now():%Y-%m-%d}.csv"
        return Response(
            trades_csv(dashboard_state.fills),
            media_type="text/csv; charset=utf-8",
            headers={
                "Content-Disposition": f'attachment; filename="{name}"',
                "Cache-Control": "private, no-store",
            },
        )

    @app.get("/performance", response_class=HTMLResponse)
    async def performance_page(request: Request):
        """Performance analysis page"""
        if not verify_session(request):
            return RedirectResponse(url="/login", status_code=302)

        await _load_fills_for_web()
        bundle = await _equity_bundle()
        # The first visit after a start has no rate yet: the page does not
        # wait for Yahoo, it fills the tax card in when the answer is there
        fx = await usdkrw_rates(dashboard_state.fills, wait=0.2)
        # Last, with nothing awaited between here and the reply: every page
        # recalculates this shared object, and one loading during the FX
        # lookup left its own numbers (a +0.00% return) on this page
        dashboard_state.calculate_performance(
            (bundle["series"], bundle["returns"])
        )

        context = {
            "request": request,
            "active_page": "performance",
            "performance": dashboard_state.performance.model_dump(),
            "principal_usd": sum(
                f["amount_usd"] for f in dashboard_state.cash_flows
            ),
            "cash_flows": dashboard_state.cash_flows,
            "trade_logs": [log.model_dump() for log in dashboard_state.trade_logs],
            "fills": dashboard_state.fills,
            "tax_years": capital_gains_tax_by_year(dashboard_state.fills, fx or {}),
            "tax_pending": fx is None,
            "tax_last_day": last_day_to_sell(datetime.now()),
            "balance_usd": float(dashboard_state.balance_usd),
            "pnl_usd": float(dashboard_state.pnl_usd),
            "bot_status": dashboard_state.bot_status,
            "trading_paused": dashboard_state.trading_paused,
            "last_update": dashboard_state.last_update,
        }
        return templates.TemplateResponse(
            request=request,
            name="performance.html",
            context=context,
        )

    @app.get("/menu", response_class=HTMLResponse)
    async def menu_page(request: Request):
        """Mobile menu page"""
        if not verify_session(request):
            return RedirectResponse(url="/login", status_code=302)

        context = {
            "request": request,
            "active_page": "menu",
            "bot_status": dashboard_state.bot_status,
            "trading_paused": dashboard_state.trading_paused,
            "last_update": dashboard_state.last_update,
            "pnl_usd": float(dashboard_state.pnl_usd),
        }
        return templates.TemplateResponse(
            request=request,
            name="menu.html",
            context=context,
        )

    @app.get("/api/status")
    async def get_status():
        """Get current bot status"""
        return {
            "bot_status": dashboard_state.bot_status,
            "trading_paused": dashboard_state.trading_paused,
            "system_status": _system_status(),
            "balance_krw": float(dashboard_state.balance_krw),
            "balance_usd": float(dashboard_state.balance_usd),
            "cash_krw": float(dashboard_state.cash_krw),
            "cash_usd": float(dashboard_state.cash_usd),
            "pnl_krw": float(dashboard_state.pnl_krw),
            "pnl_usd": float(dashboard_state.pnl_usd),
            "daily_pnl": float(dashboard_state.daily_pnl),
            "total_pnl": float(dashboard_state.total_pnl),
            "last_update": dashboard_state.last_update.isoformat()
            if dashboard_state.last_update
            else None,
        }

    @app.get("/api/positions")
    async def get_positions():
        """Get current positions"""
        positions = await _get_current_positions_for_web()
        return [p.model_dump() for p in positions]

    @app.get("/api/rsi")
    async def get_rsi():
        """Get RSI values"""
        return dashboard_state.rsi_values

    @app.get("/api/signals")
    async def get_signals():
        """Get recent signals"""
        return dashboard_state.recent_signals

    @app.get("/api/orders")
    async def get_orders():
        """Get recent orders"""
        return dashboard_state.recent_orders

    @app.get("/api/trade-logs")
    async def get_trade_logs(limit: int = 50):
        """Get trade logs"""
        await _load_fills_for_web()
        return [log.model_dump() for log in dashboard_state.trade_logs[:limit]]

    @app.get("/api/signal-candidates")
    async def get_signal_candidates():
        """Get signal candidates"""
        dashboard_state.update_signal_candidates()
        return [c.model_dump() for c in dashboard_state.signal_candidates]

    @app.get("/api/market-status")
    async def get_market_status():
        """Get market status"""
        dashboard_state.update_market_status()
        return {
            "krx": dashboard_state.market_status_krx.model_dump(),
            "us": dashboard_state.market_status_us.model_dump(),
        }

    @app.get("/api/risk-alerts")
    async def get_risk_alerts():
        """Get risk alerts"""
        dashboard_state.update_risk_alerts()
        return dashboard_state.risk_alerts

    @app.get("/symbol/{symbol}", response_class=HTMLResponse)
    async def symbol_detail(request: Request, symbol: str):
        """Symbol detail page with chart"""
        if not verify_session(request):
            return RedirectResponse(url="/login", status_code=302)

        symbol_upper = symbol = _ticker_or_404(symbol)
        await _load_fills_for_web()
        positions = await _get_current_positions_for_web()
        position = {p.symbol: p for p in positions}.get(symbol_upper)
        rsi = position.rsi if position and position.rsi is not None else (
            dashboard_state.rsi_values.get(symbol_upper)
        )
        trade_points = dashboard_state.trade_points.get(symbol_upper, [])

        # Get current price from rsi_prices (available even without position)
        price_info = dashboard_state.rsi_prices.get(symbol_upper, {})
        current_price = position.current_price if position else (
            price_info.get("price") if price_info else None
        )
        market = position.market if position else (
            price_info.get("market", "nasdaq") if price_info else None
        )

        # Get symbol-specific trade logs
        symbol_trades = [
            log.model_dump()
            for log in dashboard_state.trade_logs
            if log.symbol == symbol_upper
        ][:20]

        # RSI reference lines: the position's next rungs, else the symbol's
        # first rungs (where it would start buying / selling)
        from src.strategy.plan import position_plan

        symbol_params = dashboard_state.symbol_params.get(symbol_upper, {})
        first = position_plan(symbol_params, 0, 0, 0, 0)
        rsi_buy_line = (
            position.next_buy_rsi
            if position and position.next_buy_rsi is not None
            else first["next_buy_rsi"]
        )
        rsi_sell_line = (
            position.next_sell_rsi
            if position and position.next_sell_rsi is not None
            else first["next_sell_rsi"]
        )

        # Today against the last close of an earlier day (days in KST, as
        # everywhere). The page used to take the last two points of its
        # chart, which is the move of the latest tick.
        today_change = None
        storage = await _get_web_storage()
        if storage and current_price:
            try:
                rows = await storage.get_daily_close_rsi([symbol_upper], limit=5)
                today = datetime.now().date().isoformat()
                earlier = [
                    r["close"] for r in rows.get(symbol_upper, [])
                    if r["day"] < today and r["close"]
                ]
                if earlier:
                    today_change = (current_price / earlier[-1] - 1) * 100
            except Exception as e:
                logger.warning(f"Previous close of {symbol_upper} not read: {e}")
            finally:
                await storage.close()

        prev_symbol, next_symbol = symbol_neighbours(
            symbol_upper,
            [p.symbol for p in positions],
            list(dashboard_state.rsi_prices),
        )

        context = {
            "request": request,
            "active_page": "symbols",
            "symbol": symbol_upper,
            "prev_symbol": prev_symbol,
            "next_symbol": next_symbol,
            "position": position,
            # What fires next, and the price that would do it today
            "rungs": {
                side: {
                    "rsi": line,
                    "price": dashboard_state.price_at_rsi(symbol_upper, line),
                    "stage": stage,
                    "of": len(symbol_params.get(levels) or []) or 3,
                }
                for side, line, stage, levels in (
                    ("buy", position.next_buy_rsi if position else first["next_buy_rsi"],
                     position.next_buy_stage if position else 1, "avg_down_levels"),
                    ("sell", position.next_sell_rsi if position else first["next_sell_rsi"],
                     position.next_sell_stage if position else 1, "sell_levels"),
                )
            },
            "rsi_buy_line": rsi_buy_line,
            "rsi_sell_line": rsi_sell_line,
            "rsi": rsi,
            "current_price": current_price,
            "today_change": today_change,
            "symbol_market": market,
            # False: no strategy trades it, so it has no rungs and no stop
            "symbol_traded": (
                dashboard_state.traded_symbols is None
                or symbol_upper in dashboard_state.traded_symbols
            ),
            # neither held, nor priced, nor configured: an address typed by hand
            # or a symbol that has since been removed
            "symbol_known": bool(
                position or price_info or symbol_trades
                or symbol_upper in dashboard_state.symbol_params
            ),
            "trade_points": trade_points,
            "symbol_trades": symbol_trades,
            "bot_status": dashboard_state.bot_status,
            "trading_paused": dashboard_state.trading_paused,
            "last_update": dashboard_state.last_update,
            "pnl_usd": float(dashboard_state.pnl_usd),
        }
        return templates.TemplateResponse(
            request=request,
            name="symbol.html",
            context=context,
        )

    @app.get("/api/symbol/{symbol}/history")
    async def get_symbol_history(
        symbol: str,
        limit: int = 100,
        before: str | None = None,
    ):
        """Get price history for a symbol (from DB, falls back to memory).

        ``before`` is a "YYYY-MM-DD HH:MM" cursor (same format as response
        ``time`` fields). Records strictly older than the cursor are returned,
        enabling lazy-loading when the user scrolls back on the chart.
        """
        symbol = _ticker_or_404(symbol)
        limit = max(1, min(limit, 5000))
        await _load_fills_for_web()
        trade_points = dashboard_state.trade_points.get(symbol, [])

        before_dt: datetime | None = None
        if before:
            try:
                before_dt = datetime.fromisoformat(before)
            except ValueError:
                raise HTTPException(
                    status_code=400,
                    detail="Invalid 'before' timestamp format",
                )

        storage = await _get_web_storage()
        if storage:
            try:
                history = await storage.get_price_rsi_history(
                    symbol, limit=limit, before=before_dt,
                )
                prices = []
                rsi_points = []
                for record in history:
                    # Skip records without RSI so price and RSI series stay
                    # index-aligned — chart sync uses logical bar indices.
                    if record["rsi"] is None:
                        continue
                    ts = f"{record['timestamp']:%Y-%m-%d %H:%M}"
                    price = record["price"]
                    prices.append({
                        "time": ts,
                        "open": price,
                        "high": price,
                        "low": price,
                        "close": price,
                        "volume": 0,
                    })
                    rsi_points.append({"time": ts, "value": record["rsi"]})
                return {
                    "symbol": symbol,
                    "prices": prices,
                    "rsi": rsi_points,
                    "trade_points": trade_points[-limit:],
                }
            finally:
                await storage.close()

        prices = dashboard_state.price_history.get(symbol, [])
        rsi = dashboard_state.rsi_history.get(symbol, [])
        if before:
            prices = [p for p in prices if p.time < before]
            rsi = [r for r in rsi if r["time"] < before]
        return {
            "symbol": symbol,
            "prices": [p.model_dump() for p in prices[-limit:]],
            "rsi": rsi[-limit:],
            "trade_points": trade_points[-limit:],
        }

    @app.get("/api/symbol/{symbol}/daily")
    async def get_symbol_daily(symbol: str, limit: int = 250):
        """Daily OHLC candles for a symbol, aggregated from per-tick history.

        Each day's last recorded tick is the close (and carries the day's
        RSI); open/high/low come from that day's intraday ticks. Same
        response shape as the history endpoint so the chart can swap
        series in place. ``time`` fields are "YYYY-MM-DD" business days.
        """
        symbol = _ticker_or_404(symbol)
        limit = max(1, min(limit, 5000))
        await _load_fills_for_web()
        trade_points = dashboard_state.trade_points.get(symbol, [])

        storage = await _get_web_storage()
        if not storage:
            return {
                "symbol": symbol,
                "prices": [],
                "rsi": [],
                "trade_points": [],
            }
        try:
            rows = await storage.get_daily_ohlc_rsi(symbol, limit=limit)
        finally:
            await storage.close()

        prices = [
            {
                "time": r["day"],
                "open": r["open"],
                "high": r["high"],
                "low": r["low"],
                "close": r["close"],
            }
            for r in rows
        ]
        rsi_points = [{"time": r["day"], "value": r["rsi"]} for r in rows]
        return {
            "symbol": symbol,
            "prices": prices,
            "rsi": rsi_points,
            "trade_points": trade_points,
        }

    @app.get("/api/symbol/{symbol}")
    async def get_symbol_info(symbol: str):
        """Get symbol info"""
        symbol_upper = _ticker_or_404(symbol)
        positions = await _get_current_positions_for_web()
        position = {p.symbol: p for p in positions}.get(symbol_upper)
        rsi = position.rsi if position and position.rsi is not None else (
            dashboard_state.rsi_values.get(symbol_upper)
        )

        return {
            "symbol": symbol_upper,
            "position": position.model_dump() if position else None,
            "rsi": rsi,
        }

    @app.get("/api/equity-history")
    async def get_equity_history(
        limit: int | None = None, before: str | None = None, daily: bool = False,
    ):
        """Get equity curve data from the DB.

        Reads from storage (full 90-day window) instead of the in-memory
        ``equity_history``, which is capped at the last 1000 snapshots and so
        truncated the curve to only the most recent ~3-4 weeks. Falls back to
        the in-memory cache if storage is unavailable.

        ``limit``+``before`` switch to cursor pagination (same convention as
        ``/api/symbol/{symbol}/history``) so the 분봉 chart can lazy-load
        instead of pulling the full window upfront. Called with no params,
        returns the full window. ``daily=true`` folds that full window into
        one row per day (see ``daily_equity_rows``) for the 일봉 chart and
        Monthly Returns, which otherwise pulled megabytes of snapshots.
        """
        before_dt: datetime | None = None
        if before:
            try:
                before_dt = datetime.fromisoformat(before)
            except ValueError:
                raise HTTPException(
                    status_code=400, detail="Invalid 'before' timestamp format",
                )

        if daily and limit is None:
            # The whole window, folded per day: served from the shared series
            # the Performance page just built instead of reading it again
            return {"data": _daily_rows(await _equity_bundle())}

        storage = await _get_web_storage()
        if storage:
            try:
                points = await storage.get_equity_history(limit=limit, before=before_dt)
                flows = await storage.get_cash_flows()
                series, _ = flow_adjusted_series(points, flows)
                return {"data": daily_equity_rows(series) if daily else series}
            except Exception as e:
                logger.warning(f"Equity history DB read failed: {e}")
            finally:
                await storage.close()
        series, _ = flow_adjusted_series(
            dashboard_state.equity_history, dashboard_state.cash_flows
        )
        return {"data": daily_equity_rows(series) if daily else series}

    @app.get("/api/benchmark")
    async def get_benchmark():
        """The account's return beside the S&P 500's. Asked for by the
        Performance page once it stands: Yahoo can take its time."""
        from src.analytics.benchmark import (
            benchmark_closes, compare, index_by_us_day,
        )

        account = index_by_us_day((await _equity_bundle())["series"])
        if len(account) < 2:
            return {"rows": [], "reason": "history"}
        closes = await benchmark_closes(min(account))
        rows = compare(account, closes)
        return {"rows": rows, "reason": None if rows else "market"}

    class PrincipalUpdate(BaseModel):
        principal_usd: float
        # When the money actually moved. Without it the flow is stamped with
        # the moment of the edit, so a deposit entered late reads as return
        # for the whole stretch between arrival and entry.
        occurred_on: date | None = None

    @app.get("/api/principal")
    async def get_principal():
        """Current principal (sum of the recorded cash flow ledger)"""
        flows = dashboard_state.cash_flows
        storage = await _get_web_storage()
        if storage:
            try:
                flows = await storage.get_cash_flows()
                dashboard_state.cash_flows = flows
            except Exception as e:
                logger.warning(f"Cash flow DB read failed: {e}")
            finally:
                await storage.close()
        return {
            "principal_usd": sum(f["amount_usd"] for f in flows),
            "flows": flows,
        }

    @app.post("/api/principal")
    async def update_principal(body: PrincipalUpdate):
        """Set current principal; the delta is recorded as a deposit/withdrawal.

        The first ever update registers the starting principal ('initial',
        excluded from return adjustment since it is already reflected in the
        equity history). Later updates store only the difference as an
        'adjustment' flow, which the TWR metrics strip out.

        Pass occurred_on to backfill a deposit that already happened; the
        flow is dated then instead of now, which is what the time-weighted
        metrics need to strip it out of the right interval. Backfilling
        several deposits means one call each, oldest first.
        """
        if not math.isfinite(body.principal_usd) or body.principal_usd < 0:
            raise HTTPException(
                status_code=400, detail="Principal must be >= 0",
            )
        if body.principal_usd > MAX_PRINCIPAL_USD:
            raise HTTPException(
                status_code=400,
                detail=f"Principal must be at most ${MAX_PRINCIPAL_USD:,.0f}",
            )
        if body.occurred_on and body.occurred_on > date.today():
            raise HTTPException(
                status_code=400, detail="Date must not be in the future",
            )
        storage = await _get_web_storage()
        if not storage:
            raise HTTPException(
                status_code=503, detail="Storage not available",
            )
        occurred_at = (
            datetime.combine(body.occurred_on, datetime.min.time())
            if body.occurred_on else None
        )
        try:
            flows = await storage.get_cash_flows()
            current = sum(f["amount_usd"] for f in flows)
            delta = body.principal_usd - current
            if not flows:
                await storage.save_cash_flow(
                    Decimal(str(body.principal_usd)), flow_type="initial",
                    timestamp=occurred_at,
                )
            elif abs(delta) >= 0.01:
                await storage.save_cash_flow(
                    Decimal(str(round(delta, 2))), flow_type="adjustment",
                    timestamp=occurred_at,
                )
            flows = await storage.get_cash_flows()
        finally:
            await storage.close()

        dashboard_state.cash_flows = flows
        dashboard_state.calculate_performance()
        return {
            "success": True,
            "principal_usd": sum(f["amount_usd"] for f in flows),
        }

    @app.delete("/api/principal/last")
    async def undo_last_principal_entry():
        """Remove the entry recorded last, to take back a mistyped amount.

        An offsetting withdrawal would not undo it: both flows would stay
        in the ledger and bend the time-weighted return between them.
        """
        storage = await _get_web_storage()
        if not storage:
            raise HTTPException(
                status_code=503, detail="Storage not available",
            )
        try:
            removed = await storage.delete_last_cash_flow()
            if removed is None:
                raise HTTPException(status_code=404, detail="Nothing to undo")
            flows = await storage.get_cash_flows()
        finally:
            await storage.close()

        logger.info(f"Principal entry removed: {removed}")
        dashboard_state.cash_flows = flows
        dashboard_state.calculate_performance()
        return {
            "success": True,
            "removed": removed,
            "principal_usd": sum(f["amount_usd"] for f in flows),
        }

    # ==================== Backtest ====================

    @app.get("/backtest", response_class=HTMLResponse)
    async def backtest_page(request: Request):
        """Backtest UI — slider + price chart with buy/sell markers."""
        if not verify_session(request):
            return RedirectResponse(url="/login", status_code=302)
        from scripts.backtest_registry import KEY_BY_LIVE_CLASS

        return templates.TemplateResponse(
            request=request,
            name="backtest.html",
            context={"active_page": "backtest", "backtest_keys": KEY_BY_LIVE_CLASS},
        )

    @app.get("/backtest/portfolio", response_class=HTMLResponse)
    async def backtest_portfolio_page(request: Request):
        """Portfolio backtest UI: several symbols on one account."""
        if not verify_session(request):
            return RedirectResponse(url="/login", status_code=302)
        # The rows the page opens with are part of the page. Fetched by the
        # page afterwards, they arrived a moment after it was drawn and
        # pushed everything below them down (and cost a second request).
        try:
            initial = await current_portfolio_for_backtest()
        except Exception as e:
            logger.warning(f"Could not preload the backtest portfolio: {e}")
            initial = {"items": [], "strategies": [], "unsupported": []}
        return templates.TemplateResponse(
            request=request,
            name="backtest_portfolio.html",
            context={"active_page": "backtest", "initial_portfolio": initial},
        )

    @app.get("/api/backtest/portfolio/current")
    async def current_portfolio_for_backtest():
        """The bot's portfolio as backtest rows: every enabled symbol of
        every enabled strategy, with its max_weight and its strategy."""
        from scripts.backtest_registry import backtest_key_for_class_path

        storage = await _get_web_storage()
        if not storage:
            return {"items": [], "strategies": [], "unsupported": []}
        try:
            configs = await storage.get_all_strategy_configs()
        finally:
            await storage.close()

        items, strategies, unsupported = [], [], []
        for cfg in configs:
            key = backtest_key_for_class_path(cfg.get("class_path"))
            if key is None:
                unsupported.append(cfg["name"])
                continue
            strategies.append({"name": cfg["name"], "key": key})
            if not cfg.get("enabled"):
                continue
            for s in cfg.get("symbols", []):
                entry = s if isinstance(s, dict) else {"symbol": s}
                if not entry.get("enabled", True):
                    continue
                symbol = str(entry["symbol"]).upper()
                items.append({
                    "symbol": symbol,
                    "market": str(entry.get("market") or cfg.get("market") or "nasdaq").lower(),
                    "weight": float(entry.get("max_weight", 20.0)),
                    "strategy": cfg["name"],
                    "held": symbol in dashboard_state.positions,
                })
        return {"items": items, "strategies": strategies, "unsupported": unsupported}

    @app.post("/api/backtest/portfolio")
    @limiter.limit("6/minute")
    async def run_portfolio_backtest(
        request: Request,
        body: PortfolioBacktestRequest,
        _: None = Depends(require_auth),
    ):
        """Backtest several symbols sharing one account. Each row trades by
        a saved strategy, read from the DB so its params are the live ones."""
        from scripts.backtest_engine import run_portfolio_simulation
        from scripts.backtest_registry import build_backtest

        async def simulate(inputs: dict) -> dict:
            # In a thread: seconds of arithmetic would hold every other page
            result = await asyncio.to_thread(
                run_portfolio_simulation,
                inputs["frames"],
                {
                    s: build_backtest(inputs["keys"][s], inputs["params"][s])
                    for s in inputs["frames"]
                },
                inputs["weights"],
                initial_capital=body.initial_capital,
                **inputs["options"],
            )
            result["skipped"] = sorted(set(result["skipped"]) | set(inputs["missing"]))
            for row in result["symbols"]:
                row["market"] = inputs["markets"][row["symbol"]]
            return result

        return await _portfolio_backtest(body, simulate)

    # One comparison at a time: each is the work of eight backtests, in the
    # process that also trades
    nearby_running = asyncio.Lock()

    @app.post("/api/backtest/portfolio/nearby")
    @limiter.limit("4/minute")
    async def run_nearby_backtests(
        request: Request,
        body: PortfolioBacktestRequest,
        _: None = Depends(require_auth),
    ):
        """The same backtest with settings a little to each side."""
        from scripts.backtest_nearby import compare_nearby

        if nearby_running.locked():
            return JSONResponse({"error": "busy"}, status_code=409)

        async def compare(inputs: dict) -> dict:
            return {"rows": await asyncio.to_thread(
                compare_nearby, inputs["frames"], inputs["keys"], inputs["params"],
                inputs["weights"], body.initial_capital, **inputs["options"],
            )}

        async with nearby_running:
            return await _portfolio_backtest(body, compare)

    # The prices of the last run: a comparison follows the run it is about,
    # and downloading twenty histories again takes longer than the comparison
    _last_prices: dict[str, Any] = {}

    async def _portfolio_backtest(
        body: PortfolioBacktestRequest,
        work: Callable[[dict], Awaitable[dict]],
    ):
        from scripts.backtest_engine import load_price_history
        from scripts.backtest_registry import backtest_key_for_class_path

        storage = await _get_web_storage()
        if storage is None:
            return JSONResponse({"error": "internal_error"}, status_code=500)

        try:
            configs = {
                c["name"]: c for c in await storage.get_all_strategy_configs()
            }
            keys, params, weights, markets = {}, {}, {}, {}
            for item in body.items:
                cfg = configs.get(item.strategy)
                key = backtest_key_for_class_path(cfg.get("class_path")) if cfg else None
                if cfg is None or key is None:
                    return JSONResponse(
                        {"error": "strategy_invalid", "detail": item.strategy},
                        status_code=422,
                    )
                symbol = item.symbol.strip().upper()
                keys[symbol] = key
                params[symbol] = {
                    **(cfg.get("params") or {}), "intrabar_exits": body.intrabar_exits,
                }
                weights[symbol] = item.weight / 100.0
                markets[symbol] = item.market.lower()

            # A few symbols at a time: each load is a blocking download
            gate = asyncio.Semaphore(4)

            async def load(symbol: str):
                async with gate:
                    return symbol, await load_price_history(
                        symbol, markets[symbol], body.start_date, body.end_date,
                        storage,
                    )

            wanted = (tuple(markets.items()), body.start_date, body.end_date)
            kept = _last_prices.get("prices")
            if (
                kept is not None and _last_prices["for"] == wanted
                and time.monotonic() - _last_prices["at"] < 600
            ):
                frames, missing = kept
            else:
                frames, missing = {}, []
                for symbol, (df, source) in await asyncio.gather(*(load(s) for s in keys)):
                    if source in ("none", "timeout") or df.empty:
                        missing.append(symbol)
                    else:
                        frames[symbol] = df
                if not missing:
                    _last_prices.update(
                        {"for": wanted, "at": time.monotonic(), "prices": (frames, missing)},
                    )
            if not frames:
                return JSONResponse({"error": "ticker_not_found"}, status_code=422)

            return await work({
                "frames": frames, "missing": missing, "markets": markets,
                "keys": keys, "params": params,
                "weights": {s: weights[s] for s in frames},
                "options": {
                    "start": datetime.fromisoformat(body.start_date),
                    "commission_pct": body.commission_pct,
                    "slippage_pct": body.slippage_pct,
                    "position_cap": (dashboard_state.position_cap_pct or 100.0) / 100,
                    "daily_loss_limit": (
                        dashboard_state.daily_loss_limit_pct / 100
                        if dashboard_state.daily_loss_limit_pct else None
                    ),
                },
            })
        except ValueError as e:
            logger.warning(f"Portfolio backtest validation error: {e}")
            return JSONResponse(
                {"error": "market_invalid", "detail": str(e)}, status_code=422,
            )
        except Exception as e:
            logger.error(f"Portfolio backtest error: {e}", exc_info=True)
            return JSONResponse({"error": "internal_error"}, status_code=500)
        finally:
            await storage.close()

    @app.post("/api/backtest")
    @limiter.limit("10/minute")
    async def run_backtest(
        request: Request,
        body: BacktestRequest,
        _: None = Depends(require_auth),
    ):
        """Run a backtest. KIS DB first, yfinance fallback."""
        from scripts.backtest_engine import run_symbol_async
        from scripts.backtest_registry import build_from_request

        storage = await _get_web_storage()
        if storage is None:
            return JSONResponse({"error": "internal_error"}, status_code=500)

        try:
            # Each strategy pulls the fields it actually reads.
            strategy = build_from_request(body)
            result, err = await run_symbol_async(
                symbol=body.symbol,
                market=body.market,
                start_date=body.start_date,
                end_date=body.end_date,
                strategy=strategy,
                storage=storage,
                initial_capital=body.initial_capital,
                commission_pct=body.commission_pct,
                slippage_pct=body.slippage_pct,
            )
            if err is not None:
                # ticker_not_found / data_source_timeout → 422
                return JSONResponse({"error": err}, status_code=422)
            result["alpha_pct"] = round(
                result["total_return_pct"] - result["buy_hold_return_pct"], 4
            )
            # Strip trades (Trade dataclass) — frontend reads buy_trades/sell_trades payloads
            result.pop("trades", None)
            return result
        except ValueError as e:
            # Market.from_string raises ValueError for unknown markets
            logger.warning(f"Backtest validation error: {e}")
            return JSONResponse({"error": "market_invalid", "detail": str(e)}, status_code=422)
        except Exception as e:
            logger.error(f"Backtest error: {e}", exc_info=True)
            return JSONResponse({"error": "internal_error"}, status_code=500)
        finally:
            await storage.close()

    # ==================== Trading Control ====================

    async def _persist_pause(paused: bool) -> bool:
        """Write the pause so a restart keeps it; False if it could not."""
        from src.bot.runtime_state import PAUSE_KEY

        try:
            storage = await _get_web_storage()
            await storage.set_bot_state(PAUSE_KEY, "1" if paused else "0")
            return True
        except Exception as e:
            logger.error(f"Failed to persist trading pause={paused}: {e}")
            return False

    @app.post("/api/trading/pause")
    async def pause_trading():
        """Pause trading (data collection continues)"""
        # Stop first, save second: the pause must hold even if the DB is down
        dashboard_state.trading_paused = True
        logger.info("Trading PAUSED by user")
        return {"paused": True, "persisted": await _persist_pause(True)}

    @app.post("/api/trading/resume")
    async def resume_trading():
        """Resume trading"""
        dashboard_state.trading_paused = False
        logger.info("Trading RESUMED by user")
        return {"paused": False, "persisted": await _persist_pause(False)}

    @app.get("/api/trading/status")
    async def trading_status():
        """Get trading pause status"""
        return {"paused": dashboard_state.trading_paused}

    # ==================== Debug: Seed Test Positions ====================

    @app.post("/api/debug/seed-positions")
    async def seed_test_positions():
        """Inject test positions into dashboard (dev only)"""
        if not _debug_endpoints_enabled():
            raise HTTPException(status_code=404, detail="Not found")
        import random
        dashboard_state.debug_freeze = True
        test_positions = [
            ("AAPL", "NASDAQ", 15, 245.30, 258.90),
            ("GOOG", "NASDAQ", 8, 158.20, 165.80),
            ("NVDA", "NASDAQ", 10, 170.50, 182.08),
            ("QQQ", "NASDAQ", 5, 460.00, 478.20),
            ("KO", "NYSE", 25, 74.50, 77.29),
            ("VZ", "NYSE", 30, 43.20, 41.80),
            ("XLE", "AMEX", 20, 84.00, 80.10),
            ("SOXX", "NASDAQ", 12, 355.00, 370.40),
            ("IAU", "AMEX", 40, 44.50, 47.85),
            ("SPY", "AMEX", 5, 505.00, 520.10),
        ]
        for symbol, market, qty, avg, curr in test_positions:
            rsi = random.uniform(25, 75)
            stage = random.randint(0, 2)
            dashboard_state.update_position(
                symbol=symbol, market=market, quantity=qty,
                avg_price=avg, current_price=curr, rsi=round(rsi, 1),
                buy_stage=stage, max_buy_stages=3,
            )
        # Seed RSI values near buy/sell thresholds to trigger signal candidates
        signal_rsi = [
            ("WMT", "NASDAQ", 127.26, 28.5),   # buy candidate
            ("JNJ", "NYSE", 152.30, 32.1),      # buy candidate
            ("O", "NYSE", 55.40, 33.2),          # buy candidate
            ("SOXX", "NASDAQ", 370.40, 74.5),    # sell candidate
            ("IAU", "AMEX", 47.85, 71.2),        # sell candidate
            ("SPY", "AMEX", 520.10, 76.8),       # sell candidate
        ]
        for symbol, market, price, rsi in signal_rsi:
            dashboard_state.update_rsi(symbol, rsi, price=price, market=market)

        dashboard_state.update_signal_candidates()
        dashboard_state.set_bot_status(
            running=True,
            paper_trading=True,
            strategies=["RSI Mean Reversion"],
            uptime="0d 1h 23m",
        )
        return {"seeded": len(test_positions), "signals": len(signal_rsi)}

    @app.post("/api/debug/seed-trades")
    async def seed_test_trades():
        """Inject sample trade logs into dashboard (dev only)."""
        if not _debug_endpoints_enabled():
            raise HTTPException(status_code=404, detail="Not found")

        dashboard_state.trade_logs = []
        dashboard_state.trade_points = {}
        now = datetime.now().replace(microsecond=0)
        sample_trades = [
            {
                "symbol": "IAU",
                "market": "AMEX",
                "action": "buy",
                "price": 82.90,
                "quantity": 2,
                "trigger_rule": "RSI <= 35",
                "rsi": 32.8,
                "timestamp": now - timedelta(minutes=58),
            },
            {
                "symbol": "AMZN",
                "market": "NASDAQ",
                "action": "buy",
                "price": 245.29,
                "quantity": 1,
                "trigger_rule": "RSI <= 30",
                "rsi": 29.7,
                "timestamp": now - timedelta(minutes=45),
            },
            {
                "symbol": "AXP",
                "market": "NYSE",
                "action": "partial_sell",
                "price": 337.91,
                "quantity": 1,
                "trigger_rule": "RSI >= 70",
                "rsi": 70.2,
                "pnl": 35.86,
                "pnl_pct": 11.9,
                "timestamp": now - timedelta(minutes=31),
            },
            {
                "symbol": "CVX",
                "market": "NYSE",
                "action": "buy",
                "price": 175.64,
                "quantity": 3,
                "trigger_rule": "Average down stage 1",
                "rsi": 34.1,
                "timestamp": now - timedelta(minutes=22),
            },
            {
                "symbol": "XLE",
                "market": "AMEX",
                "action": "stop_loss",
                "price": 51.25,
                "quantity": 4,
                "trigger_rule": "Stop loss -10%",
                "rsi": 41.5,
                "pnl": -13.80,
                "pnl_pct": -6.3,
                "timestamp": now - timedelta(minutes=11),
            },
            {
                "symbol": "GOOG",
                "market": "NASDAQ",
                "action": "sell",
                "price": 365.80,
                "quantity": 1,
                "trigger_rule": "RSI >= 65",
                "rsi": 66.4,
                "pnl": 10.27,
                "pnl_pct": 2.9,
                "timestamp": now - timedelta(minutes=3),
            },
        ]
        for trade in sample_trades:
            dashboard_state.add_trade_log(result="success", **trade)

        return {"seeded": len(sample_trades)}

    @app.post("/api/debug/seed-tax-fills")
    async def seed_tax_fills():
        """Write sample sell fills so the Capital Gains Tax table has rows.

        Unlike seed-trades these go to the DB, because /performance reloads
        fills from storage on every request and would drop in-memory ones.
        They carry a SEED- order_id so they can be taken out again:
        DELETE FROM fills WHERE order_id LIKE 'SEED-TAX-%';
        """
        if not _debug_endpoints_enabled():
            raise HTTPException(status_code=404, detail="Not found")

        storage = await _get_web_storage()
        if not storage:
            raise HTTPException(status_code=503, detail="Storage unavailable")

        from src.core.types import Fill, Market, OrderSide

        year = datetime.now().year
        # (symbol, market, years back, pnl) — one year under the deduction,
        # one over it, one a net loss, plus a KRX row the tax calc drops.
        samples = [
            ("AAPL", Market.NASDAQ, 0, "1500.00"),
            ("TSLA", Market.NASDAQ, 0, "-300.00"),
            ("NVDA", Market.NASDAQ, 1, "5000.00"),
            ("MSFT", Market.NASDAQ, 1, "-500.00"),
            ("005930", Market.KRX, 1, "9999.00"),
            ("GOOG", Market.NASDAQ, 2, "-800.00"),
        ]
        try:
            for i, (symbol, market, years_back, pnl) in enumerate(samples):
                await storage.save_fill(Fill(
                    order_id=f"SEED-TAX-{i}",
                    symbol=symbol,
                    market=market,
                    side=OrderSide.SELL,
                    quantity=1,
                    price=Decimal("100"),
                    commission=Decimal("0"),
                    pnl=Decimal(pnl),
                    timestamp=datetime(year - years_back, 6, 1, 12, 0),
                ))
        finally:
            await storage.close()

        return {"seeded": len(samples)}

    # ==================== Symbol Management Routes ====================

    def _one_config_write_at_a_time(endpoint):
        """Run the endpoints that rewrite a strategy's saved config one
        after another.

        Each reads the config's whole symbol list, changes one entry and
        writes the list back. Two of them overlapping — the weight stepper
        tapped quickly, two rows edited in a row — each wrote back the list
        it had read, and one edit silently replaced the other.
        """
        @functools.wraps(endpoint)
        async def serialised(*args, **kwargs):
            loop = asyncio.get_running_loop()
            lock = _config_write_locks.get(loop)
            if lock is None:
                lock = _config_write_locks[loop] = asyncio.Lock()
            async with lock:
                return await endpoint(*args, **kwargs)
        return serialised

    class WatchedSymbolCreate(BaseModel):
        symbol: str
        market: str
        strategy_name: str
        max_weight: float = 20.0
        sector: str = ""

    async def _get_web_storage():
        """Storage for web requests, shared per event loop and database.

        Every request used to build a new engine, re-run create_all and the
        migration checks, then dispose of the pool — several times per page,
        each a round of connects and schema queries on MySQL. One engine per
        (loop, db_url) is now kept for the process; the engine's pool is tied
        to the loop it was created on, and the web server runs on its own.
        Callers still ``await storage.close()``; on the shared handle that is
        a no-op, and engines are disposed of on shutdown.
        """
        if not dashboard_state.db_url:
            return None
        return _SharedStorage(await _shared_storage(dashboard_state.db_url))

    async def _get_current_positions_for_web() -> list[PositionInfo]:
        """Read current positions from DB, falling back to in-memory state."""
        storage = await _get_web_storage()
        if not storage:
            dashboard_state.apply_position_plans()
            return list(dashboard_state.positions.values())

        try:
            records = await storage.get_current_positions()
            dashboard_state.replace_positions_from_records(records)
            try:
                configs = await storage.get_all_strategy_configs()
                dashboard_state.symbol_params = _params_by_symbol(configs)
                dashboard_state.traded_symbols = _traded_symbols(configs)
                dashboard_state.symbol_names = _names_by_symbol(configs)
            except Exception as e:
                logger.warning(f"Failed to load strategy params for web: {e}")
        except Exception as e:
            logger.warning(f"Failed to load current positions for web: {e}")
        finally:
            await storage.close()
        dashboard_state.apply_position_plans()
        return list(dashboard_state.positions.values())

    async def _refresh_symbol_configs() -> None:
        storage = await _get_web_storage()
        if not storage:
            return
        try:
            configs = await storage.get_all_strategy_configs()
            dashboard_state.symbol_params = _params_by_symbol(configs)
            dashboard_state.traded_symbols = _traded_symbols(configs)
        except Exception as e:
            logger.warning(f"Failed to re-read the strategies: {e!r}")
        finally:
            await storage.close()

    def _names_by_symbol(configs: list[dict]) -> dict[str, str]:
        return {
            str(s["symbol"]).upper(): s["name"]
            for cfg in configs
            for s in cfg.get("symbols", [])
            if isinstance(s, dict) and s.get("name")
        }

    def _traded_symbols(configs: list[dict]) -> set[str]:
        """What the bot works on: switched on, in a strategy that is on."""
        from src.bot._utils import extract_symbols

        return {
            symbol.upper()
            for cfg in configs if cfg.get("enabled", True)
            for symbol in extract_symbols(cfg.get("symbols", []))
        }

    def _params_by_symbol(configs: list[dict]) -> dict[str, dict]:
        out: dict[str, dict] = {}
        for cfg in configs:
            for s in cfg.get("symbols", []):
                sym = s["symbol"] if isinstance(s, dict) else s
                out[str(sym).upper()] = cfg.get("params", {}) or {}
        return out

    async def _month_trend() -> dict[str, Any] | None:
        """The account's last 30 days for the dashboard: the return index of
        each day (deposits taken out) as an SVG line, and the change over
        them. None with fewer than three days. Read again every ten minutes."""
        flows = dashboard_state.cash_flows
        key = (
            dashboard_state.db_url, datetime.now().date(),
            tuple((f.get("timestamp"), f.get("amount_usd")) for f in flows),
        )
        if (
            _trend_cache.get("key") == key
            and time.monotonic() - _trend_cache["at"] < 600
        ):
            return _trend_cache["value"]
        storage = await _get_web_storage()
        if not storage:
            return None
        try:
            history = await storage.get_equity_history(
                days=TREND_DAYS + 1, slim=True, thin_seconds=3600,
            )
            flows = await storage.get_cash_flows()
        except Exception as e:
            logger.warning(f"Failed to load the month's trend: {e}")
            return None
        finally:
            await storage.close()
        series, _ = flow_adjusted_series(history, flows)
        by_day = {str(p["timestamp"])[:10]: p["twr_index"] for p in series}
        value = _trend_line(by_day)
        _trend_cache.update(key=key, at=time.monotonic(), value=value)
        return value

    async def _day_start_equity_for_web() -> float | None:
        """Baseline for the dashboard's "today" change. See day_start_equity."""
        storage = await _get_web_storage()
        if not storage:
            return day_start_equity(
                dashboard_state.equity_history, dashboard_state.cash_flows
            )
        # The baseline is fixed from one rollover to the next unless money
        # is moved in or out, so every dashboard load in between can share
        # one answer instead of reading four days of snapshots each time.
        flows = dashboard_state.cash_flows
        key = (
            dashboard_state.db_url, day_boundary(),
            tuple((f.get("timestamp"), f.get("amount_usd")) for f in flows),
        )
        if _day_start_cache.get("key") == key:
            return _day_start_cache["value"]
        try:
            # 4 days back covers a weekend with no snapshots; with deposits
            # on record, far enough to see when their money arrived
            history = await storage.get_equity_history(
                days=9 if len(flows) > 1 else 4, slim=True,
            )
            value = day_start_equity(history, flows)
            if value is not None:
                _day_start_cache.update(key=key, value=value)
            return value
        except Exception as e:
            logger.warning(f"Failed to load day-start equity: {e}")
            return None
        finally:
            await storage.close()

    async def _equity_bundle() -> dict[str, Any]:
        """The account's equity history, read and chained once and shared.

        All of it: Total Return is measured against the principal, and a
        drawdown or a CAGR of the last 90 days beside it told of another
        account. Days older than that are down to their close (retention).

        The Performance and Analytics pages and their chart/drawdown APIs all
        walk the whole window — well over a hundred thousand snapshots on a
        long-running account. Each used to read and rebuild it for itself, so
        opening one page did the work twice. It is now read slim (only the
        totals), built once, and kept for EQUITY_TTL; a change in cash flows
        (a principal edit) drops it at once.

        Keys: history (slim points), series and returns (flow_adjusted_series),
        plus results derived from them on first use (see _usd_drawdown).
        """
        loop = asyncio.get_running_loop()
        storage = await _get_web_storage()
        if not storage:
            series, returns = flow_adjusted_series(
                dashboard_state.equity_history, dashboard_state.cash_flows
            )
            return {
                "history": dashboard_state.equity_history,
                "series": series, "returns": returns,
            }
        try:
            flows = await storage.get_cash_flows()
            dashboard_state.cash_flows = flows
            key = (
                dashboard_state.db_url,
                tuple((f.get("timestamp"), f.get("amount_usd")) for f in flows),
            )
            cached = _equity_cache.get(loop)
            if (
                cached is not None and cached["key"] == key
                and time.monotonic() - cached["at"] < EQUITY_TTL
            ):
                return cached
            history = await storage.get_equity_history(
                days=EQUITY_ALL_DAYS, slim=True, thin_seconds=EQUITY_THIN_SECONDS,
            )
            series, returns = flow_adjusted_series(history, flows)
            bundle = {
                "key": key, "at": time.monotonic(),
                "history": history, "series": series, "returns": returns,
            }
            _equity_cache[loop] = bundle
            return bundle
        finally:
            await storage.close()

    def _usd_drawdown(bundle: dict[str, Any]):
        """Deposit-neutral drawdown analysis of the bundle, computed once."""
        if "drawdown" not in bundle:
            from src.analytics import DrawdownAnalyzer
            bundle["drawdown"] = DrawdownAnalyzer(bundle["series"]).analyze("usd")
        return bundle["drawdown"]

    def _daily_rows(bundle: dict[str, Any]) -> list[dict[str, Any]]:
        if "daily" not in bundle:
            bundle["daily"] = daily_equity_rows(bundle["series"])
        return bundle["daily"]

    async def _load_equity_history_for_web() -> None:
        """Read persisted equity history so performance metrics use the same
        90-day DB window as the equity curve (in-memory history is empty in
        standalone web mode and capped at 1000 points under the bot)."""
        storage = await _get_web_storage()
        if not storage:
            return
        try:
            dashboard_state.equity_history = await storage.get_equity_history()
        except Exception as e:
            logger.warning(f"Failed to load equity history for web: {e}")
        finally:
            await storage.close()

    async def _load_fills_for_web() -> None:
        """Read persisted fills into dashboard state for standalone web views."""
        storage = await _get_web_storage()
        if not storage:
            return

        try:
            try:
                dashboard_state.cash_flows = await storage.get_cash_flows()
            except Exception as e:
                logger.warning(f"Failed to load cash flows for web: {e}")
            # Nearly every page calls this, and it used to read the whole
            # fills table and rebuild the trade log each time. The table only
            # grows, so its row count and newest id say whether anything is
            # new; when nothing is, the lists built last time are reused.
            key = (dashboard_state.db_url, await storage.get_fills_signature())
            cached = _fills_cache.get("built")
            if cached is not None and cached["key"] == key:
                dashboard_state.fills = list(cached["fills"])
                dashboard_state.trade_logs = list(cached["trade_logs"])
                dashboard_state.trade_points = {
                    symbol: list(points)
                    for symbol, points in cached["trade_points"].items()
                }
                dashboard_state.calculate_performance()
                return
            fills = await storage.get_all_fills()
        except Exception as e:
            logger.warning(f"Failed to load fills for web: {e}")
            return
        finally:
            await storage.close()

        from src.core.types import realized_pct, trade_action

        def _enum_value(value) -> str:
            if hasattr(value, "value"):
                return str(value.value)
            return str(value)

        dashboard_state.fills = [
            {
                "order_id": fill.order_id,
                "symbol": fill.symbol,
                "market": _enum_value(fill.market).upper(),
                "side": _enum_value(fill.side),
                "quantity": fill.quantity,
                "price": float(fill.price),
                "commission": float(fill.commission),
                "pnl": float(fill.pnl) if fill.pnl is not None else None,
                "rsi": float(fill.rsi) if fill.rsi is not None else None,
                "reason": fill.reason,
                "timestamp": (
                    fill.timestamp.isoformat() if fill.timestamp else None
                ),
            }
            for fill in fills
        ]

        dashboard_state.trade_logs = []
        dashboard_state.trade_points = {}
        for fill in fills:
            side = _enum_value(fill.side)
            pnl = float(fill.pnl) if fill.pnl is not None else None
            dashboard_state.add_trade_log(
                symbol=fill.symbol,
                market=_enum_value(fill.market).upper(),
                action=trade_action(side, fill.reason),
                price=float(fill.price),
                quantity=fill.quantity,
                rsi=float(fill.rsi) if fill.rsi is not None else None,
                trigger_rule=fill.reason or "historical",
                result="success",
                pnl=pnl,
                pnl_pct=realized_pct(pnl, fill.price, fill.quantity),
                timestamp=fill.timestamp,
            )

        # Copies: the bot adds to these lists between page loads
        _fills_cache["built"] = {
            "key": key,
            "fills": list(dashboard_state.fills),
            "trade_logs": list(dashboard_state.trade_logs),
            "trade_points": {
                symbol: list(points)
                for symbol, points in dashboard_state.trade_points.items()
            },
        }
        dashboard_state.calculate_performance()

    @app.get("/symbols", response_class=HTMLResponse)
    async def symbols_page(request: Request):
        """Symbol management page"""
        if not verify_session(request):
            return RedirectResponse(url="/login", status_code=302)

        # Shares held, for the warning before a symbol is switched off
        held = {
            p.symbol: p.quantity
            for p in await _get_current_positions_for_web() if p.quantity > 0
        }

        # Build flat symbol list from strategy_configs
        symbols = []
        strategies: list[dict[str, Any]] = []
        storage = await _get_web_storage()
        if storage:
            try:
                configs = (
                    await storage.get_all_strategy_configs()
                )
                # market comes with the name so a row can only offer the
                # strategies its symbol can actually move to
                strategies = [
                    {
                        "name": cfg["name"],
                        "market": cfg["market"],
                        "enabled": cfg["enabled"],
                    }
                    for cfg in configs
                ]
                for cfg in configs:
                    # Stage-1 buy portion, so the page can show how many
                    # shares a weight actually buys. Strategies without an
                    # averaging-down ladder (Heikin Ashi) buy the full room.
                    levels = cfg.get("params", {}).get("avg_down_levels")
                    if not levels:
                        levels = (
                            [[0, 0.5]]
                            if "MeanReversion" in cfg.get("class_path", "")
                            else [[0, 1.0]]
                        )
                    buy_portion = float(levels[0][1])
                    for s in cfg.get("symbols", []):
                        sym = (
                            s["symbol"]
                            if isinstance(s, dict) else s
                        )
                        mw = (
                            s.get("max_weight", 20.0)
                            if isinstance(s, dict)
                            else 20.0
                        )
                        sym_enabled = (
                            s.get("enabled", True)
                            if isinstance(s, dict)
                            else True
                        )
                        sym_market = (
                            s.get("market") if isinstance(s, dict) else None
                        ) or cfg["market"]
                        symbols.append({
                            "id": cfg["id"],
                            "symbol": sym,
                            "market": sym_market,
                            "sector": (
                                s.get("sector") if isinstance(s, dict)
                                else None
                            ),
                            "strategy_name": cfg["name"],
                            "name": (
                                s.get("name") if isinstance(s, dict) else None
                            ) or "",
                            "enabled": cfg["enabled"] and sym_enabled,
                            "max_weight": mw,
                            "buy_portion": buy_portion,
                            "price": dashboard_state.rsi_prices.get(
                                sym, {},
                            ).get("price"),
                            "created_at": cfg.get(
                                "created_at",
                            ),
                            "updated_at": cfg.get(
                                "updated_at",
                            ),
                        })
            finally:
                await storage.close()

        context = {
            "request": request,
            "active_page": "symbols",
            "symbols": symbols,
            "held": held,
            "bot_status": dashboard_state.bot_status,
            "trading_paused": dashboard_state.trading_paused,
            "last_update": dashboard_state.last_update,
            "markets": ["krx", "nasdaq", "nyse", "amex"],
            "strategies": strategies,
            # GICS order first; any stored value that predates the list is
            # appended rather than dropped, so opening the page and saving
            # cannot silently rewrite it.
            "sector_choices": list(SECTOR_CHOICES) + sorted(
                {s["sector"] for s in symbols if s["sector"]}
                - set(SECTOR_CHOICES)
            ),
            "pnl_usd": float(dashboard_state.pnl_usd),
            "balance_krw": float(dashboard_state.balance_krw),
            "balance_usd": float(dashboard_state.balance_usd),
        }
        return templates.TemplateResponse(
            request=request,
            name="symbols.html",
            context=context,
        )

    @app.get("/api/symbols")
    async def get_symbols(
        strategy_name: str = None,
        enabled_only: bool = False,
    ):
        """Get symbols from strategy_configs"""
        storage = await _get_web_storage()
        if not storage:
            return {"symbols": []}
        try:
            configs = (
                await storage.get_all_strategy_configs()
            )
            symbols = []
            for cfg in configs:
                if strategy_name and (
                    cfg["name"] != strategy_name
                ):
                    continue
                if enabled_only and not cfg["enabled"]:
                    continue
                for s in cfg.get("symbols", []):
                    sym = (
                        s["symbol"]
                        if isinstance(s, dict) else s
                    )
                    sym_market = (
                        s.get("market") if isinstance(s, dict) else None
                    ) or cfg["market"]
                    symbols.append({
                        "symbol": sym,
                        "market": sym_market,
                        "strategy_name": cfg["name"],
                        "enabled": cfg["enabled"],
                    })
            return {"symbols": symbols}
        finally:
            await storage.close()

    async def _validate_symbol_kis(
        symbol: str, market_code: str, kis_config: dict,
        auth: Any,
    ) -> dict:
        """Validate symbol via KIS API using the bot's shared KISAuth"""
        import aiohttp

        base_url = (
            "https://openapivts.koreainvestment.com:29443"
            if kis_config.get("paper_trading")
            else "https://openapi.koreainvestment.com:9443"
        )

        if market_code == "krx":
            tr_id = "FHKST01010100"
            endpoint = (
                "/uapi/domestic-stock/v1"
                "/quotations/inquire-price"
            )
            params = {
                "FID_COND_MRKT_DIV_CODE": "J",
                "FID_INPUT_ISCD": symbol,
            }
        else:
            tr_id = "HHDFS00000300"
            endpoint = (
                "/uapi/overseas-price/v1"
                "/quotations/price"
            )
            excd_map = {
                "nyse": "NYS",
                "nasdaq": "NAS",
                "amex": "AMS",
            }
            params = {
                "AUTH": "",
                "EXCD": excd_map.get(market_code, "NAS"),
                "SYMB": symbol,
            }

        # aiohttp's default allows five minutes; the form is waiting
        timeout = aiohttp.ClientTimeout(total=15)
        try:
            async with aiohttp.ClientSession(timeout=timeout) as session:
                # Refreshes if the shared token has expired (24h TTL)
                await auth.ensure_authenticated(session)
                async with session.get(
                    f"{base_url}{endpoint}",
                    headers=auth.get_headers(tr_id),
                    params=params,
                ) as resp:
                    data = await resp.json()
        except (asyncio.TimeoutError, aiohttp.ClientError) as e:
            logger.warning(f"Symbol check for {symbol} failed: {e!r}")
            return {
                "valid": False,
                "error": "the broker did not answer, try again",
            }

        if data.get("rt_cd") != "0":
            return {
                "valid": False,
                "error": data.get("msg1", "Unknown error"),
            }

        # Check price exists
        output = data.get("output", {})
        if market_code == "krx":
            price = output.get("stck_prpr", "0")
        else:
            price = output.get("last", "0")

        if not price or price == "0":
            return {
                "valid": False,
                "error": f"No price data for {symbol}",
            }

        return {"valid": True, "price": price}

    async def _strategy_holding(
        storage: Any, symbol: str, except_id: int | None = None,
    ) -> str | None:
        """Name of a strategy (other than except_id) that lists the symbol."""
        for cfg in await storage.get_all_strategy_configs():
            if cfg["id"] == except_id:
                continue
            for s in cfg["symbols"]:
                if (s["symbol"] if isinstance(s, dict) else s) == symbol:
                    return cfg["name"]
        return None

    @app.post("/api/symbols")
    async def add_symbol(body: WatchedSymbolCreate):
        """Add a symbol to a strategy config's symbols list"""
        if body.max_weight < 1 or body.max_weight > 100:
            raise HTTPException(
                status_code=400,
                detail="Weight must be between 1 and 100",
            )

        # The ticker ends up in URLs, DOM ids and broker requests, so its
        # shape is checked here whether or not the broker can be asked
        symbol_upper = body.symbol.strip().upper()
        if not SYMBOL_RE.fullmatch(symbol_upper):
            raise HTTPException(
                status_code=400,
                detail=(
                    "Ticker must be 1-12 letters or digits "
                    "(a dot or dash inside is allowed)"
                ),
            )
        try:
            from src.core.types import Market
            Market.from_string(body.market)
        except ValueError:
            raise HTTPException(
                status_code=400, detail=f"Unknown market '{body.market}'",
            )
        body.symbol = symbol_upper

        # Validate symbol via KIS API — before, not inside, the config
        # lock: while KIS was slow to answer, every other edit (weights,
        # switches, sectors, a Settings save) waited behind this request.
        if dashboard_state.kis_config and dashboard_state.kis_auth:
            validation = await _validate_symbol_kis(
                symbol=body.symbol.upper(),
                market_code=body.market.lower(),
                kis_config=dashboard_state.kis_config,
                auth=dashboard_state.kis_auth,
            )
            if not validation["valid"]:
                raise HTTPException(
                    status_code=400,
                    detail=(
                        f"Invalid symbol '{body.symbol}': "
                        f"{validation['error']}"
                    ),
                )

        return await _store_new_symbol(body)

    @_one_config_write_at_a_time
    async def _store_new_symbol(body: WatchedSymbolCreate):
        storage = await _get_web_storage()
        if not storage:
            raise HTTPException(
                status_code=503, detail="Storage not available",
            )

        try:
            config = await storage.get_strategy_config(body.strategy_name)
            if not config:
                raise HTTPException(
                    status_code=404,
                    detail=f"Strategy '{body.strategy_name}' not found",
                )

            symbol_upper = body.symbol.upper()
            symbols_list = config["symbols"]

            # Check for duplicate
            existing = [
                s["symbol"] if isinstance(s, dict) else s
                for s in symbols_list
            ]
            if symbol_upper in existing:
                return {"symbol": symbol_upper, "duplicate": True}

            # One symbol, one strategy: the account holds a single position
            # per symbol, and two strategies would both trade it
            holder = await _strategy_holding(
                storage, symbol_upper, except_id=config["id"],
            )
            if holder:
                raise HTTPException(
                    status_code=400,
                    detail=(
                        f"{symbol_upper} is already in '{holder}'. A symbol "
                        f"can be in one strategy only; move it instead."
                    ),
                )

            entry = {
                "symbol": symbol_upper,
                "market": body.market.lower(),
                "max_weight": body.max_weight,
            }
            # An unset sector stays absent rather than stored as "", so
            # "never classified" and "cleared on purpose" look the same to
            # the breakdown page — both read as 미지정.
            if (sector := security.clean_label(body.sector)):
                entry["sector"] = sector
            symbols_list.append(entry)
            await storage.update_strategy_config(
                body.strategy_name, symbols=symbols_list,
            )
            return {
                "symbol": symbol_upper,
                "strategy_name": body.strategy_name,
                "duplicate": False,
            }
        finally:
            await storage.close()

    @app.delete("/api/symbols/{config_id}")
    @_one_config_write_at_a_time
    async def delete_symbol(config_id: int, symbol: str):
        """Remove a symbol from a strategy config's symbols list"""
        storage = await _get_web_storage()
        if not storage:
            raise HTTPException(
                status_code=503, detail="Storage not available",
            )

        try:
            config = await storage.get_strategy_config_by_id(config_id)
            if not config:
                raise HTTPException(
                    status_code=404, detail="Strategy config not found",
                )

            symbol_upper = symbol.upper()
            new_symbols = [
                s for s in config["symbols"]
                if (s["symbol"] if isinstance(s, dict) else s) != symbol_upper
            ]
            if len(new_symbols) == len(config["symbols"]):
                raise HTTPException(
                    status_code=404, detail="Symbol not found",
                )

            await storage.update_strategy_config(
                config["name"], symbols=new_symbols,
            )
            return {"success": True}
        finally:
            await storage.close()

    @app.post("/api/symbols/{config_id}/toggle")
    @_one_config_write_at_a_time
    async def toggle_symbol(
        config_id: int, symbol: str, enabled: bool | None = None,
    ):
        """Switch a symbol on or off within a strategy config.

        `enabled` is the state the page wants. Without it the flag is
        flipped, which goes wrong the moment the page and the stored value
        disagree (a second device, or a retry after a lost reply): the tap
        meant to stop a symbol would start it.
        """
        storage = await _get_web_storage()
        if not storage:
            raise HTTPException(
                status_code=503, detail="Storage not available",
            )

        try:
            config = await storage.get_strategy_config_by_id(config_id)
            if not config:
                raise HTTPException(
                    status_code=404, detail="Strategy config not found",
                )

            symbol_upper = symbol.upper()
            new_symbols = []
            found = False
            for s in config["symbols"]:
                sym = s["symbol"] if isinstance(s, dict) else s
                if sym == symbol_upper:
                    found = True
                    entry = s if isinstance(s, dict) else {"symbol": sym}
                    entry["enabled"] = (
                        enabled if enabled is not None
                        else not entry.get("enabled", True)
                    )
                    new_symbols.append(entry)
                else:
                    new_symbols.append(s)

            if not found:
                raise HTTPException(
                    status_code=404, detail="Symbol not found",
                )

            await storage.update_strategy_config(
                config["name"], symbols=new_symbols,
            )
            toggled = next(
                s for s in new_symbols
                if (s["symbol"] if isinstance(s, dict) else s) == symbol_upper
            )
            return {"symbol": symbol_upper, "enabled": toggled.get("enabled", True)}
        finally:
            await storage.close()

    class SymbolStrategyUpdate(BaseModel):
        strategy_name: str

    @app.post("/api/symbols/{config_id}/strategy")
    @_one_config_write_at_a_time
    async def move_symbol_strategy(
        config_id: int, body: SymbolStrategyUpdate, symbol: str,
    ):
        """Move a symbol to another strategy, keeping weight and enabled"""
        storage = await _get_web_storage()
        if not storage:
            raise HTTPException(
                status_code=503, detail="Storage not available",
            )

        try:
            source = await storage.get_strategy_config_by_id(config_id)
            if not source:
                raise HTTPException(
                    status_code=404, detail="Strategy config not found",
                )

            target = await storage.get_strategy_config(body.strategy_name)
            if not target:
                raise HTTPException(
                    status_code=404,
                    detail=f"Strategy '{body.strategy_name}' not found",
                )

            symbol_upper = symbol.upper()
            if target["id"] == source["id"]:
                return {
                    "symbol": symbol_upper, "strategy_name": source["name"],
                }

            entry = next(
                (
                    s for s in source["symbols"]
                    if (s["symbol"] if isinstance(s, dict) else s)
                    == symbol_upper
                ),
                None,
            )
            if entry is None:
                raise HTTPException(
                    status_code=404, detail="Symbol not found",
                )

            target_symbols = target["symbols"]
            if any(
                (s["symbol"] if isinstance(s, dict) else s) == symbol_upper
                for s in target_symbols
            ):
                raise HTTPException(
                    status_code=400,
                    detail=(
                        f"{symbol_upper} is already in '{target['name']}'"
                    ),
                )

            if not isinstance(entry, dict):
                entry = {"symbol": symbol_upper, "max_weight": 20.0}
            # The symbol carries its market with it. Legacy entries that
            # inherited it from the source config get it pinned here, so a
            # move into a strategy with a different default cannot silently
            # retarget the symbol at another exchange.
            entry.setdefault("market", source["market"])

            # ponytail: two writes, not one transaction. Add to the target
            # first so a failure between them leaves a visible duplicate
            # rather than silently dropping the symbol. Wrap in a storage
            # transaction if moves ever get frequent enough to collide.
            await storage.update_strategy_config(
                target["name"], symbols=[*target_symbols, entry],
            )
            await storage.update_strategy_config(
                source["name"],
                symbols=[
                    s for s in source["symbols"]
                    if (s["symbol"] if isinstance(s, dict) else s)
                    != symbol_upper
                ],
            )
            return {"symbol": symbol_upper, "strategy_name": target["name"]}
        finally:
            await storage.close()

    class WeightUpdate(BaseModel):
        max_weight: float

    @app.post("/api/symbols/{config_id}/weight")
    @_one_config_write_at_a_time
    async def update_symbol_weight(
        config_id: int, body: WeightUpdate, symbol: str,
    ):
        """Update max_weight for a symbol within a strategy config"""
        storage = await _get_web_storage()
        if not storage:
            raise HTTPException(
                status_code=503, detail="Storage not available",
            )

        if body.max_weight < 1 or body.max_weight > 100:
            raise HTTPException(
                status_code=400,
                detail="Weight must be between 1 and 100",
            )

        try:
            config = await storage.get_strategy_config_by_id(config_id)
            if not config:
                raise HTTPException(
                    status_code=404, detail="Strategy config not found",
                )

            symbol_upper = symbol.upper()
            new_symbols = []
            found = False
            for s in config["symbols"]:
                sym = s["symbol"] if isinstance(s, dict) else s
                if sym == symbol_upper:
                    found = True
                    entry = s if isinstance(s, dict) else {"symbol": sym}
                    entry["max_weight"] = body.max_weight
                    new_symbols.append(entry)
                else:
                    new_symbols.append(s)

            if not found:
                raise HTTPException(
                    status_code=404, detail="Symbol not found",
                )

            await storage.update_strategy_config(
                config["name"], symbols=new_symbols,
            )
            return {"symbol": symbol_upper, "max_weight": body.max_weight}
        finally:
            await storage.close()

    class OrderUpdate(BaseModel):
        # The place itself rather than "one up": a request whose reply is
        # lost and that is sent again then changes nothing further
        position: int = Field(..., ge=0)

    @app.post("/api/symbols/{config_id}/order")
    @_one_config_write_at_a_time
    async def update_symbol_order(
        config_id: int, body: OrderUpdate, symbol: str,
    ):
        """Put a symbol at a place (from 0) in its strategy's list. The bot
        goes through the list from the top, so when cash is short the
        symbols higher up buy first."""
        storage = await _get_web_storage()
        if not storage:
            raise HTTPException(
                status_code=503, detail="Storage not available",
            )
        try:
            config = await storage.get_strategy_config_by_id(config_id)
            if not config:
                raise HTTPException(
                    status_code=404, detail="Strategy config not found",
                )

            def name_of(entry) -> str:
                return entry["symbol"] if isinstance(entry, dict) else entry

            symbols = list(config["symbols"])
            at = next(
                (i for i, s in enumerate(symbols) if name_of(s) == symbol.upper()),
                None,
            )
            if at is None:
                raise HTTPException(
                    status_code=404, detail="Symbol not found",
                )
            symbols.insert(min(body.position, len(symbols) - 1), symbols.pop(at))
            await storage.update_strategy_config(config["name"], symbols=symbols)
            return {"order": [name_of(s) for s in symbols]}
        finally:
            await storage.close()

    class SectorUpdate(BaseModel):
        sector: str

    class SymbolNameUpdate(BaseModel):
        name: str

    @app.post("/api/symbols/{config_id}/name")
    @_one_config_write_at_a_time
    async def update_symbol_name(
        config_id: int, body: SymbolNameUpdate, symbol: str,
    ):
        """Set a display name for a symbol (e.g. 삼성전자 for 005930)"""
        storage = await _get_web_storage()
        if not storage:
            raise HTTPException(
                status_code=503, detail="Storage not available",
            )
        name = security.clean_label(body.name)
        try:
            config = await storage.get_strategy_config_by_id(config_id)
            if not config:
                raise HTTPException(
                    status_code=404, detail="Strategy config not found",
                )
            symbol_upper = symbol.upper()
            new_symbols = []
            found = False
            for s in config["symbols"]:
                sym = s["symbol"] if isinstance(s, dict) else s
                if sym == symbol_upper:
                    found = True
                    entry = s if isinstance(s, dict) else {"symbol": sym}
                    if name:
                        entry["name"] = name
                    else:
                        entry.pop("name", None)
                    new_symbols.append(entry)
                else:
                    new_symbols.append(s)
            if not found:
                raise HTTPException(
                    status_code=404, detail="Symbol not found",
                )
            await storage.update_strategy_config(
                config["name"], symbols=new_symbols,
            )
            dashboard_state.symbol_names[symbol_upper] = name
            return {"symbol": symbol_upper, "name": name}
        finally:
            await storage.close()

    @app.post("/api/symbols/{config_id}/sector")
    @_one_config_write_at_a_time
    async def update_symbol_sector(
        config_id: int, body: SectorUpdate, symbol: str,
    ):
        """Update the stored sector for a symbol within a strategy config"""
        storage = await _get_web_storage()
        if not storage:
            raise HTTPException(
                status_code=503, detail="Storage not available",
            )

        sector = security.clean_label(body.sector)

        try:
            config = await storage.get_strategy_config_by_id(config_id)
            if not config:
                raise HTTPException(
                    status_code=404, detail="Strategy config not found",
                )

            symbol_upper = symbol.upper()
            new_symbols = []
            found = False
            for s in config["symbols"]:
                sym = s["symbol"] if isinstance(s, dict) else s
                if sym == symbol_upper:
                    found = True
                    entry = s if isinstance(s, dict) else {"symbol": sym}
                    if sector:
                        entry["sector"] = sector
                    else:
                        entry.pop("sector", None)
                    new_symbols.append(entry)
                else:
                    new_symbols.append(s)

            if not found:
                raise HTTPException(
                    status_code=404, detail="Symbol not found",
                )

            await storage.update_strategy_config(
                config["name"], symbols=new_symbols,
            )
            return {"symbol": symbol_upper, "sector": sector}
        finally:
            await storage.close()

    # ==================== Portfolio Routes ====================

    @app.get("/portfolio", response_class=HTMLResponse)
    async def portfolio_page(request: Request):
        """Portfolio overview page"""
        if not verify_session(request):
            return RedirectResponse(url="/login", status_code=302)

        # Get symbol weights from strategy_configs. The same pass collects
        # every monitored symbol's sector, so the allocation donut can regroup
        # by sector without a second read.
        symbol_weights = {}
        monitored: list[dict] = []
        storage = await _get_web_storage()
        if storage:
            try:
                configs = (
                    await storage.get_all_strategy_configs()
                )
                for cfg in configs:
                    for s in cfg.get("symbols", []):
                        if isinstance(s, dict):
                            symbol_weights[s["symbol"]] = (
                                s.get("max_weight", 20.0)
                            )
                            monitored.append({
                                "symbol": s["symbol"],
                                "max_weight": s.get("max_weight", 20.0),
                                "sector": s.get("sector"),
                            })
            finally:
                await storage.close()

        # Build portfolio data from positions
        await _load_fills_for_web()
        positions = await _get_current_positions_for_web()
        total_value = float(dashboard_state.balance_usd)

        portfolio = []
        for pos in positions:
            value = pos.current_price * pos.quantity
            weight = (value / total_value * 100) if total_value > 0 else 0
            max_weight = symbol_weights.get(pos.symbol, 20.0)
            portfolio.append({
                "symbol": pos.symbol,
                "market": pos.market,
                "quantity": pos.quantity,
                "avg_price": pos.avg_price,
                "current_price": pos.current_price,
                "value": value,
                "weight": weight,
                "max_weight": max_weight,
                "over_limit": weight > max_weight,
                "pnl": pos.pnl,
                "pnl_pct": pos.pnl_pct,
            })
        # Largest first: the table, the chart's legend and its colours all
        # follow this order
        portfolio.sort(key=lambda row: -row["value"])

        risk = risk_to_stops(positions)

        # Cash weight. Shown as Cash, but it is the main screen's Buying
        # Power (KIS 주문가능금액, else the 예수금): the 예수금 leaves out
        # sale proceeds until T+1, and they read as Invested meanwhile.
        buying_power = _buying_power_usd()
        cash_total = (
            buying_power if buying_power is not None
            else float(dashboard_state.cash_usd)
        )
        cash_weight = (
            (cash_total / total_value * 100)
            if total_value > 0 else 100
        )

        # A holding no strategy lists any more is part of the account too:
        # left out, the sectors did not add up to it
        listed = {s["symbol"] for s in monitored}
        sectors = aggregate_by_sector(
            symbols=monitored + [
                {"symbol": p.symbol, "max_weight": 0.0, "sector": None}
                for p in positions if p.symbol not in listed
            ],
            positions=[
                {
                    "symbol": p.symbol,
                    "quantity": p.quantity,
                    "current_price": p.current_price,
                }
                for p in positions
            ],
            fills=dashboard_state.fills,
            total_value=total_value,
        )

        context = {
            "request": request,
            "active_page": "portfolio",
            "portfolio": portfolio,
            "sectors": sectors,
            "unassigned": sum(
                1 for s in monitored if not (s.get("sector") or "").strip()
            ),
            "total_value": total_value,
            "cash_total": cash_total,
            "cash_weight": cash_weight,
            "risk": risk,
            "bot_status": dashboard_state.bot_status,
            "trading_paused": dashboard_state.trading_paused,
            "last_update": dashboard_state.last_update,
            "pnl_usd": float(dashboard_state.pnl_usd),
        }
        return templates.TemplateResponse(
            request=request,
            name="portfolio.html",
            context=context,
        )

    @app.get("/api/portfolio")
    async def get_portfolio():
        """Get portfolio data"""
        symbol_weights = {}
        storage = await _get_web_storage()
        if storage:
            try:
                configs = (
                    await storage.get_all_strategy_configs()
                )
                for cfg in configs:
                    for s in cfg.get("symbols", []):
                        if isinstance(s, dict):
                            symbol_weights[s["symbol"]] = (
                                s.get("max_weight", 20.0)
                            )
            finally:
                await storage.close()

        positions = await _get_current_positions_for_web()
        total_value = float(dashboard_state.balance_usd)

        portfolio = []
        for pos in positions:
            value = pos.current_price * pos.quantity
            weight = (value / total_value * 100) if total_value > 0 else 0
            max_weight = symbol_weights.get(pos.symbol, 20.0)
            portfolio.append({
                "symbol": pos.symbol,
                "market": pos.market,
                "value": value,
                "weight": round(weight, 2),
                "max_weight": max_weight,
                "over_limit": weight > max_weight,
                "pnl_pct": round(pos.pnl_pct, 2),
            })

        cash_total = float(dashboard_state.cash_usd)
        cash_weight = (
            (cash_total / total_value * 100)
            if total_value > 0 else 100
        )

        return {
            "total_value": round(total_value, 2),
            "cash": round(cash_total, 2),
            "cash_weight": round(cash_weight, 2),
            "positions": portfolio,
        }

    @app.get("/portfolio/correlation", response_class=HTMLResponse)
    async def portfolio_correlation_page(request: Request):
        """Preview: how correlated is each holding with its single most
        correlated other holding? One number per symbol (not a full N×N
        matrix, which stops being readable past a handful of holdings, and
        not an average, which dilutes a genuinely dangerous pair once the
        rest of the portfolio is diversified)."""
        if not verify_session(request):
            return RedirectResponse(url="/login", status_code=302)

        def corr_color(value: float) -> str:
            if value < 0.3:
                return "var(--positive)"
            if value < 0.6:
                return "var(--warning)"
            return "var(--negative)"

        positions = await _get_current_positions_for_web()
        symbols = [p.symbol for p in positions]
        correlations: list[dict[str, Any]] = []
        matrix_symbols: list[str] = []
        matrix_rows: list[dict[str, Any]] = []

        if len(symbols) >= 3:
            import pandas as pd

            storage = await _get_web_storage()
            closes = {}
            if storage:
                try:
                    daily = await storage.get_daily_close_rsi(symbols, limit=60)
                    for sym, rows in daily.items():
                        closes[sym] = pd.Series(
                            {r["day"]: r["close"] for r in rows}
                        )
                finally:
                    await storage.close()

            if len(closes) >= 3:
                df = pd.DataFrame(closes).sort_index().pct_change().dropna(how="all")
                # A pair needs a month of days in common: two days always
                # line up, and a symbol bought this week showed 1.00
                corr = df.corr(min_periods=CORRELATION_MIN_DAYS)
                seen_pairs: set[frozenset[str]] = set()
                for sym in corr.columns:
                    others = corr[sym].drop(sym).dropna()
                    if others.empty:
                        continue
                    max_corr = float(others.max())
                    with_symbol = others.idxmax()
                    pair = frozenset({sym, with_symbol})
                    if pair in seen_pairs:
                        continue
                    seen_pairs.add(pair)
                    correlations.append({
                        "symbol": sym,
                        "max_corr": round(max_corr, 2),
                        "with_symbol": with_symbol,
                        "color": corr_color(max_corr),
                    })
                correlations.sort(key=lambda c: c["max_corr"], reverse=True)

                # Full N×N grid — kept for side-by-side comparison against the
                # per-symbol list above. Same corr() call, just rendered in
                # full instead of collapsed to one number per symbol; gets
                # unreadable past a handful of holdings (that's the whole
                # reason the list exists), so .table-wrap scrolls it instead
                # of breaking the page layout.
                matrix_symbols = list(corr.columns)
                for sym in matrix_symbols:
                    cells = []
                    for other in matrix_symbols:
                        value = float(corr.loc[sym, other])
                        cells.append({
                            "other": other,
                            "value": round(value, 2) if math.isfinite(value) else None,
                        })
                    matrix_rows.append({"symbol": sym, "cells": cells})

        context = {
            "request": request,
            "active_page": "portfolio",
            "correlations": correlations,
            "symbol_count": len(symbols),
            "matrix_symbols": matrix_symbols,
            "matrix_rows": matrix_rows,
        }
        return templates.TemplateResponse(
            request=request,
            name="portfolio_correlation.html",
            context=context,
        )

    @app.get("/portfolio/rsi-trend", response_class=HTMLResponse)
    async def portfolio_rsi_trend_page(request: Request):
        """Preview: one blended RSI line across every enabled registered
        symbol (not just current holdings). View-only — no strategy reads
        this; it's just a way to eyeball whether the whole book is
        oversold/overbought as a group, day by day."""
        if not verify_session(request):
            return RedirectResponse(url="/login", status_code=302)

        storage = await _get_web_storage()
        symbols: list[str] = []
        daily: dict[str, list[float]] = {}
        if storage:
            try:
                configs = await storage.get_all_strategy_configs()
                seen = set()
                for cfg in configs:
                    for s in cfg.get("symbols", []):
                        sym = s["symbol"] if isinstance(s, dict) else s
                        sym_enabled = (
                            s.get("enabled", True)
                            if isinstance(s, dict) else True
                        )
                        if cfg["enabled"] and sym_enabled and sym not in seen:
                            seen.add(sym)
                            symbols.append(sym)

                # Same 60-day window the correlation preview uses.
                by_symbol = await storage.get_daily_close_rsi(symbols, limit=60)
                for rows in by_symbol.values():
                    for row in rows:
                        daily.setdefault(row["day"], []).append(row["rsi"])
            finally:
                await storage.close()

        # Simple equal-weighted average — every registered symbol counts the
        # same regardless of position size, since this is a viewing aid, not
        # a trading signal.
        trend = [
            {"day": day, "rsi": round(sum(vals) / len(vals), 2)}
            for day, vals in sorted(daily.items())
        ]

        context = {
            "request": request,
            "active_page": "symbols",
            "symbol_count": len(symbols),
            "trend": trend,
            "latest_rsi": trend[-1]["rsi"] if trend else None,
        }
        return templates.TemplateResponse(
            request=request,
            name="portfolio_rsi_trend.html",
            context=context,
        )

    # ==================== Strategy Settings Routes ====================

    class StrategyParamsUpdate(BaseModel):
        strategy_name: str
        params: dict[str, Any]

    @app.get("/settings", response_class=HTMLResponse)
    async def settings_page(request: Request):
        """Strategy settings page"""
        if not verify_session(request):
            return RedirectResponse(url="/login", status_code=302)

        from scripts.backtest_registry import backtest_key_for_class_path
        from src.bot._utils import extract_symbols

        # Get strategy configs from DB
        strategy_configs = []
        storage = await _get_web_storage()
        if storage:
            try:
                strategy_configs = (
                    await storage.get_all_strategy_configs()
                )
            finally:
                await storage.close()

        # Symbols with shares, for the warning before a strategy goes off
        held = {
            p.symbol for p in await _get_current_positions_for_web()
            if p.quantity > 0
        }

        # A strategy can hold several markets, so show the ones its symbols
        # actually trade rather than the config's default.
        for cfg in strategy_configs:
            markets = []
            for s in cfg.get("symbols", []):
                mkt = (
                    s.get("market") if isinstance(s, dict) else None
                ) or cfg["market"]
                if mkt and mkt not in markets:
                    markets.append(mkt)
            cfg["markets"] = markets
            cfg["held"] = sorted(held.intersection(extract_symbols(cfg.get("symbols", []))))
            cfg["backtest_key"] = backtest_key_for_class_path(cfg.get("class_path"))

        # Get available strategy classes
        from src.strategy import available_strategies
        strategy_classes = [
            {"class_path": k, "name": v}
            for k, v in available_strategies().items()
        ]

        context = {
            "request": request,
            "active_page": "settings",
            "strategy_configs": strategy_configs,
            "strategy_classes": strategy_classes,
            "strategy_names": dashboard_state.strategy_names,
            "bot_status": dashboard_state.bot_status,
            "trading_paused": dashboard_state.trading_paused,
            "last_update": dashboard_state.last_update,
            "pnl_usd": float(dashboard_state.pnl_usd),
        }
        return templates.TemplateResponse(
            request=request,
            name="settings.html",
            context=context,
        )

    @app.get("/api/settings")
    async def get_settings():
        """Get all strategy params"""
        storage = await _get_web_storage()
        if not storage:
            return {"params": []}
        try:
            params = await storage.get_all_strategy_params()
            return {"params": params}
        finally:
            await storage.close()

    @app.get("/api/settings/{strategy_name}")
    async def get_strategy_settings(strategy_name: str):
        """Get params for a strategy"""
        storage = await _get_web_storage()
        if not storage:
            raise HTTPException(
                status_code=503,
                detail="Storage not available",
            )
        try:
            params = await storage.get_strategy_params(
                strategy_name,
            )
            if params is None:
                raise HTTPException(
                    status_code=404,
                    detail="Strategy not found",
                )
            return {"strategy_name": strategy_name, "params": params}
        finally:
            await storage.close()

    @app.post("/api/settings")
    async def update_settings(body: StrategyParamsUpdate):
        """Update strategy params (saves to DB + live update)"""
        storage = await _get_web_storage()
        if not storage:
            raise HTTPException(
                status_code=503,
                detail="Storage not available",
            )

        # The same checks as a Settings save: this older route wrote whatever
        # it was sent into the database and into the running strategy
        _validate_strategy_name(body.strategy_name)
        params = _checked_params(body.params)

        try:
            await storage.save_strategy_params(
                body.strategy_name, params,
            )
        finally:
            await storage.close()

        # Live update: apply to running strategy
        applied = False
        for strategy in (
            dashboard_state.strategy_instances or []
        ):
            if strategy.name_with_market == body.strategy_name:
                strategy.params.update(params)
                applied = True
                logger.info(
                    f"Live params updated: {body.strategy_name}"
                )
                break

        return {
            "success": True,
            "applied_live": applied,
            "strategy_name": body.strategy_name,
            "params": params,
        }

    # ==================== Strategy Config CRUD ====================

    class StrategyConfigCreate(BaseModel):
        name: str
        class_path: str
        market: str
        symbols: list
        params: dict
        enabled: bool = True

    class StrategyConfigUpdate(BaseModel):
        name: str | None = None
        class_path: str | None = None
        market: str | None = None
        symbols: list | None = None
        params: dict | None = None
        enabled: bool | None = None

    def _checked_params(params: dict) -> dict:
        """Saved params go straight to the live bot; refuse a bad shape."""
        from src.strategy.params import validate_strategy_params

        try:
            return validate_strategy_params(params)
        except ValueError as e:
            raise HTTPException(status_code=400, detail=str(e))

    MAX_SYMBOLS_PER_STRATEGY = 200

    async def _checked_symbols(
        symbols: list, storage: Any, except_id: int | None,
    ) -> list[dict]:
        """A strategy's symbol list as the rest of the app expects it.

        The Symbols page edits one entry at a time through endpoints that
        check it. This list arrives whole through the strategy API and used
        to be stored as sent: a ticker with a quote in it ran as script on
        the Symbols page (it is written into inline handlers there), a
        weight of -5 or a market that does not exist went to the bot, and
        a symbol could be put into two strategies at once.
        """
        from src.core.types import Market

        if len(symbols) > MAX_SYMBOLS_PER_STRATEGY:
            raise HTTPException(
                status_code=400,
                detail=f"At most {MAX_SYMBOLS_PER_STRATEGY} symbols per strategy",
            )
        cleaned: list[dict] = []
        seen: set[str] = set()
        for raw in symbols:
            entry = {"symbol": raw} if isinstance(raw, str) else raw
            if not isinstance(entry, dict) or not isinstance(entry.get("symbol"), str):
                raise HTTPException(
                    status_code=400, detail="Each symbol needs a ticker",
                )
            ticker = entry["symbol"].strip().upper()
            if not SYMBOL_RE.fullmatch(ticker):
                raise HTTPException(
                    status_code=400,
                    detail=(
                        "Ticker must be 1-12 letters or digits "
                        "(a dot or dash inside is allowed)"
                    ),
                )
            if ticker in seen:
                raise HTTPException(
                    status_code=400, detail=f"{ticker} is listed twice",
                )
            seen.add(ticker)
            item: dict[str, Any] = {"symbol": ticker}
            if entry.get("market") not in (None, ""):
                try:
                    item["market"] = Market.from_string(str(entry["market"])).value
                except ValueError:
                    raise HTTPException(
                        status_code=400,
                        detail=f"Unknown market '{entry['market']}'",
                    )
            if "max_weight" in entry:
                weight = entry["max_weight"]
                if (
                    isinstance(weight, bool)
                    or not isinstance(weight, (int, float))
                    or not math.isfinite(weight)
                    or weight < 1 or weight > 100
                ):
                    raise HTTPException(
                        status_code=400,
                        detail="Weight must be between 1 and 100",
                    )
                item["max_weight"] = float(weight)
            if "enabled" in entry:
                item["enabled"] = bool(entry["enabled"])
            for key in ("sector", "name"):
                if (label := security.clean_label(entry.get(key))):
                    item[key] = label
            holder = await _strategy_holding(storage, ticker, except_id=except_id)
            if holder:
                raise HTTPException(
                    status_code=400,
                    detail=(
                        f"{ticker} is already in '{holder}'. A symbol "
                        f"can be in one strategy only; move it instead."
                    ),
                )
            cleaned.append(item)
        return cleaned

    def _validate_strategy_name(name: str) -> str:
        """Strategy names become DOM ids and inline JS string literals on the
        settings page, so anything outside this set can break that markup."""
        name = name.strip()
        if not re.fullmatch(r"[A-Za-z0-9_-]{1,100}", name):
            raise HTTPException(
                status_code=400,
                detail=(
                    "Strategy name must be 1-100 characters of letters, "
                    "digits, underscore or hyphen"
                ),
            )
        return name

    @app.get("/api/strategies")
    async def get_strategies():
        """Get all strategy configurations"""
        storage = await _get_web_storage()
        if not storage:
            return {"strategies": []}
        try:
            configs = (
                await storage.get_all_strategy_configs()
            )
            return {"strategies": configs}
        finally:
            await storage.close()

    @app.get("/api/strategy-classes")
    async def get_strategy_classes():
        """Get available strategy classes for dropdown"""
        from src.strategy import available_strategies
        classes = available_strategies()
        return {
            "classes": [
                {"class_path": k, "name": v}
                for k, v in classes.items()
            ]
        }

    @app.post("/api/strategies")
    async def create_strategy(body: StrategyConfigCreate):
        """Create a new strategy configuration"""
        from src.strategy import available_strategies

        new_name = _validate_strategy_name(body.name)

        # Validate class_path against allowlist
        allowed = available_strategies()
        if body.class_path not in allowed:
            raise HTTPException(
                status_code=400,
                detail=(
                    f"Invalid class_path. "
                    f"Allowed: {list(allowed.keys())}"
                ),
            )

        # Validate market
        try:
            from src.core.types import Market
            Market.from_string(body.market)
        except ValueError as e:
            raise HTTPException(
                status_code=400, detail=str(e),
            )

        _checked_params(body.params)

        storage = await _get_web_storage()
        if not storage:
            raise HTTPException(
                status_code=503,
                detail="Storage not available",
            )

        try:
            body.symbols = await _checked_symbols(
                body.symbols, storage, except_id=None,
            )
            result = (
                await storage.create_strategy_config(
                    name=new_name,
                    class_path=body.class_path,
                    market=body.market,
                    symbols=body.symbols,
                    params=body.params,
                    enabled=body.enabled,
                )
            )
        except IntegrityError:
            # The name is the table's unique key. This used to look for
            # SQLite's wording ("UNIQUE") in the message; MySQL says
            # "Duplicate entry", so in production it was a 500.
            raise HTTPException(
                status_code=400,
                detail=f"Strategy '{body.name}' "
                f"already exists",
            )
        finally:
            await storage.close()

        # Trigger hot reload
        bot_running = _trigger_bot_reload()

        return {
            "success": True,
            "strategy": result,
            "bot_reloaded": bot_running,
        }

    @app.put("/api/strategies/{name}")
    @_one_config_write_at_a_time
    async def update_strategy(
        name: str, body: StrategyConfigUpdate,
    ):
        """Update a strategy configuration"""
        renamed_to = None
        if body.name is not None:
            renamed_to = _validate_strategy_name(body.name)

        # Validate class_path if provided
        if body.class_path is not None:
            from src.strategy import available_strategies
            allowed = available_strategies()
            if body.class_path not in allowed:
                raise HTTPException(
                    status_code=400,
                    detail="Invalid class_path",
                )

        if body.market is not None:
            try:
                from src.core.types import Market
                Market.from_string(body.market)
            except ValueError as e:
                raise HTTPException(
                    status_code=400, detail=str(e),
                )

        storage = await _get_web_storage()
        if not storage:
            raise HTTPException(
                status_code=503,
                detail="Storage not available",
            )

        try:
            kwargs = {
                k: v
                for k, v in body.model_dump().items()
                if v is not None and k != "name"
            }
            # the row is looked up by its current name, so a rename has to
            # travel under a different key than the path parameter
            if renamed_to is not None and renamed_to != name:
                if await storage.get_strategy_config(renamed_to):
                    raise HTTPException(
                        status_code=400,
                        detail=f"Strategy '{renamed_to}' already exists",
                    )
                kwargs["new_name"] = renamed_to
            if body.symbols is not None:
                current_cfg = await storage.get_strategy_config(name)
                kwargs["symbols"] = await _checked_symbols(
                    body.symbols, storage,
                    except_id=(current_cfg or {}).get("id"),
                )
            if body.params is not None:
                # Check what this request sends, then keep the keys it does
                # not mention: the settings form only sends the ones it
                # shows. Keys already stored are left as they are, so an old
                # config cannot block its own next save.
                current = await storage.get_strategy_config(name)
                kwargs["params"] = {
                    **((current or {}).get("params") or {}),
                    **_checked_params(body.params),
                }
            result = (
                await storage.update_strategy_config(
                    name, **kwargs,
                )
            )
        finally:
            await storage.close()

        if result is None:
            raise HTTPException(
                status_code=404,
                detail=f"Strategy '{name}' not found",
            )

        # Trigger hot reload
        bot_running = _trigger_bot_reload()

        return {
            "success": True,
            "strategy": result,
            "bot_reloaded": bot_running,
        }

    @app.delete("/api/strategies/{name}")
    @_one_config_write_at_a_time
    async def delete_strategy(name: str):
        """Delete a strategy configuration"""
        storage = await _get_web_storage()
        if not storage:
            raise HTTPException(
                status_code=503,
                detail="Storage not available",
            )

        try:
            deleted = (
                await storage.delete_strategy_config(name)
            )
        finally:
            await storage.close()

        if not deleted:
            raise HTTPException(
                status_code=404,
                detail=f"Strategy '{name}' not found",
            )

        # Trigger hot reload
        bot_running = _trigger_bot_reload()

        return {
            "success": True,
            "deleted": name,
            "bot_reloaded": bot_running,
        }

    # ==================== Analytics Routes ====================

    @app.get("/analytics", response_class=HTMLResponse)
    async def analytics_page(request: Request):
        """Analytics page with reports, drawdown, and statistics"""
        if not verify_session(request):
            return RedirectResponse(url="/login", status_code=302)

        from src.analytics import ReportGenerator, TradeStatistics

        await _load_fills_for_web()
        bundle = await _equity_bundle()
        # Generate reports
        if "report_index" not in bundle:
            bundle["report_index"] = ReportGenerator.build_equity_index(
                bundle["history"]
            )
        report_gen = ReportGenerator(
            fills=dashboard_state.fills,
            equity_history=bundle["history"],
            equity_index=bundle["report_index"],
        )
        daily_report = report_gen.generate_daily_report()
        weekly_report = report_gen.generate_weekly_report()
        monthly_report = report_gen.generate_monthly_report()

        # Drawdown analysis
        # Deposit-neutral, like the Performance page's MDD
        drawdown = _usd_drawdown(bundle)

        # Trade statistics
        stats_calc = TradeStatistics(dashboard_state.fills)
        statistics = stats_calc.calculate()

        context = {
            "request": request,
            "active_page": "analytics",
            "daily_report": daily_report,
            "weekly_report": weekly_report,
            "monthly_report": monthly_report,
            "drawdown": drawdown,
            "statistics": statistics,
            "bot_status": dashboard_state.bot_status,
            "trading_paused": dashboard_state.trading_paused,
            "last_update": dashboard_state.last_update,
            "pnl_usd": float(dashboard_state.pnl_usd),
            "timedelta": timedelta,
        }
        return templates.TemplateResponse(
            request=request,
            name="analytics.html",
            context=context,
        )

    @app.get("/api/analytics/reports")
    async def get_analytics_reports(period: str = "daily"):
        """Get trade reports"""
        from src.analytics import ReportGenerator

        await _load_fills_for_web()
        report_gen = ReportGenerator(
            fills=dashboard_state.fills,
            equity_history=dashboard_state.equity_history,
        )

        if period == "daily":
            report = report_gen.generate_daily_report()
        elif period == "weekly":
            report = report_gen.generate_weekly_report()
        elif period == "monthly":
            report = report_gen.generate_monthly_report()
        else:
            report = report_gen.generate_daily_report()

        return {
            "period_type": report.period_type,
            "start_date": report.start_date.isoformat(),
            "end_date": report.end_date.isoformat(),
            "total_trades": report.total_trades,
            "winning_trades": report.winning_trades,
            "losing_trades": report.losing_trades,
            "win_rate": report.win_rate,
            "total_pnl": float(report.total_pnl),
            "avg_win": float(report.avg_win),
            "avg_loss": float(report.avg_loss),
            "profit_factor": report.profit_factor,
            "best_trade": float(report.best_trade),
            "worst_trade": float(report.worst_trade),
            "return_pct": report.return_pct,
            "by_symbol": {k: {
                "trades": v["trades"],
                "wins": v["wins"],
                "losses": v["losses"],
                "pnl": float(v["pnl"]),
            } for k, v in report.by_symbol.items()},
        }

    @app.get("/api/analytics/drawdown")
    async def get_analytics_drawdown(currency: str = "usd"):
        """Get drawdown analysis"""
        from src.analytics import DrawdownAnalyzer

        if currency == "usd":
            analysis = _usd_drawdown(await _equity_bundle())
        else:
            await _load_equity_history_for_web()
            analysis = DrawdownAnalyzer(
                dashboard_state.equity_history
            ).analyze(currency)

        return {
            "current_equity": float(analysis.current_equity),
            "peak_equity": float(analysis.peak_equity),
            "current_drawdown": float(analysis.current_drawdown),
            "current_drawdown_pct": analysis.current_drawdown_pct,
            "mdd": float(analysis.mdd),
            "mdd_pct": analysis.mdd_pct,
            "mdd_start": analysis.mdd_start.isoformat() if analysis.mdd_start else None,
            "mdd_bottom": analysis.mdd_bottom.isoformat() if analysis.mdd_bottom else None,
            "avg_drawdown_pct": analysis.avg_drawdown_pct,
            "max_drawdown_duration_days": analysis.max_drawdown_duration_days,
            "current_drawdown_duration_days": analysis.current_drawdown_duration_days,
            "alert_triggered": analysis.alert_triggered,
            "alert_level": analysis.alert_level,
            "history": analysis.drawdown_history[-100:],  # Last 100 points
        }

    @app.get("/api/analytics/statistics")
    async def get_analytics_statistics():
        """Get trade statistics"""
        from src.analytics import TradeStatistics

        await _load_fills_for_web()
        calc = TradeStatistics(dashboard_state.fills)
        stats = calc.calculate()

        return {
            "total_trades": stats.total_trades,
            "winning_trades": stats.winning_trades,
            "losing_trades": stats.losing_trades,
            "win_rate": stats.win_rate,
            "total_pnl": float(stats.total_pnl),
            "avg_pnl": float(stats.avg_pnl),
            "avg_win": float(stats.avg_win),
            "avg_loss": float(stats.avg_loss),
            "best_trade": float(stats.best_trade),
            "worst_trade": float(stats.worst_trade),
            "profit_factor": stats.profit_factor,
            "current_streak": stats.current_streak,
            "max_win_streak": stats.max_win_streak,
            "max_loss_streak": stats.max_loss_streak,
            "last_7_days_win_rate": stats.last_7_days_win_rate,
            "last_30_days_win_rate": stats.last_30_days_win_rate,
            "by_symbol": [{
                "symbol": s.symbol,
                "total_trades": s.total_trades,
                "win_rate": s.win_rate,
                "total_pnl": float(s.total_pnl),
                "profit_factor": s.profit_factor,
            } for s in stats.by_symbol],
            "by_hour": [{
                "label": t.label,
                "total_trades": t.total_trades,
                "win_rate": t.win_rate,
                "total_pnl": float(t.total_pnl),
            } for t in stats.by_hour],
            "by_day_of_week": [{
                "label": t.label,
                "total_trades": t.total_trades,
                "win_rate": t.win_rate,
                "total_pnl": float(t.total_pnl),
            } for t in stats.by_day_of_week],
        }

    @app.websocket("/ws")
    async def websocket_endpoint(websocket: WebSocket):
        """WebSocket endpoint for real-time updates"""
        # A page on another site can open this socket from the owner's
        # browser; without the origin check it would receive the account's
        # live data.
        if not verify_session(websocket) or security.is_cross_site(websocket.headers):
            await websocket.close(code=1008)  # Policy Violation
            return
        await ws_manager.connect(websocket)
        try:
            # Send initial data on connect
            await websocket.send_text(_ws_json({
                "type": "init",
                "data": get_dashboard_snapshot()
            }))

            # Keep connection alive and handle incoming messages
            while True:
                try:
                    # Wait for messages (ping/pong or commands)
                    data = await websocket.receive_text()
                    if data == "ping":
                        await websocket.send_text("pong")
                except WebSocketDisconnect:
                    break
        except Exception as e:
            logger.error(f"WebSocket error: {e}")
        finally:
            ws_manager.disconnect(websocket)

    return app


def _usd_or_none(value) -> float | None:
    return float(value) if value is not None else None


def _buying_power_usd() -> float | None:
    """KIS 주문가능금액 (USD): cash plus unsettled sale proceeds that can be
    reused. None when the broker could not report it; the screen then
    shows a dash next to the separate 예수금 (Cash)."""
    return _usd_or_none(dashboard_state.buying_power_usd)


def _recent_decisions() -> list[dict]:
    from src.core import decisions
    return decisions.recent(10)


def _system_status() -> dict:
    """System Status as the pages show it. The bot asks the broker nothing
    while the market is closed, so a fault from the last minutes before that
    is no longer known to be one: it would stay on show all weekend."""
    status = dashboard_state.system_status
    check = dashboard_state.market_open_check
    if status.error_message and check is not None:
        try:
            closed = not check()
        except Exception:
            closed = False
        if closed:
            status = status.model_copy(update={
                "api_connected": True, "account_tradable": True,
                "data_collection_ok": True, "error_message": None,
            })
    return status.model_dump()


def _candidates() -> tuple[list[dict], list[dict]]:
    """(buy, sell) candidates as the dashboard lists them.

    The page shows the RSI, so that is the order to read them in: the most
    extreme first. Sorted by distance to a rung, the numbers looked shuffled.
    """
    found = dashboard_state.signal_candidates
    buys = sorted((c for c in found if "buy" in c.signal_type), key=lambda c: c.rsi)
    sells = sorted(
        (c for c in found if c.signal_type == "sell_candidate"),
        key=lambda c: -c.rsi,
    )
    return (
        [{"symbol": c.symbol, "rsi": c.rsi} for c in buys[:10]],
        [{"symbol": c.symbol, "rsi": c.rsi} for c in sells[:10]],
    )


def _planned_positions() -> list[dict]:
    dashboard_state.apply_position_plans()
    return [p.model_dump() for p in list(dashboard_state.positions.values())]


def risk_to_stops(positions: list[PositionInfo]) -> dict[str, Any]:
    """What it would cost if every holding fell from here to its stop.

    ``loss`` counts all of a holding's shares at its next stop line, in USD;
    one already past the line sells about where it stands, so it adds
    nothing. ``without`` names the holdings no stop would ever sell."""
    loss, without = 0.0, []
    for p in positions:
        if p.market.upper() == "KRX" or p.quantity <= 0:
            continue
        if not p.stop_armed or p.stop_price is None:
            without.append(p.symbol)
        else:
            loss += p.quantity * max(p.current_price - p.stop_price, 0.0)
    return {"loss": loss, "without": without}


def position_cap_pct() -> float | None:
    """The most of the account one stock may take, whatever its weight."""
    return dashboard_state.position_cap_pct


def last_trade_key() -> str | None:
    """Names the newest trade, so an open dashboard can tell that its
    Recent Trades list is behind (see script.js) without being sent the
    list on every tick."""
    logs = dashboard_state.trade_logs
    if not logs:
        return None
    newest = logs[0]
    return f"{newest.timestamp}|{newest.symbol}|{newest.action}|{newest.quantity}"


templates.env.globals["last_trade_key"] = last_trade_key
templates.env.globals["position_cap_pct"] = position_cap_pct


def get_dashboard_snapshot() -> dict:
    """Get current dashboard state as a snapshot for WebSocket"""
    positions = _planned_positions()     # sets the stop lines the lists below use
    dashboard_state.update_signal_candidates()
    dashboard_state.update_market_status()
    dashboard_state.update_risk_alerts()
    buy_candidates, sell_candidates = _candidates()

    return {
        # The day "today" is measured over, by the server's clock: an open
        # dashboard reloads when this moves on (see script.js)
        "day": day_boundary().date().isoformat(),
        "balance_krw": float(dashboard_state.balance_krw),
        "balance_usd": float(dashboard_state.balance_usd),
        "cash_krw": float(dashboard_state.cash_krw),
        "cash_usd": float(dashboard_state.cash_usd),
        "buying_power_usd": _buying_power_usd(),
        "buying_power_cash_usd": _usd_or_none(dashboard_state.buying_power_cash_usd),
        "buying_power_proceeds_usd": _usd_or_none(
            dashboard_state.buying_power_proceeds_usd
        ),
        "pnl_krw": float(dashboard_state.pnl_krw),
        "pnl_usd": float(dashboard_state.pnl_usd),
        "positions": positions,
        "buy_candidates": buy_candidates,
        "sell_candidates": sell_candidates,
        "risk_alerts": [
            {k: a[k] for k in ("symbol", "pnl_pct", "stop_loss_pct", "distance")}
            for a in dashboard_state.risk_alerts
        ],
        "decisions": _recent_decisions(),
        "symbol_names": dict(dashboard_state.symbol_names),
        "rsi_values": dict(dashboard_state.rsi_values),
        "rsi_prices": dict(dashboard_state.rsi_prices),
        "rsi_thresholds": dict(dashboard_state.rsi_thresholds),
        "recent_signals": dashboard_state.recent_signals[:10],
        "recent_orders": dashboard_state.recent_orders[:10],
        "last_trade": last_trade_key(),
        # The pause button is drawn once per page; this keeps an open page
        # honest when trading is paused or resumed from somewhere else
        "trading_paused": bool(dashboard_state.trading_paused),
        "bot_status": dashboard_state.bot_status.model_dump() if dashboard_state.bot_status else None,
        "system_status": _system_status(),
        "last_update": dashboard_state.last_update.isoformat() if dashboard_state.last_update else None,
    }


async def broadcast_update(update_type: str = "update"):
    """Broadcast dashboard update to all connected clients"""
    await ws_manager.broadcast({
        "type": update_type,
        "data": get_dashboard_snapshot()
    })


def get_dashboard_state() -> DashboardState:
    """Get the global dashboard state"""
    return dashboard_state


def get_ws_manager() -> ConnectionManager:
    """Get the global WebSocket manager"""
    return ws_manager
