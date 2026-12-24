"""Tests for RiskManager — limits are fractions of account equity."""

import pytest
from decimal import Decimal
from datetime import date, datetime
from unittest.mock import patch
from zoneinfo import ZoneInfo

from src.risk.manager import RiskManager, trading_day
from src.risk.limits import RiskLimits
from src.core.types import Order, Position, Market, OrderSide, OrderType


def _order(symbol="AAPL", side=OrderSide.BUY, quantity=10,
           price=Decimal("100"), market=Market.NASDAQ):
    return Order(
        symbol=symbol, market=market, side=side,
        order_type=OrderType.LIMIT, quantity=quantity, price=price,
    )


class TestRiskLimitsConfig:
    def test_defaults_are_fractions(self):
        lim = RiskLimits()
        assert lim.max_daily_loss_pct == 0.03
        assert lim.max_position_pct == 0.25
        assert lim.max_total_exposure_pct == 1.0

    def test_from_config_reads_pct_keys(self):
        lim = RiskLimits.from_config({
            "max_daily_loss_pct": 0.05,
            "max_position_pct": 0.30,
            "max_total_exposure_pct": 0.8,
            "max_daily_trades": 20,
            "position_sizing": {"risk_per_trade": 0.01},
        })
        assert lim.max_daily_loss_pct == 0.05
        assert lim.max_position_pct == 0.30
        assert lim.max_total_exposure_pct == 0.8
        assert lim.max_daily_trades == 20
        assert lim.risk_per_trade == 0.01


class TestPctHelper:
    def test_pct_scales_with_equity(self):
        m = RiskManager(RiskLimits(), account_value=Decimal("10000"))
        assert m._pct(0.25) == Decimal("2500.00")

    def test_zero_equity_yields_zero_limit(self):
        m = RiskManager(RiskLimits(), account_value=Decimal("0"))
        assert m._pct(0.25) == Decimal("0")

    def test_negative_equity_treated_as_zero(self):
        m = RiskManager(RiskLimits(), account_value=Decimal("-5"))
        assert m._pct(0.25) == Decimal("0")


class TestValidateOrder:
    @pytest.fixture
    def manager(self):
        # equity $10,000 → per-position cap 25% = $2,500,
        # daily-loss cap 3% = $300, total-exposure cap 100% = $10,000
        return RiskManager(
            RiskLimits(
                max_daily_loss_pct=0.03,
                max_position_pct=0.25,
                max_total_exposure_pct=1.0,
                max_daily_trades=5,
                max_position_quantity=100,
            ),
            account_value=Decimal("10000"),
        )

    def test_valid_usd_order_passes(self, manager):
        # 10 × $100 = $1,000 ≤ $2,500
        ok, reason = manager.validate_order(_order(quantity=10))
        assert ok is True and reason is None

    def test_position_pct_rejects_oversized_usd_order(self, manager):
        # 30 × $100 = $3,000 > $2,500 (25% of $10k). The exact bug class
        # the KRW-limit audit flagged: a realistic USD order now trips.
        ok, reason = manager.validate_order(_order(quantity=30))
        assert ok is False
        assert "Position value too large" in reason

    def test_position_pct_at_boundary_passes(self, manager):
        # 25 × $100 = $2,500 == cap (not strictly greater)
        ok, _ = manager.validate_order(_order(quantity=25))
        assert ok is True

    def test_total_exposure_pct_rejects(self, manager):
        manager.update_positions([Position(
            symbol="MSFT", market=Market.NASDAQ, quantity=90,
            avg_entry_price=Decimal("100"), current_price=Decimal("100"),
            unrealized_pnl=Decimal("0"),
        )])  # existing exposure $9,000
        # new $2,000 → $11,000 > $10,000 cap
        ok, reason = manager.validate_order(
            _order(quantity=20, price=Decimal("100"))
        )
        assert ok is False
        assert "Total exposure limit exceeded" in reason

    def test_daily_loss_pct_blocks_further_orders(self, manager):
        manager.record_trade(Decimal("-301"))  # beyond -3% ($300)
        ok, reason = manager.validate_order(_order(quantity=1))
        assert ok is False
        assert "Daily loss limit exceeded" in reason

    def test_daily_loss_exactly_at_limit_allowed(self, manager):
        manager.record_trade(Decimal("-300"))  # not < -300
        ok, _ = manager.validate_order(_order(quantity=1))
        assert ok is True

    def test_zero_equity_is_fail_safe(self):
        # Unknown balance ⇒ every priced order rejected (never trade blind)
        m = RiskManager(RiskLimits(), account_value=Decimal("0"))
        ok, reason = m.validate_order(_order(quantity=1, price=Decimal("1")))
        assert ok is False
        assert "Position value too large" in reason

    def test_market_order_without_price_skips_value_checks(self, manager):
        o = Order(symbol="AAPL", market=Market.NASDAQ, side=OrderSide.BUY,
                  order_type=OrderType.MARKET, quantity=90, price=None)
        ok, _ = manager.validate_order(o)
        assert ok is True

    def test_daily_trade_limit(self, manager):
        for _ in range(5):
            manager.record_trade(Decimal("0"))
        ok, reason = manager.validate_order(_order())
        assert ok is False
        assert "Daily trade limit exceeded" in reason

    def test_position_quantity_limit(self, manager):
        manager.update_positions([Position(
            symbol="AAPL", market=Market.NASDAQ, quantity=95,
            avg_entry_price=Decimal("1"), current_price=Decimal("1"),
            unrealized_pnl=Decimal("0"),
        )])
        ok, reason = manager.validate_order(
            _order(quantity=10, price=Decimal("1"))
        )
        assert ok is False
        assert "Single position quantity limit exceeded" in reason

    # A sell only shrinks a held position (the bot never sells short), so
    # none of the limits may stop it — above all not a stop-loss.

    def test_sell_passes_after_daily_loss_limit(self, manager):
        manager.record_trade(Decimal("-301"))  # buys are blocked now
        ok, reason = manager.validate_order(_order(side=OrderSide.SELL))
        assert ok is True and reason is None

    def test_sell_passes_after_daily_trade_limit(self, manager):
        for _ in range(5):
            manager.record_trade(Decimal("0"))
        ok, _ = manager.validate_order(_order(side=OrderSide.SELL))
        assert ok is True

    def test_sell_passes_when_exposure_is_at_the_cap(self, manager):
        manager.update_positions([Position(
            symbol="AAPL", market=Market.NASDAQ, quantity=100,
            avg_entry_price=Decimal("100"), current_price=Decimal("100"),
            unrealized_pnl=Decimal("0"),
        )])  # exposure $10,000 == cap; selling $2,000 must not "exceed" it
        ok, _ = manager.validate_order(
            _order(side=OrderSide.SELL, quantity=20)
        )
        assert ok is True

    def test_sell_of_a_large_position_passes(self, manager):
        # 40 × $100 = $4,000, over the $2,500 per-position buy cap
        ok, _ = manager.validate_order(
            _order(side=OrderSide.SELL, quantity=40)
        )
        assert ok is True

    def test_sell_passes_with_unknown_equity(self):
        # Buys fail safe on an unknown balance; exits must not
        m = RiskManager(RiskLimits(), account_value=Decimal("0"))
        ok, _ = m.validate_order(
            _order(side=OrderSide.SELL, quantity=1, price=Decimal("1"))
        )
        assert ok is True


class TestRecordTradeAndStats:
    @pytest.fixture
    def manager(self):
        return RiskManager(
            RiskLimits(max_daily_loss_pct=0.03),
            account_value=Decimal("10000"),
        )

    def test_record_accumulates(self, manager):
        manager.record_trade(Decimal("100"))
        manager.record_trade(Decimal("-40"))
        assert manager._daily_pnl == Decimal("60")
        assert manager._daily_trades == 2

    def test_daily_stats_budget_is_equity_based(self, manager):
        manager.record_trade(Decimal("-50"))
        stats = manager.get_daily_stats()
        # cap = 3% of $10,000 = $300; remaining = 300 + (-50) = 250
        assert stats["remaining_loss_budget"] == Decimal("250.00")
        assert stats["daily_pnl"] == Decimal("-50")

    def test_daily_reset_clears(self, manager):
        manager.record_trade(Decimal("-999"))
        with patch("src.risk.manager.trading_day", return_value=date(2099, 1, 1)):
            ok, _ = manager.validate_order(
                _order(quantity=1, price=Decimal("1"))
            )
        assert ok is True
        assert manager._daily_pnl == Decimal("0")


class TestCalculatePositionSize:
    @pytest.fixture
    def manager(self):
        m = RiskManager(
            RiskLimits(max_position_pct=0.25, max_position_quantity=500),
            account_value=Decimal("10000"),
        )
        m.available_cash = Decimal("5000")
        return m

    def test_capped_by_quantity(self, manager):
        assert manager.calculate_position_size("AAPL", Decimal("100"), 0.1) == 5

    def test_capped_by_position_pct(self, manager):
        # signal 1.0 → buy_amount 5000, qty 100 @ $50;
        # value 100×50=5000 > 25% of 10000 ($2500) → 2500/50 = 50
        assert manager.calculate_position_size("AAPL", Decimal("50"), 1.0) == 50

    def test_zero_or_negative_price(self, manager):
        assert manager.calculate_position_size("AAPL", Decimal("0"), 0.5) == 0
        assert manager.calculate_position_size("AAPL", Decimal("-1"), 0.5) == 0


class TestUpdateMethods:
    def test_update_account_value_rescales_limits(self):
        m = RiskManager(RiskLimits(max_position_pct=0.25),
                         account_value=Decimal("1000"))
        assert m._pct(0.25) == Decimal("250.00")
        m.update_account_value(Decimal("4000"))
        assert m._pct(0.25) == Decimal("1000.00")


class TestLimitsCountWhatIsHeld:
    """The per-stock and total limits saw each order on its own: with
    nothing ever reported as held, 96% of the account went into one stock."""

    @pytest.fixture
    def manager(self):
        return RiskManager(RiskLimits(), account_value=Decimal("10000"))

    def _hold(self, manager, **quantities):
        manager.update_positions([Position(
            symbol=symbol, market=Market.NASDAQ, quantity=quantity,
            avg_entry_price=Decimal("100"), current_price=Decimal("100"),
            unrealized_pnl=Decimal("0"),
        ) for symbol, quantity in quantities.items()])

    def test_held_shares_count_towards_the_stock_limit(self, manager):
        self._hold(manager, AAPL=20)
        assert manager.validate_order(_order(quantity=5))[0] is True       # 25%
        ok, reason = manager.validate_order(_order(quantity=6))
        assert ok is False and "Position value too large" in reason

    def test_other_stocks_count_towards_the_total(self, manager):
        self._hold(manager, MSFT=90)
        ok, reason = manager.validate_order(_order(quantity=11))
        assert ok is False and "Total exposure" in reason

    @pytest.mark.parametrize("held, allowed", [
        ({}, 25), ({"AAPL": 20}, 5), ({"AAPL": 30}, 0), ({"MSFT": 90}, 10),
    ])
    def test_the_most_a_buy_may_add_is_what_validation_accepts(self, manager, held, allowed):
        self._hold(manager, **held)
        assert manager.max_buy_quantity("AAPL", Decimal("100")) == allowed
        if allowed:
            assert manager.validate_order(_order(quantity=allowed))[0] is True
        assert manager.validate_order(_order(quantity=allowed + 1))[0] is False

    def test_unknown_equity_allows_nothing(self):
        manager = RiskManager(RiskLimits(), account_value=Decimal("0"))
        assert manager.max_buy_quantity("AAPL", Decimal("100")) == 0


class TestTradingDay:
    def _kst(self, *args):
        return datetime(*args, tzinfo=ZoneInfo("Asia/Seoul"))

    @pytest.mark.parametrize("year_month", [(2026, 12), (2026, 7)])
    def test_korean_midnight_is_the_middle_of_a_us_day(self, year_month):
        before = self._kst(*year_month, 15, 23, 59)
        after = self._kst(*year_month, 16, 0, 1)
        close = self._kst(*year_month, 16, 6, 59)
        assert trading_day(before) == trading_day(after) == trading_day(close)
        assert trading_day(self._kst(*year_month, 16, 11, 0)) == date(*year_month, 16)

    def test_a_losing_day_stays_closed_across_a_restart(self):
        manager = RiskManager(RiskLimits(), account_value=Decimal("10000"))
        manager.record_trade(Decimal("-301"))
        saved = manager.export_day()

        restarted = RiskManager(RiskLimits(), account_value=Decimal("10000"))
        restarted.record_trade(Decimal("-10"))       # filled while it was down
        restarted.restore_day(saved)
        assert restarted.get_daily_stats()["daily_pnl"] == Decimal("-311")
        assert restarted.validate_order(_order(quantity=1))[0] is False

        next_day = RiskManager(RiskLimits(), account_value=Decimal("10000"))
        next_day.restore_day({**saved, "day": "2020-01-02"})
        assert next_day.get_daily_stats()["daily_trades"] == 0
