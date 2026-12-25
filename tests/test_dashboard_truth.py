"""What the dashboard and the alerts say must match what the bot will do."""

import json
import math
from datetime import datetime, timedelta
from decimal import Decimal
from unittest.mock import AsyncMock, MagicMock

import pytest

import src.web.app as web_app
from src.bot.dashboard_sync import DashboardSyncMixin
from src.broker.kis.auth import WEBSOCKET_KEY_TTL, KISAuth
from src.strategy.plan import position_plan
from src.web.app import NO_STOP_PCT, DashboardState, PositionInfo

PARAMS = {
    "avg_down_levels": [[35, 0.5], [30, 0.3], [25, 0.2]],
    "sell_levels": [[65, 0.3], [70, 0.3], [75, 0.4]],
    "stop_loss_levels": [[-10, 0.5], [-20, 1.0]],
    "cooldown_days": 3,
}


def _position(**over) -> PositionInfo:
    record = {
        "symbol": "AAPL", "market": "NASDAQ", "quantity": 10,
        "avg_price": 100.0, "current_price": 85.0, "pnl": -150.0,
        "pnl_pct": -15.0, "stage_cooldown_days": 3, **over,
    }
    return DashboardState._position_from_record(record)


def _planned(**over) -> PositionInfo:
    state = DashboardState()
    state.symbol_params = {"AAPL": PARAMS}
    state.positions = {"AAPL": _position(**over)}
    state.apply_position_plans()
    return state.positions["AAPL"]


class TestNextRung:
    def test_a_ladder_past_its_cooldown_starts_over(self):
        old = (datetime.now() - timedelta(days=4)).isoformat()
        pos = _planned(
            buy_stage=2, sell_stage=3, last_buy_date=old, last_sell_date=old,
        )
        assert (pos.next_buy_rsi, pos.next_buy_stage) == (35, 1)
        assert pos.next_sell_rsi == 65

    def test_a_ladder_in_its_cooldown_goes_on(self):
        recent = (datetime.now() - timedelta(days=1)).isoformat()
        pos = _planned(
            buy_stage=2, sell_stage=3, last_buy_date=recent, last_sell_date=recent,
        )
        assert (pos.next_buy_rsi, pos.next_buy_stage) == (25, 3)
        assert pos.next_sell_rsi is None

    def test_no_time_on_record_is_ready_for_buys_only(self):
        pos = _planned(buy_stage=1, sell_stage=1)
        assert pos.next_buy_stage == 1
        assert pos.next_sell_rsi == 70

    def test_the_plan_agrees_with_the_trading_rule(self):
        """The RSI shown is the one at which the strategy's own ladder fires."""
        from src.strategy.rsi_rules import resolve_buy_stage, resolve_sell_stage

        buys, sells = PARAMS["avg_down_levels"], PARAMS["sell_levels"]
        for stage in range(4):
            for ready in (False, True):
                plan = position_plan(
                    PARAMS, stage, stage, 0, 100.0, buy_ready=ready, sell_ready=ready,
                )
                fires = [r for r in range(100, -1, -1)
                         if resolve_buy_stage(r, stage, buys, ready)[0] is not None]
                assert plan["next_buy_rsi"] == (fires[0] if fires else None)
                fires = [r for r in range(101)
                         if resolve_sell_stage(r, stage, sells, ready)[0] is not None]
                assert plan["next_sell_rsi"] == (fires[0] if fires else None)


class TestStopLine:
    def test_distance_is_measured_to_the_armed_rung(self):
        first = _planned(sl_stage=0)
        assert first.stop_loss_pct == -10 and first.stop_loss_distance == -5
        second = _planned(sl_stage=1)
        assert second.stop_loss_pct == -20 and second.stop_loss_distance == 5

    def test_no_stop_armed(self):
        spent = _planned(sl_stage=2)
        assert spent.stop_loss_pct == NO_STOP_PCT and not spent.stop_armed
        assert _planned(sl_stage=0).stop_armed

    def test_a_spent_ladder_is_not_near_its_stop(self):
        state = DashboardState()
        state.symbol_params = {"AAPL": PARAMS}
        state.positions = {"AAPL": _position(sl_stage=2)}
        state.apply_position_plans()
        state.update_risk_alerts()
        assert state.risk_alerts == []


class TestStopAlert:
    @pytest.mark.asyncio
    async def test_one_message_while_the_price_wobbles_at_the_line(self):
        bot = DashboardSyncMixin()
        bot.notifier = MagicMock()
        bot.notifier.notify_stop_loss_imminent = AsyncMock()
        pos = MagicMock(symbol="AAPL")
        for pnl in [-8.1, -7.9, -8.2, -10.1, -9.5, -7.0] * 10:
            await bot._check_stop_loss_alert(pos, pnl, -10.0)
        assert bot.notifier.notify_stop_loss_imminent.await_count == 1

        await bot._check_stop_loss_alert(pos, -3.0, -10.0)   # clear of the line
        await bot._check_stop_loss_alert(pos, -8.5, -10.0)
        assert bot.notifier.notify_stop_loss_imminent.await_count == 2


class TestLiveSnapshot:
    def test_nan_does_not_cost_the_page_its_update(self):
        text = web_app._ws_json({"data": {"rsi": math.nan, "x": [1.5, math.inf]}})
        assert json.loads(text) == {"data": {"rsi": None, "x": [1.5, None]}}
        assert "NaN" not in text and "Infinity" not in text

    def test_snapshot_carries_the_lists_the_page_shows(self, monkeypatch):
        state = DashboardState()
        state.symbol_params = {"AAPL": PARAMS}
        state.positions = {"AAPL": _position(current_price=91.0, pnl_pct=-9.0)}
        state.rsi_values = {"AAPL": 31.0, "MSFT": 22.0}
        monkeypatch.setattr(web_app, "dashboard_state", state)
        snap = web_app.get_dashboard_snapshot()
        assert [c["symbol"] for c in snap["buy_candidates"]] == ["MSFT", "AAPL"]
        assert snap["sell_candidates"] == []
        assert snap["risk_alerts"][0]["symbol"] == "AAPL"
        assert snap["risk_alerts"][0]["distance"] == pytest.approx(1.0)


class TestErrorPage:
    def test_a_failed_page_carries_the_security_headers(self, monkeypatch):
        from fastapi.testclient import TestClient

        monkeypatch.setenv("DASHBOARD_NO_AUTH", "1")
        monkeypatch.setattr(web_app, "verify_session", lambda *_: True)
        app = web_app.create_app()

        @app.get("/boom")
        async def boom():
            raise RuntimeError("x")

        resp = TestClient(app, raise_server_exceptions=False).get(
            "/boom", headers={"accept": "text/html"},
        )
        assert resp.status_code == 500
        assert resp.headers["x-frame-options"] == "DENY"
        assert "content-security-policy" in resp.headers


class TestSocketKey:
    @pytest.mark.asyncio
    async def test_an_old_key_is_not_reused(self):
        keys = iter(["one", "two"])

        class Resp:
            status = 200
            async def __aenter__(self): return self
            async def __aexit__(self, *_): return False
            async def json(self): return {"approval_key": next(keys)}

        session = MagicMock()
        session.post = lambda *a, **k: Resp()
        auth = KISAuth("k", "s", "1", "https://example.invalid")
        assert await auth.get_websocket_key(session) == "one"
        assert await auth.get_websocket_key(session) == "one"
        auth._websocket_key_at -= WEBSOCKET_KEY_TTL
        assert await auth.get_websocket_key(session) == "two"


class TestFillMessages:
    def _manager(self):
        from src.execution.order_manager import OrderManager

        om = OrderManager.__new__(OrderManager)
        om.notifier = MagicMock()
        om.notifier.notify_sell_executed = AsyncMock()
        om.broker = MagicMock()
        return om

    @pytest.mark.asyncio
    @pytest.mark.parametrize("filled, partial", [(4, True), (20, False)])
    async def test_partly_filled_exit_is_not_called_everything(self, filled, partial):
        from src.core.types import Market, Order, OrderSide, OrderType

        om = self._manager()
        order = Order(
            symbol="AAPL", market=Market.NASDAQ, side=OrderSide.SELL,
            order_type=OrderType.MARKET, quantity=20, price=Decimal("90"),
        )
        await om._send_trade_notification(
            order, {"reason": "take_profit", "sell_portion": 1.0},
            Decimal("90"), filled, submitted=False,
        )
        kwargs = om.notifier.notify_sell_executed.await_args.kwargs
        assert kwargs["is_partial"] is partial

    @pytest.mark.asyncio
    async def test_a_failed_quote_is_named(self):
        from src.core.types import Market, Signal, SignalType

        om = self._manager()
        om.broker.get_current_price = AsyncMock(side_effect=TimeoutError())
        signal = MagicMock(spec=Signal)
        signal.symbol, signal.market = "AAPL", Market.NASDAQ
        signal.signal_type = SignalType.EXIT_LONG
        assert await om._signal_to_order(signal) is None
        assert "시세 조회 실패" in om._no_order_note
