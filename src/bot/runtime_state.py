"""Runtime state that must survive a restart, kept in the bot_state table.

Positions, ladder stages and last buy/sell dates already persist through
current_positions. What did not, and silently reset on every restart (a
Kubernetes reschedule included):

- strategy timers: when a symbol last went flat, last stopped out (gates
  re-entry for stop_loss_reentry_days) and last filled a stop rung (re-arms
  the loss ladder after cooldown_days);
- the notifier's repeat-suppression for failure alerts;
- the order manager's buy backoff after an insufficient-funds rejection;
- orders the broker gave no answer for;
- the ladder state of symbols that are switched off while still held;
- what the daily risk limits have counted so far today;
- the dashboard's activity feed;
- the trading pause (its own key, written the moment the button is pressed:
  a restart must never resume trading the owner had stopped).

They are saved as one JSON document under RUNTIME_STATE_KEY: restored before
trading starts, saved every SAVE_INTERVAL seconds when it changed, and once
on shutdown.
"""

from __future__ import annotations

import asyncio
import json
import logging
from datetime import datetime, timedelta
from decimal import Decimal
from typing import Any

from src.bot.position_state import (
    apply_position_record, state_from_json, state_to_json,
)
from src.core import decisions
from src.core.types import Market, Order, OrderSide, OrderType

logger = logging.getLogger(__name__)

RUNTIME_STATE_KEY = "runtime_state"
PAUSE_KEY = "trading_paused"
SAVE_INTERVAL = 30
# Strategy attributes holding {symbol: datetime}
STRATEGY_TIMERS = ("_last_exit_time", "_last_stop_exit_time", "_last_sl_time")
# Suppressed alerts older than this are not worth carrying over
THROTTLE_MAX_AGE = timedelta(days=1)
# Timers of symbols no running strategy trades right now are kept under this
# key in the saved document. Parentheses cannot occur in a config name.
PARKED_KEY = "(parked)"
# ... and dropped once they are too old to gate anything
PARKED_MAX_AGE = timedelta(days=30)


def _dict_attr(obj: Any, name: str) -> dict:
    value = getattr(obj, name, None)
    return value if isinstance(value, dict) else {}


def _timer_key(strategy: Any) -> str:
    """The saved config's name, which is unique. `strategy.name` is the
    class's name: two configs of one class shared a key, and whichever was
    written last replaced the other's re-entry and re-arm timers."""
    return str(getattr(strategy, "name_with_market", None) or strategy.name)


def _iso(value: datetime) -> str:
    return value.isoformat(timespec="seconds")


def _parse(value: Any) -> datetime | None:
    try:
        return datetime.fromisoformat(str(value))
    except ValueError:
        return None


class RuntimeStateMixin:
    """Collect / apply / persist the runtime state above."""

    # Provided by TradingBot
    storage: Any
    strategy_engine: Any
    notifier: Any
    order_manager: Any
    broker: Any
    risk_manager: Any
    _parked_symbol_state: dict
    _running: bool

    _runtime_state_saved: str | None = None
    _runtime_state_task: asyncio.Task | None = None

    # ---------- timers of symbols between strategies ----------

    def _parked_timer_map(self) -> dict[str, dict[str, datetime]]:
        """{timer attribute: {symbol: when}} for symbols whose strategy
        instance went away or let them go. Timers used to live only inside
        the instance: renaming a strategy, or switching its only symbol off
        and on, built a new one with no memory that the symbol had just been
        stopped out (re-entry wait gone) or had just used a stop rung (the
        loss ladder re-armed on the next tick)."""
        parked = self.__dict__.get("_parked_timers")
        if parked is None:
            parked = self.__dict__["_parked_timers"] = {}
        return parked

    def park_symbol_timers(self, strategy: Any, symbol: str) -> None:
        """Take a symbol's timers out of a strategy that lets it go. They
        leave the instance, so a copy cannot go stale there and win over a
        newer one when the symbol comes back."""
        parked = self._parked_timer_map()
        for attr in STRATEGY_TIMERS:
            when = _dict_attr(strategy, attr).pop(symbol, None)
            if isinstance(when, datetime):
                known = parked.setdefault(attr, {}).get(symbol)
                if known is None or when > known:
                    parked[attr][symbol] = when

    def unpark_symbol_timers(self, strategy: Any, symbol: str) -> None:
        """Hand a symbol's parked timers to the strategy that now trades it.
        Where the strategy has one of its own, the later of the two stands."""
        parked = self._parked_timer_map()
        for attr in STRATEGY_TIMERS:
            when = parked.get(attr, {}).pop(symbol, None)
            target = getattr(strategy, attr, None)
            if when is None or not isinstance(target, dict):
                continue
            own = target.get(symbol)
            if not isinstance(own, datetime) or when > own:
                target[symbol] = when

    def rehome_strategy_timers(self, old: list, new: list) -> None:
        """Hot reload: no symbol's timers are lost with its old instance.

        carry_strategy_timers matches instances by config name; this goes
        by symbol, which also covers a renamed strategy and one that was
        dropped (no enabled symbols) and comes back later.
        """
        kept = {id(s) for s in new}
        for strategy in old:
            if id(strategy) in kept:
                continue
            symbols: set[str] = set()
            for attr in STRATEGY_TIMERS:
                symbols.update(_dict_attr(strategy, attr))
            for symbol in symbols:
                self.park_symbol_timers(strategy, symbol)
        for strategy in new:
            for symbol in list(getattr(strategy, "symbols", [])):
                self.unpark_symbol_timers(strategy, symbol)

    # ---------- collect / apply ----------

    def collect_runtime_state(self) -> dict:
        now = datetime.now()
        strategies: dict[str, dict] = {}
        for strategy in (
            self.strategy_engine.get_strategies() if self.strategy_engine else []
        ):
            timers = {
                attr: {sym: _iso(t) for sym, t in getattr(strategy, attr).items()}
                for attr in STRATEGY_TIMERS
                if getattr(strategy, attr, None)
            }
            if timers:
                strategies[_timer_key(strategy)] = timers

        parked = {
            attr: {
                sym: _iso(when) for sym, when in by_symbol.items()
                if now - when < PARKED_MAX_AGE
            }
            for attr, by_symbol in self._parked_timer_map().items()
        }
        parked = {attr: values for attr, values in parked.items() if values}
        if parked:
            strategies[PARKED_KEY] = parked

        throttle = [
            {
                "key": list(key),
                "sent_at": _iso(st["sent_at"]),
                "suppressed": st["suppressed"],
                "last_seen": _iso(st["last_seen"]),
            }
            for key, st in _dict_attr(self.notifier, "_throttle").items()
            if now - st["last_seen"] < THROTTLE_MAX_AGE
        ]
        backoff = {
            sym: _iso(until)
            for sym, until in _dict_attr(self.order_manager, "_buy_backoff").items()
            if until > now
        }
        return {
            "strategies": strategies,
            "alert_throttle": throttle,
            "buy_backoff": backoff,
            "decisions": decisions.export(),
            **self._collect_unanswered(),
            **self._collect_price_guard(),
            # Holdings no strategy trades, as last listed (data_loader)
            **({"untraded": self._untraded} if "_untraded" in self.__dict__ else {}),
            "parked_positions": {
                symbol: state_to_json(state)
                for symbol, state in _dict_attr(self, "_parked_symbol_state").items()
            },
            **self._collect_risk_day(),
        }

    def _collect_unanswered(self) -> dict:
        """Orders KIS has not answered for. Forgotten, one that had arrived
        after all was sent a second time by the next process."""
        export = getattr(getattr(self, "order_manager", None), "export_unanswered", None)
        orders = export() if callable(export) else None
        return {"unanswered_orders": orders} if isinstance(orders, list) and orders else {}

    def _collect_price_guard(self) -> dict:
        export = getattr(self, "export_price_guard", None)
        guard = export() if callable(export) else None
        return {"price_guard": guard} if guard and any(guard.values()) else {}

    async def load_price_guard(self) -> None:
        """The last prices seen and the splits under way, ahead of the rest
        of the saved state: the daily bars are loaded before that."""
        if not self.storage:
            return
        for pause in self.READ_PAUSES:
            try:
                raw = await self.storage.get_bot_state(RUNTIME_STATE_KEY)
                saved = json.loads(raw or "{}")
                self.restore_price_guard(saved.get("price_guard"))  # type: ignore[attr-defined]
                return
            except Exception as e:
                logger.warning(f"Price guard state not read: {e!r}")
                await asyncio.sleep(pause)

    async def take_over_unanswered_orders(self) -> None:
        """Look for the previous process's unanswered orders at the broker.

        Before the open orders are reconciled: one that is found is saved
        and goes through that like any other. One that is not is waited for
        a little longer, as it would have been without the restart.
        """
        finder = getattr(self.broker, "find_submitted_order", None)
        if not self.storage or not self.order_manager or not callable(finder):
            return
        try:
            saved = json.loads(
                await self.storage.get_bot_state(RUNTIME_STATE_KEY) or "{}",
            ).get("unanswered_orders") or []
            # Finished ones too: an order booked just before a crash is still
            # on the saved list, and was found and booked a second time
            known = tuple(await self.storage.get_order_ids_since(
                datetime.now() - timedelta(days=2),
            ))
        except Exception as e:
            logger.warning(f"Unanswered orders not read: {e!r}")
            return
        for entry in saved:
            try:
                order = Order(
                    symbol=entry["symbol"], market=Market(entry["market"]),
                    side=OrderSide(entry["side"]),
                    order_type=OrderType(entry["order_type"]),
                    quantity=int(entry["quantity"]),
                    price=Decimal(entry["price"]) if entry.get("price") else None,
                    created_at=datetime.fromisoformat(entry["created_at"]),
                    metadata=entry.get("metadata") or {},
                )
            except (KeyError, TypeError, ValueError, ArithmeticError) as e:
                logger.warning(f"Unanswered order not restored: {e!r}")
                continue
            if datetime.now() - order.created_at > timedelta(hours=20):
                continue    # a day order: it is gone, whatever became of it
            try:
                found = await finder(order, known, order.created_at)
                if found:
                    await self.storage.save_order(order)
            except Exception as e:
                logger.warning(f"[{order.symbol}] Order lookup failed: {e!r}")
                found = None
            if not found:
                # If it turns up later, the positions may already hold it
                order.baseline_unknown = True
                self.order_manager.hold_unanswered(order, entry.get("meta") or {})

    def _collect_risk_day(self) -> dict:
        export = getattr(getattr(self, "risk_manager", None), "export_day", None)
        day = export() if callable(export) else None
        return {"risk_day": day} if isinstance(day, dict) else {}

    def _restore_parked_positions(self, saved: dict) -> None:
        """Ladder state of symbols that were switched off before the restart.

        A symbol switched on again while the bot was down is trading by now,
        from a row the ticks had meanwhile written zeros into: it takes the
        parked state, if the broker still shows the same number of shares.
        """
        parked = getattr(self, "_parked_symbol_state", None)
        if not isinstance(parked, dict):
            return
        trading = {
            symbol: strategy
            for strategy in (
                self.strategy_engine.get_strategies() if self.strategy_engine else []
            )
            for symbol in getattr(strategy, "symbols", [])
        }
        for symbol, fields in saved.items():
            state = state_from_json(fields) if isinstance(fields, dict) else None
            if state is None:
                continue
            strategy = trading.get(symbol)
            if strategy is None:
                parked.setdefault(symbol, state)
            elif strategy.get_position(symbol) == state.quantity:
                state.avg_price = None  # what the broker says stays
                apply_position_record(strategy, symbol, state)
                logger.info(f"[{symbol}] Ladder state from before it was switched off restored")

    def apply_runtime_state(self, state: dict) -> None:
        self.apply_strategy_timers(state.get("strategies") or {})

        throttle = getattr(self.notifier, "_throttle", None)
        if throttle is not None:
            for entry in state.get("alert_throttle") or []:
                sent, seen = _parse(entry.get("sent_at")), _parse(entry.get("last_seen"))
                if sent and seen:
                    throttle[tuple(entry["key"])] = {
                        "sent_at": sent,
                        "suppressed": int(entry.get("suppressed", 0)),
                        "last_seen": seen,
                    }

        backoff = getattr(self.order_manager, "_buy_backoff", None)
        if backoff is not None:
            for sym, until in (state.get("buy_backoff") or {}).items():
                if (when := _parse(until)) and when > datetime.now():
                    backoff[sym] = when

        decisions.restore(state.get("decisions") or [])
        if isinstance(untraded := state.get("untraded"), dict):
            kept = self.__dict__.setdefault("_untraded", {})
            for symbol, (quantity, average, market) in untraded.items():
                kept.setdefault(symbol, [int(quantity), float(average), str(market)])
        self._restore_parked_positions(state.get("parked_positions") or {})
        restore_day = getattr(getattr(self, "risk_manager", None), "restore_day", None)
        if callable(restore_day) and state.get("risk_day"):
            restore_day(state["risk_day"])

    def apply_strategy_timers(self, timers_by_name: dict) -> None:
        strategies = (
            self.strategy_engine.get_strategies() if self.strategy_engine else []
        )
        claimed: set[str] = set()
        for strategy in strategies:
            # Documents saved before the key change used the class name
            key = _timer_key(strategy)
            if key not in timers_by_name and strategy.name in timers_by_name:
                key = strategy.name
            claimed.add(key)
            timers = timers_by_name.get(key) or {}
            for attr in STRATEGY_TIMERS:
                target = getattr(strategy, attr, None)
                if target is None:
                    continue
                for sym, value in (timers.get(attr) or {}).items():
                    if sym in strategy.symbols and (when := _parse(value)):
                        target.setdefault(sym, when)

        # Entries no running strategy claims: the parked ones, and those
        # saved under a name that no longer exists (renamed, switched off,
        # deleted). They go by symbol to whoever trades it now, or wait.
        parked = self._parked_timer_map()
        for name, timers in timers_by_name.items():
            if name in claimed or not isinstance(timers, dict):
                continue
            for attr in STRATEGY_TIMERS:
                for sym, value in (timers.get(attr) or {}).items():
                    when = _parse(value)
                    if when is None:
                        continue
                    known = parked.setdefault(attr, {}).get(sym)
                    if known is None or when > known:
                        parked[attr][sym] = when
        for strategy in strategies:
            for symbol in list(getattr(strategy, "symbols", [])):
                self.unpark_symbol_timers(strategy, symbol)

    @staticmethod
    def carry_strategy_timers(old: list, new: list) -> None:
        """Hot reload builds fresh instances; keep the old ones' timers."""
        by_name = {_timer_key(s): s for s in old}
        for strategy in new:
            previous = by_name.get(_timer_key(strategy))
            if previous is None or previous is strategy:
                continue
            for attr in STRATEGY_TIMERS:
                source = getattr(previous, attr, None)
                target = getattr(strategy, attr, None)
                if source and target is not None:
                    for sym, when in source.items():
                        if sym in strategy.symbols:
                            target.setdefault(sym, when)

    # ---------- persist ----------

    async def load_runtime_state(self) -> bool:
        """False when the saved state could not be read. Then nothing is
        saved over it either, until a later try succeeds."""
        if not self.storage:
            return True
        await self.load_trading_pause()
        return await self._read_runtime_state()

    READ_PAUSES = (1, 3, 0)     # seconds after each failed read

    async def _read_runtime_state(self) -> bool:
        for pause in self.READ_PAUSES:
            try:
                raw = await self.storage.get_bot_state(RUNTIME_STATE_KEY)
                break
            except Exception as e:
                logger.warning(f"Runtime state not read: {e!r}")
                await asyncio.sleep(pause)
        else:
            return False
        try:
            if raw:
                self.apply_runtime_state(json.loads(raw))
                self._runtime_state_saved = raw
                logger.info("Runtime state restored")
        except Exception as e:
            logger.warning(f"Failed to restore runtime state: {e}")
        return True

    async def load_trading_pause(self) -> None:
        """Restore the pause before any signal can be processed.

        If the flag cannot be read the bot starts paused: resuming by
        accident is the worse mistake, and the owner can press resume.
        """
        from src.web.app import get_dashboard_state

        dashboard = get_dashboard_state()
        try:
            paused = await self.storage.get_bot_state(PAUSE_KEY) == "1"
        except Exception as e:
            logger.error(f"Could not read the trading pause, starting paused: {e}")
            paused = True
            if self.notifier:
                await self.notifier.notify_account_error(
                    error="일시정지 상태를 읽지 못해 매매를 정지한 채 시작합니다. "
                          "대시보드에서 재개하세요.",
                )
        if paused:
            dashboard.trading_paused = True
            logger.warning("Trading is PAUSED (restored from the last session)")

    async def save_runtime_state(self) -> None:
        if not self.storage:
            return
        if not getattr(self, "_state_restored", True):
            # Told to stop (or a fill came in) while still starting: what is
            # in memory is blank, and what is saved is still needed
            return
        try:
            raw = json.dumps(
                self.collect_runtime_state(), ensure_ascii=False, sort_keys=True,
            )
            if raw == self._runtime_state_saved:
                return
            await self.storage.set_bot_state(RUNTIME_STATE_KEY, raw)
            self._runtime_state_saved = raw
        except Exception as e:
            logger.warning(f"Failed to save runtime state: {e}")

    async def _runtime_state_loop(self) -> None:
        while self._running:
            try:
                await asyncio.sleep(SAVE_INTERVAL)
                if not getattr(self, "_state_restored", True):
                    self._state_restored = await self._read_runtime_state()
                if self.order_manager:
                    await self.order_manager.flush_unsaved()
                await self.save_runtime_state()
            except asyncio.CancelledError:
                break
