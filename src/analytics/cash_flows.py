"""When a deposit or withdrawal reached the account.

The ledger holds when it was typed in, or midnight of the day it was dated.
The money itself shows up in the equity snapshots as a jump, usually before
anyone gets to record it. Taking the ledger's time at its word stripped the
amount out of the wrong interval: the jump stayed in as a gain, and minutes
later the same amount came off as a loss — a 20% "drawdown" on an account
that had not lost anything.
"""

from __future__ import annotations

from bisect import bisect_left, bisect_right
from datetime import datetime, timedelta
from typing import Any

from .drawdown import equity_usd_value

# How far from the recorded time the jump is looked for
LOOK_BACK = timedelta(days=7)
LOOK_AHEAD = timedelta(days=2)
# The rest of the interval's change is the market's, so the jump only has to
# come this close to the amount
MATCH_WITHIN = 0.2
# Below this share of the account a flow is no larger than an ordinary move:
# nothing to recognise it by, and little harm done where it is
MIN_SHARE = 0.01


def parse_time(value: Any) -> datetime | None:
    try:
        when = datetime.fromisoformat(str(value).replace("Z", "+00:00"))
    except (TypeError, ValueError):
        return None
    return when.replace(tzinfo=None)


def date_flows_by_equity(
    history: list[dict[str, Any]], flows: list[dict[str, Any]] | None,
) -> list[dict[str, Any]]:
    """The flows, each timed at the snapshot in which its money appeared.

    ``history`` is in time order. A flow whose jump cannot be found (no
    snapshots around it, or too small to tell) keeps its recorded time, and
    so does the 'initial' principal, which never adjusts anything.
    """
    flows = list(flows or [])
    if not any(f.get("flow_type") != "initial" for f in flows):
        return flows
    points = [
        (when, value) for p in history
        if (when := parse_time(p.get("timestamp"))) is not None
        and (value := float(equity_usd_value(p))) > 0
    ]
    times = [when for when, _ in points]
    taken: set[int] = set()
    dated = []
    for flow in flows:
        recorded = parse_time(flow.get("timestamp"))
        amount = float(flow.get("amount_usd") or 0)
        if flow.get("flow_type") == "initial" or recorded is None or not amount:
            dated.append(flow)
            continue
        best: tuple[timedelta, float, int] | None = None
        first = max(1, bisect_left(times, recorded - LOOK_BACK))
        for i in range(first, bisect_right(times, recorded + LOOK_AHEAD)):
            before = points[i - 1][1]
            off = abs(points[i][1] - before - amount)
            if (
                i in taken or abs(amount) < MIN_SHARE * before
                or off > MATCH_WITHIN * abs(amount)
            ):
                continue
            # The nearest in time of those that fit. The closest amount used
            # to win: a deposit noted the minute it landed was matched to an
            # opening gap of two days before that happened to be nearer to it.
            candidate = (abs(times[i] - recorded), off, i)
            if best is None or candidate < best:
                best = candidate
        if best is None:
            dated.append(flow)
            continue
        taken.add(best[2])
        dated.append({**flow, "timestamp": times[best[2]].isoformat()})
    return dated
