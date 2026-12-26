"""One symbol's position state inside a strategy instance: read it, write it,
clear it.

A strategy mirrors what the broker holds (quantity, cost basis) and keeps
its own ladder counters. That state has to follow the symbol whenever the
instance holding it changes — a restart, a hot reload, the symbol moving to
another strategy — and has to give way to the broker when the two disagree.
These helpers are the single place that knows which attributes are involved.
"""

from __future__ import annotations

import logging
from collections.abc import Iterable
from datetime import datetime
from decimal import Decimal
from types import SimpleNamespace
from typing import Any

logger = logging.getLogger(__name__)

# {symbol: datetime} attributes that travel with a held symbol
_TIME_ATTRS = ("_last_buy_time", "_last_sell_time")
# {symbol: datetime} attributes that gate re-entry / re-arming
_TIMER_ATTRS = ("_last_exit_time", "_last_stop_exit_time", "_last_sl_time")
_STAGE_ATTRS = ("_buy_stages", "_sell_stages", "_tp_stages", "_sl_stages")


def _iso(value: Any) -> str | None:
    return value.isoformat(timespec="seconds") if isinstance(value, datetime) else None


def _parse(value: Any) -> datetime | None:
    if isinstance(value, datetime):
        return value
    if isinstance(value, str) and value:
        try:
            return datetime.fromisoformat(value)
        except ValueError:
            return None
    return None


def _positive(value: Any) -> bool:
    try:
        return value is not None and Decimal(str(value)) > 0
    except (ArithmeticError, ValueError):
        return False


def snapshot_symbol_state(strategy: Any, symbol: str) -> SimpleNamespace | None:
    """What ``strategy`` knows about a symbol it holds, shaped like a stored
    position record so ``apply_position_record`` can take either. None when
    it holds nothing."""
    quantity = int(getattr(strategy, "_positions", {}).get(symbol, 0) or 0)
    if quantity <= 0:
        return None
    market = strategy.market_for(symbol) if hasattr(strategy, "market_for") else None
    stages = {
        attr: int(getattr(strategy, attr, {}).get(symbol, 0) or 0)
        for attr in _STAGE_ATTRS
    }
    # None, not 0, when this strategy keeps no cost basis (HA flip, momentum):
    # a zero handed to an RSI strategy reads as "no loss, ever" — no stop
    # loss, averaging down inside the stop zone, a division by zero on sells
    basis = getattr(strategy, "_entry_prices", {}).get(symbol)
    return SimpleNamespace(
        quantity=quantity,
        avg_price=basis if _positive(basis) else None,
        market=market.value.upper() if market is not None else "",
        buy_stage=stages["_buy_stages"],
        sell_stage=stages["_sell_stages"],
        tp_stage=stages["_tp_stages"],
        sl_stage=stages["_sl_stages"],
        last_buy_date=_iso(getattr(strategy, "_last_buy_time", {}).get(symbol)),
        last_sell_date=_iso(getattr(strategy, "_last_sell_time", {}).get(symbol)),
        timers={
            attr: getattr(strategy, attr, {}).get(symbol)
            for attr in _TIMER_ATTRS
            if getattr(strategy, attr, {}).get(symbol) is not None
        },
    )


def apply_position_record(strategy: Any, symbol: str, record: Any) -> bool:
    """Give ``strategy`` a held symbol's state. Returns False when the record
    is empty, flat, or for another market.

    Quantity and cost basis are mirrors of broker truth, and an instance that
    lacks them is dangerous in a specific way: every exit path is gated on
    ``position > 0`` while the buy path is not, so it keeps buying with no
    way out, and its first buy fill replaces the real cost basis.
    """
    if not (hasattr(strategy, "_positions") and hasattr(strategy, "symbols")):
        return False
    if record is None or int(getattr(record, "quantity", 0) or 0) <= 0:
        return False
    symbol_market = strategy.market_for(symbol)
    record_market = str(getattr(record, "market", "") or "").upper()
    if symbol_market is None or record_market != symbol_market.value.upper():
        return False

    strategy._positions[symbol] = int(record.quantity)
    if hasattr(strategy, "_entry_prices"):
        basis = getattr(record, "avg_price", None)
        if _positive(basis):
            strategy._entry_prices[symbol] = Decimal(str(basis))
        elif not _positive(strategy._entry_prices.get(symbol)):
            # An unknown basis is left unknown rather than stored as zero
            strategy._entry_prices.pop(symbol, None)

    if hasattr(strategy, "_buy_stages"):
        # Holding shares means at least the first buy rung was used
        strategy._buy_stages[symbol] = max(int(getattr(record, "buy_stage", 0) or 0), 1)
        strategy._sell_stages[symbol] = max(int(getattr(record, "sell_stage", 0) or 0), 0)
    if hasattr(strategy, "_tp_stages"):
        strategy._tp_stages[symbol] = max(int(getattr(record, "tp_stage", 0) or 0), 0)
        strategy._sl_stages[symbol] = max(int(getattr(record, "sl_stage", 0) or 0), 0)

    for attr, field in (
        ("_last_buy_time", "last_buy_date"), ("_last_sell_time", "last_sell_date"),
    ):
        when = _parse(getattr(record, field, None))
        if when is not None and hasattr(strategy, attr):
            getattr(strategy, attr)[symbol] = when

    for attr, when in (getattr(record, "timers", None) or {}).items():
        target = getattr(strategy, attr, None)
        if isinstance(target, dict) and isinstance(when, datetime):
            target.setdefault(symbol, when)
    return True


def state_to_json(state: Any) -> dict:
    """A snapshot as plain JSON values, for the saved runtime state."""
    fields = dict(vars(state))
    fields["avg_price"] = str(state.avg_price) if state.avg_price is not None else None
    fields["timers"] = {
        attr: _iso(when) for attr, when in (state.timers or {}).items()
    }
    return fields


def state_from_json(fields: dict) -> SimpleNamespace | None:
    """state_to_json undone. None when it is not a usable snapshot."""
    try:
        quantity = int(fields["quantity"])
        basis = fields.get("avg_price")
        stages = {
            name: int(fields.get(name) or 0)
            for name in ("buy_stage", "sell_stage", "tp_stage", "sl_stage")
        }
        state = SimpleNamespace(
            quantity=quantity,
            avg_price=Decimal(str(basis)) if _positive(basis) else None,
            market=str(fields.get("market") or ""),
            last_buy_date=fields.get("last_buy_date"),
            last_sell_date=fields.get("last_sell_date"),
            timers={
                attr: when for attr, raw in (fields.get("timers") or {}).items()
                if attr in _TIMER_ATTRS and (when := _parse(raw)) is not None
            },
            **stages,
        )
    except (KeyError, TypeError, ValueError, ArithmeticError, AttributeError):
        return None
    return state if quantity > 0 else None


def known_states(strategies: Iterable[Any]) -> dict[str, SimpleNamespace | None]:
    """{symbol: snapshot, or None when flat} for every symbol the strategies
    keep a position for. A symbol that is missing is one nobody knows."""
    known: dict[str, SimpleNamespace | None] = {}
    for strategy in strategies:
        if not hasattr(strategy, "_positions"):
            continue
        for symbol in list(getattr(strategy, "symbols", [])):
            state = snapshot_symbol_state(strategy, symbol)
            if state is not None or symbol not in known:
                known[symbol] = state
    return known


def clear_symbol_state(strategy: Any, symbol: str) -> None:
    """Forget a symbol the strategy no longer trades, so stale counters
    cannot resurface if it is added back later.

    Its price history goes too. A symbol switched back on weeks later used
    to keep the bars it had when it left: RSI was then computed across the
    hole, one huge "daily" move, until the next restart. With the bars gone
    it counts as having no history and is fetched fresh when it returns.
    """
    for attr in ("_positions", "_entry_prices", *_STAGE_ATTRS, *_TIME_ATTRS):
        target = getattr(strategy, attr, None)
        if isinstance(target, dict):
            target.pop(symbol, None)
    forget = getattr(strategy, "forget_history", None)
    if callable(forget):
        forget(symbol)


def stage_fields(strategy: Any, symbol: str) -> dict | None:
    """The persisted columns of a held symbol, from the strategy's memory.
    None for a strategy without ladders or a symbol it does not hold."""
    if not hasattr(strategy, "_buy_stages"):
        return None
    state = snapshot_symbol_state(strategy, symbol)
    if state is None:
        return None
    return {
        "quantity": state.quantity,
        "buy_stage": state.buy_stage,
        "sell_stage": state.sell_stage,
        "tp_stage": state.tp_stage,
        "sl_stage": state.sl_stage,
        "last_buy_date": state.last_buy_date,
        "last_sell_date": state.last_sell_date,
    }


def reconcile_with_broker(
    strategy: Any, symbol: str, broker_position: Any,
) -> str | None:
    """Make the strategy's quantity and cost basis match the broker for one
    symbol, keeping its ladder counters. Returns what changed, or None.

    ``broker_position`` is None when the broker (queried successfully) does
    not hold the symbol.
    """
    held = int(getattr(strategy, "_positions", {}).get(symbol, 0) or 0)
    broker_qty = int(getattr(broker_position, "quantity", 0) or 0)

    if broker_qty <= 0:
        if held == 0:
            return None
        # Sold while we were not looking (a resting order filled during a
        # restart, or a manual sale). Keeping the phantom shares makes every
        # tick try to exit them and never reach the buy logic. Below zero is
        # the same trade seen from the other side: our own sell filled for
        # shares the strategy did not know it had.
        if hasattr(strategy, "_reset_position"):
            strategy._reset_position(symbol)
        strategy._positions[symbol] = 0
        if held > 0:
            # Whoever sold did not mean for the bot to buy it back on the
            # next tick: the waits after an exit apply, the longer one of a
            # stop included. A missed fill of our own sets them itself
            # afterwards (mark_stage_used).
            now = datetime.now()
            for attr in ("_last_exit_time", "_last_stop_exit_time"):
                if isinstance(getattr(strategy, attr, None), dict):
                    getattr(strategy, attr)[symbol] = now
        return f"held {held} in the saved state, none at the broker: cleared"

    avg = getattr(broker_position, "avg_entry_price", None)
    changed = None
    if held != broker_qty:
        strategy._positions[symbol] = broker_qty
        changed = f"quantity {held} → {broker_qty} (broker)"
        if held <= 0 and hasattr(strategy, "_buy_stages"):
            # Shares we had no record of: at least the first rung is used
            strategy._buy_stages[symbol] = max(
                int(strategy._buy_stages.get(symbol, 0) or 0), 1,
            )
    if hasattr(strategy, "_entry_prices") and avg is not None and avg > 0:
        if strategy._entry_prices.get(symbol) != avg:
            strategy._entry_prices[symbol] = avg
            changed = changed or "cost basis updated from the broker"
    return changed


def mark_stage_used(
    strategy: Any, symbol: str, side: str, metadata: dict, complete: bool,
    mostly: bool = False,
) -> bool:
    """Advance the ladder counter an order's fill used up, when the fill
    itself was never seen (it happened while the bot was down).

    Mirrors the stage part of the strategy's own fill handling and leaves
    quantities alone — those come from the broker. Returns whether a
    counter moved.
    """
    stage = metadata.get("stage")
    if not isinstance(stage, int) or isinstance(stage, bool) or stage <= 0:
        return False
    if not hasattr(strategy, "_buy_stages"):
        return False
    now = datetime.now()
    reason = str(metadata.get("reason", ""))
    if int(getattr(strategy, "_positions", {}).get(symbol, 0) or 0) <= 0:
        # Flat now: the reset already cleared the ladders. What the live
        # fill would also have done is start the re-entry clocks — without
        # them a stop-out that completed during a restart was bought back
        # on the first tick instead of waiting stop_loss_reentry_days.
        if side != "sell" or not hasattr(strategy, "_last_exit_time"):
            return False
        strategy._last_exit_time[symbol] = now
        stop_exits = getattr(strategy, "_last_stop_exit_time", None)
        if isinstance(stop_exits, dict):
            if reason == "stop_loss":
                stop_exits[symbol] = now
            else:
                stop_exits.pop(symbol, None)
        return True

    def advance(stages_attr: str, clock_attr: str | None) -> bool:
        # Set, not max, and the clock always restarts — exactly what the
        # live fill does. After a cooldown the ladder starts over, so the
        # missed fill can be rung 1 while the saved counter still says 3:
        # keeping the 3 and its old clock sent rung 1 out a second time.
        stages = getattr(strategy, stages_attr)
        before = int(stages.get(symbol, 0) or 0)
        stages[symbol] = stage
        if clock_attr is not None:
            getattr(strategy, clock_attr)[symbol] = now
        return stages[symbol] != before

    if side == "buy":
        return advance("_buy_stages", "_last_buy_time")
    if not (complete or (mostly and reason != "stop_loss")):
        return False  # a partly filled rung stays armed, as on a live fill
    if reason == "stop_loss":
        if float(metadata.get("sell_portion") or 0) >= 1:
            return False    # everything was to go, and something is left
        return advance("_sl_stages", "_last_sl_time")
    if reason == "take_profit":
        return advance("_tp_stages", None)
    return advance("_sell_stages", "_last_sell_time")
