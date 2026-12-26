"""Dashboard synchronization for trading bot"""

import time
import asyncio
from datetime import datetime
from decimal import Decimal
from functools import cached_property
from typing import TYPE_CHECKING
import logging

from src.bot.health import BotHealth
from src.bot.position_state import stage_fields
from src.core.types import Market, Position
from src.strategy.rsi_rules import as_levels
from src.web.app import NO_STOP_PCT, broadcast_update

if TYPE_CHECKING:
    from src.bot.core import TradingBot

logger = logging.getLogger(__name__)

# How far from the stop line (points of P&L) a position has to get before
# "손절 임박" may be sent for it again; it is sent at 2
STOP_ALERT_REARM = 4.0
# Less than this share of the account left to buy with is worth a message
LOW_CASH_PCT = 10.0


class DashboardSyncMixin:
    """Mixin for dashboard synchronization methods"""

    # Set by TradingBot.__init__
    _equity_save_seconds: float
    _equity_saved_at: float | None

    @cached_property
    def health(self) -> BotHealth:
        """What the broker answered lately (see BotHealth)."""
        return BotHealth()

    async def update_dashboard_positions(self: "TradingBot") -> None:
        """Update dashboard with current positions"""
        try:
            strategy_states = self._get_strategy_states()
            self.dashboard.set_rsi_thresholds(strategy_states)

            # Skip KRX entirely when running US-only — fetching KRX
            # positions/balance every tick is pure wasted API there.
            us_only = bool(self.scheduler and self.scheduler.us_only)
            markets = [Market.NASDAQ, Market.NYSE, Market.AMEX]
            if not us_only:
                markets.insert(0, Market.KRX)

            stored_positions = False
            storage_failed = False
            asked_at = datetime.now()
            answers: dict[Market, list[dict]] = {}
            for market in markets:
                positions = await self._update_market_positions(
                    market,
                    strategy_states,
                )
                if positions is not None:
                    answers[market] = positions
                    self.dashboard.replace_positions_from_records(
                        positions,
                        market=market.value.upper(),
                    )
                    if self.storage:
                        try:
                            replace_positions = (
                                self.storage.replace_current_positions_for_market
                            )
                            changed = await replace_positions(market, positions)
                            stored_positions = stored_positions or changed
                            # NOTE: price_rsi는 tick 경로(_process_symbol_tick)가
                            # 단일 소스로 기록한다. 여기서 잔고 API 평가가
                            # (ovrs_now_pric1)를 추가로 저장하면 같은 테이블에
                            # 출처/정밀도 다른 가격이 섞이고, 그 행의 rsi는 tick
                            # 가격으로 계산된 값이라 (가격,rsi)가 어긋난다 →
                            # 차트 빗살/노이즈. 그래서 저장하지 않는다.
                        except Exception as e:
                            storage_failed = True
                            logger.warning(
                                "Failed to save current positions for "
                                f"{market.value}: {e}"
                            )
                await asyncio.sleep(1)

            if stored_positions and not storage_failed:
                await self.load_current_positions()

            await self._update_balances(us_only)

            us_rows = [
                row for market, rows in answers.items()
                if market != Market.KRX for row in rows
            ]
            if len(answers) == len(markets):
                # The risk limits are in USD; a symbol missing because its
                # market did not answer would look sold
                if self.risk_manager:
                    self.risk_manager.update_positions([
                        Position(
                            symbol=row["symbol"], market=Market(row["market"].lower()),
                            quantity=row["quantity"],
                            avg_entry_price=Decimal(str(row["avg_price"])),
                            current_price=Decimal(str(row["current_price"])),
                            unrealized_pnl=Decimal(str(row["pnl"])),
                        )
                        for row in us_rows
                    ], asked_at)
                try:
                    await self.follow_outside_trades(us_rows, asked_at)
                except Exception as e:
                    logger.warning(f"Position comparison failed: {e!r}")

        except Exception as e:
            logger.warning(f"Error updating dashboard positions: {e!r}")

    async def persist_symbol_state(self: "TradingBot", strategy, symbol: str) -> None:
        """Save one symbol's ladder state right after a fill changed it.

        Stages used to reach the database only with the next tick's sweep.
        A fill followed by a restart before that tick — a deploy, or the
        last tick before the market closed — came back with the old stage
        and fired the same rung again.
        """
        fields = stage_fields(strategy, symbol)
        if fields is None:
            return  # flat, or a strategy without ladders: the sweep handles it
        position = self.dashboard.positions.get(symbol)
        if position is not None:
            for key, value in fields.items():
                if hasattr(position, key):
                    setattr(position, key, value)
        if self.storage:
            await self.storage.update_current_position_state(symbol, fields)

    async def persist_all_symbol_states(self: "TradingBot") -> None:
        """Shutdown: write every held symbol's ladder state one last time."""
        if not self.strategy_engine:
            return
        for strategy in self.strategy_engine.get_strategies():
            for symbol in list(getattr(strategy, "symbols", [])):
                try:
                    await self.persist_symbol_state(strategy, symbol)
                except Exception as e:
                    logger.warning(f"[{symbol}] Could not save ladder state: {e}")

    def _get_strategy_states(self: "TradingBot") -> dict:
        """Get strategy states for all symbols"""
        assert self.strategy_engine is not None
        strategy_states = {}
        for strategy in self.strategy_engine.get_strategies():
            if hasattr(strategy, "_buy_stages"):
                # Same key-existence rule as rsi_mean_reversion.py: only a
                # missing key falls back to the scalar. An explicitly empty
                # ladder means "no stop loss armed" — falling back on `or`
                # would misreport the old scalar as still active once the
                # user clears the ladder in settings. -1000 is unreachable
                # by any real PnL, so distance_to_stop alerts never fire.
                if "stop_loss_levels" in strategy.params:
                    _sl_levels = strategy.params["stop_loss_levels"]
                else:
                    _sl_levels = as_levels(
                        strategy.params.get("stop_loss", -10),
                    )
                _buy_levels = strategy.params.get(
                    "avg_down_levels", [(30, 0.5), (25, 0.3), (20, 0.2)]
                )
                _sell_levels = strategy.params.get(
                    "sell_levels", [(70, 0.3), (75, 0.4), (80, 0.5)]
                )
                for symbol in strategy.symbols:
                    # The rung that stops this symbol out next. The first
                    # one stayed on show after it had fired: the position
                    # read "Past stop" for good, and nothing warned of the
                    # second. With every rung used no stop is armed until
                    # the ladder's cooldown has passed.
                    _sl_stage = getattr(strategy, "_sl_stages", {}).get(symbol, 0)
                    _sl_pct = (
                        _sl_levels[_sl_stage][0]
                        if _sl_levels and _sl_stage < len(_sl_levels)
                        else NO_STOP_PCT
                    )
                    strategy_states[symbol] = {
                        # First rungs of each ladder — the dashboard's buy/sell
                        # candidate bands sit ±5 RSI around them.
                        "buy_1": _buy_levels[0][0] if _buy_levels else None,
                        "buy_2": (
                            _buy_levels[1][0] if len(_buy_levels) > 1 else None
                        ),
                        "sell_1": _sell_levels[0][0] if _sell_levels else None,
                        "sell_2": (
                            _sell_levels[1][0] if len(_sell_levels) > 1 else None
                        ),
                        "buy_stage": strategy._buy_stages.get(symbol, 0),
                        "sell_stage": strategy._sell_stages.get(symbol, 0),
                        "tp_stage": getattr(
                            strategy, "_tp_stages", {},
                        ).get(symbol, 0),
                        "sl_stage": _sl_stage,
                        "max_buy_stages": len(_buy_levels),
                        "max_sell_stages": len(_sell_levels),
                        # At least a day, as the strategy counts it
                        "stage_cooldown_days": max(
                            int(strategy.params.get("cooldown_days", 1)), 1,
                        ),
                        "last_buy_time": strategy._last_buy_time.get(symbol),
                        "last_sell_time": getattr(
                            strategy, "_last_sell_time", {},
                        ).get(symbol),
                        "stop_loss_pct": _sl_pct,
                    }
        return strategy_states

    async def _update_market_positions(
        self: "TradingBot", market: Market, strategy_states: dict
    ) -> list[dict] | None:
        """Update positions for a specific market"""
        assert self.broker is not None
        try:
            try:
                positions = await self.broker.get_positions(market)
            except Exception:
                self.health.note_positions(market.value.upper(), False)
                raise
            self.health.note_positions(market.value.upper(), True)
            dashboard_positions = []
            for pos in positions:
                rsi = self.dashboard.rsi_values.get(pos.symbol)
                state = strategy_states.get(pos.symbol, {})
                last_buy_date = None
                if state.get("last_buy_time"):
                    last_buy_date = state["last_buy_time"].isoformat(
                        timespec="seconds"
                    )
                last_sell_date = None
                if state.get("last_sell_time"):
                    last_sell_date = state["last_sell_time"].isoformat(
                        timespec="seconds"
                    )

                pnl_pct = 0
                if pos.avg_entry_price > 0:
                    pnl_pct = float(
                        (pos.current_price - pos.avg_entry_price)
                        / pos.avg_entry_price
                        * 100
                    )

                stop_loss_pct = state.get("stop_loss_pct", -10.0)
                pnl = float(
                    (pos.current_price - pos.avg_entry_price) * pos.quantity
                )
                dashboard_positions.append({
                    "symbol": pos.symbol,
                    "market": market.value.upper(),
                    "quantity": pos.quantity,
                    "avg_price": float(pos.avg_entry_price),
                    "current_price": float(pos.current_price),
                    "pnl": pnl,
                    "pnl_pct": pnl_pct,
                    "rsi": rsi,
                    "buy_stage": state.get("buy_stage", 0),
                    "sell_stage": state.get("sell_stage", 0),
                    "tp_stage": state.get("tp_stage", 0),
                    "sl_stage": state.get("sl_stage", 0),
                    "max_buy_stages": state.get("max_buy_stages", 3),
                    "max_sell_stages": state.get("max_sell_stages", 3),
                    "stage_cooldown_days": state.get("stage_cooldown_days", 0),
                    "last_buy_date": last_buy_date,
                    "last_sell_date": last_sell_date,
                    "stop_loss_pct": stop_loss_pct,
                    "stop_loss_distance": pnl_pct - stop_loss_pct,
                })

                await self._check_stop_loss_alert(pos, pnl_pct, stop_loss_pct)
            return dashboard_positions

        except Exception as e:
            logger.warning(f"Failed to update positions for {market.value}: {e!r}")
            return None

    async def _check_stop_loss_alert(
        self: "TradingBot", pos, pnl_pct: float, stop_loss_pct: float
    ) -> None:
        """Check and send stop loss alerts"""
        distance_to_stop = pnl_pct - stop_loss_pct
        alert_attr = f"_stop_loss_alert_{pos.symbol}"

        if distance_to_stop <= 2.0 and distance_to_stop > 0:
            if self.notifier and not hasattr(self, alert_attr):
                await self.notifier.notify_stop_loss_imminent(
                    symbol=pos.symbol,
                    current_pnl_pct=pnl_pct,
                    stop_loss_pct=stop_loss_pct,
                    distance_pct=distance_to_stop,
                )
                setattr(self, alert_attr, True)
        elif distance_to_stop > STOP_ALERT_REARM and hasattr(self, alert_attr):
            # Only once it has moved clear of the line. Re-arming at the
            # same 2 points sent the alert again on every wobble across it:
            # thirty messages in an hour for one position.
            delattr(self, alert_attr)

    async def _fetch_and_apply_balance(
        self: "TradingBot", market: Market,
    ) -> dict:
        """Fetch balance for market and update corresponding dashboard fields"""
        assert self.broker is not None
        # Before the request: an order sent while it is under way may or may
        # not be in the answer, and is then counted as not
        asked_at = datetime.now()
        balance = await self.broker.get_account_balance(market)
        logger.debug(f"{market.value} balance response: {balance}")
        # Only the numbers the broker alone can know are carried over. P&L is
        # not among them: dashboard.pnl_krw/pnl_usd are derived from the
        # position rows so a header and the table under it cannot disagree.
        # See DashboardState._unrealized_pnl.
        if market == Market.KRX:
            self.dashboard.balance_krw = balance.get("total_eval", Decimal("0"))
            self.dashboard.cash_krw = balance.get("cash", Decimal("0"))
            self.dashboard.cash_asked_at["krw"] = asked_at
        else:
            self.dashboard.balance_usd = balance.get("total_eval", Decimal("0"))
            self.dashboard.cash_usd = balance.get("cash", Decimal("0"))
            self.dashboard.cash_asked_at["usd"] = asked_at
            self.dashboard.buying_power_usd = balance.get("buying_power")
            self.dashboard.buying_power_cash_usd = balance.get("buying_power_cash")
            self.dashboard.buying_power_proceeds_usd = balance.get(
                "buying_power_proceeds"
            )
            self._unsettled_usd = balance.get("unsettled", Decimal("0"))
            self.dashboard.unsettled_buys_usd = (
                balance.get("unsettled_buys") or Decimal("0")
            )
        return balance

    async def _update_balances(
        self: "TradingBot", us_only: bool = False,
    ) -> None:
        """Update account balances"""
        try:
            if not us_only:
                await self._fetch_and_apply_balance(Market.KRX)
                await asyncio.sleep(1)
            try:
                await self._fetch_and_apply_balance(Market.NASDAQ)
            except Exception:
                self.health.note_balance(False)
                raise
            # An answer of zero is as good as none: every order is refused
            self.health.note_balance(
                self.dashboard.balance_usd > 0, answered=True,
            )

            # Keep risk equity tracking live USD balance so the
            # equity-pct limits scale intraday.
            if self.risk_manager and self.dashboard.balance_usd > 0:
                self.risk_manager.update_account_value(
                    self.dashboard.balance_usd
                )
                self._zero_equity_ticks = 0
            elif self.risk_manager:
                # Risk equity is 0 → every order rejected (fail-safe).
                # Make the otherwise-silent deadlock loud (throttled).
                n = getattr(self, "_zero_equity_ticks", 0) + 1
                self._zero_equity_ticks = n
                if n == 1 or n == 5 or n % 30 == 0:
                    logger.critical(
                        f"USD balance unavailable for {n} tick(s) — bot is "
                        f"rejecting ALL orders (risk equity = 0)"
                    )
                    if self.notifier:
                        await self.notifier.notify_account_error(
                            error=(
                                f"USD balance unavailable for {n} ticks — "
                                f"all orders rejected (risk equity = 0)"
                            ),
                        )

            await self._save_equity_snapshot()
            await self._check_low_cash_alert()

        except Exception as e:
            logger.error(f"Failed to update balances: {e}")
            # During an outage the one message about it is enough
            if self.notifier and self.health.down_since is None:
                await self.notifier.notify_account_error(error=str(e))

    async def _save_equity_snapshot(self: "TradingBot") -> None:
        """Save equity snapshot periodically"""
        assert self.storage is not None
        now = time.monotonic()
        if (
            self._equity_saved_at is not None
            and now - self._equity_saved_at < self._equity_save_seconds
        ):
            return

        if self.dashboard.balance_usd <= 0 and self.dashboard.balance_krw <= 0:
            # Not an account worth nothing but a balance that was not told.
            # Kept, it read as a day of -100%.
            return

        self._equity_saved_at = now

        position_value_krw = self.dashboard.balance_krw - self.dashboard.cash_krw
        # balance_usd is execution basis, so back the unsettled leg out of the
        # position figure — otherwise pending sale proceeds show up as holdings.
        settlement_adjustment_usd = getattr(self, "_unsettled_usd", Decimal("0"))
        position_value_usd = (
            self.dashboard.balance_usd
            - self.dashboard.cash_usd
            - settlement_adjustment_usd
        )
        adjusted_total_usd = self.dashboard.balance_usd

        await self.storage.save_equity_snapshot(
            total_krw=self.dashboard.balance_krw,
            total_usd=self.dashboard.balance_usd,
            cash_krw=self.dashboard.cash_krw,
            cash_usd=self.dashboard.cash_usd,
            position_value_krw=position_value_krw,
            position_value_usd=position_value_usd,
            adjusted_total_usd=adjusted_total_usd,
            settlement_adjustment_usd=settlement_adjustment_usd,
        )

        self.dashboard.equity_history.append(
            {
                "timestamp": datetime.now().isoformat(),
                "total_krw": float(self.dashboard.balance_krw),
                "total_usd": float(self.dashboard.balance_usd),
                "cash_krw": float(self.dashboard.cash_krw),
                "cash_usd": float(self.dashboard.cash_usd),
                "position_value_krw": float(position_value_krw),
                "position_value_usd": float(position_value_usd),
                "adjusted_total_usd": float(adjusted_total_usd),
                "settlement_adjustment_usd": float(settlement_adjustment_usd),
            }
        )

        # Keep only last 1000 points in memory
        if len(self.dashboard.equity_history) > 1000:
            self.dashboard.equity_history = self.dashboard.equity_history[-1000:]

    _low_cash_told: bool | None = None      # None: not known since the start

    async def _check_low_cash_alert(self: "TradingBot") -> None:
        """Say once when hardly anything is left to buy with"""
        if self.dashboard.balance_usd <= 0 or not self.notifier:
            return

        # What KIS lets a buy use. The settled cash alone leaves out sales of
        # the last days, and read "short" with a fifth of the account free.
        usable = self.dashboard.buying_power_usd
        if usable is None:
            usable = self.dashboard.cash_usd
        ratio = float(usable / self.dashboard.balance_usd * 100)

        if ratio < LOW_CASH_PCT:
            if not self._low_cash_told:
                self._low_cash_told = True
                await self.notifier.notify_low_cash_ratio(
                    cash_ratio=ratio, min_ratio=LOW_CASH_PCT,
                )
        elif ratio >= LOW_CASH_PCT + 2 and self._low_cash_told is not False:
            # Clearly over it: the next time is news, after a restart as well
            self._low_cash_told = False
            self.notifier.reset_throttle("low_cash")

    async def update_dashboard_status(self: "TradingBot") -> None:
        """Update dashboard with current bot status"""
        assert self.strategy_engine is not None
        assert self.broker is not None
        assert self.risk_manager is not None
        strategy_names = [s.name for s in self.strategy_engine.get_strategies()]

        # Calculate uptime from bot start time
        if self._bot_start_time:
            uptime = datetime.now() - self._bot_start_time
            hours, remainder = divmod(int(uptime.total_seconds()), 3600)
            minutes = remainder // 60
            uptime_str = f"{hours}h {minutes}m"
        else:
            uptime_str = "0m"

        self.dashboard.set_bot_status(
            running=self._running,
            paper_trading=self.broker.paper_trading,
            strategies=strategy_names,
            uptime=uptime_str,
            warmup_remaining=await self._warmup.get_remaining_str(),
        )

        self.dashboard.account_value = self.risk_manager.account_value
        self.dashboard.last_strategy_run = datetime.now()
        self.dashboard.update_system_status(
            auto_trading=await self._warmup.is_complete(),
            **self.health.summary(),
        )

    async def broadcast_tick_update(self: "TradingBot") -> None:
        """Broadcast tick update to WebSocket clients"""
        try:
            await broadcast_update("tick")
        except Exception as e:
            logger.debug(f"WebSocket broadcast failed: {e}")
