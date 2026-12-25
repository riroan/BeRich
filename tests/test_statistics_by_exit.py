"""What each kind of exit earned or cost."""

from src.analytics.statistics import TradeStatistics


def test_exits_are_told_apart():
    def sale(pnl, reason):
        return {"symbol": "AAPL", "timestamp": "2026-12-01T10:00:00", "pnl": pnl, "reason": reason}

    stats = TradeStatistics([
        sale(50, "staged_sell_stage_1"), sale(30, "rsi_overbought"), sale(-90, "stop_loss"),
        sale(20, "take_profit"), sale(5, None), {"symbol": "AAPL", "pnl": None},
    ]).calculate()
    assert {e.symbol: (e.total_trades, float(e.total_pnl)) for e in stats.by_exit} == {
        "Signal": (2, 80.0), "Stop loss": (1, -90.0),
        "Take profit": (1, 20.0), "Not recorded": (1, 5.0),
    }
