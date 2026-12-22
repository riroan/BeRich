from sqlalchemy import (
    Column, Integer, String, Date, DateTime, Numeric, Text,
    Enum as SQLEnum, Index,
)
from sqlalchemy.orm import declarative_base
from datetime import datetime

from src.core.types import Market, OrderSide, OrderStatus

Base = declarative_base()


class BarModel(Base):
    """OHLCV bar data table"""

    __tablename__ = "bars"

    id = Column(Integer, primary_key=True)
    symbol = Column(String(20), nullable=False)
    market = Column(SQLEnum(Market), nullable=False)
    timeframe = Column(String(10), nullable=False)
    timestamp = Column(DateTime, nullable=False)
    open = Column(Numeric(20, 8), nullable=False)
    high = Column(Numeric(20, 8), nullable=False)
    low = Column(Numeric(20, 8), nullable=False)
    close = Column(Numeric(20, 8), nullable=False)
    volume = Column(Integer, nullable=False)

    __table_args__ = (
        Index("idx_bars_symbol_timeframe_timestamp", "symbol", "timeframe", "timestamp"),
    )


class OrderModel(Base):
    """Order history table"""

    __tablename__ = "orders"

    id = Column(Integer, primary_key=True)
    order_id = Column(String(50), unique=True, nullable=False)
    symbol = Column(String(20), nullable=False)
    market = Column(SQLEnum(Market), nullable=False)
    side = Column(SQLEnum(OrderSide), nullable=False)
    quantity = Column(Integer, nullable=False)
    price = Column(Numeric(20, 8))
    status = Column(SQLEnum(OrderStatus), nullable=False)
    filled_quantity = Column(Integer, default=0)
    filled_avg_price = Column(Numeric(20, 8))
    # The originating signal's metadata (reason, ladder stage, cost basis).
    # An order still open across a restart needs it back: without the stage
    # its fill cannot advance the ladder, and the same rung fires again.
    metadata_json = Column(Text)
    created_at = Column(DateTime, default=datetime.now)
    updated_at = Column(DateTime, default=datetime.now, onupdate=datetime.now)


class FillModel(Base):
    """Fill history table"""

    __tablename__ = "fills"

    id = Column(Integer, primary_key=True)
    order_id = Column(String(50), nullable=False)
    symbol = Column(String(20), nullable=False)
    market = Column(SQLEnum(Market), nullable=False)
    side = Column(SQLEnum(OrderSide), nullable=False)
    quantity = Column(Integer, nullable=False)
    price = Column(Numeric(20, 8), nullable=False)
    commission = Column(Numeric(20, 8), nullable=False)
    pnl = Column(Numeric(20, 8))
    rsi = Column(Numeric(10, 4))
    # Originating signal reason (avg_down_stage_N / staged_sell_N / stop_loss)
    # so partial_sell / stop_loss labels survive a restart (load_fills).
    reason = Column(String(40))
    timestamp = Column(DateTime, nullable=False)


class PositionSnapshot(Base):
    """Daily position snapshot table"""

    __tablename__ = "position_snapshots"

    id = Column(Integer, primary_key=True)
    date = Column(DateTime, nullable=False)
    symbol = Column(String(20), nullable=False)
    market = Column(SQLEnum(Market), nullable=False)
    quantity = Column(Integer, nullable=False)
    avg_price = Column(Numeric(20, 8), nullable=False)
    market_value = Column(Numeric(20, 8), nullable=False)
    unrealized_pnl = Column(Numeric(20, 8), nullable=False)


class CurrentPositionModel(Base):
    """Current broker position state used by the dashboard"""

    __tablename__ = "current_positions"

    id = Column(Integer, primary_key=True)
    symbol = Column(String(20), nullable=False)
    market = Column(SQLEnum(Market), nullable=False)
    quantity = Column(Integer, nullable=False)
    avg_price = Column(Numeric(20, 8), nullable=False)
    buy_stage = Column(Integer, nullable=False, default=0)
    sell_stage = Column(Integer, nullable=False, default=0)
    # PnL ladders. Persisted for the same reason as buy/sell stages: a
    # restart that forgets them re-fires the same level at the same PnL.
    tp_stage = Column(Integer, nullable=False, default=0)
    sl_stage = Column(Integer, nullable=False, default=0)
    max_buy_stages = Column(Integer, nullable=False, default=3)
    max_sell_stages = Column(Integer, nullable=False, default=3)
    stage_cooldown_days = Column(Integer, nullable=False, default=0)
    last_buy_date = Column(String(20))
    last_sell_date = Column(String(20))
    stop_loss_pct = Column(Numeric(10, 4), nullable=False, default=-10.0)
    updated_at = Column(DateTime, default=datetime.now, onupdate=datetime.now)

    __table_args__ = (
        Index(
            "idx_current_positions_market_symbol",
            "market",
            "symbol",
            unique=True,
        ),
    )


class PriceRSIModel(Base):
    """Price and RSI history table"""

    __tablename__ = "price_rsi"

    id = Column(Integer, primary_key=True)
    symbol = Column(String(20), nullable=False)
    market = Column(SQLEnum(Market), nullable=False)
    price = Column(Numeric(20, 8), nullable=False)
    rsi = Column(Numeric(10, 4))
    timestamp = Column(DateTime, nullable=False)

    __table_args__ = (
        Index("idx_price_rsi_symbol_timestamp", "symbol", "timestamp"),
    )


class DailyCloseRSIModel(Base):
    """That day's last tick, one row per symbol per day.

    price_rsi stores ~1,000 ticks per symbol per day. Folding those into
    daily points at render time cost 16s on the RSI-trend page and grew
    with the table — and `date(timestamp)` keeps the grouping off the
    index, so no amount of query tuning got it under ~6s. Every day but
    today is immutable, so the tick path writes the fold once here and the
    pages read it back already folded.
    """

    __tablename__ = "daily_close_rsi"

    symbol = Column(String(20), primary_key=True)
    day = Column(Date, primary_key=True)
    close = Column(Numeric(20, 8), nullable=False)
    rsi = Column(Numeric(10, 4))
    # Filled when retention folds the day's ticks away (src/data/retention),
    # so the daily candle chart keeps the day once its raw ticks are gone.
    # NULL for days whose ticks are still in price_rsi.
    open = Column(Numeric(20, 8))
    high = Column(Numeric(20, 8))
    low = Column(Numeric(20, 8))
    updated_at = Column(DateTime, default=datetime.now, onupdate=datetime.now)


class EquitySnapshot(Base):
    """Daily equity/portfolio value snapshot"""

    __tablename__ = "equity_snapshots"

    id = Column(Integer, primary_key=True)
    timestamp = Column(DateTime, nullable=False)
    total_krw = Column(Numeric(20, 2), nullable=False)  # KRW total value
    total_usd = Column(Numeric(20, 2), nullable=False)  # USD total value
    cash_krw = Column(Numeric(20, 2), nullable=False)
    cash_usd = Column(Numeric(20, 2), nullable=False)
    position_value_krw = Column(Numeric(20, 2), nullable=False)
    position_value_usd = Column(Numeric(20, 2), nullable=False)
    adjusted_total_usd = Column(Numeric(20, 2))
    settlement_adjustment_usd = Column(Numeric(20, 2), nullable=False, default=0)

    __table_args__ = (
        Index("idx_equity_timestamp", "timestamp"),
    )



class CashFlow(Base):
    """External cash flow ledger (principal registration + deposits/withdrawals).

    flow_type 'initial' records the starting principal (already reflected in
    equity history, so excluded from return adjustment); 'adjustment' records
    subsequent deposits (+) / withdrawals (-) in USD terms.
    """

    __tablename__ = "cash_flows"

    id = Column(Integer, primary_key=True)
    timestamp = Column(DateTime, nullable=False)
    amount_usd = Column(Numeric(20, 2), nullable=False)
    flow_type = Column(String(20), nullable=False, default="adjustment")

    __table_args__ = (
        Index("idx_cash_flows_timestamp", "timestamp"),
    )


class StrategyParams(Base):
    """Strategy parameters (overrides YAML defaults)"""

    __tablename__ = "strategy_params"

    id = Column(Integer, primary_key=True)
    strategy_name = Column(String(100), unique=True, nullable=False)
    params_json = Column(Text, nullable=False)  # JSON string
    updated_at = Column(DateTime, default=datetime.now, onupdate=datetime.now)


class StrategyConfigModel(Base):
    """Unified strategy configuration (replaces WatchedSymbol + StrategyParams)"""

    __tablename__ = "strategy_configs"

    id = Column(Integer, primary_key=True)
    name = Column(String(100), unique=True, nullable=False)
    class_path = Column(String(200), nullable=False)
    market = Column(String(20), nullable=False)
    enabled = Column(Integer, default=1)
    symbols_json = Column(Text, nullable=False)
    params_json = Column(Text, nullable=False)
    created_at = Column(DateTime, default=datetime.now)
    updated_at = Column(DateTime, default=datetime.now, onupdate=datetime.now)


class BotStateModel(Base):
    """Bot persistent state (warmup time, etc.)"""

    __tablename__ = "bot_state"

    id = Column(Integer, primary_key=True)
    key = Column(String(100), unique=True, nullable=False)
    value = Column(Text, nullable=False)
    updated_at = Column(DateTime, default=datetime.now, onupdate=datetime.now)
