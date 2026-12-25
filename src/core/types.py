from enum import Enum, auto
from dataclasses import dataclass, field
from datetime import datetime
from decimal import Decimal


class Market(Enum):
    """Trading market"""
    KRX = "krx"
    NYSE = "nyse"
    NASDAQ = "nasdaq"
    AMEX = "amex"

    @classmethod
    def from_string(cls, value: str) -> "Market":
        """Convert string to Market enum (case-insensitive)"""
        try:
            return cls(value.lower())
        except ValueError:
            raise ValueError(f"Unknown market: {value}. Valid: {[m.value for m in cls]}")


class OrderSide(Enum):
    BUY = "buy"
    SELL = "sell"


class OrderType(Enum):
    MARKET = "market"
    LIMIT = "limit"


class OrderStatus(Enum):
    PENDING = "pending"
    SUBMITTED = "submitted"
    PARTIAL_FILLED = "partial_filled"
    FILLED = "filled"
    CANCELLED = "cancelled"
    REJECTED = "rejected"


class SignalType(Enum):
    ENTRY_LONG = auto()
    EXIT_LONG = auto()
    HOLD = auto()


@dataclass
class Quote:
    """Real-time quote data"""
    symbol: str
    market: Market
    bid_price: Decimal
    ask_price: Decimal
    bid_size: int
    ask_size: int
    last_price: Decimal
    last_size: int
    timestamp: datetime


@dataclass
class Bar:
    """OHLCV bar data"""
    symbol: str
    market: Market
    open: Decimal
    high: Decimal
    low: Decimal
    close: Decimal
    volume: int
    timestamp: datetime
    timeframe: str  # "1m", "5m", "1h", "1d"


@dataclass
class Order:
    """Order information"""
    symbol: str
    market: Market
    side: OrderSide
    order_type: OrderType
    quantity: int
    price: Decimal | None = None
    order_id: str | None = None
    status: OrderStatus = OrderStatus.PENDING
    created_at: datetime = field(default_factory=datetime.now)
    filled_quantity: int = 0
    filled_avg_price: Decimal | None = None
    # Originating signal metadata (rsi/reason/stage/...). Rides the same
    # Order object through the broker so fills can advance stage counters.
    metadata: dict = field(default_factory=dict)
    # Left over from before a restart, and the broker could not say how much
    # of it had filled when the positions were read (see StrategyEngine)
    baseline_unknown: bool = False


@dataclass
class Position:
    """Position information"""
    symbol: str
    market: Market
    quantity: int
    avg_entry_price: Decimal
    current_price: Decimal
    unrealized_pnl: Decimal
    realized_pnl: Decimal = field(default_factory=lambda: Decimal("0"))


@dataclass
class Signal:
    """Trading signal"""
    signal_type: SignalType
    symbol: str
    market: Market
    strength: float  # 0.0 ~ 1.0
    target_price: Decimal | None = None
    stop_loss: Decimal | None = None
    metadata: dict = field(default_factory=dict)
    timestamp: datetime = field(default_factory=datetime.now)


@dataclass
class Fill:
    """Fill information"""
    order_id: str
    symbol: str
    market: Market
    side: OrderSide
    quantity: int
    price: Decimal
    commission: Decimal
    timestamp: datetime
    pnl: Decimal | None = None
    rsi: float | None = None
    # Originating signal metadata, propagated from the Order so the
    # strategy can advance stage counters on the actual fill.
    metadata: dict = field(default_factory=dict)
    # Originating signal reason (avg_down_stage_N / staged_sell_N /
    # stop_loss), persisted so trade-log labels survive a restart.
    reason: str | None = None
    # Did the originating order reach the quantity it was submitted for?
    # Money moves on every fill, but a ladder rung is only spent once the
    # order that claimed it is done — otherwise one partial fill retires a
    # rung that never sold its share. Defaults True so fills reconstructed
    # from the DB or built in tests keep the old behaviour.
    complete: bool = True
    # Did it reach at least half of that quantity?
    mostly: bool = False


def realized_pct(pnl, price, quantity) -> float | None:
    """A sale's realized P&L as a percent of what the shares had cost.

    Fill rows keep the sale price and the P&L, not the cost; the two give it
    back. Dividing by the proceeds instead showed a 20% loss as -25%.
    """
    if pnl is None or not price or not quantity:
        return None
    cost = float(price) * quantity - float(pnl)
    return round(float(pnl) / cost * 100, 2) if cost > 0 else None


def trade_action(side: str, reason: str | None) -> str:
    """Map an order side + signal reason to a dashboard trade-log action.

    Single source for the buy / sell / partial_sell / stop_loss /
    take_profit labels used by both the live submit path and the DB-reload
    path, so they agree.
    """
    if side == "buy":
        return "buy"
    r = reason or ""
    if r == "stop_loss":
        return "stop_loss"
    if r == "take_profit":
        return "take_profit"
    if "staged_sell" in r:
        return "partial_sell"
    return "sell"
