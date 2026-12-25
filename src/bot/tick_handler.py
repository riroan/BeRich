"""Tick handler for trading bot"""

import asyncio
from datetime import datetime, timedelta
from typing import TYPE_CHECKING
import logging

from src.bot._utils import extract_symbols, extract_symbol_markets, rsi_base_of
from src.bot.position_state import (
    apply_position_record, clear_symbol_state, snapshot_symbol_state,
)
from src.core.events import Event, EventType
from src.core.types import Bar
from src.utils.scheduler import daytime_tag, settled_bars

if TYPE_CHECKING:
    from src.bot.core import TradingBot

logger = logging.getLogger(__name__)

# A symbol whose daily bars failed to load is retried after this long,
# doubling each time up to the maximum
HISTORY_RETRY_BASE = timedelta(minutes=2)
HISTORY_RETRY_MAX = timedelta(hours=1)
# Shortest gap between automatic strategy reloads
RELOAD_RETRY_AFTER = timedelta(minutes=5)


class TickHandlerMixin:
    """Mixin for tick handling methods"""

    async def on_tick(self: "TradingBot") -> None:
        """Called every minute - fetch prices and check strategies"""
        assert self.strategy_engine is not None
        if getattr(self.dashboard, 'debug_freeze', False):
            return
        await self._warmup.log_status()
        # React to US session changes: RSI base slide + stop-loss re-price.
        await self._handle_session_transition()
        await self.update_dashboard_status()
        await self.update_dashboard_positions()
        # Orders whose submission got no answer: look for them again, whether
        # or not the signal that caused them is still there. And cancels
        # that did not go through at the session change.
        for name in ("resolve_unconfirmed", "retry_failed_cancels"):
            follow_up = getattr(self.order_manager, name, None)
            if follow_up is not None:
                try:
                    await follow_up()
                except Exception as e:
                    logger.warning(f"Order follow-up {name} failed: {e!r}")
        # Symbol reconciliation runs in _config_sync_loop (market-independent),
        # not here — on_tick is gated behind is_market_open().

        logger.debug(f"Tick: {datetime.now():%H:%M:%S}")

        for strategy in self.strategy_engine.get_strategies():
            for symbol in list(strategy.symbols):
                # Switched off or moved while this tick was going on
                if symbol in strategy.symbols:
                    await self._process_symbol_tick(strategy, symbol)

        self.health.end_tick()
        await self._report_broker_faults()
        self.health.forget_others({
            symbol for strategy in self.strategy_engine.get_strategies()
            for symbol in strategy.symbols
        })
        self.dashboard.update_system_status(
            auto_trading=await self._warmup.is_complete(),
            **self.health.summary(),
        )

        await self.broadcast_tick_update()

    async def _report_broker_faults(self: "TradingBot") -> None:
        """Tell Discord what the tick could not get.

        With KIS down every symbol fails, and each one had its own message:
        twenty for one fault, and none for its end. That is one message now,
        and one when it answers again.
        """
        errors, self.health.price_errors = self.health.price_errors, []
        if not self.notifier:
            return
        since = self.health.down_since
        if since is not None:
            # Told only once it has arrived: when the network drops, Discord
            # is out of reach as well, and the one message would be lost
            if self.health.outage_told is None and (
                await self.notifier.notify_broker_outage(
                    since, errors[-1][1] if errors else "",
                )
            ):
                self.health.outage_told = since
            return
        if self.health.outage_told is not None:
            began, self.health.outage_told = self.health.outage_told, None
            await self.notifier.notify_broker_recovered(began, datetime.now())
        if unread := self.health.unread_markets:
            await self.notifier.notify_account_error(
                error=(
                    f"보유 종목을 조회하지 못하고 있습니다 ({', '.join(unread)}). "
                    f"조회될 때까지 이 시장은 손절을 포함한 매도가 나가지 않습니다."
                ),
            )
        for symbol, error in errors:
            await self.notifier.notify_data_fetch_failed(symbol=symbol, error=error)

    async def _sync_enabled_symbols(self: "TradingBot") -> None:
        """Bring the running strategies in line with strategy_configs.

        Runs every few seconds whether or not the market is open. Symbols
        are added to and removed from running instances here; a strategy
        that has no instance yet, and history that failed to load, are
        picked up at the end.
        """
        assert self.storage is not None
        assert self.strategy_engine is not None
        assert self.broker is not None
        try:
            from collections import defaultdict

            configs = (
                await self.storage.get_all_strategy_configs()
            )
            symbols_by_strategy: dict = defaultdict(set)
            order: dict = defaultdict(list)
            markets_by_strategy: dict = defaultdict(dict)
            for cfg in configs:
                if not cfg["enabled"]:
                    continue
                listed = extract_symbols(cfg["symbols"])
                symbols_by_strategy[cfg["name"]].update(listed)
                order[cfg["name"]].extend(listed)
                markets_by_strategy[cfg["name"]].update(
                    extract_symbol_markets(cfg)
                )

            strategies = list(self.strategy_engine.get_strategies())
            # What each instance knows about the symbols it holds, taken
            # before anything changes: a symbol moving to another strategy
            # has to take its quantity, cost basis and ladder stages along.
            # The receiving instance used to start from nothing — no stop
            # loss, no sells, and a fresh stage-1 buy on top of the shares.
            held: dict = {}
            for strategy in strategies:
                for symbol in list(strategy.symbols):
                    if (state := snapshot_symbol_state(strategy, symbol)) is not None:
                        held[symbol] = state

            changed = False
            for strategy in strategies:
                name = strategy.name_with_market
                enabled = symbols_by_strategy.get(name, set())
                current = set(strategy.symbols)

                if enabled != current:
                    changed = True
                    added = enabled - current
                    removed = current - enabled
                    # In the order of the Symbols page. The first in line
                    # gets the cash when several want to buy, and a set's
                    # order is a different one after every start.
                    strategy.symbols = list(dict.fromkeys(order[name]))
                    # A newly enabled symbol brings its own market with it —
                    # without this the bar fetch below has no market to use.
                    strategy.symbol_markets = {
                        sym: mkt
                        for sym, mkt in markets_by_strategy[name].items()
                        if sym in enabled
                    }

                    for symbol in removed:
                        # Park what the instance knew in case the symbol
                        # comes back (switched off and on again), then
                        # forget it so stale counters cannot resurface.
                        if (state := held.get(symbol)) is not None:
                            self._parked_symbol_state[symbol] = state
                        # Re-entry and re-arm timers outlive the position,
                        # so they are kept for a flat symbol as well
                        self.park_symbol_timers(strategy, symbol)
                        clear_symbol_state(strategy, symbol)
                        self.dashboard.rsi_values.pop(symbol, None)
                        self.dashboard.rsi_prices.pop(symbol, None)
                        self.dashboard.rsi_bases.pop(symbol, None)
                        if not any(symbol in on for on in symbols_by_strategy.values()):
                            self.forget_price(symbol)   # off, not moved

                    for symbol in added:
                        if apply_position_record(
                            strategy, symbol, self._state_for_added_symbol(symbol, held),
                        ):
                            logger.info(
                                f"[{symbol}] Position state carried into {name}"
                            )
                        self._parked_symbol_state.pop(symbol, None)
                        self.unpark_symbol_timers(strategy, symbol)

                    logger.info(
                        f"[{name}] Symbols synced: "
                        f"{sorted(enabled)}"
                    )
                elif (listed := list(dict.fromkeys(order[name]))) != strategy.symbols:
                    # The same symbols in another order: who buys first when
                    # cash is short
                    strategy.symbols = listed
                    logger.info(f"[{name}] Order is now {listed}")

            if changed:
                # A symbol switched off has its ladder state only in memory
                # and in this document; it must not wait for the next save
                await self.save_runtime_state()
            await self._load_missing_history()
            await self._reload_if_out_of_step(configs)
        except Exception as e:
            logger.warning(f"Symbol sync error: {e}")

    def _state_for_added_symbol(self: "TradingBot", symbol: str, held: dict):
        """Where a symbol that just joined a strategy gets its state from.

        First choice: the instance that held it a moment ago (a move). Then
        what was parked when it was last removed — only if the broker still
        shows the same quantity, since anything else means it was traded in
        between. Otherwise the broker-backed dashboard record.
        """
        record = self.dashboard.positions.get(symbol)
        def with_basis(state):
            if state.avg_price is None and record is not None:
                # The instance it comes from keeps no cost basis (HA flip,
                # momentum); the broker-backed record has the real one
                state.avg_price = getattr(record, "avg_price", None)
            return state

        if (state := held.get(symbol)) is not None:
            return with_basis(state)
        parked = self._parked_symbol_state.get(symbol)
        if (
            parked is not None and record is not None
            and int(record.quantity) == int(parked.quantity)
        ):
            return with_basis(parked)
        return record

    async def _load_missing_history(self: "TradingBot") -> None:
        """Fetch daily bars for any traded symbol that has none.

        Without bars a symbol has no RSI and produces no signal at all — not
        even a stop loss — and one failed request at startup or when the
        symbol was added used to leave it that way until the next restart.
        Each symbol is retried with a growing delay, and a held one that
        stays without bars is reported.
        """
        assert self.strategy_engine is not None
        assert self.broker is not None
        now = datetime.now()
        for strategy in list(self.strategy_engine.get_strategies()):
            has_history = getattr(strategy, "has_history", None)
            if not callable(has_history):
                continue
            for symbol in list(strategy.symbols):
                key = (strategy.name_with_market, symbol)
                if has_history(symbol):
                    self._history_retry.pop(key, None)
                    continue
                attempts, not_before = self._history_retry.get(key, (0, now))
                if now < not_before:
                    continue
                try:
                    await asyncio.sleep(0.5)
                    bars = await self.broker.get_historical_bars(
                        symbol=symbol,
                        market=strategy.market_for(symbol),
                        days=strategy.history_window + 1,
                    )
                    bars = self.split_adjusted(symbol, settled_bars(bars))
                    if not bars:
                        raise ValueError("no bars returned")
                    strategy.initialize({symbol: bars})
                    self._history_retry.pop(key, None)
                    logger.info(f"[{symbol}] Loaded {len(bars)} daily bars")
                except Exception as e:
                    delay = min(
                        HISTORY_RETRY_BASE * (2 ** attempts), HISTORY_RETRY_MAX,
                    )
                    self._history_retry[key] = (attempts + 1, now + delay)
                    logger.error(
                        f"[{symbol}] No price history ({e}); no signals until "
                        f"it loads. Retrying in {delay.total_seconds() / 60:.0f} min"
                    )
                    if self.notifier and strategy.get_position(symbol) > 0:
                        await self.notifier.notify_account_error(
                            error=(
                                f"{symbol} 과거 시세를 불러오지 못했습니다. "
                                f"불러올 때까지 손절을 포함한 모든 신호가 "
                                f"나가지 않습니다. 자동으로 다시 시도합니다."
                            ),
                        )

    async def _reload_if_out_of_step(self: "TradingBot", configs: list) -> None:
        """Rebuild strategies when the running set does not match the DB.

        Two cases reach here. A strategy created with no symbols has no
        instance, and adding symbols on the Symbols page did not create one
        — it showed as active and traded nothing until a restart. And a
        reload that failed (a history request died) kept the old instance
        and was never tried again, while the dashboard showed the new
        settings as saved.
        """
        assert self.strategy_engine is not None
        wanted = {
            cfg["name"] for cfg in configs
            if cfg["enabled"] and extract_symbols(cfg["symbols"])
        }
        running = {
            s.name_with_market for s in self.strategy_engine.get_strategies()
        }
        if wanted == running and not self._reload_retry_pending:
            return
        now = datetime.now()
        if now < self._reload_not_before:
            return
        self._reload_not_before = now + RELOAD_RETRY_AFTER
        logger.info(
            f"Strategies out of step with the DB (wanted {sorted(wanted)}, "
            f"running {sorted(running)}) — reloading"
        )
        await self.reload_strategies()
        # The wait above is for a reload that did not get there. One that
        # did leaves the next edit free to apply at once: a strategy's only
        # symbol switched off and back on used to sit out up to five
        # minutes, trading nothing, behind the reload that had dropped it.
        running = {
            s.name_with_market for s in self.strategy_engine.get_strategies()
        }
        if running == wanted and not self._reload_retry_pending:
            self._reload_not_before = datetime.min

    async def _process_symbol_tick(self: "TradingBot", strategy, symbol: str) -> None:
        """Process tick for a single symbol"""
        assert self.broker is not None
        assert self.storage is not None
        try:
            # Once, for all of this: the symbol can be switched off while
            # the quote is on its way, and then has no market any more
            market = strategy.market_for(symbol)
            # Rate limit: wait between API calls
            await asyncio.sleep(1)

            try:
                price = await self.broker.get_current_price(symbol, market)
            except Exception as e:
                logger.error(f"Error fetching {symbol}: {e!r}")
                self.health.note_price(symbol, False)
                self.health.price_errors.append((symbol, str(e) or repr(e)))
                return
            self.health.note_price(symbol, bool(price and price > 0))

            if not price or price <= 0:
                logger.warning(f"[{symbol}] Invalid price: {price}")
                return
            if symbol not in strategy.symbols or market is None:
                return

            if not await self.price_is_plausible(strategy, symbol, float(price)):
                return
            if hasattr(strategy, "update_daily_close"):
                strategy.update_daily_close(symbol, float(price))

            bar = Bar(
                symbol=symbol,
                market=market,
                open=price,
                high=price,
                low=price,
                close=price,
                volume=0,
                timestamp=datetime.now(),
                timeframe="1d",
            )

            await self.event_bus.publish(
                Event(
                    event_type=EventType.BAR_UPDATE,
                    data=bar,
                    timestamp=datetime.now(),
                    source="Scheduler",
                )
            )

            rsi = None
            rsi_str = ""
            if hasattr(strategy, "get_current_rsi"):
                if (rsi := strategy.get_current_rsi(symbol)) is not None:
                    rsi_str = f" | RSI: {rsi:.1f}"

            store_error = None
            try:
                await self.storage.save_price_rsi(
                    symbol=symbol, market=market, price=price, rsi=rsi,
                )
            except Exception as e:
                # The chart misses a point; the price itself is good, and
                # the dashboard must not stand still over it
                store_error = e

            if rsi is not None:
                self.dashboard.update_rsi(
                    symbol, rsi, price=float(price),
                    market=market.value.upper(), base=rsi_base_of(strategy, symbol),
                )
                self.dashboard.add_rsi_point(symbol, datetime.now(), rsi)
                self.dashboard.add_price_point(
                    symbol=symbol,
                    time=datetime.now(),
                    open_=float(price),
                    high=float(price),
                    low=float(price),
                    close=float(price),
                )

            self.dashboard.last_price_update = datetime.now()
            # 주간거래 세션 tick은 로그에서 바로 구분되도록 마커를 붙인다
            # (정규 외 시간엔 BAQ/BAY/BAA venue로 시세 조회 — 별도 추적용).
            logger.info(
                f"{daytime_tag(self._last_session)}[{symbol}] "
                f"Price: {price:,}{rsi_str}"
            )
            if store_error is not None:
                logger.error(f"[{symbol}] Price not stored: {store_error}")
                if self.notifier:
                    await self.notifier.notify_data_fetch_failed(
                        symbol=symbol, error=f"시세 저장 실패: {store_error}",
                    )

        except Exception as e:
            logger.error(f"Error processing {symbol}: {e}")
            if self.notifier:
                await self.notifier.notify_data_fetch_failed(
                    symbol=symbol,
                    error=str(e),
                )
