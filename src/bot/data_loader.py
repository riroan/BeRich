"""Data loading utilities for trading bot"""

from datetime import datetime, timedelta
from decimal import Decimal
from types import SimpleNamespace
from typing import TYPE_CHECKING
import logging

from src.bot._utils import extract_symbols, rsi_base_of
from src.bot.position_state import apply_position_record, reconcile_with_broker
from src.core import decisions
from src.core.types import Fill, Market, OrderSide, realized_pct, trade_action

if TYPE_CHECKING:
    from src.bot.core import TradingBot

logger = logging.getLogger(__name__)

# Equity snapshots kept in memory (dashboard_sync trims to the same)
EQUITY_MEMORY_POINTS = 1000
# How long the broker's share count has to differ from ours, unchanged and
# with no order of ours open, before it is taken over. Long enough for a
# balance that trails a fill, and for one odd answer to pass.
OUTSIDE_TRADE_AFTER = timedelta(minutes=2)
# Longest a balance can trail a fill of ours and be waited for
BALANCE_TRAILS = timedelta(minutes=15)
# How long KIS is asked again about a trade made outside the bot: over the
# hours the market is closed, and as far back as its orders are listed
BOOKING_TRIES = timedelta(hours=20)


def _adding_up_to(change: int, orders: list[dict]) -> list[dict]:
    """The newest orders in a row (of a list that starts with the newest)
    that together change a holding by ``change``."""
    for first in range(len(orders)):
        left = change
        for last in range(first, len(orders)):
            order = orders[last]
            left -= order["quantity"] if order["side"] == "buy" else -order["quantity"]
            if left == 0:
                return orders[first:last + 1]
    return []


class DataLoaderMixin:
    """Mixin for data loading methods"""

    async def update_initial_rsi(self: "TradingBot") -> None:
        """Calculate and update initial RSI values from loaded historical data"""
        assert self.strategy_engine is not None
        logger.info("Calculating initial RSI values...")

        self.dashboard.rsi_values.clear()
        self.dashboard.rsi_prices.clear()
        self.dashboard.rsi_bases.clear()

        for strategy in self.strategy_engine.get_strategies():
            for symbol in strategy.symbols:
                try:
                    if hasattr(strategy, "get_current_rsi"):
                        if (rsi := strategy.get_current_rsi(symbol)) is not None:
                            df = strategy.get_dataframe(symbol)
                            price = float(df["close"].iloc[-1]) if len(df) > 0 else None
                            market = strategy.market_for(symbol).value.upper()

                            self.dashboard.update_rsi(
                                symbol, rsi, price=price, market=market,
                                base=rsi_base_of(strategy, symbol),
                            )
                            logger.info(f"  [{symbol}] RSI: {rsi:.1f}")
                except Exception as e:
                    logger.error(f"Failed to calculate RSI for {symbol}: {e}")

    async def load_chart_history(self: "TradingBot") -> None:
        """Load price/RSI history from database on startup (enabled only)"""
        assert self.storage is not None
        try:
            # Only load history for enabled symbols
            configs = (
                await self.storage.get_all_strategy_configs()
            )
            enabled_symbols = {
                sym
                for cfg in configs if cfg["enabled"]
                for sym in extract_symbols(cfg["symbols"])
            }

            all_symbols = await self.storage.get_all_symbols_with_history()
            symbols = [s for s in all_symbols if s in enabled_symbols]
            logger.info(f"Loading chart history for {len(symbols)} symbols...")

            for symbol in symbols:
                history = await self.storage.get_price_rsi_history(symbol, limit=2000)

                for record in history:
                    if record["rsi"] is not None:
                        self.dashboard.add_price_point(
                            symbol=record["symbol"],
                            time=record["timestamp"],
                            open_=record["price"],
                            high=record["price"],
                            low=record["price"],
                            close=record["price"],
                        )
                        self.dashboard.add_rsi_point(
                            symbol=record["symbol"],
                            time=record["timestamp"],
                            rsi=record["rsi"],
                        )

                if history:
                    latest = history[-1]
                    if latest["rsi"] is not None:
                        self.dashboard.update_rsi(
                            symbol,
                            latest["rsi"],
                            price=latest.get("price"),
                            market=latest.get("market"),
                        )
                    logger.info(f"  [{symbol}] Loaded {len(history)} history points")

            logger.info("Chart history loaded successfully")
        except Exception as e:
            logger.warning(f"Failed to load chart history: {e}")

    async def load_equity_history(self: "TradingBot") -> None:
        """Load equity history from database for equity curve chart"""
        assert self.storage is not None
        try:
            # Only the tail: the in-memory list is trimmed to this many on the
            # next snapshot anyway, and the pages read their 90 days from the
            # DB. Loading the whole window first held every row at startup.
            history = await self.storage.get_equity_history(
                limit=EQUITY_MEMORY_POINTS,
            )
            self.dashboard.equity_history = history
            self.dashboard.cash_flows = await self.storage.get_cash_flows()
            logger.info(
                f"Loaded {len(history)} equity history points, "
                f"{len(self.dashboard.cash_flows)} cash flows"
            )
        except Exception as e:
            logger.warning(f"Failed to load equity history: {e}")

    async def load_current_positions(self: "TradingBot") -> None:
        """Load current positions from database into dashboard state."""
        if not self.storage:
            return

        try:
            positions = await self.storage.get_current_positions()
            self.dashboard.replace_positions_from_records(positions)
            logger.info(f"Loaded {len(positions)} current positions")
        except Exception as e:
            logger.warning(f"Failed to load current positions: {e}")

    def restore_strategy_state_from_positions(self: "TradingBot") -> None:
        """Rehydrate a strategy instance from DB-backed dashboard positions.

        Restores everything a freshly built instance is missing: the broker
        mirrors (quantity, cost basis) and the stage counters. Hot reload
        replaces instances without touching the broker, so this is the only
        thing standing between a param edit and a strategy that cannot exit.
        """
        if not self.strategy_engine:
            return

        restored = 0
        positions = self.dashboard.positions

        for strategy in self.strategy_engine.get_strategies():
            # Every strategy with a position mirror, not only the RSI ladder
            # ones — a strategy without stages (HA) still needs its quantity
            # back (see apply_position_record).
            if not (
                hasattr(strategy, "_positions")
                and hasattr(strategy, "symbols")
            ):
                continue

            for symbol in strategy.symbols:
                if apply_position_record(strategy, symbol, positions.get(symbol)):
                    restored += 1

        if restored:
            logger.info(f"Restored strategy stage state for {restored} positions")

    def reconcile_strategies_with_broker(self: "TradingBot") -> list[str]:
        """After a startup restore, let the broker's holdings win.

        The restore above reads the rows saved before the last shutdown.
        Whatever changed while the bot was down — a resting order that
        filled, a trade made in the KIS app — is in the broker's answer and
        not in those rows. Ladder counters stay as restored; quantity and
        cost basis follow the broker. Symbols in a market the broker could
        not be asked about are left alone. Returns one line per change.
        """
        engine = self.strategy_engine
        if not engine or engine.synced_markets is None:
            return []
        changed: list[str] = []
        for strategy in engine.get_strategies():
            if not hasattr(strategy, "_positions"):
                continue
            for symbol in strategy.symbols:
                if strategy.market_for(symbol) not in engine.synced_markets:
                    continue
                ours = int(strategy._positions.get(symbol, 0) or 0)
                basis = getattr(strategy, "_entry_prices", {}).get(symbol)
                position = engine.synced_positions.get(symbol)
                theirs = int(position.quantity) if position else 0
                if ours != theirs:
                    self.__dict__.setdefault("_changed_while_down", []).append(
                        (symbol, strategy.market_for(symbol), ours, theirs, basis),
                    )
                what = reconcile_with_broker(
                    strategy, symbol, engine.synced_positions.get(symbol),
                )
                if what:
                    changed.append(f"{symbol}: {what}")
                    logger.warning(f"[{symbol}] Reconciled with broker: {what}")
        return changed

    async def follow_outside_trades(
        self: "TradingBot", rows: list[dict], asked_at: datetime,
    ) -> None:
        """Notice shares bought or sold outside the bot (in the KIS app).

        The strategies count their own fills, and were compared with the
        broker at startup only. Shares sold by hand stayed "held": exits for
        them failed on every tick and the symbol was never bought again.
        Shares bought by hand had no stop loss until the next restart.

        ``rows`` is every US position the broker just listed, asked for at
        ``asked_at``. A symbol of ours with an order open, unanswered or
        just finished is left alone: there the difference is our own. A split
        changes the count without a trade and is taken over the same way.
        """
        engine, orders = self.strategy_engine, self.order_manager
        if not engine or not orders or getattr(orders, "_stopping", False):
            return
        broker = {row["symbol"]: row for row in rows}
        lines: list[str] = []
        for strategy in engine.get_strategies():
            if not isinstance(getattr(strategy, "_positions", None), dict):
                continue
            for symbol in list(strategy.symbols):
                if strategy.market_for(symbol) in (None, Market.KRX):
                    continue
                row = broker.get(symbol)
                ours = int(strategy._positions.get(symbol, 0) or 0)
                theirs = int(row["quantity"]) if row else 0
                before, moved_at = self._broker_counts.get(symbol, (theirs, None))
                if before != theirs:
                    moved_at = asked_at
                self._broker_counts[symbol] = (theirs, moved_at)
                if ours == theirs:
                    self._position_mismatch.pop(symbol, None)
                    continue
                seen = self._position_mismatch.get(symbol)
                if seen is None or seen[:2] != (ours, theirs):
                    self._position_mismatch[symbol] = (ours, theirs, asked_at)
                    continue
                if not orders.is_settled(symbol, seen[2]):
                    # Ours after all: start watching over once it is done
                    self._position_mismatch.pop(symbol, None)
                    continue
                if asked_at - seen[2] < OUTSIDE_TRADE_AFTER:
                    continue
                filled_at = orders.last_fill_at.get(symbol)
                if (
                    filled_at and ours >= 0 and asked_at - filled_at < BALANCE_TRAILS
                    and (moved_at is None or moved_at < filled_at)
                ):
                    # The broker's count has not moved since our own fill: it
                    # may just not show it yet. Taking it over would bring
                    # shares back that we sold, or drop ones we bought. Not
                    # for ever: a sale by hand just before we heard of ours
                    # moves the count only once, and looked like this for good.
                    continue
                self._position_mismatch.pop(symbol, None)
                basis = getattr(strategy, "_entry_prices", {}).get(symbol)
                if basis is None and (shown := self.dashboard.positions.get(symbol)):
                    basis = getattr(shown, "avg_price", None)
                what = reconcile_with_broker(
                    strategy, symbol, None if row is None else SimpleNamespace(
                        quantity=theirs,
                        avg_entry_price=Decimal(str(row["avg_price"])),
                    ),
                )
                logger.warning(f"[{symbol}] Changed outside the bot: {what}")
                decisions.record(
                    symbol, decisions.BLOCKED, "sell" if theirs < ours else "buy",
                    f"봇 밖에서 수량이 바뀜 — 보유 {ours}주 → {theirs}주로 맞춤",
                )
                await self._after_fill(strategy, symbol)
                booked = await self.book_outside_trades(
                    symbol, strategy.market_for(symbol), ours, theirs, basis,
                )
                lines.append(f"{symbol}: {ours}주 → {theirs}주{booked}")
        await self._follow_untraded(broker, asked_at)
        await self._book_again(asked_at)
        if lines and self.notifier:
            await self.notifier.send(
                "ℹ️ **봇 밖에서 보유 수량이 바뀐 종목을 증권사 잔고에 맞췄습니다**\n```\n"
                + "\n".join(lines[:15]) + "\n```",
            )

    async def _follow_untraded(
        self: "TradingBot", broker: dict[str, dict], asked_at: datetime,
    ) -> None:
        """Book trades by hand in holdings no strategy trades: switched off,
        or on no list. Nothing here counts their shares, so what the broker
        listed last time is compared with what it lists now."""
        assert self.strategy_engine is not None
        traded = {
            symbol for strategy in self.strategy_engine.get_strategies()
            for symbol in strategy.symbols
        }
        # Nothing noted yet: whatever is held now was held before
        first = "_untraded" not in self.__dict__
        known: dict[str, list] = self.__dict__.setdefault("_untraded", {})
        since: dict[str, datetime] = self.__dict__.setdefault("_untraded_since", {})
        for symbol in {*known, *broker} - traded:
            row = broker.get(symbol)
            quantity = int(row["quantity"]) if row else 0
            before = known.get(symbol)
            if before is None and row and not first:
                before = [0, 0.0, str(row["market"]).lower()]       # new in the account
            if before is None or before[0] == quantity:
                since.pop(symbol, None)
            else:
                # As above: not on the first sight of it
                if asked_at - since.setdefault(symbol, asked_at) < OUTSIDE_TRADE_AFTER:
                    continue
                since.pop(symbol)
                await self.book_outside_trades(
                    symbol, Market(before[2]), before[0], quantity, before[1] or None,
                )
            if row and quantity:
                known[symbol] = [quantity, float(row["avg_price"]), str(row["market"]).lower()]
            else:
                known.pop(symbol, None)
        # Kept for the traded ones as well: once switched off, a change is
        # one from what they had, not from nothing
        off, self._was_off = self.__dict__.get("_was_off", set()), {*known, *broker} - traded
        for symbol in traded:
            row, before = broker.get(symbol), known.get(symbol)
            quantity = int(row["quantity"]) if row else 0
            if symbol in off and before and before[0] != quantity:
                # Switched on again just then: it starts with the count of now
                await self.book_outside_trades(
                    symbol, Market(before[2]), before[0], quantity, before[1] or None,
                )
            if row and quantity:
                known[symbol] = [
                    int(row["quantity"]), float(row["avg_price"]), str(row["market"]).lower(),
                ]
            else:
                known.pop(symbol, None)

    async def _book_again(self: "TradingBot", now: datetime) -> None:
        """Trades by hand KIS could not be asked about when they were seen."""
        waiting: list[tuple] = self.__dict__.setdefault("_outside_unbooked", [])
        self._outside_unbooked = []
        for since, *change in waiting:
            if now - since < BOOKING_TRIES:
                await self.book_outside_trades(*change, since=since)

    async def book_outside_trades(
        self: "TradingBot", symbol: str, market: Market, ours: int, theirs: int, basis,
        since: datetime | None = None,
    ) -> str:
        """Put trades made in the KIS app into the trade history.

        They only ever showed in the share count: no row, no profit or loss,
        and nothing in the tax estimate. KIS lists every order of the
        account; the newest ones that are not ours and add up to the change
        are what happened. When none do (shares moved in, a split), nothing
        is recorded. Returns a few words for the message.
        """
        finder = getattr(self.broker, "orders_of_others", None)
        change = theirs - ours
        if not callable(finder) or not self.storage or not change:
            return ""
        now = datetime.now()
        try:
            ids = await self.storage.get_order_ids_since(now - timedelta(days=5))
            booked: dict[str, int] = {}
            for old in await self.storage.get_fills(now - timedelta(days=5), now, symbol):
                booked[old.order_id] = booked.get(old.order_id, 0) + old.quantity
            # A part of one may have been taken over before the rest filled
            others = [
                {**order, "quantity": left} for order in await finder(symbol, market, ids)
                if (left := order["quantity"] - booked.get(order["order_id"], 0)) > 0
            ]
            trades = _adding_up_to(change, others)
            if not trades:
                if others:
                    seen = ", ".join(
                        f"{t['order_id']} {t['side']} {t['quantity']}" for t in others
                    )
                    logger.info(
                        f"[{symbol}] Changed by {change:+d}, not explained by the "
                        f"orders that are not ours: {seen}"
                    )
                return ""

            held, cost = max(ours, 0), Decimal(str(basis)) if basis else None
            words = []
            for trade in reversed(trades):
                price, quantity = Decimal(str(trade["price"])), trade["quantity"]
                sold = trade["side"] == "sell"
                pnl = (price - cost) * quantity if sold and cost else None
                if not sold:
                    cost = (cost * held + price * quantity) / (held + quantity) if cost else price
                held = max(held + (-quantity if sold else quantity), 0)
                fill = Fill(
                    order_id=trade["order_id"], symbol=symbol, market=market,
                    side=OrderSide.SELL if sold else OrderSide.BUY,
                    quantity=quantity, price=price, commission=Decimal("0"),
                    timestamp=(trade["at"] or now).replace(microsecond=0),
                    pnl=pnl, reason="manual",
                )
                await self.storage.save_fill(fill)
                self.dashboard.add_trade_log(
                    symbol=symbol, market=market.value.upper(),
                    action=trade_action(trade["side"], "manual"),
                    price=float(price), quantity=quantity, trigger_rule="manual",
                    pnl=float(pnl) if pnl is not None else None,
                    pnl_pct=realized_pct(pnl, price, quantity),
                    timestamp=fill.timestamp,
                )
                words.append(
                    f"{'매도' if sold else '매수'} {quantity}주 @ ${price:,.2f}"
                    + (f", 손익 {'+' if pnl >= 0 else '-'}${abs(pnl):,.2f}" if pnl is not None else "")
                )
            return f" ({'; '.join(words)})"
        except Exception as e:
            logger.warning(f"[{symbol}] Trades outside the bot not recorded yet: {e!r}")
            self.__dict__.setdefault("_outside_unbooked", []).append(
                (since or now, symbol, market, ours, theirs, basis),
            )
            return ""

    async def load_fills(self: "TradingBot") -> None:
        """Load fills from database for performance calculation and trade logs"""
        assert self.storage is not None
        try:
            fills = await self.storage.get_all_fills()
            self.dashboard.fills = [
                {
                    "order_id": f.order_id,
                    "symbol": f.symbol,
                    "market": f.market.value if f.market else None,
                    "side": f.side.value if f.side else None,
                    "quantity": f.quantity,
                    "price": float(f.price),
                    "commission": float(f.commission),
                    "pnl": float(f.pnl) if f.pnl is not None else None,
                    "timestamp": f.timestamp.isoformat() if f.timestamp else None,
                }
                for f in fills
            ]

            # Populate trade_logs from fills for Trades page. The persisted
            # `reason` restores the partial_sell / stop_loss label so it
            # survives a restart (NULL reason on old rows → plain buy/sell).
            for f in fills:
                side_val = f.side.value if f.side else "buy"
                action = trade_action(side_val, f.reason)
                pnl = float(f.pnl) if f.pnl is not None else None
                self.dashboard.add_trade_log(
                    symbol=f.symbol,
                    market=f.market.value.upper() if f.market else "US",
                    action=action,
                    price=float(f.price),
                    quantity=f.quantity,
                    rsi=f.rsi,
                    trigger_rule=f.reason or "historical",
                    result="success",
                    pnl=pnl,
                    pnl_pct=realized_pct(pnl, f.price, f.quantity),
                    timestamp=f.timestamp,
                )

            self.dashboard.calculate_performance()
            logger.info(f"Loaded {len(fills)} fills, performance calculated")
        except Exception as e:
            logger.warning(f"Failed to load fills: {e}")
