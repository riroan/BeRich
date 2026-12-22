"""Saved strategy parameters are checked before they reach the live bot.

A bad shape used to be stored as sent: every dashboard page then returned
500, and the running bot hot-reloaded the same values.
"""

import asyncio

import pytest
from fastapi.testclient import TestClient

from src.data.storage import Storage
from src.strategy.params import validate_strategy_params
from src.web import app as web_app
from src.web.app import DashboardState

GOOD = {
    "rsi_period": 14,
    "rsi_method": "wilder",
    "cooldown_days": 1,
    "stop_loss_reentry_days": 3,
    "avg_down_levels": [[30, 0.5], [25, 0.3], [20, 0.2]],
    "sell_levels": [[70, 0.3], [75, 0.4], [80, 0.5]],
    "stop_loss_levels": [[-10, 0.5], [-15, 1.0]],
    "take_profit_levels": [],
}


def test_good_params_pass_unchanged():
    assert validate_strategy_params(dict(GOOD)) == GOOD


def test_unknown_keys_are_left_alone():
    assert validate_strategy_params({"my_custom_knob": "x"}) == {"my_custom_knob": "x"}


@pytest.mark.parametrize("patch, message", [
    ({"avg_down_levels": "oops"}, "Buy levels must be a list"),
    ({"avg_down_levels": [[10]]}, "row 1 must be two numbers"),
    ({"avg_down_levels": None}, "Buy levels must be a list"),
    ({"avg_down_levels": [[30, 0.5], [40, 0.3], [25, 0.2]]}, "Buy levels must get lower"),
    ({"avg_down_levels": [[30, 0.5], [30, 0.3]]}, "Buy levels must get lower"),
    ({"sell_levels": [[80, 0.5], [70, 0.5]]}, "Sell levels must get higher"),
    ({"sell_levels": [[70, 1.5]]}, "portion must be above 0% and at most 100%"),
    ({"sell_levels": [[70, 0]]}, "portion must be above 0%"),
    ({"avg_down_levels": [[30, 0]]}, "portion must be above 0%"),
    ({"stop_loss_levels": [[-10, 0.0]]}, "portion must be above 0%"),
    ({"sell_levels": [[170, 0.5]]}, "must be between 0 and 100"),
    ({"stop_loss_levels": [[-10, 0.5], [-5, 0.5]]}, "Stop loss levels must get lower"),
    ({"stop_loss_levels": [[5, 1.0]]}, "must be between -100 and -0.01"),
    ({"take_profit_levels": [[20, 0.5], [10, 0.5]]}, "Take profit levels must get higher"),
    ({"sell_levels": [[70, True]]}, "row 1 must be two numbers"),
    ({"rsi_period": "14"}, "rsi_period must be a whole number"),
    ({"rsi_period": None}, "rsi_period must be a whole number"),
    ({"rsi_period": 0}, "rsi_period must be between 1 and 100"),
    ({"rsi_period": 14.5}, "rsi_period must be a whole number"),
    ({"cooldown_days": -1}, "cooldown_days must be between"),
    ({"rsi_method": "sma"}, "rsi_method must be"),
    ({"stop_loss": 5}, "stop_loss must be between"),
    ({"sell_levels": [[i, 0.1] for i in range(50, 62)]}, "at most 10 rows"),
])
def test_bad_params_are_refused(patch, message):
    with pytest.raises(ValueError, match=message):
        validate_strategy_params({**GOOD, **patch})


def test_params_must_be_an_object():
    with pytest.raises(ValueError, match="must be an object"):
        validate_strategy_params([1, 2])


# ---------- through the API ----------


@pytest.fixture
def client(tmp_path, monkeypatch):
    db_url = f"sqlite+aiosqlite:///{tmp_path / 'params.db'}"

    async def seed():
        storage = Storage(db_url)
        await storage.initialize()
        await storage.create_strategy_config(
            name="RSI",
            class_path="src.strategy.builtin.rsi_mean_reversion.RSIMeanReversionStrategy",
            market="nasdaq",
            symbols=[{"symbol": "AAPL", "max_weight": 12.0}],
            params={**GOOD, "reentry_cooldown_days": 2},
        )
        await storage.close()

    asyncio.run(seed())

    state = DashboardState()
    state.db_url = db_url
    monkeypatch.setattr(web_app, "MOCK_MODE", True)
    monkeypatch.setattr(web_app, "dashboard_state", state)
    return TestClient(web_app.create_app())


def _params(client):
    return client.get("/api/strategies").json()["strategies"][0]["params"]


def test_update_refuses_a_bad_ladder_and_keeps_the_saved_one(client):
    resp = client.put("/api/strategies/RSI", json={"params": {"avg_down_levels": "oops"}})

    assert resp.status_code == 400
    assert "Buy levels" in resp.json()["detail"]
    assert _params(client)["avg_down_levels"] == GOOD["avg_down_levels"]
    # and the pages that read the ladder still render
    assert client.get("/settings").status_code == 200
    assert client.get("/").status_code == 200


def test_update_refuses_a_ladder_out_of_order(client):
    resp = client.put(
        "/api/strategies/RSI",
        json={"params": {"avg_down_levels": [[30, 0.5], [40, 0.3], [25, 0.2]]}},
    )

    assert resp.status_code == 400
    assert "must get lower" in resp.json()["detail"]


def test_update_keeps_keys_the_form_does_not_send(client):
    resp = client.put("/api/strategies/RSI", json={"params": {**GOOD, "rsi_period": 10}})

    assert resp.status_code == 200
    saved = _params(client)
    assert saved["rsi_period"] == 10
    assert saved["reentry_cooldown_days"] == 2


def test_create_refuses_bad_params(client):
    resp = client.post("/api/strategies", json={
        "name": "Bad",
        "class_path": "src.strategy.builtin.rsi_mean_reversion.RSIMeanReversionStrategy",
        "market": "nasdaq",
        "symbols": [],
        "params": {"sell_levels": [[10]]},
    })

    assert resp.status_code == 400
    assert len(client.get("/api/strategies").json()["strategies"]) == 1


def test_update_is_not_blocked_by_an_old_value_it_does_not_touch(client, tmp_path):
    """Only what the request sends is checked; legacy keys stay as stored."""
    async def plant():
        storage = Storage(f"sqlite+aiosqlite:///{tmp_path / 'params.db'}")
        await storage.initialize()
        await storage.update_strategy_config("RSI", params={**GOOD, "take_profit": 0})
        await storage.close()

    asyncio.run(plant())

    resp = client.put("/api/strategies/RSI", json={"params": {"rsi_period": 9}})

    assert resp.status_code == 200
    assert _params(client)["rsi_period"] == 9
    assert _params(client)["take_profit"] == 0
