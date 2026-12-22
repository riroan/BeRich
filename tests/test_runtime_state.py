"""State that must survive a restart round-trips through bot_state."""

import json
from datetime import datetime, timedelta
from types import SimpleNamespace

import pytest

from src.bot.runtime_state import RUNTIME_STATE_KEY, RuntimeStateMixin
from src.core import decisions
from src.core.types import Market
from src.strategy.builtin.rsi_mean_reversion import RSIMeanReversionStrategy
from src.utils.notifier import DiscordNotifier


class _Store:
    def __init__(self):
        self.data = {}

    async def get_bot_state(self, key):
        return self.data.get(key)

    async def set_bot_state(self, key, value):
        self.data[key] = value


class _Bot(RuntimeStateMixin):
    def __init__(self, storage):
        self.storage = storage
        self.strategy = RSIMeanReversionStrategy(
            symbols=["AAPL", "NVDA"], market=Market.NASDAQ, params={},
        )
        self.strategy_engine = SimpleNamespace(get_strategies=lambda: [self.strategy])
        self.notifier = DiscordNotifier(webhook_url=None)
        self.order_manager = SimpleNamespace(_buy_backoff={})
        self._running = True


@pytest.fixture(autouse=True)
def _clean_feed():
    decisions.clear()
    yield
    decisions.clear()


@pytest.mark.asyncio
async def test_state_survives_a_restart():
    store = _Store()
    now = datetime.now().replace(microsecond=0)
    before = _Bot(store)
    before.strategy._last_stop_exit_time["AAPL"] = now - timedelta(days=1)
    before.strategy._last_sl_time["NVDA"] = now - timedelta(hours=3)
    before.strategy._last_exit_time["AAPL"] = now - timedelta(days=1)
    before.notifier._throttle[("order_failed", "AAPL", "buy", "code:X")] = {
        "sent_at": now, "suppressed": 4, "last_seen": now,
    }
    before.order_manager._buy_backoff["AAPL"] = now + timedelta(minutes=20)
    decisions.record("AAPL", decisions.BLOCKED, "buy", "손절 후 재진입 쿨다운 3일")
    await before.save_runtime_state()

    decisions.clear()
    after = _Bot(store)        # a new process: everything empty
    await after.load_runtime_state()

    assert after.strategy._last_stop_exit_time["AAPL"] == now - timedelta(days=1)
    assert after.strategy._last_sl_time["NVDA"] == now - timedelta(hours=3)
    assert after.notifier._throttle[("order_failed", "AAPL", "buy", "code:X")]["suppressed"] == 4
    assert after.order_manager._buy_backoff["AAPL"] == now + timedelta(minutes=20)
    assert decisions.recent()[0]["detail"] == "손절 후 재진입 쿨다운 3일"


@pytest.mark.asyncio
async def test_expired_backoff_and_removed_symbols_are_not_restored():
    store = _Store()
    store.data[RUNTIME_STATE_KEY] = json.dumps({
        "strategies": {"RSI Mean Reversion": {
            "_last_exit_time": {"GONE": "2026-11-01T10:00:00"},
        }},
        "buy_backoff": {"AAPL": "2000-01-01T00:00:00"},
    })
    bot = _Bot(store)
    bot.strategy_engine = SimpleNamespace(get_strategies=lambda: [bot.strategy])
    await bot.load_runtime_state()

    assert "GONE" not in bot.strategy._last_exit_time
    assert bot.order_manager._buy_backoff == {}


@pytest.mark.asyncio
async def test_unchanged_state_is_not_rewritten():
    store = _Store()
    bot = _Bot(store)
    await bot.save_runtime_state()
    store.data[RUNTIME_STATE_KEY] = "sentinel"
    await bot.save_runtime_state()
    assert store.data[RUNTIME_STATE_KEY] == "sentinel"


def test_hot_reload_carries_timers_to_the_new_instance():
    old = RSIMeanReversionStrategy(symbols=["AAPL"], market=Market.NASDAQ, params={})
    new = RSIMeanReversionStrategy(symbols=["AAPL"], market=Market.NASDAQ, params={"cooldown_days": 2})
    old._last_stop_exit_time["AAPL"] = datetime(2026, 11, 3, 10)

    RuntimeStateMixin.carry_strategy_timers([old], [new])

    assert new._last_stop_exit_time["AAPL"] == datetime(2026, 11, 3, 10)


# ---------- trading pause ----------


@pytest.fixture
def _dashboard():
    from src.web.app import get_dashboard_state

    state = get_dashboard_state()
    before = state.trading_paused
    state.trading_paused = False
    yield state
    state.trading_paused = before


async def test_pause_survives_a_restart(_dashboard):
    from src.bot.runtime_state import PAUSE_KEY

    store = _Store()
    store.data[PAUSE_KEY] = "1"
    await _Bot(store).load_runtime_state()
    assert _dashboard.trading_paused is True


async def test_resumed_state_survives_a_restart(_dashboard):
    from src.bot.runtime_state import PAUSE_KEY

    store = _Store()
    store.data[PAUSE_KEY] = "0"
    await _Bot(store).load_runtime_state()
    assert _dashboard.trading_paused is False


async def test_unreadable_pause_starts_paused(_dashboard):
    class _Broken(_Store):
        async def get_bot_state(self, key):
            raise RuntimeError("db down")

    await _Bot(_Broken()).load_runtime_state()
    assert _dashboard.trading_paused is True


# ---------- timers belong to a config, not to a class ----------


class _TwoStrategyBot(RuntimeStateMixin):
    def __init__(self, storage):
        self.storage = storage
        self.a = RSIMeanReversionStrategy(
            symbols=["AAPL"], market=Market.NASDAQ, params={}, config_name="rsi_a",
        )
        self.b = RSIMeanReversionStrategy(
            symbols=["NVDA"], market=Market.NASDAQ, params={}, config_name="rsi_b",
        )
        self.strategy_engine = SimpleNamespace(get_strategies=lambda: [self.a, self.b])
        self.notifier = DiscordNotifier(webhook_url=None)
        self.order_manager = SimpleNamespace(_buy_backoff={})
        self._running = True


async def test_two_strategies_of_one_class_keep_their_own_timers(_dashboard):
    """Both used to be saved under the class name, the second replacing
    the first — which dropped the first one's stop-loss re-entry block."""
    store = _Store()
    now = datetime.now().replace(microsecond=0)
    before = _TwoStrategyBot(store)
    before.a._last_stop_exit_time["AAPL"] = now - timedelta(hours=5)
    before.b._last_sl_time["NVDA"] = now - timedelta(hours=1)
    await before.save_runtime_state()

    after = _TwoStrategyBot(store)
    await after.load_runtime_state()

    assert after.a._last_stop_exit_time["AAPL"] == now - timedelta(hours=5)
    assert after.b._last_sl_time["NVDA"] == now - timedelta(hours=1)


async def test_timers_saved_under_the_class_name_are_still_read(_dashboard):
    store = _Store()
    when = (datetime.now() - timedelta(hours=2)).replace(microsecond=0)
    store.data[RUNTIME_STATE_KEY] = json.dumps({
        "strategies": {
            "RSI_MeanReversion": {"_last_stop_exit_time": {"AAPL": when.isoformat()}},
        },
    })
    bot = _TwoStrategyBot(store)
    await bot.load_runtime_state()

    assert bot.a._last_stop_exit_time["AAPL"] == when


def test_hot_reload_carries_timers_between_configs_of_one_class():
    old_a = RSIMeanReversionStrategy(
        symbols=["AAPL"], market=Market.NASDAQ, params={}, config_name="rsi_a",
    )
    old_b = RSIMeanReversionStrategy(
        symbols=["AAPL"], market=Market.NASDAQ, params={}, config_name="rsi_b",
    )
    when = datetime.now() - timedelta(hours=3)
    old_a._last_stop_exit_time["AAPL"] = when
    new_a = RSIMeanReversionStrategy(
        symbols=["AAPL"], market=Market.NASDAQ, params={"rsi_period": 9},
        config_name="rsi_a",
    )
    new_b = RSIMeanReversionStrategy(
        symbols=["AAPL"], market=Market.NASDAQ, params={"rsi_period": 9},
        config_name="rsi_b",
    )

    RuntimeStateMixin.carry_strategy_timers([old_a, old_b], [new_a, new_b])

    assert new_a._last_stop_exit_time["AAPL"] == when
    assert "AAPL" not in new_b._last_stop_exit_time
