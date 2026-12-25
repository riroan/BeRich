import asyncio
from collections.abc import Awaitable, Callable
from datetime import datetime
from decimal import Decimal
import logging
from typing import Any

from src.core.types import Bar, Quote, Signal, Market, Position, Fill
from src.core.events import EventBus, Event, EventType
from src.broker.base import Broker
from src.utils.notifier import DiscordNotifier
from src.utils.scheduler import settled_bars
from .base import BaseStrategy

logger = logging.getLogger("TradingBot")


def _fill_key(order: Any) -> str:
    """An order in the fill counts. KIS numbers orders per day: with the
    number alone, a later order that got an old one's number looked like one
    already counted, and its fill never reached the strategy."""
    at = getattr(order, "created_at", None)
    day = f"@{at:%Y-%m-%d}" if isinstance(at, datetime) else ""
    return f"{order.order_id or ''}{day}"


class StrategyEngine:
    """Strategy execution engine"""

    def __init__(
        self,
        event_bus: EventBus,
        broker: Broker,
        notifier: DiscordNotifier | None = None,
    ):
        self.event_bus = event_bus
        self.broker = broker
        self.notifier = notifier
        self._strategies: list[BaseStrategy] = []
        self._running = False
        # order_id → cumulative qty / cumulative avg price already
        # applied to strategies. Makes fills idempotent, lets partials
        # apply as deltas, and lets us hand the strategy the delta's
        # MARGINAL price so its incremental weighted-average cost is
        # correct on both the WS and REST-poller paths.
        self._applied_fills: dict[str, int] = {}
        self._applied_avg: dict[str, Decimal] = {}
        # (symbol, bars) -> bars, before a strategy gets them
        self.prepare_bars: Callable[[str, list], list] | None = None
        # What sync_positions() last learned from the broker, and which
        # markets answered (None until it has run). The bot reconciles the
        # restored state against these.
        self.synced_positions: dict[str, Position] = {}
        self.synced_markets: set[Market] | None = None
        # Awaited after a fill has been applied to a strategy, with
        # (strategy, symbol) — the bot persists the new ladder state there
        self.on_position_changed: Callable[[BaseStrategy, str], Awaitable[None]] | None = None

    def adopt_open_order(self, order) -> None:
        """Note how much of a still-open order had filled before a restart.

        Those shares are already in the position the broker reported. With
        no baseline, the order's next fill event (a cumulative quantity)
        would be applied from zero and count them a second time.
        """
        if not getattr(order, "order_id", None):
            return
        self._applied_fills[_fill_key(order)] = order.filled_quantity or 0
        self._applied_avg[_fill_key(order)] = order.filled_avg_price or Decimal("0")

    def register_strategy(self, strategy: BaseStrategy) -> None:
        """Register a strategy"""
        self._strategies.append(strategy)
        logger.info(f"Strategy registered: {strategy.name}")

    async def initialize(self) -> None:
        """Initialize all strategies with historical data"""
        for strategy in self._strategies:
            historical_bars = {}

            for symbol in strategy.symbols:
                try:
                    await asyncio.sleep(1)
                    bars = await self.broker.get_historical_bars(
                        symbol=symbol,
                        market=strategy.market_for(symbol),
                        # one more: today's may be dropped again
                        days=strategy.history_window + 1,
                    )
                    bars = settled_bars(bars)
                    if self.prepare_bars is not None:
                        bars = self.prepare_bars(symbol, bars)
                    historical_bars[symbol] = bars
                    logger.info(f"Loaded {len(bars)} bars for {symbol}")
                except Exception as e:
                    logger.error(f"Failed to load bars for {symbol}: {e}")
                    historical_bars[symbol] = []

            strategy.initialize(historical_bars)
            logger.info(f"Strategy initialized: {strategy.name}")

    async def start(self) -> None:
        """Start the engine"""
        self._running = True

        # Subscribe to events
        self.event_bus.subscribe(EventType.BAR_UPDATE, self._on_bar)
        self.event_bus.subscribe(EventType.QUOTE_UPDATE, self._on_quote)
        self.event_bus.subscribe(EventType.ORDER_FILLED, self._on_fill)
        self.event_bus.subscribe(EventType.ORDER_PARTIAL_FILLED, self._on_fill)

        logger.info("Strategy engine started")

    async def stop(self) -> None:
        """Stop the engine"""
        self._running = False
        logger.info("Strategy engine stopped")

    async def _on_bar(self, event: Event) -> None:
        """Handle bar data"""
        bar: Bar = event.data

        for strategy in self._strategies:
            if bar.market == strategy.market_for(bar.symbol):
                try:
                    signal = await strategy.on_bar(bar)
                    if signal:
                        # What it was decided on: the order checks the price again
                        if isinstance(signal.metadata, dict):
                            signal.metadata.setdefault("signal_price", float(bar.close))
                        await self._emit_signal(signal, strategy.name)
                except Exception as e:
                    logger.error(f"Error in strategy {strategy.name}: {e}")
                    if self.notifier:
                        await self.notifier.notify_strategy_error(
                            strategy_name=strategy.name,
                            error=str(e),
                        )

    async def _on_quote(self, event: Event) -> None:
        """Handle quote data"""
        quote: Quote = event.data

        for strategy in self._strategies:
            if quote.market == strategy.market_for(quote.symbol):
                try:
                    signal = await strategy.on_quote(quote)
                    if signal:
                        await self._emit_signal(signal, strategy.name)
                except Exception as e:
                    logger.error(f"Error in strategy {strategy.name}: {e}")
                    if self.notifier:
                        await self.notifier.notify_strategy_error(
                            strategy_name=strategy.name,
                            error=str(e),
                        )

    async def _on_fill(self, event: Event) -> None:
        """Apply fills to strategies exactly once, as incremental deltas.

        Routes both ORDER_FILLED and ORDER_PARTIAL_FILLED here.
        ``order.filled_quantity`` is CUMULATIVE; we apply only the delta
        versus what was already applied for this order_id. This makes a
        duplicate/redelivered event a no-op (no position double-count)
        and accounts partial fills as they happen, so a
        partial-then-cancelled order still tracks the real shares.
        """
        order = event.data
        if not hasattr(order, "symbol"):
            return

        order_id, key = order.order_id or "", _fill_key(order)
        cum_q = order.filled_quantity or 0
        cum_avg = order.filled_avg_price or Decimal("0")
        prev_q = self._applied_fills.get(key, 0)
        prev_avg = self._applied_avg.get(key, Decimal("0"))
        delta = cum_q - prev_q
        if delta <= 0:
            return  # duplicate event or no new shares

        # filled_avg_price is now the CUMULATIVE average on both the WS
        # and poller paths. Hand the strategy the delta's MARGINAL price
        # so its incremental weighted-average entry cost reconstructs the
        # true cumulative average exactly (and equals cum_avg on the
        # common single-fill case).
        if cum_q > 0:
            marginal = (cum_avg * cum_q - prev_avg * prev_q) / delta
        else:
            marginal = cum_avg
        self._applied_fills[key] = cum_q
        self._applied_avg[key] = cum_avg

        if getattr(order, "baseline_unknown", False) is True:
            order.baseline_unknown = False
            if (counted := await self._not_yet_counted(order, delta)) != delta:
                delta, marginal = counted, cum_avg
                if delta == 0:
                    await self._stage_only(order, cum_q >= (order.quantity or 0))
                    return

        for strategy in self._strategies:
            if order.symbol in strategy.symbols:
                fill = Fill(
                    order_id=order_id,
                    symbol=order.symbol,
                    market=order.market,
                    side=order.side,
                    quantity=delta,
                    price=marginal,
                    commission=Decimal("0"),
                    timestamp=datetime.now(),
                    metadata=getattr(order, "metadata", None) or {},
                    complete=cum_q >= (order.quantity or 0),
                    mostly=cum_q * 2 >= (order.quantity or 0),
                )
                await strategy.on_fill(fill)
                if self.on_position_changed is not None:
                    try:
                        await self.on_position_changed(strategy, order.symbol)
                    except Exception as e:
                        logger.warning(
                            f"[{order.symbol}] Could not persist state "
                            f"after fill: {e}"
                        )

    # The balance can trail a fill by some seconds
    BALANCE_PAUSES = (0, 2, 4)

    async def _not_yet_counted(self, order, delta: int) -> int:
        """How much of a first fill the strategies do not hold yet.

        For an order from before a restart whose state could not be read
        then: its fills may already be in the positions the broker reported.
        Applied again, a half-filled stop left the bot at 0 shares with the
        rest still in the account and no stop loss on it. What the broker
        holds now settles it.
        """
        strategy = next((s for s in self._strategies if order.symbol in s.symbols), None)
        if strategy is None:
            return delta
        held = strategy.get_position(order.symbol)
        missing = None
        for pause in self.BALANCE_PAUSES:
            await asyncio.sleep(pause)
            try:
                positions = await self.broker.get_positions(order.market)
            except Exception as e:
                logger.warning(f"[{order.symbol}] Positions not read: {e!r}")
                continue
            at_broker = sum(p.quantity for p in positions if p.symbol == order.symbol)
            missing = at_broker - held if order.side.value == "buy" else held - at_broker
            if missing >= delta:
                return delta
            # Less than the fill: counted already, or the balance is behind
        if missing is None:
            logger.error(
                f"[{order.symbol}] Cannot tell whether order {order.order_id} "
                f"was counted at the start; applying its fill"
            )
            return delta
        return max(0, min(delta, missing))

    async def _stage_only(self, order, complete: bool) -> None:
        """The shares are counted; the ladder rung they used up is not."""
        from src.bot.position_state import mark_stage_used

        for strategy in self._strategies:
            if order.symbol in strategy.symbols:
                mark_stage_used(
                    strategy, order.symbol, order.side.value,
                    getattr(order, "metadata", None) or {}, complete,
                    mostly=(order.filled_quantity or 0) * 2 >= (order.quantity or 0),
                )
                if self.on_position_changed is not None:
                    try:
                        await self.on_position_changed(strategy, order.symbol)
                    except Exception as e:
                        logger.warning(f"[{order.symbol}] Could not persist state: {e}")

    async def _emit_signal(self, signal: Signal, strategy_name: str) -> None:
        """Emit signal event"""
        await self.event_bus.publish(
            Event(
                event_type=EventType.SIGNAL_GENERATED,
                data={"signal": signal, "strategy": strategy_name},
                timestamp=datetime.now(),
                source="StrategyEngine",
            )
        )
        logger.info(
            f"Signal generated: {strategy_name} - {signal.signal_type.name} "
            f"{signal.symbol} (strength={signal.strength:.2f})"
        )

    def get_strategies(self) -> list[BaseStrategy]:
        """Get all registered strategies"""
        return self._strategies

    async def sync_positions(self) -> None:
        """Sync positions from broker to all strategies"""
        logger.info("Syncing positions from broker...")

        # Collect all unique markets from strategies
        markets: set[Market] = set()
        for strategy in self._strategies:
            markets.update(strategy.markets)

        # Fetch positions for each market
        all_positions: dict[str, Position] = {}
        answered: set[Market] = set()
        for market in markets:
            try:
                await asyncio.sleep(0.5)
                positions = await self.broker.get_positions(market)
                for pos in positions:
                    all_positions[pos.symbol] = pos
                answered.add(market)
                logger.info(f"Fetched {len(positions)} positions from {market.value}")
            except Exception as e:
                logger.error(f"Failed to fetch positions for {market.value}: {e}")
        self.synced_positions = all_positions
        self.synced_markets = answered

        if not all_positions:
            logger.info("No existing positions found")
            return

        # Sync to each strategy
        for strategy in self._strategies:
            for symbol in strategy.symbols:
                if symbol in all_positions:
                    pos = all_positions[symbol]
                    strategy.sync_position(
                        symbol=symbol,
                        quantity=pos.quantity,
                        avg_price=pos.avg_entry_price,
                    )

        logger.info(f"Position sync complete: {len(all_positions)} positions")
