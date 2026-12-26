from collections import deque
from collections.abc import Awaitable, Callable
from datetime import datetime, timedelta
from decimal import Decimal
import asyncio
import json
import logging

from sqlalchemy.exc import DataError, DBAPIError, IntegrityError, ProgrammingError

from src.core.types import (
    Order,
    OrderStatus,
    Fill,
    Signal,
    SignalType,
    OrderSide,
    OrderType,
    Market,
    realized_pct,
    trade_action,
)
from src.core.events import EventBus, Event, EventType
from src.core.exceptions import OrderOutcomeUnknown
from src.broker.base import Broker
from src.risk.manager import RiskManager
from src.data.storage import Storage, _metadata_json
from src.utils.notifier import DiscordNotifier
from src.utils.scheduler import daytime_tag
from src.web.app import get_dashboard_state
from src.core import decisions

# After the broker rejects a buy for lack of funds, that symbol's buys pause
BUY_BACKOFF = timedelta(minutes=30)
# An order whose submission got no answer is looked for at the broker this
# often, and for this long, before the bot is allowed to send it again
UNCONFIRMED_RECHECK = timedelta(seconds=15)
UNCONFIRMED_HOLD = timedelta(minutes=2)
# How far the price may move between a signal and its order
SIGNAL_DRIFT = 0.03
# A stop-loss order still open after this long, with the market now below its
# limit, cannot fill any more: it is cancelled and sent again at today's price
REPRICE_AFTER = timedelta(seconds=60)
# A cancel that failed is tried again, first after this long, then less often
CANCEL_RETRY = timedelta(seconds=30)
CANCEL_RETRY_MAX = timedelta(minutes=5)
# Longest a shutdown waits for its cancels
SHUTDOWN_CANCEL_SECONDS = 20.0
# Phrases KIS uses when an order exceeds what the account can pay for
_INSUFFICIENT_FUNDS = ("주문가능", "매수가능", "증거금", "잔고")


def _is_insufficient_funds(error: Exception) -> bool:
    return any(phrase in str(error) for phrase in _INSUFFICIENT_FUNDS)


# Signal reason (minus its stage number) -> activity-feed label
_REASON_LABEL = {
    "avg_down_stage": "단계 매수",
    "staged_sell": "단계 매도",
    "sell_stage": "단계 매도",
    "stop_loss": "손절",
    "take_profit": "익절",
}

logger = logging.getLogger(__name__)


class OrderManager:
    """Order manager - converts signals to orders"""

    # Why _signal_to_order had nothing to send, when not the usual reason
    _no_order_note: str | None = None

    def __init__(
        self,
        event_bus: EventBus,
        broker: Broker,
        risk_manager: RiskManager,
        storage: Storage,
        is_trading_enabled: Callable = None,
        notifier: DiscordNotifier | None = None,
    ):
        self.event_bus = event_bus
        self.broker = broker
        self.risk_manager = risk_manager
        self.storage = storage
        async def _default_enabled():
            return True
        self._is_trading_enabled = is_trading_enabled or _default_enabled
        self.notifier = notifier

        self._pending_orders: dict[str, Order] = {}
        self._active_orders: dict[str, Order] = {}
        # Signal metadata kept per order_id from submit until the order is
        # accounted, so the fill notification/PnL can include
        # rsi/stage/reason and the cost basis. Presence = "an order we
        # submitted" (ownership). Idempotency is tracked separately so a
        # cancel handler clearing meta can't suppress fill accounting.
        self._order_meta: dict[str, dict] = {}
        # order_ids whose realized fill has been fully accounted
        # (PnL recorded + fill persisted + notified) — exactly once.
        self._accounted_orders: set[str] = set()
        # FIX-001: Duplicate order prevention
        # Key: (symbol, side) → timestamp of last order
        self._recent_orders: dict[tuple[str, str], datetime] = {}
        self._dedup_window = timedelta(seconds=60)
        # symbol -> when buys may resume after the broker said funds were
        # short. Without it the unfilled stage re-fired every minute (the
        # dedup window) and was rejected again each time.
        self._buy_backoff: dict[str, datetime] = {}
        self._stopping = False
        # (symbol, side) -> the order whose submission got no answer
        self._unconfirmed: dict[tuple[str, str], dict] = {}
        # Called when one is added (the bot saves its state)
        self.on_unanswered: Callable | None = None
        # order_id -> (failed attempts, when to cancel it again)
        self._cancel_retry: dict[str, tuple[int, datetime]] = {}
        # Symbols with a request on its way to the broker, and when anything
        # last happened to a symbol's orders. See is_settled.
        self._submitting: set[str] = set()
        self._touched: dict[str, datetime] = {}
        # Buys the last cash reading does not know of yet: [order, cash per
        # share it takes, when the broker had answered it]. See _cash_promised.
        self._buys_sent: list[list] = []
        # Orders and fills the database did not take yet, oldest first
        self._unsaved: deque[Callable[[bool], Awaitable[None]]] = deque()
        self._retrying: Callable | None = None      # the first of them, once it failed
        self._saving = asyncio.Lock()
        # When a fill of ours last came in for a symbol
        self.last_fill_at: dict[str, datetime] = {}

    async def _save(self, write: Callable[[bool], Awaitable[None]]) -> None:
        """Write an order or a fill, now or once the database is back.

        A connection lost at that moment used to end the handler: no fill
        row, no P&L in the day's limits, no message, for good.
        ``write`` is told whether it was tried before.
        """
        self._unsaved.append(write)
        await self.flush_unsaved()

    async def flush_unsaved(self) -> None:
        """Write what is still waiting, in order. Called with every new
        write and every half minute by the bot."""
        async with self._saving:
            while self._unsaved:
                write = self._unsaved[0]
                again, self._retrying = self._retrying is write, write
                try:
                    await write(again)
                except (DBAPIError, OSError, TimeoutError) as e:
                    if isinstance(e, (IntegrityError, DataError, ProgrammingError)):
                        logger.error(f"A record the database will never take: {e!r}")
                    else:
                        logger.warning(
                            f"Database not reachable, {len(self._unsaved)} "
                            f"record(s) to be written later: {e!r}"
                        )
                        return
                except Exception as e:
                    logger.error(f"Could not record an order or fill: {e!r}")
                self._unsaved.popleft()

    async def _save_order(self, order: Order) -> None:
        async def write(again: bool) -> None:
            await self.storage.save_order(order)
        await self._save(write)

    def _touch(self, symbol: str) -> None:
        self._touched[symbol] = datetime.now()

    def is_settled(self, symbol: str, since: datetime) -> bool:
        """Whether nothing has been going on with a symbol's orders since
        ``since``: none open, unanswered or being sent, no fill, no cancel.
        Only then does a different share count at the broker mean that
        someone else traded, and not that our own fill is still on its way.
        """
        if symbol in self._submitting:
            return False
        if any(o.symbol == symbol for o in self._active_orders.values()):
            return False
        if any(key[0] == symbol for key in self._unconfirmed):
            return False
        last = self._touched.get(symbol)
        return last is None or last < since

    async def start(self) -> None:
        """Start order manager"""
        self.event_bus.subscribe(EventType.SIGNAL_GENERATED, self._on_signal)
        self.event_bus.subscribe(EventType.ORDER_FILLED, self._on_fill)
        self.event_bus.subscribe(EventType.ORDER_PARTIAL_FILLED, self._on_partial_fill)
        self.event_bus.subscribe(EventType.ORDER_CANCELLED, self._on_order_closed)
        self.event_bus.subscribe(EventType.ORDER_REJECTED, self._on_order_closed)
        logger.info("Order manager started")

    async def stop(self) -> None:
        """Stop order manager"""
        # No new orders from here on: a signal still in the queue would
        # otherwise be submitted behind the cancels and left open
        self._stopping = True
        try:
            async with asyncio.timeout(SHUTDOWN_CANCEL_SECONDS):
                # Together, so one request that hangs does not use up the
                # time of the others; what failed gets a second try
                await asyncio.gather(*map(self._try_cancel, list(self._active_orders)))
                if self._cancel_retry:
                    await asyncio.sleep(1)
                    await asyncio.gather(*map(self._try_cancel, list(self._cancel_retry)))
        except TimeoutError:
            logger.warning("Shutdown: not every cancel was answered in time")
        # A full fill found while cancelling leaves with its own event
        left = [
            o for o in self._active_orders.values()
            if o.status not in (OrderStatus.FILLED, OrderStatus.CANCELLED)
        ]
        if left:
            logger.error(
                "Orders still open at the broker (checked again at the next "
                "start): " + ", ".join(f"{o.symbol} {o.order_id}" for o in left)
            )
        logger.info("Order manager stopped")

    def adopt_open_order(self, order: Order) -> None:
        """Take over an order a previous process left open at the broker.

        Everything here is memory-only, so after a restart such an order was
        invisible: the in-flight guard let the same rung be ordered again,
        and when the old order filled it was "not an order we submitted" —
        no fill row, no P&L, no notification.
        """
        if not order.order_id:
            return
        self._active_orders[order.order_id] = order
        self._order_meta.setdefault(order.order_id, dict(order.metadata or {}))
        logger.info(
            f"Adopted open order {order.order_id}: {order.side.value} "
            f"{order.symbol} {order.filled_quantity or 0}/{order.quantity}"
        )

    async def account_missed_fill(self, order: Order) -> None:
        """Book an order that filled while no process was running: the fill
        row, realized P&L and the notification it never got."""
        oid = order.order_id
        if not oid or oid in self._accounted_orders:
            return
        if not (order.filled_quantity or 0):
            return
        self._accounted_orders.add(oid)
        self._order_meta.pop(oid, None)
        await self._account_fill(order, dict(order.metadata or {}))

    def _has_active_order(self, symbol: str, side_key: str) -> bool:
        """True if a not-yet-terminal order for (symbol, side) is live.

        _active_orders is populated on submit and cleared on full fill /
        cancel / reject (partial fills stay live), so this is a precise
        in-flight check.
        """
        for order in self._active_orders.values():
            order_side = "buy" if order.side == OrderSide.BUY else "sell"
            if order.symbol == symbol and order_side == side_key:
                return True
        return False

    async def _on_signal(self, event: Event) -> None:
        """Handle signal events"""
        signal: Signal = event.data["signal"]
        strategy_name: str = event.data["strategy"]
        action = "buy" if signal.signal_type == SignalType.ENTRY_LONG else "sell"
        reason = str((signal.metadata or {}).get("reason", ""))

        def note(outcome: str, detail: str, **kw) -> None:
            decisions.record(signal.symbol, outcome, action, detail, **kw)

        if getattr(self, "_stopping", False):
            logger.info(f"[STOPPING] Signal ignored: {signal.signal_type.name} {signal.symbol}")
            return

        # Check if trading is enabled (warmup check)
        if not await self._is_trading_enabled():
            logger.info(f"[WARMUP] Signal ignored: {signal.signal_type.name} {signal.symbol}")
            note(decisions.BLOCKED, "워밍업 중이라 신호 무시")
            return

        # Check if trading is paused
        dashboard = get_dashboard_state()
        if dashboard.trading_paused:
            logger.info(f"[PAUSED] Signal ignored: {signal.signal_type.name} {signal.symbol}")
            note(decisions.BLOCKED, "매매 일시정지 중이라 신호 무시")
            return

        logger.info(f"Processing signal from {strategy_name}: {signal.signal_type.name} {signal.symbol}")

        # FIX-001: Duplicate order prevention
        side_key = "buy" if signal.signal_type == SignalType.ENTRY_LONG else "sell"
        dedup_key = (signal.symbol, side_key)
        now = datetime.now()
        if (
            (last_order_time := self._recent_orders.get(dedup_key))
            and (now - last_order_time) < self._dedup_window
        ):
            logger.warning(
                f"[DEDUP] Duplicate signal ignored: {side_key} {signal.symbol} "
                f"(last order {(now - last_order_time).seconds}s ago)"
            )
            note(decisions.BLOCKED, "60초 안에 같은 주문이 있어 중복 방지")
            return

        if action == "buy" and (until := self._buy_backoff.get(signal.symbol)):
            if now < until:
                note(
                    decisions.BLOCKED, "주문가능금액 부족 — 잠시 매수 중단",
                    repeat_after=decisions.FUNDS_REPEAT_AFTER,
                )
                return
            del self._buy_backoff[signal.symbol]

        # An order for this side went out and KIS never answered: find out
        # whether it exists before anything else is sent
        if await self._awaiting_confirmation(dedup_key):
            note(
                decisions.BLOCKED, "주문 응답이 없어 접수 여부 확인 중",
                repeat_after=decisions.FUNDS_REPEAT_AFTER,
            )
            return

        # In-flight guard: with stage counters now advancing on FILL (not at
        # signal time), an unfilled order would otherwise have its stage
        # re-emitted every tick → duplicate orders. Suppress while a same-
        # side order for this symbol is still live; it clears on fill/cancel/
        # reject, so the stage retries next tick if it never filled.
        if self._has_active_order(signal.symbol, side_key):
            if reason == "stop_loss" and (
                what := await self._clear_the_way_for_stop(signal.symbol, signal.market)
            ):
                # The stop itself goes out on the next tick, sized on what
                # the broker shows once the cancel has settled
                self._recent_orders.pop(dedup_key, None)
                note(decisions.BLOCKED, what)
                return
            logger.info(
                f"[IN-FLIGHT] Signal suppressed: {side_key} {signal.symbol} "
                f"(active order outstanding)"
            )
            note(decisions.BLOCKED, "체결 대기 중인 주문이 있어 보류")
            return

        # Convert signal to order
        order = await self._signal_to_order(signal)
        if not order:
            logger.debug("No order generated for signal")
            if self._no_order_note:
                note(
                    decisions.BLOCKED, self._no_order_note,
                    repeat_after=(
                        decisions.FUNDS_REPEAT_AFTER if action == "buy" else decisions.REPEAT_AFTER
                    ),
                )
            elif action == "buy":
                note(
                    decisions.BLOCKED, "매수 여유 비중·현금이 없어 주문 수량 0",
                    repeat_after=decisions.FUNDS_REPEAT_AFTER,
                )
            else:
                note(decisions.BLOCKED, "매도할 보유 수량 없음")
            return

        # Validate with risk manager
        is_valid, reject_reason = self.risk_manager.validate_order(order)
        if not is_valid:
            logger.warning(f"Order rejected by risk manager: {reject_reason}")
            note(decisions.REJECTED, f"리스크 한도: {(reject_reason or '').split(':')[0]}")
            return

        # FIX-001: Record order timestamp for dedup
        self._recent_orders[dedup_key] = now

        # Submit order
        logger.info(
            f"{daytime_tag()}*** SUBMITTING ORDER *** | "
            f"{order.side.value.upper()} {order.symbol} | "
            f"Qty: {order.quantity} | Price: {order.price:,} | "
            f"Value: {order.quantity * order.price:,}"
        )
        note(
            decisions.ORDER,
            f"{_REASON_LABEL.get(reason.rstrip('_0123456789'), reason or '신호')} "
            f"{order.quantity}주 주문",
        )
        await self._submit_order(order, signal_metadata=signal.metadata)

    async def _clear_the_way_for_stop(self, symbol: str, market: Market) -> str | None:
        """A stop loss fired while a sell of the symbol is still open.

        That order used to win, always: a resting take-profit (or one filled
        in part, which the session change leaves alone), or an earlier stop
        whose limit the market had already fallen through, kept every later
        stop from going out until the session changed. The stop comes first:
        another sell is cancelled for it, and a stop that can no longer fill
        is cancelled to be priced again.

        Returns what was done, for the activity feed, or None.
        """
        now = datetime.now()
        for order_id, order in list(self._active_orders.items()):
            if order.symbol != symbol or order.side != OrderSide.SELL:
                continue
            _, retry_at = self._cancel_retry.get(order_id, (0, now))
            if now < retry_at:
                continue
            meta = self._order_meta.get(order_id) or order.metadata or {}
            what = "손절이 먼저 — 대기 중이던 매도 주문 취소"
            if meta.get("reason") == "stop_loss":
                if not await self._stop_left_behind(order, market):
                    continue
                what = "가격이 손절 주문가 아래로 내려가 새 가격으로 다시 주문"
            if await self._try_cancel(order_id):
                logger.info(f"[{symbol}] Cancelled {order_id} so the stop loss can go out")
                return what
        return None

    async def _stop_left_behind(self, order: Order, market: Market) -> bool:
        """Whether the market has fallen below an open stop order's limit."""
        if datetime.now() - order.created_at < REPRICE_AFTER:
            return False
        limit_price = getattr(self.broker, "order_limit_price", None)
        limit = limit_price(order) if callable(limit_price) else order.price
        if not isinstance(limit, Decimal):
            return False
        try:
            return await self.broker.get_current_price(order.symbol, market) < limit
        except Exception as e:
            logger.warning(f"[{order.symbol}] No price to check the open stop: {e!r}")
            return False

    async def _signal_to_order(self, signal: Signal) -> Order | None:
        """Convert signal to order. None when there is nothing to send;
        ``_no_order_note`` then says why, if it was not the usual reason."""
        self._no_order_note = None
        # Determine order side
        if signal.signal_type == SignalType.ENTRY_LONG:
            side = OrderSide.BUY
        elif signal.signal_type == SignalType.EXIT_LONG:
            side = OrderSide.SELL
        else:
            return None

        # Get current price
        try:
            price = await self.broker.get_current_price(signal.symbol, signal.market)
        except Exception as e:
            logger.error(f"Failed to get price for {signal.symbol}: {e}")
            self._no_order_note = "시세 조회 실패로 주문 보류"
            return None

        if (changed := self._no_longer_holds(signal, price)):
            logger.warning(f"[{signal.symbol}] {changed} (price now {price})")
            self._no_order_note = changed
            return None

        # Calculate buy quantity based on portfolio weight
        if signal.signal_type == SignalType.ENTRY_LONG:
            quantity = await self._calculate_buy_quantity(
                signal.symbol, signal.market, price, signal.strength,
                held=(signal.metadata or {}).get("held") or 0,
            )
            if quantity <= 0:
                return None

        # For exit signals, use current position (with portion support)
        if signal.signal_type == SignalType.EXIT_LONG:
            quantity = 0
            positions = await self.broker.get_positions(signal.market)
            for pos in positions:
                if pos.symbol == signal.symbol:
                    # None means "everything"; 0 means nothing. A 0% rung
                    # used to fall through `or 1.0` and sell the whole
                    # position.
                    sell_portion = (
                        1.0 if signal.strength is None else float(signal.strength)
                    )
                    if sell_portion <= 0:
                        logger.warning(
                            f"[{signal.symbol}] Sell signal with portion "
                            f"{sell_portion:g} ignored"
                        )
                        return None
                    quantity = int(pos.quantity * Decimal(str(min(sell_portion, 1.0))))

                    if quantity == 0 and pos.quantity > 0:
                        quantity = 1

                    logger.info(
                        f"Selling {sell_portion*100:.0f}% of {signal.symbol}: "
                        f"{quantity}/{pos.quantity} shares"
                    )
                    break

            if quantity <= 0:
                logger.debug(f"No position to sell for {signal.symbol}")
                return None

        return Order(
            symbol=signal.symbol,
            market=signal.market,
            side=side,
            order_type=OrderType.MARKET,
            quantity=quantity,
            price=price,
            # Ride the signal metadata through the broker so the strategy
            # advances stage counters on the ACTUAL fill, not at signal time.
            metadata=dict(signal.metadata or {}),
        )

    @staticmethod
    def _no_longer_holds(signal: Signal, price: Decimal) -> str | None:
        """Why a signal is not true at the price the order would go out at.

        The price is asked for again just before an order. One wrong quote
        made a 50% loss of nothing, and the stop sold the whole holding at
        the right price a second later. The next tick decides afresh, so a
        real move is late by one tick at most.
        """
        meta = signal.metadata or {}
        now = float(price)
        reason, threshold = meta.get("reason"), meta.get("threshold")
        if reason in ("stop_loss", "take_profit") and threshold is not None:
            avg = float(meta.get("avg_price") or 0)
            if avg <= 0:
                return None
            pnl_pct = (now / avg - 1) * 100
            if reason == "stop_loss" and pnl_pct > float(threshold) + 1e-6:
                return "주문 직전 시세가 손절선 위라 보류"
            if reason == "take_profit" and pnl_pct < float(threshold) - 1e-6:
                return "주문 직전 시세가 익절선 아래라 보류"
            return None
        decided_at = meta.get("signal_price")
        if decided_at and abs(now / float(decided_at) - 1) > SIGNAL_DRIFT:
            return "신호 뒤 시세가 3% 넘게 바뀌어 다시 확인"
        return None

    def _cash_promised(
        self, is_krx: bool, asked_at, *, with_open: bool, held_at=None,
    ) -> Decimal:
        """Cash that buys already sent will take, and the reading does not
        show: every buy sent since the broker was asked (``asked_at``).

        The balance is read once per tick and all symbols are sized on it.
        Three buys in one tick each saw the whole of it, and $1,200 of cash
        went out as $2,974 of orders.

        ``with_open`` adds the unfilled part of older buys as well, for
        figures that do not set open orders aside: KIS's 주문가능금액 does,
        the 예수금 and the positions held do not.

        ``held_at``: when the positions were asked for, if the amount is
        added to them. Shares that filled before that are among them already;
        with the balance unreadable they stayed in here as well, and the
        limit counted them twice.
        """
        def ours(order: Order) -> bool:
            return order.side == OrderSide.BUY and (order.market == Market.KRX) == is_krx

        if isinstance(asked_at, datetime):
            self._buys_sent = [
                entry for entry in self._buys_sent
                if not ours(entry[0]) or entry[2] is None or entry[2] >= asked_at
            ]
        total = Decimal("0")
        counted = set()
        for order, unit_cost, _ in self._buys_sent:
            if not ours(order):
                continue
            counted.add(id(order))
            closed = order.status in (OrderStatus.CANCELLED, OrderStatus.REJECTED)
            filled = order.filled_quantity or 0
            if not filled and order.status == OrderStatus.FILLED:
                filled = order.quantity
            shares = filled if closed else order.quantity
            filled_at = self.last_fill_at.get(order.symbol)
            if (
                isinstance(held_at, datetime) and filled_at is not None
                and filled_at < held_at
            ):
                shares -= filled
            total += max(shares, 0) * unit_cost
        if with_open:
            for order in self._active_orders.values():
                if order.status in (OrderStatus.CANCELLED, OrderStatus.REJECTED):
                    # Paper accounts leave a refused order among the active
                    continue
                if ours(order) and id(order) not in counted and order.price:
                    left = order.quantity - (order.filled_quantity or 0)
                    total += max(left, 0) * order.price * Decimal(str(self._cost_factor()))
        return total

    def _cost_factor(self) -> float:
        """Cash a buy takes per unit of quoted price: the order goes out as a
        limit above the quote, and the broker reserves that plus its fee."""
        factor = getattr(self.broker, "buy_cost_factor", 1.0)
        if isinstance(factor, bool) or not isinstance(factor, (int, float)) or factor < 1:
            return 1.0
        return factor

    async def _calculate_buy_quantity(
        self, symbol: str, market: Market, price, stage_portion: float,
        held: int = 0,
    ) -> int:
        """Calculate buy quantity based on portion of REMAINING weight room.

        remaining_room = (total_value × max_weight) − current_position_value
        buy_amount = remaining_room × stage_portion

        Example: $10,000 total × 20% = $2,000 max. If already holding $1,000,
        remaining = $1,000, stage 0.5 → buy $500.

        KRX and US markets are intentionally budgeted separately: KRX signals use
        KRW balance/cash, while NYSE/NASDAQ/AMEX signals use USD balance/cash.
        This avoids spending USD-buying power based on KRW cash, and vice versa.

        ``held``: the strategy's own count. With the positions query failing
        the dashboard shows none, and each rung was sized as the first.
        """
        dashboard = get_dashboard_state()
        is_krx = market == Market.KRX
        total_value = float(dashboard.balance_krw if is_krx else dashboard.balance_usd)
        currency_symbol = "₩" if is_krx else "$"
        if total_value <= 0:
            logger.debug(f"[{symbol}] No portfolio value for {market.value}")
            return 0

        # Get max_weight from strategy_configs DB
        max_weight = 20.0  # default
        if dashboard.storage:
            try:
                configs = (
                    await dashboard.storage
                    .get_all_strategy_configs()
                )
                for cfg in configs:
                    for s in cfg.get("symbols", []):
                        sym = (
                            s["symbol"]
                            if isinstance(s, dict) else s
                        )
                        if sym == symbol:
                            max_weight = (
                                s.get("max_weight", 20.0)
                                if isinstance(s, dict)
                                else 20.0
                            )
                            break
            except Exception as e:
                # Not the default 20%: that is four times a 5% symbol's room.
                # The signal is back on the next tick.
                logger.warning(f"[{symbol}] Weight not read, no buy: {e!r}")
                self._no_order_note = "종목 비중을 읽지 못해 매수 보류"
                return 0

        # Check current position value
        current_value = 0.0
        if (pos := dashboard.positions.get(symbol)):
            current_value = pos.current_price * pos.quantity
        current_value = max(current_value, held * float(price))

        # Max allowed value for this symbol
        max_symbol_value = total_value * max_weight / 100

        # Already at or over limit
        if current_value >= max_symbol_value:
            logger.info(
                f"[{symbol}] Skipping buy: weight "
                f"{current_value / total_value * 100:.1f}% >= "
                f"limit {max_weight:.0f}%"
            )
            return 0

        # Target buy amount = remaining weight room × stage portion
        remaining_room = max_symbol_value - current_value
        buy_amount = remaining_room * stage_portion

        # Check available cash in the signal market currency. USD caps on
        # KIS 주문가능금액: it counts unsettled sale proceeds KIS lets a buy
        # reuse, which the settlement-basis 예수금 leaves out until T+1 —
        # right after a sell that sized every buy to 0 shares. The 예수금
        # is the fallback when that query fails.
        if is_krx:
            cash = float(dashboard.cash_krw)
        else:
            buying_power = dashboard.buying_power_usd
            if buying_power is not None:
                cash = float(buying_power)
            else:
                # What was bought and is not paid for yet is still in there
                owed = getattr(dashboard, "unsettled_buys_usd", 0)
                cash = float(dashboard.cash_usd) - (
                    float(owed) if isinstance(owed, Decimal) else 0.0
                )

        # What the buys sent since that reading take is no longer there
        asked = getattr(dashboard, "cash_asked_at", None)
        asked_at = asked.get("krw" if is_krx else "usd") if isinstance(asked, dict) else None
        cash_read = cash
        cash -= float(self._cash_promised(
            is_krx, asked_at, with_open=is_krx or dashboard.buying_power_usd is None,
        ))

        if buy_amount <= 0 or cash_read <= 0:
            return 0

        # The weight room is measured at the quote, but the order goes out as
        # a limit above it (marketable limit) and the broker reserves cash at
        # that limit plus its fee. Sizing the cash-bound case at the quote
        # asked for more than the account could pay — a rejection, a
        # 30-minute backoff, and the same arithmetic again afterwards.
        cost = float(price) * self._cost_factor()
        wanted = int(buy_amount / float(price))
        quantity = min(wanted, int(max(cash, 0.0) / cost))
        if quantity <= 0 < min(wanted, int(cash_read / cost)):
            self._no_order_note = "먼저 나간 매수 주문에 현금이 배정되어 보류"
            logger.info(
                f"[{symbol}] No buy: of {currency_symbol}{cash_read:,.2f} cash, "
                f"{currency_symbol}{cash_read - cash:,.2f} is taken by buys "
                f"already sent"
            )
            return 0
        buy_amount = min(buy_amount, cash)
        # The account-wide limits on one stock and on everything held. A
        # weight set above them buys up to them; sending the full size had
        # the risk check refuse the order, and the next one, every time.
        if not is_krx:
            allowed = self.risk_manager.max_buy_quantity(
                symbol, price,
                pending=self._cash_promised(
                    is_krx, asked_at, with_open=True,
                    held_at=getattr(self.risk_manager, "positions_asked_at", None),
                ),
            )
            if isinstance(allowed, int) and allowed < quantity:
                logger.info(
                    f"[{symbol}] Buy trimmed by the risk limits: "
                    f"{quantity} → {allowed} shares"
                )
                quantity = allowed

        logger.info(
            f"[{symbol}] Buy calc: "
            f"remaining {currency_symbol}{remaining_room:,.0f} × "
            f"{stage_portion * 100:.0f}% = {currency_symbol}{buy_amount:,.0f} "
            f"(max {currency_symbol}{max_symbol_value:,.0f}, "
            f"held {currency_symbol}{current_value:,.0f}) "
            f"→ {quantity} shares @ {currency_symbol}{float(price):,.2f}"
        )

        return quantity

    async def _submit_order(self, order: Order, signal_metadata: dict = None) -> None:
        """Submit order to broker"""
        refused = False
        self._submitting.add(order.symbol)
        sent = None
        if order.side == OrderSide.BUY and order.price:
            # Before it goes out: the next buy is sized without this cash
            unit_cost = Decimal(str(order.price)) * Decimal(str(self._cost_factor()))
            sent = [order, unit_cost, None]
            self._buys_sent.append(sent)
        try:
            # FIX-003: Attach PnL before submission
            if signal_metadata and order.side == OrderSide.SELL:
                if (pnl := signal_metadata.get("pnl")) is not None:
                    order.realized_pnl = pnl

            # FIX-003: Register in active_orders BEFORE submit to prevent lost fills
            order_id = await self.broker.submit_order(order)
            if sent is not None:
                sent[2] = datetime.now()
            await self._after_submit(order, order_id, signal_metadata)
        except asyncio.CancelledError:
            # The shutdown ran out of patience with KIS. The order may have
            # arrived: the next process looks for it before sending another
            self._note_unanswered(order, signal_metadata)
            raise
        except OrderOutcomeUnknown as e:
            # Not a failure: nobody knows yet. Sending it again now is how
            # one signal became two orders.
            side_key = self._note_unanswered(order, signal_metadata)
            if self.on_unanswered is not None:
                # Written down at once: a kill in the next half minute would
                # otherwise forget it
                try:
                    await self.on_unanswered()
                except Exception as error:
                    logger.warning(f"Unanswered order not saved: {error!r}")
            logger.warning(f"Order outcome unknown: {e}")
            decisions.record(
                order.symbol, decisions.BLOCKED, side_key,
                "주문 응답 없음 — 접수 여부 확인 중",
            )
            if self.notifier:
                await self.notifier.notify_account_error(
                    error=(
                        f"{order.symbol} {'매수' if side_key == 'buy' else '매도'} "
                        f"{order.quantity}주 주문에 증권사 응답이 없습니다. "
                        f"접수됐는지 확인하고, 접수되지 않은 것이 확인된 "
                        f"뒤에만 다시 주문합니다."
                    ),
                )
        except Exception as e:
            refused = True
            self._forget_buy(order)
            await self._on_submit_failed(order, signal_metadata, e)
        finally:
            self._submitting.discard(order.symbol)
            # A refused order changed nothing. Counted as activity, one
            # refusal a minute kept a changed share count from ever being
            # taken over (see is_settled).
            if not refused:
                self._touch(order.symbol)

    def _note_unanswered(self, order: Order, meta: dict | None) -> str:
        side_key = "buy" if order.side == OrderSide.BUY else "sell"
        now = datetime.now()
        self._unconfirmed[(order.symbol, side_key)] = {
            "order": order, "meta": meta or {}, "since": now, "checked": now,
        }
        return side_key

    def _forget_buy(self, order: Order) -> None:
        """A buy the broker does not have: its cash is free again."""
        self._buys_sent = [e for e in self._buys_sent if e[0] is not order]

    async def _after_submit(
        self, order: Order, order_id: str, signal_metadata: dict | None,
    ) -> None:
        """Everything that follows a submission the broker accepted."""
        try:
            self._active_orders[order_id] = order
            self._order_meta[order_id] = signal_metadata or {}
            # KIS numbers orders per day: this may be the number of one booked
            # long ago, and its fill would pass for that one's
            self._accounted_orders.discard(order_id)
            # It went through, so the next failure for it is news again
            if self.notifier:
                self.notifier.reset_order_failures(order.symbol, order.side.value)
            await self._save_order(order)
            logger.info(f"Order submitted: {order_id}")

            # Not in the trade log yet: that lists trades, and this is only an
            # order. It goes in with the fill (_account_fill).
            dashboard = get_dashboard_state()
            trigger_rule = signal_metadata.get("reason", "manual") if signal_metadata else "manual"
            rsi = signal_metadata.get("rsi") if signal_metadata else None

            # Add signal to dashboard
            dashboard.add_signal({
                "type": "ENTRY_LONG" if order.side == OrderSide.BUY else "EXIT_LONG",
                "symbol": order.symbol,
                "rsi": rsi,
                "reason": trigger_rule,
            })

            # Add order to dashboard
            dashboard.add_order({
                "symbol": order.symbol,
                "side": order.side.value.upper(),
                "quantity": order.quantity,
                "price": float(order.price),
            })

            # Order accepted by broker — estimated price, fill not confirmed
            await self._send_trade_notification(
                order, signal_metadata,
                order.price, order.quantity,
                submitted=True,
            )
        except Exception as e:
            # The order is at the broker and tracked; what failed is the
            # bookkeeping around it. Calling this a failed order was wrong
            # and invited a second one.
            logger.error(
                f"Order {order_id} was submitted, but recording it failed: {e!r}"
            )

    async def _on_submit_failed(
        self, order: Order, signal_metadata: dict | None, e: Exception,
    ) -> None:
        logger.error(f"Failed to submit order: {e}")

        if order.side == OrderSide.BUY and _is_insufficient_funds(e):
            self._buy_backoff[order.symbol] = datetime.now() + BUY_BACKOFF
            decisions.record(
                order.symbol, decisions.REJECTED, "buy",
                "주문가능금액 부족 — 30분 뒤 다시 시도",
                repeat_after=decisions.FUNDS_REPEAT_AFTER,
            )
        else:
            decisions.record(
                order.symbol, decisions.REJECTED,
                "buy" if order.side == OrderSide.BUY else "sell",
                "증권사에서 주문을 받지 않음",
            )

        # Send order failed notification (HIGH PRIORITY). Repeats of the
        # same failure are held back by the notifier.
        if self.notifier:
            await self.notifier.notify_order_failed(
                symbol=order.symbol,
                side=order.side.value,
                reason=str(e),
                code=getattr(e, "code", None),
                stop_loss=(signal_metadata or {}).get("reason") == "stop_loss",
            )

        await self.event_bus.publish(
            Event(
                event_type=EventType.ERROR,
                data={"error": str(e), "order": order},
                timestamp=datetime.now(),
                source="OrderManager",
            )
        )

    def export_unanswered(self) -> list[dict]:
        """Orders still waiting for an answer, for the next process."""
        return [
            {
                "symbol": order.symbol, "market": order.market.value,
                "side": order.side.value, "order_type": order.order_type.value,
                "quantity": order.quantity,
                "price": str(order.price) if order.price else None,
                "created_at": order.created_at.isoformat(timespec="seconds"),
                "metadata": json.loads(_metadata_json(order.metadata) or "{}"),
                "meta": json.loads(_metadata_json(pending["meta"]) or "{}"),
            }
            for pending in self._unconfirmed.values()
            for order in (pending["order"],)
        ]

    def hold_unanswered(self, order: Order, meta: dict) -> None:
        """Keep looking for an order a previous process sent unanswered."""
        side_key = "buy" if order.side == OrderSide.BUY else "sell"
        now = datetime.now()
        self._unconfirmed[(order.symbol, side_key)] = {
            "order": order, "meta": meta, "since": now, "checked": now,
            "placed_at": order.created_at,
        }

    async def _awaiting_confirmation(self, key: tuple[str, str]) -> bool:
        """Whether an unanswered order still blocks this (symbol, side)."""
        if key not in self._unconfirmed:
            return False
        await self.resolve_unconfirmed()
        return key in self._unconfirmed

    async def resolve_unconfirmed(self) -> None:
        """Look again for orders whose submission got no answer.

        Found: it is taken over like any accepted order. Still not at the
        broker when the hold runs out: it never arrived, and the signal may
        produce a new order. Called on every tick, so this does not depend
        on the signal that caused the order still being there.
        """
        now = datetime.now()
        finder = getattr(self.broker, "find_submitted_order", None)
        for key, pending in list(self._unconfirmed.items()):
            order = pending["order"]
            if callable(finder) and now - pending["checked"] >= UNCONFIRMED_RECHECK:
                pending["checked"] = now
                try:
                    # placed_at: only for one from before a restart
                    at = pending.get("placed_at")
                    order_id = await (finder(order, placed_at=at) if at else finder(order))
                except Exception as e:
                    logger.warning(f"[{order.symbol}] Order lookup failed: {e!r}")
                    # Not knowing is not "absent": the hold starts over
                    pending["since"] = now
                    continue
                if order_id:
                    self._unconfirmed.pop(key, None)
                    for entry in self._buys_sent:
                        if entry[0] is order:
                            entry[2] = datetime.now()
                    await self._after_submit(order, order_id, pending["meta"])
                    continue
            if now - pending["since"] >= UNCONFIRMED_HOLD:
                self._unconfirmed.pop(key, None)
                self._forget_buy(order)
                logger.warning(
                    f"[{order.symbol}] The unanswered {key[1]} order is not at "
                    f"the broker after {UNCONFIRMED_HOLD.total_seconds():.0f}s: "
                    f"it never arrived"
                )

    async def _send_trade_notification(
        self,
        order: Order,
        signal_metadata: dict | None,
        price: Decimal,
        quantity: int,
        *,
        submitted: bool,
    ) -> None:
        """Dispatch the buy / sell / stop-loss Discord notification.

        ``submitted=True`` fires at broker acceptance with the estimated
        price; ``submitted=False`` fires on the confirmed fill with the
        real fill price/qty. Branching mirrors the dashboard ``action``
        logic (stop_loss / staged_sell from signal reason).
        """
        if not self.notifier:
            return

        meta = signal_metadata or {}
        market_type = "KRX" if order.market.value == "krx" else "USD"
        reason = str(meta.get("reason", ""))
        rsi = meta.get("rsi") or 0
        stage = meta.get("stage", 1)
        total_stages = meta.get("total_stages", 3)

        if order.side == OrderSide.BUY:
            await self.notifier.notify_buy_executed(
                symbol=order.symbol,
                price=price,
                quantity=quantity,
                rsi=rsi,
                stage=stage,
                total_stages=total_stages,
                market=market_type,
                submitted=submitted,
            )
        elif reason == "stop_loss":
            await self.notifier.notify_stop_loss_executed(
                symbol=order.symbol,
                price=price,
                quantity=quantity,
                pnl=meta.get("pnl", Decimal("0")),
                pnl_pct=meta.get("pnl_pct", 0),
                market=market_type,
                submitted=submitted,
            )
        else:
            await self.notifier.notify_sell_executed(
                symbol=order.symbol,
                price=price,
                quantity=quantity,
                rsi=rsi,
                pnl=meta.get("pnl", Decimal("0")),
                pnl_pct=meta.get("pnl_pct", 0),
                stage=stage,
                total_stages=total_stages,
                # Reason-string sniffing missed take_profit (and any other
                # non-"staged_sell" reason) staged below 100%, mislabeling a
                # partial fill as "전량 매도". sell_portion is on every
                # exit reason's metadata (stop_loss/take_profit/staged_sell
                # all set it in rsi_mean_reversion.py) — use it directly.
                # And an "everything" order cancelled after 4 of its 20
                # shares sold did not sell everything.
                is_partial=(
                    float(meta.get("sell_portion", 1.0)) < 1.0
                    or (not submitted and quantity < order.quantity)
                ),
                market=market_type,
                submitted=submitted,
            )

    async def cancel_order(self, order_id: str) -> bool:
        """Cancel an order"""
        order = self._active_orders.get(order_id)
        if not order:
            return False

        success = await self.broker.cancel_order(order_id, order.market)
        self._touch(order.symbol)
        if success:
            # pop, not del: the broker's own cancel event may have been
            # handled while we awaited and removed it already
            self._active_orders.pop(order_id, None)
            # Shares that filled before the cancel are booked by the
            # cancel event (_on_order_closed), which needs the metadata
            if not (order.filled_quantity or 0):
                self._order_meta.pop(order_id, None)
            await self._save_order(order)
        return success

    async def _try_cancel(self, order_id: str) -> bool:
        """cancel_order that cannot take its caller down. One request that
        timed out used to abandon the orders after it as well, for the whole
        session. A cancel that did not work is noted for another try (see
        retry_failed_cancels)."""
        try:
            done = await self.cancel_order(order_id)
        except Exception as e:
            logger.warning(f"Cancel of {order_id} failed: {e!r}")
            done = False
        order = self._active_orders.get(order_id)
        if done or order is None or order.status in (
            OrderStatus.FILLED, OrderStatus.CANCELLED, OrderStatus.REJECTED,
        ):
            self._cancel_retry.pop(order_id, None)
            return done
        attempts, _ = self._cancel_retry.get(order_id, (0, None))
        self._cancel_retry[order_id] = (
            attempts + 1,
            datetime.now() + min(CANCEL_RETRY * 2 ** min(attempts, 8), CANCEL_RETRY_MAX),
        )
        return False

    async def retry_failed_cancels(self) -> int:
        """Try again the cancels that did not go through. Called every tick."""
        cancelled = 0
        now = datetime.now()
        for order_id, (_, when) in list(self._cancel_retry.items()):
            if order_id not in self._active_orders:
                self._cancel_retry.pop(order_id, None)
            elif now >= when and await self._try_cancel(order_id):
                logger.info(f"Cancelled {order_id} on a later try")
                cancelled += 1
        return cancelled

    async def cancel_all_orders(self, symbol: str | None = None) -> int:
        """Cancel all orders"""
        cancelled = 0
        for order_id, order in list(self._active_orders.items()):
            if symbol and order.symbol != symbol:
                continue
            if await self._try_cancel(order_id):
                cancelled += 1
        return cancelled

    async def cancel_stale_unfilled_orders(self, only=None) -> int:
        """Cancel still-open, zero-fill orders (stop-loss, staged sell, buy).

        Called on session transitions: an order that didn't fill in the
        previous session has a stale limit price. Cancelling it frees the
        in-flight guard so the strategy re-emits at the new session's
        price next tick (stage counters and position resets are all
        fill-driven, so an unfilled order never buried a stage or
        dropped a position). A partially-filled order is left alone.
        ``only`` narrows it to the orders it returns True for.
        """
        cancelled = 0
        for order_id, order in list(self._active_orders.items()):
            if (order.filled_quantity or 0) > 0:
                continue
            if only is not None and not only(order):
                continue
            if await self._try_cancel(order_id):
                cancelled += 1
                reason = str(order.metadata.get("reason", "")) or "order"
                logger.info(
                    f"[RESUBMIT] Cancelled stale {reason} {order_id} "
                    f"({order.symbol}) — will re-price next tick"
                )
        return cancelled

    async def _account_fill(self, order: Order, meta: dict) -> None:
        """Record realized PnL (from the ACTUAL fill price), persist the
        Fill, and send the fill notification. Caller guarantees this runs
        exactly once per order via _accounted_orders.
        """
        if (rsi := meta.get("rsi")) is not None and rsi != rsi:
            # NaN: too little history for an RSI. "None" is how every
            # reader of a fill knows that.
            meta = {**meta, "rsi": None}
        realized: Decimal | None = None
        if order.side == OrderSide.SELL and order.filled_avg_price:
            avg_cost = meta.get("avg_price")
            if avg_cost:
                realized = (
                    Decimal(str(order.filled_avg_price))
                    - Decimal(str(avg_cost))
                ) * (order.filled_quantity or 0)
            else:
                est = getattr(order, "realized_pnl", None)
                realized = (
                    Decimal(str(est)) if est is not None else Decimal("0")
                )
            order.realized_pnl = realized
        self.last_fill_at[order.symbol] = datetime.now()
        # Buys count towards the daily number of trades too, with no P&L
        self.risk_manager.record_trade(realized or Decimal("0"))

        # Persist the fill — the live path never did (only PaperBroker's
        # in-memory list), so the fills table / analytics were empty.
        # Whole seconds: MySQL rounds the rest, and the trade log entry below
        # has to carry the time the row will be read back with
        filled_at = datetime.now().replace(microsecond=0)
        quantity = order.filled_quantity or order.quantity
        price = order.filled_avg_price or order.price or Decimal("0")
        fill = Fill(
            order_id=order.order_id or "",
            symbol=order.symbol,
            market=order.market,
            side=order.side,
            quantity=quantity,
            price=price,
            commission=Decimal("0"),
            timestamp=filled_at,
            pnl=realized,
            rsi=meta.get("rsi"),
            reason=meta.get("reason"),
        )

        async def write(again: bool) -> None:
            # Lost during the commit, the first try may have got through
            if again and await self.storage.has_fill(fill):
                return
            await self.storage.save_fill(fill)
        await self._save(write)
        # The trade log entry is what tells an open page that there is a new
        # trade to load (last_trade_key), so it is made here, once the row it
        # would load exists — not when the order was sent, or refused.
        get_dashboard_state().add_trade_log(
            symbol=order.symbol,
            market=order.market.value.upper(),
            action=trade_action(order.side.value, meta.get("reason")),
            price=float(price),
            quantity=quantity,
            rsi=meta.get("rsi"),
            trigger_rule=meta.get("reason") or "historical",
            pnl=float(realized) if realized is not None else None,
            pnl_pct=realized_pct(realized, price, quantity),
            timestamp=filled_at,
        )

        # The fill message reports what actually happened: realized PnL
        # from the fill price and quantity. The signal's pnl is an estimate
        # sized on the strategy's own share count, which floors a 30% sell
        # of 1-3 shares to zero, so every such fill read "+$0.00".
        notify_meta = meta
        if realized is not None:
            notify_meta = {**meta, "pnl": realized}
            avg_cost = meta.get("avg_price")
            if avg_cost and order.filled_avg_price:
                notify_meta["pnl_pct"] = float(
                    (Decimal(str(order.filled_avg_price)) / Decimal(str(avg_cost)) - 1)
                    * 100
                )

        await self._send_trade_notification(
            order, notify_meta,
            order.filled_avg_price or order.price,
            order.filled_quantity or order.quantity,
            submitted=False,
        )

    async def _on_fill(self, event: Event) -> None:
        """Confirmed (full) fill: persist, then account exactly once.

        Idempotency is tracked via _accounted_orders (NOT by popping
        meta) so the cancel/reject handler clearing meta can never
        suppress a fill's PnL/fill-row/notification.
        """
        order: Order = event.data
        oid = order.order_id
        self._touch(order.symbol)
        if oid in self._active_orders:
            del self._active_orders[oid]
        await self._save_order(order)

        if oid in self._accounted_orders:
            return  # duplicate / redelivered ORDER_FILLED
        meta = self._order_meta.get(oid)
        if meta is None:
            return  # not an order we submitted
        self._accounted_orders.add(oid)
        self._order_meta.pop(oid, None)
        await self._account_fill(order, meta)

    async def _on_partial_fill(self, event: Event) -> None:
        """Persist partial-fill status. Realized PnL/Fill for the filled
        portion is booked at the terminal event (full fill, or cancel
        with a non-zero filled quantity — see _on_order_closed)."""
        order: Order = event.data
        self._touch(order.symbol)
        self.last_fill_at[order.symbol] = datetime.now()
        await self._save_order(order)

    async def _on_order_closed(self, event: Event) -> None:
        """Broker-side CANCELLED/REJECTED: free per-order state, but
        first account any real shares that filled before the cancel
        (partial-then-cancel) so their realized PnL/Fill aren't lost.
        """
        order: Order = event.data
        oid = order.order_id
        self._touch(order.symbol)
        if oid in self._active_orders:
            del self._active_orders[oid]
        await self._save_order(order)

        meta = self._order_meta.pop(oid, None)
        if (
            meta is not None
            and oid not in self._accounted_orders
            and (order.filled_quantity or 0) > 0
        ):
            self._accounted_orders.add(oid)
            await self._account_fill(order, meta)
