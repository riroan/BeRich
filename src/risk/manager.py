from decimal import Decimal
from datetime import date, datetime, timedelta
from zoneinfo import ZoneInfo
import logging

from src.core.types import Order, Position, OrderSide
from .limits import RiskLimits

logger = logging.getLogger(__name__)


_NEW_YORK = ZoneInfo("America/New_York")


def trading_day(now: datetime | None = None) -> date:
    """The US trading day a moment belongs to.

    It starts at 20:00 New York time the evening before, when after-hours
    trading ends and Korea's 주간거래 for the next day follows. The daily
    limits used to start over at Korean midnight: in the middle of the
    regular session, handing a losing day a second loss budget.
    """
    now = now.astimezone(_NEW_YORK) if now else datetime.now(_NEW_YORK)
    return (now + timedelta(hours=4)).date()


class RiskManager:
    """Risk management system"""

    def __init__(self, limits: RiskLimits, account_value: Decimal):
        self.limits = limits
        self.account_value = account_value
        self.available_cash = account_value  # 현금 잔고 (초기값은 계좌 가치)

        # State tracking
        self._positions: dict[str, Position] = {}
        self._daily_pnl: Decimal = Decimal("0")
        self._daily_trades: int = 0
        self._last_reset_date: date = trading_day()

    def update_account_value(self, value: Decimal) -> None:
        """Update account value"""
        self.account_value = value

    def update_available_cash(self, cash: Decimal) -> None:
        """Update available cash"""
        self.available_cash = cash

    def update_positions(
        self, positions: list[Position], asked_at: datetime | None = None,
    ) -> None:
        """Update position state. ``asked_at``: when the broker was asked."""
        self._positions = {p.symbol: p for p in positions}
        self.positions_asked_at = asked_at

    def _pct(self, fraction: float) -> Decimal:
        """Absolute limit = current equity × fraction.

        Equity ≤ 0 (unknown balance) ⇒ 0 ⇒ every priced order is
        rejected. Fail-safe: never trade on unknown equity.
        """
        equity = self.account_value if self.account_value > 0 else Decimal("0")
        return equity * Decimal(str(fraction))

    def validate_order(self, order: Order) -> tuple[bool, str | None]:
        """Validate order against risk limits"""
        self._check_daily_reset()

        # Every limit below caps new risk. The bot never sells short, so a
        # sell only shrinks a held position and always passes — otherwise
        # the daily-loss limit would block stop-losses on exactly the day
        # they matter, and the exposure check (which adds the order's value
        # to exposure) would reject sells that reduce it.
        if order.side == OrderSide.SELL:
            return True, None

        # 1. Daily loss limit (fraction of equity)
        max_daily_loss = self._pct(self.limits.max_daily_loss_pct)
        if self._daily_pnl < -max_daily_loss:
            return False, (
                f"Daily loss limit exceeded: {self._daily_pnl} "
                f"(limit -{max_daily_loss})"
            )

        # 2. Daily trade count
        if self._daily_trades >= self.limits.max_daily_trades:
            return False, f"Daily trade limit exceeded: {self._daily_trades}"

        # 3. Position value limit (fraction of equity, per symbol): what is
        # already held counts, or ten orders of 20% each all pass
        held = self._positions.get(order.symbol)
        if order.price:
            order_value = order.quantity * order.price
            position_value = order_value + self._held_value(held)
            max_position_value = self._pct(self.limits.max_position_pct)
            if position_value > max_position_value:
                return False, (
                    f"Position value too large: {position_value} "
                    f"(limit {max_position_value})"
                )

            # 4. Total exposure limit (fraction of equity)
            total_exposure = sum(map(self._held_value, self._positions.values()))
            max_total_exposure = self._pct(self.limits.max_total_exposure_pct)
            if total_exposure + order_value > max_total_exposure:
                return False, "Total exposure limit exceeded"

        # 5. Position quantity limit
        new_quantity = order.quantity + (held.quantity if held else 0)
        if new_quantity > self.limits.max_position_quantity:
            return False, "Single position quantity limit exceeded"

        return True, None

    @staticmethod
    def _held_value(position: Position | None) -> Decimal:
        if position is None:
            return Decimal("0")
        return abs(position.quantity * position.current_price)

    def max_buy_quantity(
        self, symbol: str, price: Decimal, pending: Decimal = Decimal("0"),
    ) -> int:
        """The most shares of ``symbol`` a buy may add at ``price`` before
        validate_order would refuse it: what is left of the per-stock and
        total shares of equity, and of the share count limit.

        ``pending`` is the value of buys that are sent but not among the
        positions yet; the total has to have room for them as well."""
        if not price or price <= 0:
            return 0
        held = self._positions.get(symbol)
        total = sum(map(self._held_value, self._positions.values()), Decimal("0"))
        room = min(
            self._pct(self.limits.max_position_pct) - self._held_value(held),
            self._pct(self.limits.max_total_exposure_pct) - total - pending,
        )
        by_count = self.limits.max_position_quantity - (held.quantity if held else 0)
        return max(0, min(int(room / Decimal(str(price))), by_count))

    def calculate_position_size(
        self,
        symbol: str,
        price: Decimal,
        signal_strength: float,
    ) -> int:
        """Calculate position size based on available cash

        매수금액 = 현금잔고 × signal_strength
        매수수량 = 매수금액 / 주가
        """
        if price <= 0:
            return 0

        # 현금 잔고 기준으로 매수 금액 계산
        buy_amount = self.available_cash * Decimal(str(signal_strength))

        # 매수 수량 계산
        quantity = int(buy_amount / price)

        # Apply limits
        quantity = min(quantity, self.limits.max_position_quantity)

        # Check position value limit (fraction of equity)
        max_position_value = self._pct(self.limits.max_position_pct)
        position_value = quantity * price
        if position_value > max_position_value:
            quantity = int(max_position_value / price)

        return max(0, quantity)

    def record_trade(self, pnl: Decimal) -> None:
        """Record a completed trade"""
        self._check_daily_reset()
        self._daily_pnl += pnl
        self._daily_trades += 1

    def _check_daily_reset(self) -> None:
        """Reset daily counters when a new US trading day begins"""
        today = trading_day()
        if today != self._last_reset_date:
            logger.info(f"Daily reset: PnL={self._daily_pnl}, Trades={self._daily_trades}")
            self._daily_pnl = Decimal("0")
            self._daily_trades = 0
            self._last_reset_date = today

    def export_day(self) -> dict:
        """The day's counters, to be kept across a restart."""
        self._check_daily_reset()
        return {
            "day": self._last_reset_date.isoformat(),
            "pnl": str(self._daily_pnl),
            "trades": self._daily_trades,
        }

    def restore_day(self, saved: dict) -> None:
        """Take a saved day's counters back, if it is still that day. Added
        to what is counted already: fills that happened during the restart
        are booked before this runs."""
        self._check_daily_reset()
        if saved.get("day") != self._last_reset_date.isoformat():
            return
        self._daily_pnl += Decimal(str(saved.get("pnl") or 0))
        self._daily_trades += int(saved.get("trades") or 0)

    def get_daily_stats(self) -> dict:
        """Get daily statistics"""
        max_daily_loss = self._pct(self.limits.max_daily_loss_pct)
        return {
            "daily_pnl": self._daily_pnl,
            "daily_trades": self._daily_trades,
            "remaining_trades": self.limits.max_daily_trades - self._daily_trades,
            "remaining_loss_budget": max_daily_loss + self._daily_pnl,
        }
