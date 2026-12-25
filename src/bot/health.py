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
# A tick with this many requests and not one answer is an outage already;
# with fewer, the next tick has to say so as well
OUTAGE_REQUESTS = 6


@dataclass
class _Streak:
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
        return self.count >= FAULT_AFTER


def _oldest(streaks) -> datetime:
    return min(s.since for s in streaks if s.since is not None)


@dataclass
class BotHealth:
    """Failures in a row, per kind of request."""

    balance: _Streak = field(default_factory=_Streak)
    positions: dict[str, _Streak] = field(default_factory=dict)    # by market
    prices: dict[str, _Streak] = field(default_factory=dict)       # by symbol
    # Price requests of this tick that failed: [(symbol, error)]
    price_errors: list[tuple[str, str]] = field(default_factory=list)
    # When KIS stopped answering, once that is certain
    down_since: datetime | None = None
    # When the outage that was reported to Discord began
    outage_told: datetime | None = None
    # This tick's requests, and the silent tick before it
    _answered: int = 0
    _failed: int = 0
    _first_failure: datetime | None = None
    _silent_since: datetime | None = None

    def _note(self, ok: bool) -> datetime:
        now = datetime.now()
        if ok:
            self._answered += 1
        else:
            self._failed += 1
            self._first_failure = self._first_failure or now
        return now

    def note_balance(self, ok: bool, *, answered: bool | None = None) -> None:
        """``answered``: KIS replied, though the figure is of no use."""
        now = self._note(ok if answered is None else answered)
        self.balance.note(ok, now)

    def note_positions(self, market: str, ok: bool) -> None:
        self.positions.setdefault(market, _Streak()).note(ok, self._note(ok))

    def note_price(self, symbol: str, ok: bool) -> None:
        self.prices.setdefault(symbol, _Streak()).note(ok, self._note(ok))

    def end_tick(self) -> None:
        """Judge the tick as a whole. An outage is nothing answered at all:
        a row of symbols KIS has no quote for is not one, however long, when
        others were priced."""
        if self._answered:
            self._silent_since = self.down_since = None
        elif self._failed:
            certain = self._failed >= OUTAGE_REQUESTS or self._silent_since
            self._silent_since = self._silent_since or self._first_failure
            if certain:
                self.down_since = self._silent_since
        self._answered = self._failed = 0
        self._first_failure = None

    def forget_others(self, symbols: set[str]) -> None:
        """Symbols that are no longer traded cannot be missing a price."""
        for symbol in list(self.prices):
            if symbol not in symbols:
                del self.prices[symbol]

    @property
    def unread_markets(self) -> list[str]:
        """Markets whose holdings cannot be read. A sell is sized on them, so
        no stop loss goes out there."""
        return sorted(m for m, streak in self.positions.items() if streak.faulty)

    def summary(self) -> dict:
        """Keyword arguments for DashboardState.update_system_status."""
        down = self.down_since is not None
        missing = sorted(s for s, streak in self.prices.items() if streak.faulty)
        unread = self.unread_markets
        error = None
        if down:
            error = (
                f"KIS has not answered since {self.down_since:%H:%M}. "
                f"Nothing can be bought, sold or stopped out until it does."
            )
        elif unread:
            since = _oldest(self.positions[m] for m in unread)
            error = (
                f"Holdings on {', '.join(unread)} cannot be read since "
                f"{since:%H:%M}. Nothing there can be sold or stopped out "
                f"until they can."
            )
        elif missing:
            since = _oldest(self.prices[s] for s in missing)
            names = ", ".join(missing[:4])
            more = f" and {len(missing) - 4} more" if len(missing) > 4 else ""
            error = (
                f"No price for {names}{more} since {since:%H:%M}. "
                f"{'It is' if len(missing) == 1 else 'They are'} not traded "
                f"or stopped out until it is back."
            )
        elif self.balance.faulty:
            error = (
                f"The account balance cannot be read, or reads zero, since "
                f"{self.balance.since:%H:%M}. Nothing is bought until it can."
            )
        return {
            "api_connected": not down,
            "account_tradable": not (down or unread or self.balance.faulty),
            "data_ok": not (down or missing),
            "error": error,
        }
