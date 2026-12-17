"""Recent trading decisions, for the dashboard's activity feed.

The reasons a signal did or did not become an order (paused, duplicate,
in-flight, risk limit, re-entry cooldown...) used to live only in the log.
The order manager and strategies record them here; the web reads them.

Conditions that hold for many ticks (a re-entry cooldown, a pause) would
otherwise flood the feed, so the same (symbol, outcome) is recorded at most
once per ``REPEAT_AFTER``.
"""

from __future__ import annotations

from collections import deque
from datetime import datetime, timedelta

MAX_ENTRIES = 50
REPEAT_AFTER = timedelta(minutes=30)
# A cash shortfall lasts until money comes in; say it less often
FUNDS_REPEAT_AFTER = timedelta(hours=1)

# Outcome keys, shown as tags in the feed
ORDER = "order"        # an order was submitted
BLOCKED = "blocked"    # a gate held the signal back on purpose
REJECTED = "rejected"  # a risk limit or error stopped it

_entries: deque[dict] = deque(maxlen=MAX_ENTRIES)
_last_seen: dict[tuple[str, str, str], datetime] = {}


def record(
    symbol: str,
    outcome: str,
    action: str,
    detail: str,
    now: datetime | None = None,
    repeat_after: timedelta = REPEAT_AFTER,
) -> None:
    """Add a decision. ``action`` is 'buy' or 'sell'.

    ``repeat_after`` overrides how long the same (symbol, outcome, detail)
    stays quiet — longer for conditions that last, like a cash shortfall.
    """
    now = now or datetime.now()
    key = (symbol, outcome, detail)
    last = _last_seen.get(key)
    if outcome != ORDER and last is not None and now - last < repeat_after:
        return
    _last_seen[key] = now
    _entries.appendleft({
        "time": now.isoformat(timespec="seconds"),
        "symbol": symbol,
        "outcome": outcome,
        "action": action,
        "detail": detail,
    })


def recent(limit: int = 10) -> list[dict]:
    """Newest first, with repeats of one reason folded into a single line.

    A shared condition (no cash, a pause) blocks every symbol with the same
    words, and ten identical lines push everything else out of the feed. So
    held-back entries with the same (outcome, action, detail) become one
    entry: its ``time`` is the latest, ``symbols`` lists who it applied to
    (newest first, no repeats). Orders are never folded — each one is its
    own event.
    """
    out: list[dict] = []
    groups: dict[tuple[str, str, str], dict] = {}
    for entry in _entries:
        symbol = entry.get("symbol", "")
        if entry.get("outcome") == ORDER:
            out.append({**entry, "symbols": [symbol]})
            continue
        key = (entry.get("outcome", ""), entry.get("action", ""), entry.get("detail", ""))
        group = groups.get(key)
        if group is None:
            group = {**entry, "symbols": [symbol]}
            groups[key] = group
            out.append(group)
        elif symbol not in group["symbols"]:
            group["symbols"].append(symbol)
    return out[:limit]


def export() -> list[dict]:
    """Entries for persisting (newest first); see restore()."""
    return list(_entries)


def restore(entries: list[dict]) -> None:
    """Put persisted entries back, under any recorded since startup."""
    known = {(e["time"], e["symbol"], e["detail"]) for e in _entries}
    for entry in entries[:MAX_ENTRIES]:
        if not isinstance(entry, dict) or "time" not in entry:
            continue
        if (entry["time"], entry.get("symbol"), entry.get("detail")) in known:
            continue
        if len(_entries) >= MAX_ENTRIES:
            break
        _entries.append(dict(entry))


def clear() -> None:
    _entries.clear()
    _last_seen.clear()
