from datetime import datetime, timedelta
from decimal import Decimal
from typing import Any
from sqlalchemy.ext.asyncio import create_async_engine, AsyncSession
from sqlalchemy.orm import sessionmaker
from sqlalchemy import (
    Float, Integer, cast, delete, func, select, type_coerce, update,
)
from sqlalchemy.exc import DBAPIError
import logging

from src.core.types import Bar, Order, Fill, Market, OrderStatus
from .models import (
    Base, BarModel, OrderModel, FillModel,
    CurrentPositionModel, PriceRSIModel, DailyCloseRSIModel, EquitySnapshot,
    StrategyParams,
    StrategyConfigModel, BotStateModel, CashFlow,
)

logger = logging.getLogger(__name__)


def _metadata_json(metadata: dict | None) -> str | None:
    """Order metadata as JSON; Decimals become floats (every reader of it
    converts through str/float again)."""
    import json

    if not metadata:
        return None
    try:
        return json.dumps(
            metadata,
            default=lambda v: float(v) if isinstance(v, Decimal) else str(v),
        )
    except (TypeError, ValueError):
        return None


def _metadata_dict(raw: str | None) -> dict:
    import json

    if not raw:
        return {}
    try:
        value = json.loads(raw)
    except ValueError:
        return {}
    return value if isinstance(value, dict) else {}


def _last_per_window(rows: list, seconds: int) -> list:
    """Chronological rows (timestamp first) thinned to the last of each
    ``seconds``-long window, so the newest row always survives."""
    kept: list = []
    current = None
    for row in rows:
        window = int(row[0].timestamp() // seconds)
        if window == current:
            kept[-1] = row
        else:
            kept.append(row)
            current = window
    return kept


class Storage:
    """Async database storage"""

    def __init__(self, database_url: str):
        # Ensure async driver
        if database_url.startswith("sqlite://"):
            database_url = database_url.replace("sqlite://", "sqlite+aiosqlite://")
        elif database_url.startswith("mysql://"):
            database_url = database_url.replace("mysql://", "mysql+aiomysql://")

        engine_kwargs: dict[str, Any] = {"echo": False}
        if database_url.startswith("mysql+aiomysql://"):
            # MySQL closes idle connections (wait_timeout) and Dockerized DB
            # restarts can leave stale sockets in SQLAlchemy's pool.  Validate
            # pooled connections before use and recycle them periodically so
            # scheduled account/equity snapshot writes do not fail with
            # "Lost connection to MySQL server during query".
            engine_kwargs.update(
                pool_size=5,
                max_overflow=10,
                pool_recycle=3600,
                pool_pre_ping=True,
            )

        self.engine = create_async_engine(database_url, **engine_kwargs)
        self.async_session = sessionmaker(
            self.engine, class_=AsyncSession, expire_on_commit=False
        )

    async def initialize(self) -> None:
        """Create tables and run migrations"""
        async with self.engine.begin() as conn:
            await conn.run_sync(Base.metadata.create_all)
            await self._migrate(conn)
        logger.info("Database initialized")

    async def _migrate(self, conn) -> None:
        """Run schema migrations for existing tables"""
        from sqlalchemy import text, inspect

        def _check_and_migrate(sync_conn):
            insp = inspect(sync_conn)

            def _column_names(table_name: str) -> set[str]:
                if hasattr(insp, "clear_cache"):
                    insp.clear_cache()
                return {c["name"] for c in insp.get_columns(table_name)}

            def _is_duplicate_column_error(exc: DBAPIError) -> bool:
                orig = getattr(exc, "orig", exc)
                args = getattr(orig, "args", ())
                if args and args[0] == 1060:
                    return True
                return "duplicate column" in str(orig).lower()

            def _add_column_if_missing(
                table_name: str,
                column_name: str,
                ddl: str,
                log_message: str,
            ) -> set[str]:
                cols = _column_names(table_name)
                if column_name in cols:
                    return cols
                try:
                    sync_conn.execute(text(ddl))
                    logger.info(log_message)
                except DBAPIError as exc:
                    if not _is_duplicate_column_error(exc):
                        raise
                    logger.info(
                        "Migration skipped: %s.%s already exists",
                        table_name,
                        column_name,
                    )
                return _column_names(table_name)

            if "orders" in insp.get_table_names():
                _add_column_if_missing(
                    "orders",
                    "metadata_json",
                    "ALTER TABLE orders ADD COLUMN metadata_json TEXT",
                    "Migrated: added metadata_json column to orders",
                )

            # Add rsi to fills if missing
            if "fills" in insp.get_table_names():
                cols = [c["name"] for c in insp.get_columns("fills")]
                if "rsi" not in cols:
                    sync_conn.execute(text(
                        "ALTER TABLE fills "
                        "ADD COLUMN rsi DECIMAL(10,4)"
                    ))
                    logger.info("Migrated: added rsi column to fills")
                # Add reason so partial_sell / stop_loss survive restart
                if "reason" not in cols:
                    sync_conn.execute(text(
                        "ALTER TABLE fills "
                        "ADD COLUMN reason VARCHAR(40)"
                    ))
                    logger.info("Migrated: added reason column to fills")

            if "current_positions" in insp.get_table_names():
                cols = _column_names("current_positions")
                obsolete_cols = {
                    "current_price",
                    "pnl",
                    "pnl_pct",
                    "rsi",
                    "stop_loss_distance",
                }
                if cols & obsolete_cols:
                    CurrentPositionModel.__table__.drop(sync_conn, checkfirst=True)
                    CurrentPositionModel.__table__.create(sync_conn, checkfirst=True)
                    logger.info(
                        "Migrated: recreated current_positions with holding-only schema"
                    )
                    cols = _column_names("current_positions")
                elif "last_sell_date" not in cols:
                    cols = _add_column_if_missing(
                        "current_positions",
                        "last_sell_date",
                        "ALTER TABLE current_positions "
                        "ADD COLUMN last_sell_date VARCHAR(20)",
                        "Migrated: added last_sell_date column "
                        "to current_positions",
                    )
                if "stage_cooldown_days" not in cols:
                    cols = _add_column_if_missing(
                        "current_positions",
                        "stage_cooldown_days",
                        "ALTER TABLE current_positions "
                        "ADD COLUMN stage_cooldown_days INTEGER NOT NULL DEFAULT 0",
                        "Migrated: added stage_cooldown_days column "
                        "to current_positions",
                    )
                for _stage_col in ("tp_stage", "sl_stage"):
                    if _stage_col not in cols:
                        cols = _add_column_if_missing(
                            "current_positions",
                            _stage_col,
                            f"ALTER TABLE current_positions "
                            f"ADD COLUMN {_stage_col} INTEGER NOT NULL DEFAULT 0",
                            f"Migrated: added {_stage_col} column "
                            f"to current_positions",
                        )

            if "daily_close_rsi" in insp.get_table_names():
                for _ohlc_col in ("open", "high", "low"):
                    _add_column_if_missing(
                        "daily_close_rsi",
                        _ohlc_col,
                        f"ALTER TABLE daily_close_rsi "
                        f"ADD COLUMN {_ohlc_col} DECIMAL(20,8)",
                        f"Migrated: added {_ohlc_col} column to daily_close_rsi",
                    )

            if "equity_snapshots" in insp.get_table_names():
                cols = {c["name"] for c in insp.get_columns("equity_snapshots")}
                if "adjusted_total_usd" not in cols:
                    sync_conn.execute(text(
                        "ALTER TABLE equity_snapshots "
                        "ADD COLUMN adjusted_total_usd DECIMAL(20,2)"
                    ))
                    sync_conn.execute(text(
                        "UPDATE equity_snapshots "
                        "SET adjusted_total_usd = total_usd "
                        "WHERE adjusted_total_usd IS NULL"
                    ))
                    logger.info(
                        "Migrated: added adjusted_total_usd column "
                        "to equity_snapshots"
                    )
                if "settlement_adjustment_usd" not in cols:
                    sync_conn.execute(text(
                        "ALTER TABLE equity_snapshots "
                        "ADD COLUMN settlement_adjustment_usd "
                        "DECIMAL(20,2) NOT NULL DEFAULT 0"
                    ))
                    logger.info(
                        "Migrated: added settlement_adjustment_usd column "
                        "to equity_snapshots"
                    )

        await conn.run_sync(_check_and_migrate)

    async def close(self) -> None:
        """Close database connection"""
        await self.engine.dispose()

    # ==================== Bars ====================

    async def save_bar(self, bar: Bar) -> None:
        """Save a bar to database"""
        async with self.async_session() as session:
            bar_model = BarModel(
                symbol=bar.symbol,
                market=bar.market,
                timeframe=bar.timeframe,
                timestamp=bar.timestamp,
                open=bar.open,
                high=bar.high,
                low=bar.low,
                close=bar.close,
                volume=bar.volume,
            )
            session.add(bar_model)
            await session.commit()

    async def save_bars(self, bars: list[Bar]) -> None:
        """Save multiple bars to database"""
        async with self.async_session() as session:
            for bar in bars:
                bar_model = BarModel(
                    symbol=bar.symbol,
                    market=bar.market,
                    timeframe=bar.timeframe,
                    timestamp=bar.timestamp,
                    open=bar.open,
                    high=bar.high,
                    low=bar.low,
                    close=bar.close,
                    volume=bar.volume,
                )
                session.add(bar_model)
            await session.commit()

    async def get_bars(
        self,
        symbol: str,
        timeframe: str,
        start: datetime,
        end: datetime,
        market: Market = Market.KRX,
    ) -> list[Bar]:
        """Get bars from database"""
        async with self.async_session() as session:
            query = (
                select(BarModel)
                .where(
                    BarModel.symbol == symbol,
                    BarModel.market == market,
                    BarModel.timeframe == timeframe,
                    BarModel.timestamp >= start,
                    BarModel.timestamp <= end,
                )
                .order_by(BarModel.timestamp)
            )

            result = await session.execute(query)
            rows = result.scalars().all()

            return [
                Bar(
                    symbol=row.symbol,
                    market=row.market,
                    open=Decimal(str(row.open)),
                    high=Decimal(str(row.high)),
                    low=Decimal(str(row.low)),
                    close=Decimal(str(row.close)),
                    volume=row.volume,
                    timestamp=row.timestamp,
                    timeframe=row.timeframe,
                )
                for row in rows
            ]

    # ==================== Orders ====================

    async def save_order(self, order: Order) -> None:
        """Save or update an order"""
        async with self.async_session() as session:
            # Check if order exists
            query = select(OrderModel).where(OrderModel.order_id == order.order_id)
            result = await session.execute(query)
            existing = result.scalar_one_or_none()
            if (
                existing and order.created_at and existing.created_at
                and abs(order.created_at - existing.created_at) > timedelta(hours=12)
            ):
                # KIS numbers orders per day: another order had this number.
                # It keeps its row, under a name of its own.
                existing.order_id = f"{order.order_id}@{existing.created_at:%Y%m%d}"
                await session.flush()
                existing = None

            if existing:
                existing.status = order.status
                existing.filled_quantity = order.filled_quantity
                existing.filled_avg_price = order.filled_avg_price
                existing.updated_at = datetime.now()
            else:
                order_model = OrderModel(
                    order_id=order.order_id,
                    symbol=order.symbol,
                    market=order.market,
                    side=order.side,
                    quantity=order.quantity,
                    price=order.price,
                    status=order.status,
                    filled_quantity=order.filled_quantity,
                    filled_avg_price=order.filled_avg_price,
                    metadata_json=_metadata_json(order.metadata),
                    created_at=order.created_at,
                )
                session.add(order_model)

            await session.commit()

    async def get_order(self, order_id: str) -> Order | None:
        """Get order by ID"""
        async with self.async_session() as session:
            query = select(OrderModel).where(OrderModel.order_id == order_id)
            result = await session.execute(query)
            row = result.scalar_one_or_none()

            if not row:
                return None

            return Order(
                symbol=row.symbol,
                market=row.market,
                side=row.side,
                order_type=row.order_type if hasattr(row, "order_type") else None,
                quantity=row.quantity,
                price=Decimal(str(row.price)) if row.price else None,
                order_id=row.order_id,
                status=row.status,
                created_at=row.created_at,
                filled_quantity=row.filled_quantity,
                filled_avg_price=(
                    Decimal(str(row.filled_avg_price)) if row.filled_avg_price else None
                ),
            )

    async def get_open_orders(self) -> list[Order]:
        """Orders still SUBMITTED/PARTIAL_FILLED.

        Used at startup to re-reconcile orders that were open when a
        previous process exited (otherwise they stay SUBMITTED forever
        since KISBroker._orders is memory-only).
        """
        async with self.async_session() as session:
            query = select(OrderModel).where(
                OrderModel.status.in_(
                    [OrderStatus.SUBMITTED, OrderStatus.PARTIAL_FILLED]
                )
            )
            result = await session.execute(query)
            rows = result.scalars().all()

            return [
                Order(
                    symbol=row.symbol,
                    market=row.market,
                    side=row.side,
                    order_type=(
                        row.order_type
                        if hasattr(row, "order_type") else None
                    ),
                    quantity=row.quantity,
                    price=Decimal(str(row.price)) if row.price else None,
                    order_id=row.order_id,
                    status=row.status,
                    created_at=row.created_at,
                    filled_quantity=row.filled_quantity,
                    filled_avg_price=(
                        Decimal(str(row.filled_avg_price))
                        if row.filled_avg_price else None
                    ),
                    metadata=_metadata_dict(row.metadata_json),
                )
                for row in rows
            ]

    async def get_order_ids_since(self, since: datetime) -> list[str]:
        """The numbers of all orders placed since then, whatever became of
        them."""
        async with self.async_session() as session:
            rows = await session.execute(
                select(OrderModel.order_id).where(OrderModel.created_at >= since)
            )
            return [row[0] for row in rows if row[0]]

    # ==================== Fills ====================

    async def save_fill(self, fill: Fill) -> None:
        """Save a fill record"""
        async with self.async_session() as session:
            fill_model = FillModel(
                order_id=fill.order_id,
                symbol=fill.symbol,
                market=fill.market,
                side=fill.side,
                quantity=fill.quantity,
                price=fill.price,
                commission=fill.commission,
                pnl=fill.pnl,
                # MySQL refuses NaN, and with it the whole fill: a symbol
                # with less history than the RSI period has no RSI, but it
                # can still be stopped out
                rsi=(
                    fill.rsi if fill.rsi is not None and fill.rsi == fill.rsi
                    else None
                ),
                reason=fill.reason,
                timestamp=fill.timestamp,
            )
            session.add(fill_model)
            await session.commit()

    async def has_fill(self, fill: Fill) -> bool:
        """Whether this very fill is there already"""
        async with self.async_session() as session:
            found = await session.execute(
                select(FillModel.id).where(
                    FillModel.order_id == fill.order_id,
                    FillModel.symbol == fill.symbol,
                    FillModel.timestamp == fill.timestamp,
                ).limit(1)
            )
            return found.first() is not None

    async def get_fills_signature(self) -> tuple:
        """A cheap fingerprint of the fills table, different whenever a
        fill has been added, removed or corrected.

        Row count and newest id catch what the bot does (it only inserts).
        The sums catch a row edited by hand — a P&L fixed in SQL — and a
        newest row deleted and re-inserted under the same id (SQLite reuses
        it), which the first two alone could not see.
        """
        async with self.async_session() as session:
            row = (await session.execute(
                select(
                    func.count(FillModel.id), func.max(FillModel.id),
                    func.sum(FillModel.quantity), func.sum(FillModel.price),
                    func.sum(FillModel.pnl),
                )
            )).one()
            return (
                int(row[0] or 0), int(row[1] or 0),
                str(row[2] or 0), str(row[3] or 0), str(row[4] or 0),
            )

    async def get_all_fills(self) -> list[Fill]:
        """Get all fills for performance calculation"""
        async with self.async_session() as session:
            query = select(FillModel).order_by(FillModel.timestamp)
            result = await session.execute(query)
            rows = result.scalars().all()

            return [
                Fill(
                    order_id=row.order_id,
                    symbol=row.symbol,
                    market=row.market,
                    side=row.side,
                    quantity=row.quantity,
                    price=Decimal(str(row.price)),
                    commission=Decimal(str(row.commission)),
                    pnl=Decimal(str(row.pnl)) if row.pnl is not None else None,
                    rsi=float(row.rsi) if row.rsi is not None else None,
                    reason=row.reason,
                    timestamp=row.timestamp,
                )
                for row in rows
            ]

    async def get_fills(
        self,
        start: datetime,
        end: datetime,
        symbol: str | None = None,
    ) -> list[Fill]:
        """Get fills within date range"""
        async with self.async_session() as session:
            query = select(FillModel).where(
                FillModel.timestamp >= start,
                FillModel.timestamp <= end,
            )

            if symbol:
                query = query.where(FillModel.symbol == symbol)

            query = query.order_by(FillModel.timestamp)

            result = await session.execute(query)
            rows = result.scalars().all()

            return [
                Fill(
                    order_id=row.order_id,
                    symbol=row.symbol,
                    market=row.market,
                    side=row.side,
                    quantity=row.quantity,
                    price=Decimal(str(row.price)),
                    commission=Decimal(str(row.commission)),
                    pnl=Decimal(str(row.pnl)) if row.pnl is not None else None,
                    rsi=float(row.rsi) if row.rsi is not None else None,
                    reason=row.reason,
                    timestamp=row.timestamp,
                )
                for row in rows
            ]

    # ==================== Price/RSI ====================

    async def rescale_prices(self, symbol: str, ratio: float) -> int:
        """Divide a symbol's stored prices by ``ratio``: 4 after a 4:1 split,
        0.1 after a 1:10 merger. Its charts and today's change are drawn from
        these. The same call with 1 / ratio undoes it. Trades keep the prices
        they were made at. Returns the number of ticks changed."""
        if not ratio > 0:
            raise ValueError(f"ratio must be above zero, not {ratio}")
        by = Decimal(str(ratio))
        async with self.async_session() as session:
            ticks = await session.execute(
                update(PriceRSIModel).where(PriceRSIModel.symbol == symbol)
                .values(price=PriceRSIModel.price / by)
            )
            days = DailyCloseRSIModel
            await session.execute(
                update(days).where(days.symbol == symbol).values(
                    close=days.close / by, open=days.open / by,
                    high=days.high / by, low=days.low / by,
                )
            )
            await session.commit()
        return ticks.rowcount or 0

    async def save_price_rsi(
        self,
        symbol: str,
        market: Market,
        price: Decimal,
        rsi: float | None = None,
    ) -> None:
        """Save price and RSI data"""
        now = datetime.now()
        rsi_dec = Decimal(str(rsi)) if rsi is not None else None
        async with self.async_session() as session:
            record = PriceRSIModel(
                symbol=symbol,
                market=market,
                price=price,
                rsi=rsi_dec,
                timestamp=now,
            )
            session.add(record)
            # Fold today's candle as it forms. merge() is a SELECT plus an
            # INSERT-or-UPDATE on the (symbol, day) primary key — dialect
            # agnostic, unlike ON DUPLICATE KEY UPDATE, and negligible next
            # to the insert above. Every later tick overwrites the row, so
            # what survives the day is its last tick (see DailyCloseRSIModel).
            #
            # Ticks without an RSI are skipped rather than folded: a restart
            # mid-session leaves get_current_rsi() returning None until the
            # strategy is warm, and overwriting the day with a NULL rsi
            # would drop the whole day from the pages, which read only rows
            # that have one. The day keeps its last RSI-bearing tick, the
            # same rule the backfill applies.
            if rsi_dec is not None:
                await session.merge(
                    DailyCloseRSIModel(
                        symbol=symbol,
                        day=now.date(),
                        close=price,
                        rsi=rsi_dec,
                    )
                )
            await session.commit()

    async def get_price_rsi_history(
        self,
        symbol: str,
        limit: int = 200,
        before: datetime | None = None,
    ) -> list[dict]:
        """Get recent price/RSI history for a symbol.

        If ``before`` is given, returns records strictly older than that
        timestamp (used for cursor-based pagination when scrolling back).
        """
        async with self.async_session() as session:
            query = (
                select(PriceRSIModel)
                .where(PriceRSIModel.symbol == symbol)
            )
            if before is not None:
                query = query.where(PriceRSIModel.timestamp < before)
            query = (
                query.order_by(PriceRSIModel.timestamp.desc())
                .limit(limit)
            )

            result = await session.execute(query)
            rows = result.scalars().all()

            # Return in chronological order
            return [
                {
                    "symbol": row.symbol,
                    "market": row.market.value.upper() if row.market else None,
                    "price": float(row.price),
                    "rsi": float(row.rsi) if row.rsi is not None else None,
                    "timestamp": row.timestamp,
                }
                for row in reversed(rows)
            ]

    async def get_daily_ohlc_rsi(
        self, symbol: str, limit: int = 250,
    ) -> list[dict]:
        """Aggregate per-tick price/RSI history into daily OHLC candles.

        Each stored-local calendar day becomes one candle: open = first
        tick of the day, high/low = intraday extremes, close = the last
        tick, rsi = that last tick's RSI. Days without a closing RSI are
        skipped so price and RSI stay index-aligned (same rule as
        get_price_rsi_history). Returns the most recent ``limit`` days in
        chronological order.
        """
        from sqlalchemy import text

        # Open/close/RSI are index lookups on (symbol, timestamp) per day.
        # Joining the grouped rows back to price_rsi instead made SQLite
        # re-run the GROUP BY for every row (minutes on ~100k ticks), and
        # the scan is bounded to the window the limit can reach: ``limit``
        # trading days fit in well under twice as many calendar days.
        sql = text(
            """
            SELECT bar_day, open, high, low, close, rsi FROM (
                SELECT daily.d AS bar_day,
                       (SELECT o.price FROM price_rsi o
                         WHERE o.symbol = :symbol AND o.timestamp = daily.mn
                         LIMIT 1) AS open,
                       daily.hi AS high,
                       daily.lo AS low,
                       (SELECT c.price FROM price_rsi c
                         WHERE c.symbol = :symbol AND c.timestamp = daily.mx
                         LIMIT 1) AS close,
                       (SELECT c.rsi FROM price_rsi c
                         WHERE c.symbol = :symbol AND c.timestamp = daily.mx
                         LIMIT 1) AS rsi
                FROM (
                    SELECT date(timestamp) AS d,
                           MIN(timestamp)  AS mn,
                           MAX(timestamp)  AS mx,
                           MAX(price)      AS hi,
                           MIN(price)      AS lo
                    FROM price_rsi
                    WHERE symbol = :symbol AND timestamp >= :since
                    GROUP BY date(timestamp)
                ) daily
            ) bars
            WHERE rsi IS NOT NULL
            ORDER BY bar_day DESC
            LIMIT :limit
            """
        )
        since = datetime.now() - timedelta(days=limit * 2 + 7)

        async with self.async_session() as session:
            result = await session.execute(
                sql, {"symbol": symbol, "since": since, "limit": limit},
            )
            rows = result.mappings().all()

            # Days whose ticks retention already folded away
            folded = await session.execute(
                select(DailyCloseRSIModel)
                .where(
                    DailyCloseRSIModel.symbol == symbol,
                    DailyCloseRSIModel.day >= since.date(),
                    DailyCloseRSIModel.open.isnot(None),
                    DailyCloseRSIModel.rsi.isnot(None),
                )
            )
            folded_rows = folded.scalars().all()

        by_day: dict[str, dict] = {
            row.day.isoformat(): {
                "day": row.day.isoformat(),
                "open": float(row.open),
                "high": float(row.high),
                "low": float(row.low),
                "close": float(row.close),
                "rsi": float(row.rsi),
            }
            for row in folded_rows
        }
        # Raw ticks win for any day present in both
        for row in rows:
            day = row["bar_day"]
            day_str = (
                day.isoformat() if hasattr(day, "isoformat") else str(day)[:10]
            )
            by_day[day_str] = {
                "day": day_str,
                "open": float(row["open"]),
                "high": float(row["high"]),
                "low": float(row["low"]),
                "close": float(row["close"]),
                "rsi": float(row["rsi"]),
            }
        return [by_day[d] for d in sorted(by_day)][-limit:]

    async def get_daily_close_rsi(
        self, symbols: list[str], limit: int = 60,
    ) -> dict[str, list[dict]]:
        """Daily close/RSI for many symbols at once, newest ``limit`` days.

        The batched counterpart to get_daily_ohlc_rsi, reading the folded
        daily_close_rsi rows instead of re-folding raw ticks. Days whose
        last tick had no RSI are dropped, the same rule get_daily_ohlc_rsi
        applies, so close and rsi stay index-aligned.

        Returns {symbol: [{"day", "close", "rsi"}, ...]} in chronological
        order. Symbols with no rows are absent.
        """
        if not symbols:
            return {}

        # ``limit`` trading days fit in twice as many calendar days with
        # room for holidays. The table keeps every day ever folded, and
        # reading all of it as ORM objects (then throwing most away) made
        # the pages built on this take a third of a second.
        since = (datetime.now() - timedelta(days=max(limit * 2, 30))).date()
        d = DailyCloseRSIModel
        async with self.async_session() as session:
            result = await session.execute(
                select(
                    d.symbol, d.day,
                    type_coerce(d.close, Float), type_coerce(d.rsi, Float),
                )
                .where(
                    d.symbol.in_(symbols),
                    d.rsi.isnot(None),
                    d.day >= since,
                )
                .order_by(d.symbol, d.day)
            )
            rows = result.all()

        out: dict[str, list[dict]] = {}
        for symbol, day, close, rsi in rows:
            out.setdefault(symbol, []).append({
                "day": day.isoformat(),
                "close": float(close),
                "rsi": float(rsi),
            })
        return {sym: days[-limit:] for sym, days in out.items()}

    async def get_all_symbols_with_history(self) -> list[str]:
        """Get all symbols that have price/RSI history"""
        async with self.async_session() as session:
            from sqlalchemy import distinct
            query = select(distinct(PriceRSIModel.symbol))
            result = await session.execute(query)
            return [row[0] for row in result.all()]

    # ==================== Current Positions ====================

    async def update_current_position_state(
        self, symbol: str, fields: dict,
    ) -> bool:
        """Write a held symbol's ladder state the moment it changes.

        The per-tick sweep is what creates and removes rows; this only
        updates one that exists, so a fill's stage is on disk before the
        next tick (or a restart) rather than after it. Returns whether a
        row was there to update.
        """
        allowed = (
            "quantity", "buy_stage", "sell_stage", "tp_stage", "sl_stage",
            "last_buy_date", "last_sell_date",
        )
        values = {k: fields[k] for k in allowed if k in fields}
        if not values:
            return False
        async with self.async_session() as session:
            result = await session.execute(
                select(CurrentPositionModel).where(
                    CurrentPositionModel.symbol == str(symbol).upper(),
                )
            )
            rows = result.scalars().all()
            for row in rows:
                for key, value in values.items():
                    setattr(row, key, value)
            if rows:
                await session.commit()
            return bool(rows)

    async def replace_current_positions_for_market(
        self,
        market: Market | str,
        positions: list[dict],
    ) -> bool:
        """Replace current-position rows for a market when holding state changed."""
        market_enum = (
            market if isinstance(market, Market)
            else Market.from_string(str(market))
        )

        async with self.async_session() as session:
            incoming = [
                {
                    "symbol": str(position["symbol"]).upper(),
                    "quantity": int(position["quantity"]),
                    "avg_price": Decimal(str(position["avg_price"])),
                    "buy_stage": int(position.get("buy_stage", 0)),
                    "sell_stage": int(position.get("sell_stage", 0)),
                    "tp_stage": int(position.get("tp_stage", 0)),
                    "sl_stage": int(position.get("sl_stage", 0)),
                    "max_buy_stages": int(position.get("max_buy_stages", 3)),
                    "max_sell_stages": int(position.get("max_sell_stages", 3)),
                    "stage_cooldown_days": int(
                        position.get("stage_cooldown_days", 0)
                    ),
                    "last_buy_date": position.get("last_buy_date"),
                    "last_sell_date": position.get("last_sell_date"),
                    "stop_loss_pct": Decimal(str(
                        position.get("stop_loss_pct", -10.0),
                    )),
                }
                for position in positions
            ]
            incoming.sort(key=lambda item: item["symbol"])

            existing_result = await session.execute(
                select(CurrentPositionModel)
                .where(CurrentPositionModel.market == market_enum)
                .order_by(CurrentPositionModel.symbol)
            )
            existing = existing_result.scalars().all()

            def _state_tuple(item) -> tuple:
                if isinstance(item, dict):
                    return (
                        item["symbol"],
                        item["quantity"],
                        item["avg_price"],
                        item["buy_stage"],
                        item["sell_stage"],
                        item["tp_stage"],
                        item["sl_stage"],
                        item["max_buy_stages"],
                        item["max_sell_stages"],
                        item["stage_cooldown_days"],
                        item["last_buy_date"],
                        item["last_sell_date"],
                        item["stop_loss_pct"],
                    )
                return (
                    item.symbol,
                    item.quantity,
                    Decimal(str(item.avg_price)),
                    item.buy_stage,
                    item.sell_stage,
                    item.tp_stage,
                    item.sl_stage,
                    item.max_buy_stages,
                    item.max_sell_stages,
                    item.stage_cooldown_days,
                    item.last_buy_date,
                    item.last_sell_date,
                    Decimal(str(item.stop_loss_pct)),
                )

            if [_state_tuple(row) for row in existing] == [
                _state_tuple(row) for row in incoming
            ]:
                return False

            await session.execute(
                delete(CurrentPositionModel).where(
                    CurrentPositionModel.market == market_enum,
                )
            )

            now = datetime.now()
            for position in incoming:
                session.add(CurrentPositionModel(
                    symbol=position["symbol"],
                    market=market_enum,
                    quantity=position["quantity"],
                    avg_price=position["avg_price"],
                    buy_stage=position["buy_stage"],
                    sell_stage=position["sell_stage"],
                    tp_stage=position["tp_stage"],
                    sl_stage=position["sl_stage"],
                    max_buy_stages=position["max_buy_stages"],
                    max_sell_stages=position["max_sell_stages"],
                    stage_cooldown_days=position["stage_cooldown_days"],
                    last_buy_date=position["last_buy_date"],
                    last_sell_date=position["last_sell_date"],
                    stop_loss_pct=position["stop_loss_pct"],
                    updated_at=now,
                ))

            await session.commit()
            return True

    async def get_current_positions(
        self,
        market: Market | str | None = None,
    ) -> list[dict]:
        """Get current-position rows for dashboard rendering."""
        async with self.async_session() as session:
            query = select(CurrentPositionModel)
            if market is not None:
                market_enum = (
                    market if isinstance(market, Market)
                    else Market.from_string(str(market))
                )
                query = query.where(CurrentPositionModel.market == market_enum)
            query = query.order_by(
                CurrentPositionModel.market,
                CurrentPositionModel.symbol,
            )

            result = await session.execute(query)
            rows = result.scalars().all()

            positions = []
            for row in rows:
                latest_result = await session.execute(
                    select(PriceRSIModel)
                    .where(
                        PriceRSIModel.symbol == row.symbol,
                        PriceRSIModel.market == row.market,
                    )
                    .order_by(PriceRSIModel.timestamp.desc())
                    .limit(1)
                )
                latest = latest_result.scalar_one_or_none()

                avg_price = Decimal(str(row.avg_price))
                current_price = Decimal(str(latest.price)) if latest else avg_price
                pnl = (current_price - avg_price) * row.quantity
                pnl_pct = (
                    (current_price - avg_price) / avg_price * Decimal("100")
                    if avg_price else Decimal("0")
                )
                stop_loss_pct = Decimal(str(row.stop_loss_pct))
                stop_loss_distance = pnl_pct - stop_loss_pct

                positions.append({
                    "symbol": row.symbol,
                    "market": (
                        row.market.value.upper()
                        if isinstance(row.market, Market)
                        else str(row.market).upper()
                    ),
                    "quantity": row.quantity,
                    "avg_price": float(avg_price),
                    "current_price": float(current_price),
                    "pnl": float(pnl),
                    "pnl_pct": float(pnl_pct),
                    "rsi": (
                        float(latest.rsi)
                        if latest and latest.rsi is not None else None
                    ),
                    "buy_stage": row.buy_stage,
                    "tp_stage": row.tp_stage,
                    "sl_stage": row.sl_stage,
                    "sell_stage": row.sell_stage,
                    "max_buy_stages": row.max_buy_stages,
                    "max_sell_stages": row.max_sell_stages,
                    "stage_cooldown_days": row.stage_cooldown_days,
                    "last_buy_date": row.last_buy_date,
                    "last_sell_date": row.last_sell_date,
                    "stop_loss_pct": float(stop_loss_pct),
                    "stop_loss_distance": float(stop_loss_distance),
                    "updated_at": (
                        row.updated_at.isoformat()
                        if row.updated_at else None
                    ),
                    "price_updated_at": (
                        latest.timestamp.isoformat()
                        if latest and latest.timestamp else None
                    ),
                })
            return positions

    # ==================== Equity Snapshots ====================

    async def save_equity_snapshot(
        self,
        total_krw: Decimal,
        total_usd: Decimal,
        cash_krw: Decimal,
        cash_usd: Decimal,
        position_value_krw: Decimal,
        position_value_usd: Decimal,
        adjusted_total_usd: Decimal | None = None,
        settlement_adjustment_usd: Decimal = Decimal("0"),
    ) -> None:
        """Save equity snapshot"""
        async with self.async_session() as session:
            adjusted_total = (
                adjusted_total_usd if adjusted_total_usd is not None else total_usd
            )
            snapshot = EquitySnapshot(
                timestamp=datetime.now(),
                total_krw=total_krw,
                total_usd=total_usd,
                cash_krw=cash_krw,
                cash_usd=cash_usd,
                position_value_krw=position_value_krw,
                position_value_usd=position_value_usd,
                adjusted_total_usd=adjusted_total,
                settlement_adjustment_usd=settlement_adjustment_usd,
            )
            session.add(snapshot)
            await session.commit()

    def _thinned_equity_query(self, query, since: datetime, seconds: int):
        """``query`` restricted to the newest snapshot of each
        ``seconds``-long window since ``since``; None where the database's
        time functions are not known here (the caller thins in Python)."""
        e = EquitySnapshot
        dialect = self.engine.dialect.name
        if dialect == "sqlite":
            window = cast(func.strftime("%s", e.timestamp), Integer) // seconds
        elif dialect in ("mysql", "mariadb"):
            window = func.floor(func.unix_timestamp(e.timestamp) / seconds)
        else:
            return None
        newest = (
            select(func.max(e.id).label("id"))
            .where(e.timestamp >= since)
            .group_by(window)
            .subquery()
        )
        return query.join(newest, e.id == newest.c.id).order_by(e.timestamp)

    async def get_equity_history(
        self,
        days: int = 90,
        limit: int | None = None,
        before: datetime | None = None,
        slim: bool = False,
        thin_seconds: int | None = None,
    ) -> list[dict]:
        """Get equity history for the last N days.

        ``slim`` returns only what the return/drawdown maths reads
        (timestamp and the totals) — a third of the columns, for callers that
        walk the whole window.

        ``thin_seconds`` (slim only) keeps the last snapshot of each window
        of that many seconds. The table holds stretches written every minute
        or so; a 90-day curve does not need them, and holding all of them in
        the web's cache cost a few hundred megabytes.

        With ``limit`` set, switches to cursor pagination instead (same
        convention as ``get_price_rsi_history``): newest ``limit`` rows
        strictly older than ``before``, returned in chronological order.
        Used by the 분봉 equity chart to lazy-load instead of pulling the
        full window on every request.
        """
        # Columns, not ORM entities: this reads tens of thousands of rows for
        # the performance page, and building an object per row (identity map,
        # attribute state) was most of the time spent.
        e = EquitySnapshot
        if slim:
            async with self.async_session() as session:
                # type_coerce, not cast: the SQL is unchanged, the driver's
                # value just skips the Decimal the Numeric type would build
                # for each of several hundred thousand cells
                query = select(
                    e.timestamp,
                    type_coerce(e.total_krw, Float),
                    type_coerce(e.total_usd, Float),
                    type_coerce(e.adjusted_total_usd, Float),
                )
                rows = None
                if limit is not None:
                    if before is not None:
                        query = query.where(e.timestamp < before)
                    query = query.order_by(e.timestamp.desc()).limit(limit)
                else:
                    since = datetime.now() - timedelta(days=days)
                    if thin_seconds:
                        # Let the database pick each window's last row, so
                        # the dense stretches never leave it. Reading every
                        # row and thinning here was most of a cold load.
                        thinned = self._thinned_equity_query(query, since, thin_seconds)
                        if thinned is not None:
                            try:
                                rows = (await session.execute(thinned)).all()
                            except DBAPIError as exc:
                                logger.warning(
                                    f"Thinned equity query failed, reading "
                                    f"every row instead: {exc}"
                                )
                                await session.rollback()
                    query = query.where(e.timestamp >= since).order_by(e.timestamp)
                if rows is None:
                    rows = (await session.execute(query)).all()
                if limit is not None:
                    rows.reverse()
                if thin_seconds:
                    rows = _last_per_window(rows, thin_seconds)
                return [
                    {
                        "timestamp": ts.isoformat(),
                        "total_krw": float(total_krw),
                        "total_usd": float(total_usd),
                        "adjusted_total_usd": float(
                            adjusted if adjusted is not None else total_usd
                        ),
                    }
                    for ts, total_krw, total_usd, adjusted in rows
                ]

        async with self.async_session() as session:
            query = select(
                e.timestamp, e.total_krw, e.total_usd, e.cash_krw, e.cash_usd,
                e.position_value_krw, e.position_value_usd,
                e.adjusted_total_usd, e.settlement_adjustment_usd,
            )
            if limit is not None:
                if before is not None:
                    query = query.where(e.timestamp < before)
                query = query.order_by(e.timestamp.desc()).limit(limit)
            else:
                from_date = datetime.now() - timedelta(days=days)
                query = (
                    query.where(e.timestamp >= from_date)
                    .order_by(e.timestamp)
                )

            rows = (await session.execute(query)).all()
            if limit is not None:
                rows.reverse()

            return [
                {
                    "timestamp": ts.isoformat(),
                    "total_krw": float(total_krw),
                    "total_usd": float(total_usd),
                    "cash_krw": float(cash_krw),
                    "cash_usd": float(cash_usd),
                    "position_value_krw": float(pos_krw),
                    "position_value_usd": float(pos_usd),
                    "adjusted_total_usd": float(
                        adjusted if adjusted is not None else total_usd
                    ),
                    "settlement_adjustment_usd": float(settlement or 0),
                }
                for (
                    ts, total_krw, total_usd, cash_krw, cash_usd,
                    pos_krw, pos_usd, adjusted, settlement,
                ) in rows
            ]

    async def save_cash_flow(
        self,
        amount_usd: Decimal,
        flow_type: str = "adjustment",
        timestamp: datetime | None = None,
    ) -> None:
        """Save a cash flow event (principal registration or deposit/withdrawal)"""
        async with self.async_session() as session:
            flow = CashFlow(
                timestamp=timestamp or datetime.now(),
                amount_usd=amount_usd,
                flow_type=flow_type,
            )
            session.add(flow)
            await session.commit()

    async def get_cash_flows(self) -> list[dict]:
        """Get all cash flow events in chronological order"""
        async with self.async_session() as session:
            query = select(CashFlow).order_by(CashFlow.timestamp, CashFlow.id)
            result = await session.execute(query)
            rows = result.scalars().all()

            return [
                {
                    "id": row.id,
                    "timestamp": row.timestamp.isoformat(),
                    "amount_usd": float(row.amount_usd),
                    "flow_type": row.flow_type,
                }
                for row in rows
            ]

    async def delete_last_cash_flow(self) -> dict | None:
        """Remove the entry recorded last (not the one dated last) and
        return it; None when the ledger is empty."""
        async with self.async_session() as session:
            query = select(CashFlow).order_by(CashFlow.id.desc()).limit(1)
            row = (await session.execute(query)).scalar_one_or_none()
            if row is None:
                return None
            removed = {
                "id": row.id,
                "timestamp": row.timestamp.isoformat(),
                "amount_usd": float(row.amount_usd),
                "flow_type": row.flow_type,
            }
            await session.delete(row)
            await session.commit()
            return removed

    # ==================== Strategy Params ====================

    async def get_strategy_params(
        self, strategy_name: str,
    ) -> dict | None:
        """Get strategy params from DB (JSON parsed)"""
        import json
        async with self.async_session() as session:
            query = select(StrategyParams).where(
                StrategyParams.strategy_name == strategy_name,
            )
            result = await session.execute(query)
            row = result.scalar_one_or_none()
            if not row:
                return None
            return json.loads(row.params_json)

    async def get_all_strategy_params(self) -> list[dict]:
        """Get all strategy params"""
        import json
        async with self.async_session() as session:
            query = select(StrategyParams).order_by(
                StrategyParams.strategy_name,
            )
            result = await session.execute(query)
            rows = result.scalars().all()
            return [
                {
                    "strategy_name": row.strategy_name,
                    "params": json.loads(row.params_json),
                    "updated_at": f"{row.updated_at:%Y-%m-%d %H:%M}" if row.updated_at else None,
                }
                for row in rows
            ]

    async def save_strategy_params(
        self, strategy_name: str, params: dict,
    ) -> None:
        """Save or update strategy params"""
        import json
        async with self.async_session() as session:
            query = select(StrategyParams).where(
                StrategyParams.strategy_name == strategy_name,
            )
            result = await session.execute(query)
            existing = result.scalar_one_or_none()

            params_json = json.dumps(params)

            if existing:
                existing.params_json = params_json
                existing.updated_at = datetime.now()
            else:
                record = StrategyParams(
                    strategy_name=strategy_name,
                    params_json=params_json,
                )
                session.add(record)

            await session.commit()

    async def seed_strategy_params(
        self, strategies_config: list,
    ) -> int:
        """Seed strategy params from YAML config"""
        count = 0
        for strategy in strategies_config:
            if not strategy.get("enabled"):
                continue
            name = strategy["name"]
            if not (params := strategy.get("params", {})):
                continue

            existing = await self.get_strategy_params(name)
            if existing is None:
                await self.save_strategy_params(name, params)
                count += 1
        return count

    # ==================== Bot State ====================

    async def get_bot_state(self, key: str) -> str | None:
        """Get a bot state value by key"""
        async with self.async_session() as session:
            query = select(BotStateModel).where(BotStateModel.key == key)
            result = await session.execute(query)
            row = result.scalar_one_or_none()
            return row.value if row else None

    async def set_bot_state(self, key: str, value: str) -> None:
        """Set a bot state value"""
        async with self.async_session() as session:
            query = select(BotStateModel).where(BotStateModel.key == key)
            result = await session.execute(query)
            existing = result.scalar_one_or_none()

            if existing:
                existing.value = value
                existing.updated_at = datetime.now()
            else:
                record = BotStateModel(key=key, value=value)
                session.add(record)

            await session.commit()

    async def delete_bot_state(self, key: str) -> None:
        """Delete a bot state value"""
        async with self.async_session() as session:
            query = select(BotStateModel).where(BotStateModel.key == key)
            result = await session.execute(query)
            record = result.scalar_one_or_none()
            if record:
                await session.delete(record)
                await session.commit()

    # ==================== Strategy Config ====================

    async def get_all_strategy_configs(self) -> list[dict]:
        """Get all strategy configurations"""
        import json
        async with self.async_session() as session:
            query = select(StrategyConfigModel).order_by(
                StrategyConfigModel.name,
            )
            result = await session.execute(query)
            rows = result.scalars().all()
            return [
                {
                    "id": row.id,
                    "name": row.name,
                    "class_path": row.class_path,
                    "market": row.market,
                    "enabled": bool(row.enabled),
                    "symbols": json.loads(row.symbols_json),
                    "params": json.loads(row.params_json),
                    "created_at": f"{row.created_at:%Y-%m-%d %H:%M}" if row.created_at else None,
                    "updated_at": f"{row.updated_at:%Y-%m-%d %H:%M}" if row.updated_at else None,
                }
                for row in rows
            ]

    async def get_strategy_config(
        self, name: str,
    ) -> dict | None:
        """Get a single strategy config by name"""
        import json
        async with self.async_session() as session:
            query = select(StrategyConfigModel).where(
                StrategyConfigModel.name == name,
            )
            result = await session.execute(query)
            row = result.scalar_one_or_none()
            if not row:
                return None
            return {
                "id": row.id,
                "name": row.name,
                "class_path": row.class_path,
                "market": row.market,
                "enabled": bool(row.enabled),
                "symbols": json.loads(row.symbols_json),
                "params": json.loads(row.params_json),
            }

    async def get_strategy_config_by_id(
        self, config_id: int,
    ) -> dict | None:
        """Get a single strategy config by id"""
        import json
        async with self.async_session() as session:
            query = select(StrategyConfigModel).where(
                StrategyConfigModel.id == config_id,
            )
            result = await session.execute(query)
            row = result.scalar_one_or_none()
            if not row:
                return None
            return {
                "id": row.id,
                "name": row.name,
                "class_path": row.class_path,
                "market": row.market,
                "enabled": bool(row.enabled),
                "symbols": json.loads(row.symbols_json),
                "params": json.loads(row.params_json),
            }

    async def create_strategy_config(
        self,
        name: str,
        class_path: str,
        market: str,
        symbols: list,
        params: dict,
        enabled: bool = True,
    ) -> dict:
        """Create a new strategy config"""
        import json
        async with self.async_session() as session:
            record = StrategyConfigModel(
                name=name,
                class_path=class_path,
                market=market.lower(),
                enabled=1 if enabled else 0,
                symbols_json=json.dumps(symbols),
                params_json=json.dumps(params),
            )
            session.add(record)
            await session.commit()
            await session.refresh(record)
            return {
                "id": record.id,
                "name": record.name,
                "class_path": record.class_path,
                "market": record.market,
                "enabled": bool(record.enabled),
                "symbols": symbols,
                "params": params,
            }

    async def update_strategy_config(
        self,
        name: str,
        **kwargs,
    ) -> dict | None:
        """Update a strategy config. Pass only fields to update."""
        import json
        async with self.async_session() as session:
            query = select(StrategyConfigModel).where(
                StrategyConfigModel.name == name,
            )
            result = await session.execute(query)
            record = result.scalar_one_or_none()
            if not record:
                return None

            if "new_name" in kwargs:
                record.name = kwargs["new_name"]
            if "class_path" in kwargs:
                record.class_path = kwargs["class_path"]
            if "market" in kwargs:
                record.market = kwargs["market"].lower()
            if "enabled" in kwargs:
                record.enabled = (
                    1 if kwargs["enabled"] else 0
                )
            if "symbols" in kwargs:
                record.symbols_json = json.dumps(
                    kwargs["symbols"],
                )
            if "params" in kwargs:
                record.params_json = json.dumps(
                    kwargs["params"],
                )

            record.updated_at = datetime.now()
            await session.commit()
            return {
                "id": record.id,
                "name": record.name,
                "class_path": record.class_path,
                "market": record.market,
                "enabled": bool(record.enabled),
                "symbols": json.loads(record.symbols_json),
                "params": json.loads(record.params_json),
            }

    async def delete_strategy_config(
        self, name: str,
    ) -> bool:
        """Delete a strategy config. Returns True if deleted."""
        async with self.async_session() as session:
            query = select(StrategyConfigModel).where(
                StrategyConfigModel.name == name,
            )
            result = await session.execute(query)
            record = result.scalar_one_or_none()
            if not record:
                return False
            await session.delete(record)
            await session.commit()
            return True
