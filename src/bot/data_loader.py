"""Data loading utilities for trading bot"""

from typing import TYPE_CHECKING
from datetime import datetime
from decimal import Decimal
import logging

from src.bot._utils import extract_symbols
from src.core.types import trade_action

if TYPE_CHECKING:
    from src.bot.core import TradingBot

logger = logging.getLogger(__name__)

# Equity snapshots kept in memory (dashboard_sync trims to the same)
EQUITY_MEMORY_POINTS = 1000


class DataLoaderMixin:
    """Mixin for data loading methods"""

    async def update_initial_rsi(self: "TradingBot") -> None:
        """Calculate and update initial RSI values from loaded historical data"""
        assert self.strategy_engine is not None
        logger.info("Calculating initial RSI values...")

        self.dashboard.rsi_values.clear()
        self.dashboard.rsi_prices.clear()

        for strategy in self.strategy_engine.get_strategies():
            for symbol in strategy.symbols:
                try:
                    if hasattr(strategy, "get_current_rsi"):
                        if (rsi := strategy.get_current_rsi(symbol)) is not None:
                            df = strategy.get_dataframe(symbol)
                            price = float(df["close"].iloc[-1]) if len(df) > 0 else None
                            market = strategy.market_for(symbol).value.upper()

                            self.dashboard.update_rsi(
                                symbol, rsi, price=price, market=market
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
            # Gate on what EVERY strategy has, not on the RSI ladder's
            # attributes — a strategy without stages (HA) still needs its
            # position mirror back, and skipping it is exactly the
            # "buying with no way out" case described above.
            if not (
                hasattr(strategy, "_positions")
                and hasattr(strategy, "symbols")
            ):
                continue

            for symbol in strategy.symbols:
                position = positions.get(symbol)
                if not position or position.quantity <= 0:
                    continue
                # Market is per symbol now, so compare against the symbol's
                # own market rather than one market for the whole strategy.
                symbol_market = strategy.market_for(symbol)
                if (
                    symbol_market is None
                    or position.market.upper() != symbol_market.value.upper()
                ):
                    continue

                # Quantity and cost basis are mirrors of broker truth, and a
                # rebuilt instance starts with them empty. Every exit path is
                # gated on `current_position > 0` while the buy path is not,
                # so skipping these leaves the strategy buying with no way
                # out — and the first buy fill then overwrites the real cost
                # basis with that fill price.
                strategy._positions[symbol] = int(position.quantity)
                if hasattr(strategy, "_entry_prices"):
                    strategy._entry_prices[symbol] = Decimal(
                        str(position.avg_price),
                    )

                if hasattr(strategy, "_buy_stages"):
                    strategy._buy_stages[symbol] = max(int(position.buy_stage), 1)
                    strategy._sell_stages[symbol] = max(int(position.sell_stage), 0)
                if hasattr(strategy, "_tp_stages"):
                    strategy._tp_stages[symbol] = max(
                        int(getattr(position, "tp_stage", 0)), 0,
                    )
                    strategy._sl_stages[symbol] = max(
                        int(getattr(position, "sl_stage", 0)), 0,
                    )
                last_buy_date = getattr(position, "last_buy_date", None)
                if (
                    hasattr(strategy, "_last_buy_time")
                    and isinstance(last_buy_date, str)
                    and last_buy_date
                ):
                    try:
                        strategy._last_buy_time[symbol] = datetime.fromisoformat(
                            last_buy_date
                        )
                    except ValueError:
                        pass
                last_sell_date = getattr(position, "last_sell_date", None)
                if (
                    hasattr(strategy, "_last_sell_time")
                    and isinstance(last_sell_date, str)
                    and last_sell_date
                ):
                    try:
                        strategy._last_sell_time[symbol] = datetime.fromisoformat(
                            last_sell_date
                        )
                    except ValueError:
                        pass
                restored += 1

        if restored:
            logger.info(f"Restored strategy stage state for {restored} positions")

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
                cost = float(f.price) * f.quantity
                pnl_pct = (
                    pnl / cost * 100
                    if pnl is not None and cost > 0 else None
                )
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
                    pnl_pct=round(pnl_pct, 2) if pnl_pct is not None else None,
                    timestamp=f.timestamp,
                )

            self.dashboard.calculate_performance()
            logger.info(f"Loaded {len(fills)} fills, performance calculated")
        except Exception as e:
            logger.warning(f"Failed to load fills: {e}")
