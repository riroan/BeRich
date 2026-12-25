"""Whether the broker answers, as the dashboard's System Status reports it.

The chips there used to be set to "OK" on every tick whatever had happened
in it. Each request of the tick now reports here, and the summary says what
does not work and since when.
"""

from __future__ import annotations

from dataclasses import dataclass, field
from datetime import datetime

# One request that fails is ordinary (KIS limits the rate, a call times
# out); this many in a row is a fault worth showing
FAULT_AFTER = 3
# More for the broker as a whole: the requests of a tick follow each other,
# so three in a row can be three symbols it does not know
API_FAULT_AFTER = 6


@dataclass
class _Streak:
    fault_after: int = FAULT_AFTER
    count: int = 0
    since: datetime | None = None

    def note(self, ok: bool, now: datetime) -> None:
        if ok:
            self.count, self.since = 0, None
            return
        self.count += 1
        self.since = self.since or now

    @property
    def faulty(self) -> bool:
        return self.count >= self.fault_after


@dataclass
class BotHealth:
    """Failures in a row, per kind of request."""

    api: _Streak = field(default_factory=lambda: _Streak(API_FAULT_AFTER))
    balance: _Streak = field(default_factory=_Streak)
    prices: dict[str, _Streak] = field(default_factory=dict)
    # Price requests of this tick that failed: [(symbol, error)]
    price_errors: list[tuple[str, str]] = field(default_factory=list)
    # When the outage that was reported to Discord began
    outage_told: datetime | None = None

    def note_api(self, ok: bool) -> None:
        self.api.note(ok, datetime.now())

    def note_balance(self, ok: bool) -> None:
        self.balance.note(ok, datetime.now())

    def note_price(self, symbol: str, ok: bool) -> None:
        self.prices.setdefault(symbol, _Streak()).note(ok, datetime.now())

    def forget_others(self, symbols: set[str]) -> None:
        """Symbols that are no longer traded cannot be missing a price."""
        for symbol in list(self.prices):
            if symbol not in symbols:
                del self.prices[symbol]

    def summary(self) -> dict:
        """Keyword arguments for DashboardState.update_system_status."""
        missing = sorted(s for s, streak in self.prices.items() if streak.faulty)
        error = None
        if self.api.faulty:
            error = (
                f"KIS has not answered since {self.api.since:%H:%M}. "
                f"Nothing can be bought, sold or stopped out until it does."
            )
        elif missing:
            since = min(self.prices[s].since for s in missing)
            names = ", ".join(missing[:4])
            more = f" and {len(missing) - 4} more" if len(missing) > 4 else ""
            error = (
                f"No price for {names}{more} since {since:%H:%M}. "
                f"{'It is' if len(missing) == 1 else 'They are'} not traded "
                f"or stopped out until it is back."
            )
        elif self.balance.faulty:
            error = (
                f"The account balance has not been readable since "
                f"{self.balance.since:%H:%M}. The figures are from before that."
            )
        return {
            "api_connected": not self.api.faulty,
            "account_tradable": not (self.api.faulty or self.balance.faulty),
            "data_ok": not (self.api.faulty or missing),
            "error": error,
        }
