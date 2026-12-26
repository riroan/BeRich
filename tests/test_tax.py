"""Capital gains tax on realized fills"""

import threading
from datetime import date, datetime

import pytest

from src.analytics.tax import (
    DEDUCTION_KRW,
    TAX_RATE,
    capital_gains_tax,
    capital_gains_tax_by_year,
    settlement_date,
)

RATE = 1000.0  # round USD/KRW so the expected KRW amounts stay readable


def _fill(pnl, year=2026, market="nasdaq"):
    return {
        "market": market,
        "pnl": pnl,
        "timestamp": f"{year}-06-01T12:00:00",
    }


def _rates(*years):
    """Flat USD/KRW covering every day of the given years."""
    years = years or (2024, 2025, 2026, datetime.now().year)
    return {
        date(y, m, d): RATE
        for y in years
        for m in range(1, 13)
        for d in range(1, 29)
    }


class TestCapitalGainsTax:
    def test_under_deduction_owes_nothing(self):
        result = capital_gains_tax([_fill(1000.0)], 2026, _rates())
        assert result["realized_pnl"] == 1_000_000.0
        assert result["tax"] == 0.0
        assert result["room"] == DEDUCTION_KRW - 1_000_000.0

    def test_over_deduction_taxes_the_excess_only(self):
        # 3,000 USD * 1,000 = 3,000,000 KRW, 500,000 over the deduction
        result = capital_gains_tax([_fill(3000.0)], 2026, _rates())
        assert result["taxable"] == 500_000.0
        assert result["tax"] == 500_000.0 * TAX_RATE
        assert result["room"] == 0.0

    def test_losses_net_against_gains(self):
        fills = [_fill(3000.0), _fill(-2000.0)]
        result = capital_gains_tax(fills, 2026, _rates())
        assert result["realized_pnl"] == 1_000_000.0
        assert result["tax"] == 0.0

    def test_losses_make_room_for_gains_in_the_same_year(self):
        """800,000 won lost: gains of 3,300,000 can follow untaxed. Taking
        them is what the figure is for, so check that they are."""
        result = capital_gains_tax([_fill(-800.0)], 2026, _rates())
        assert result["realized_pnl"] == -800_000.0
        assert result["room"] == DEDUCTION_KRW + 800_000
        assert result["tax"] == 0.0
        taken = capital_gains_tax([_fill(-800.0), _fill(3300.0)], 2026, _rates())
        assert (taken["tax"], taken["room"]) == (0.0, 0.0)

    def test_krx_is_not_taxed(self):
        fills = [_fill(9999.0, market="krx")]
        result = capital_gains_tax(fills, 2026, _rates())
        assert result["realized_pnl"] == 0.0
        assert result["tax"] == 0.0

    def test_other_years_and_open_positions_excluded(self):
        fills = [
            _fill(9999.0, year=2025),
            {"market": "nasdaq", "pnl": None, "timestamp": "2026-06-01T12:00:00"},
        ]
        result = capital_gains_tax(fills, 2026, _rates())
        assert result["realized_pnl"] == 0.0
        assert result["room"] == DEDUCTION_KRW

    def test_bad_timestamp_is_skipped(self):
        fills = [{"market": "nasdaq", "pnl": 9999.0, "timestamp": "not-a-date"}]
        assert capital_gains_tax(fills, 2026, _rates())["realized_pnl"] == 0.0

    def test_each_fill_uses_its_own_day_rate(self):
        """The whole point of the FX series: a fill converts at its own date."""
        rates = {date(2026, 1, 15): 1000.0, date(2026, 7, 15): 2000.0}
        fills = [
            {"market": "nasdaq", "pnl": 100.0, "timestamp": "2026-01-15T12:00:00"},
            {"market": "nasdaq", "pnl": 100.0, "timestamp": "2026-07-15T12:00:00"},
        ]
        result = capital_gains_tax(fills, 2026, rates)
        assert result["realized_pnl"] == 300_000.0
        # equal-sized fills at 1,000 and 2,000 average to 1,500
        assert result["fx_rate"] == 1500.0

    def test_fx_rate_is_weighted_by_fill_size(self):
        rates = {date(2026, 1, 15): 1000.0, date(2026, 7, 15): 2000.0}
        fills = [
            {"market": "nasdaq", "pnl": 300.0, "timestamp": "2026-01-15T12:00:00"},
            {"market": "nasdaq", "pnl": 100.0, "timestamp": "2026-07-15T12:00:00"},
        ]
        # (300*1000 + 100*2000) / 400 = 1,250
        assert capital_gains_tax(fills, 2026, rates)["fx_rate"] == 1250.0

    def test_fx_rate_is_an_average_when_usd_cancels_out(self):
        rates = {
            date(2026, 1, 15): 1000.0,
            date(2026, 7, 15): 2000.0,
            date(2026, 12, 31): 1400.0,
        }
        fills = [
            {"market": "nasdaq", "pnl": 100.0, "timestamp": "2026-01-15T12:00:00"},
            {"market": "nasdaq", "pnl": -100.0, "timestamp": "2026-07-15T12:00:00"},
        ]
        result = capital_gains_tax(fills, 2026, rates)
        # both fills weigh the same, whichever way they went
        assert result["fx_rate"] == 1500.0
        assert result["realized_pnl"] == -100_000.0
        assert result["realized_pnl_usd"] == 0.0

    def test_fx_rate_stays_within_the_rates_when_gains_meet_losses(self):
        """The net amounts divided gave -3,600 here, and a negative deduction."""
        rates = {date(2026, 1, 15): 1300.0, date(2026, 7, 15): 1400.0}
        fills = [
            {"market": "nasdaq", "pnl": 5000.0, "timestamp": "2026-01-15T12:00:00"},
            {"market": "nasdaq", "pnl": -4900.0, "timestamp": "2026-07-15T12:00:00"},
        ]
        result = capital_gains_tax(fills, 2026, rates)
        assert 1300.0 < result["fx_rate"] < 1400.0
        assert result["room_usd"] > 0

    def test_usd_display_round_trips_the_krw_assessment(self):
        result = capital_gains_tax([_fill(3000.0)], 2026, _rates())
        # KRW is the assessment; USD is that divided by the applied rate
        assert result["realized_pnl_usd"] == 3000.0
        assert result["tax_usd"] == result["tax"] / result["fx_rate"]
        assert result["room_usd"] == (
            result["room"] / result["fx_rate"]
        )

    def test_no_rates_reports_unavailable_instead_of_guessing(self):
        result = capital_gains_tax([_fill(9999.0)], 2026, {})
        assert result["year"] == 2026
        assert result["tax"] is None
        assert result["realized_pnl"] is None


def _trade(side, qty, price, when, pnl=None, symbol="AAPL"):
    return {
        "market": "nasdaq", "symbol": symbol, "side": side, "quantity": qty,
        "price": price, "timestamp": when, "pnl": pnl,
    }


class TestKoreanRules:
    """Settlement dates decide the rate and the year; the cost has its own
    rate."""

    @pytest.mark.parametrize("when, settles", [
        ("2026-12-14T23:40:00", date(2026, 12, 15)),    # Monday's session
        ("2026-12-15T05:30:00", date(2026, 12, 15)),    # still Monday's
        ("2026-12-15T11:00:00", date(2026, 12, 16)),    # Tuesday's day market
        ("2026-12-19T03:00:00", date(2026, 12, 21)),    # Friday's -> Monday
        ("2026-12-24T23:40:00", date(2026, 12, 28)),    # over Christmas
        ("2026-12-30T23:40:00", date(2026, 12, 31)),
        ("2026-12-31T23:40:00", date(2027, 1, 4)),
    ])
    def test_settlement(self, when, settles):
        assert settlement_date(when) == settles

    def test_the_last_session_of_december_belongs_to_the_next_year(self):
        rates = {date(2026, 1, 1): 1000.0}
        fills = [
            _trade("buy", 10, 100, "2026-12-01T23:40:00"),
            _trade("sell", 5, 200, "2026-12-30T23:40:00", pnl=500),
            _trade("sell", 5, 200, "2026-12-31T23:40:00", pnl=500),
        ]
        assert capital_gains_tax(fills, 2026, rates)["realized_pnl"] == 500_000
        assert capital_gains_tax(fills, 2027, rates)["realized_pnl"] == 500_000
        assert 2027 in [r["year"] for r in capital_gains_tax_by_year(fills, rates)]

    def test_a_rate_that_rose_is_a_gain_on_its_own(self):
        """1,000 shares bought and sold at $100, at 1,300 and 1,450."""
        rates = {date(2026, 1, 1): 1300.0, date(2026, 6, 1): 1450.0}
        fills = [
            _trade("buy", 1000, 100, "2026-02-02T23:40:00"),
            _trade("sell", 1000, 100, "2026-07-01T23:40:00", pnl=0.0),
        ]
        result = capital_gains_tax(fills, 2026, rates)
        assert result["realized_pnl_usd"] == 0
        assert result["realized_pnl"] == pytest.approx(15_000_000)
        assert result["tax"] == pytest.approx((15_000_000 - DEDUCTION_KRW) * TAX_RATE)

    def test_the_cost_rate_is_the_average_of_the_buys(self):
        rates = {date(2026, 1, 1): 1000.0, date(2026, 3, 1): 1400.0,
                 date(2026, 6, 1): 1500.0}
        fills = [
            _trade("buy", 10, 100, "2026-02-02T23:40:00"),      # 1,000
            _trade("buy", 10, 100, "2026-04-01T23:40:00"),      # 1,400
            _trade("sell", 10, 110, "2026-07-01T23:40:00", pnl=100),
            # what is left keeps the same average
            _trade("sell", 10, 110, "2026-08-03T23:40:00", pnl=100),
            # sold out and bought again: the new rate only
            _trade("buy", 10, 100, "2026-09-01T23:40:00"),
            _trade("sell", 10, 110, "2026-10-01T23:40:00", pnl=100),
        ]
        result = capital_gains_tax(fills, 2026, rates)
        one = 1100 * 1500 - 1000 * 1200
        assert result["realized_pnl"] == pytest.approx(
            2 * one + (1100 * 1500 - 1000 * 1500)
        )

    def test_shares_from_before_the_records_take_the_rate_of_the_sale(self):
        rates = {date(2026, 1, 1): 1400.0}
        fills = [_trade("sell", 10, 110, "2026-07-01T23:40:00", pnl=100)]
        assert capital_gains_tax(fills, 2026, rates)["realized_pnl"] == 140_000


class TestCapitalGainsTaxByYear:
    def test_one_row_per_year_newest_first(self):
        fills = [_fill(100.0, year=2024), _fill(200.0, year=2026)]
        rows = capital_gains_tax_by_year(fills, _rates())
        assert [r["year"] for r in rows] == sorted(
            {2024, 2026, datetime.now().year}, reverse=True
        )

    def test_current_year_shown_even_with_no_fills(self):
        rows = capital_gains_tax_by_year([], _rates())
        assert [r["year"] for r in rows] == [datetime.now().year]
        assert rows[0]["room"] == DEDUCTION_KRW

    def test_krx_only_year_gets_no_row(self):
        rows = capital_gains_tax_by_year(
            [_fill(5000.0, year=2024, market="krx")], _rates()
        )
        assert 2024 not in [r["year"] for r in rows]


class TestRateLookup:
    """No page waits for Yahoo, and a rate is never kept for good."""

    @staticmethod
    def _fresh(monkeypatch, fetch):
        from src.analytics import tax

        monkeypatch.setattr(tax, "_rates_cache", {})
        monkeypatch.setattr(tax, "_refreshing", {})
        monkeypatch.setattr(tax, "_fetch_usdkrw", fetch)
        return tax

    @pytest.mark.asyncio
    async def test_first_visit_does_not_wait(self, monkeypatch):
        gate = threading.Event()
        calls = []

        def fetch(*span):
            calls.append(span)
            gate.wait(5)
            return _rates(2026)

        tax = self._fresh(monkeypatch, fetch)
        assert await tax.usdkrw_rates([], wait=0.01) is None
        assert await tax.usdkrw_rates([], wait=0.01) is None
        gate.set()
        assert await tax.usdkrw_rates([], wait=5) == _rates(2026)
        assert len(calls) == 1

    @pytest.mark.asyncio
    async def test_an_old_rate_is_shown_while_a_new_one_is_fetched(self, monkeypatch):
        answers = iter([{"old": 1.0}, {"new": 2.0}])
        tax = self._fresh(monkeypatch, lambda *_: next(answers))
        assert await tax.usdkrw_rates([]) == {"old": 1.0}
        span, (at, rates) = next(iter(tax._rates_cache.items()))
        tax._rates_cache[span] = (at - tax.RATES_TTL - 1, rates)
        assert await tax.usdkrw_rates([], wait=0) == {"old": 1.0}
        await next(iter(tax._refreshing.values()))
        assert await tax.usdkrw_rates([], wait=0) == {"new": 2.0}

    @pytest.mark.asyncio
    async def test_a_failed_refresh_keeps_the_old_rate(self, monkeypatch):
        answers = iter([{"old": 1.0}])
        tax = self._fresh(monkeypatch, lambda *_: next(answers))
        await tax.usdkrw_rates([])
        span, (at, rates) = next(iter(tax._rates_cache.items()))
        tax._rates_cache[span] = (at - tax.RATES_TTL - 1, rates)
        await tax.usdkrw_rates([])
        await next(iter(tax._refreshing.values()))
        assert await tax.usdkrw_rates([]) == {"old": 1.0}

    @pytest.mark.asyncio
    async def test_a_failed_first_lookup_is_empty_not_pending(self, monkeypatch):
        def fetch(*_):
            raise OSError("no network")

        tax = self._fresh(monkeypatch, fetch)
        assert await tax.usdkrw_rates([]) == {}


@pytest.mark.parametrize("now, last", [
    (datetime(2026, 11, 30, 12), None),
    (datetime(2026, 12, 25, 12), date(2026, 12, 30)),
    (datetime(2026, 12, 31, 6, 59), date(2026, 12, 30)),    # its after-hours session
    (datetime(2026, 12, 31, 7, 1), None),
    (datetime(2027, 12, 20, 12), date(2027, 12, 30)),       # the 31st is a Friday
    (datetime(2028, 12, 20, 12), date(2028, 12, 28)),       # and here a Sunday
])
def test_the_last_sale_that_counts_for_this_year(now, last):
    from src.analytics.tax import last_day_to_sell, settlement_date

    assert last_day_to_sell(now) == last
    if last:
        sold = datetime(last.year, last.month, last.day, 23, 30)
        assert settlement_date(sold).year == last.year


def test_a_split_does_not_lose_the_rate_the_shares_were_bought_at():
    """10 shares became 40. After the sale of 20 the record looked empty, and
    the rest was taxed as if bought at the rate of its own sale."""
    from src.analytics.tax import capital_gains_tax

    def fill(day, side, quantity, price, pnl=None):
        return {"timestamp": datetime(2026, *day, 23, 40).isoformat(), "symbol": "A",
                "market": "nasdaq", "side": side, "quantity": quantity, "price": price, "pnl": pnl}

    rates = {date(2026, m, d): 1000.0 if m < 6 else 1500.0
             for m in range(1, 13) for d in range(1, 29)}
    fills = [fill((3, 3), "buy", 10, 100.0),
             fill((7, 7), "sell", 20, 25.0, 0.0), fill((8, 4), "sell", 20, 25.0, 0.0)]
    # Bought for 1,000,000 won, sold for 1,500,000
    assert capital_gains_tax(fills, 2026, rates)["realized_pnl"] == pytest.approx(500_000)
