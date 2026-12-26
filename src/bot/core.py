"""Core TradingBot class"""

import asyncio
from datetime import datetime, date, timedelta
from decimal import Decimal
from pathlib import Path
import logging

from src.core.events import EventBus
from src.bot.position_state import (
    apply_position_record, known_states, mark_stage_used,
)
from src.core.events import EventType
from src.core.types import Market, OrderStatus
from src.broker.base import Broker
from src.broker.factory import create_broker
from src.bot import daily_briefing
from src.data import retention
from src.data.storage import Storage
from src.strategy.engine import StrategyEngine
from src.execution.order_manager import OrderManager
from src.risk.manager import RiskManager
from src.risk.limits import RiskLimits
from src.utils.config import Config
from src.utils.scheduler import (
    TradingScheduler, Session, get_current_session, has_price, settled_bars,
)
from src.utils.notifier import DiscordNotifier
from src.web.app import get_dashboard_state

from src.bot._utils import (
    build_strategy,
    extract_symbols,
    extract_symbol_markets,
)
from src.bot.warmup import WarmupManager
from src.bot.tick_handler import TickHandlerMixin
from src.bot.price_guard import JUMP, PriceGuardMixin, bars_rescaled
from src.bot.runtime_state import RuntimeStateMixin
from src.bot.dashboard_sync import DashboardSyncMixin
from src.bot.data_loader import DataLoaderMixin

logger = logging.getLogger(__name__)

# The day the last briefing went out, and how late one may still follow
BRIEFING_KEY = "briefing_sent"
BRIEFING_CATCH_UP = timedelta(hours=3)


class TradingBot(
    TickHandlerMixin, PriceGuardMixin, DashboardSyncMixin, DataLoaderMixin,
    RuntimeStateMixin,
):
    """Main trading bot application"""

    def __init__(self, config_dir: str = "config", warmup_hours: int = 0):
        self.config = Config(config_dir)
        self.event_bus = EventBus()

        self.storage: Storage | None = None
        self.broker: Broker | None = None
        self.strategy_engine: StrategyEngine | None = None
        self.order_manager: OrderManager | None = None
        self.risk_manager: RiskManager | None = None
        self.scheduler: TradingScheduler | None = None
        self.notifier: DiscordNotifier | None = None
        self.dashboard = get_dashboard_state()

        self._running = False
        self._stopped = False
        self._stop_task: asyncio.Task | None = None
        # Whether the last process's state has been read. Until then there is
        # nothing to save but blanks, on top of the real one
        self._state_restored = False
        self._briefed_on: str | None = None
        self._status_task: asyncio.Task | None = None
        self._bot_start_time: datetime | None = None

        # Project paths
        self._project_root = Path(__file__).parent.parent.parent
        self._data_dir = self._project_root / "data"

        # Warmup management
        self._warmup = WarmupManager(warmup_hours)

        # Equity snapshot settings
        # One equity snapshot every five minutes. This used to count ticks
        # ("every 5 ticks"), written when a tick was a minute; with the 10 s
        # scheduler it stored a row every ~50 s, six times the intended
        # volume, and the Performance pages read every one of them.
        self._equity_save_seconds: float = 300.0
        self._equity_saved_at: float | None = None  # time.monotonic()

        # Daily-bar confirmation poll (RSI base slide on regular close)
        self._last_session: Session | None = None
        self._confirm_poll_task: asyncio.Task | None = None
        self._confirm_poll_date: date | None = None

        # Config-sync loop: reconcile strategy symbols from the DB
        # regardless of market hours (the web UI runs in a separate
        # thread/loop and reaches the bot only through the shared DB).
        self._config_sync_task: asyncio.Task | None = None
        self._retention_task: asyncio.Task | None = None
        self._briefing_task: asyncio.Task | None = None
        self._config_sync_interval = 15  # seconds
        # See TickHandlerMixin: state of symbols removed from a strategy,
        # retry bookkeeping for history loads and for failed reloads
        self._parked_symbol_state: dict = {}
        # symbol -> (our count, the broker's, since when they differ)
        self._position_mismatch: dict[str, tuple[int, int, datetime]] = {}
        # symbol -> (the broker's count, when it last changed; None: not seen
        # to change since the start)
        self._broker_counts: dict[str, tuple[int, datetime | None]] = {}
        self._history_retry: dict = {}
        self._reload_retry_pending: bool = False
        self._reload_not_before: datetime = datetime.min
        self._reload_lock: asyncio.Lock = asyncio.Lock()
        self._orders_filled_while_down: list = []
        # Share counts the broker had otherwise at the start: (symbol, market,
        # ours, the broker's, our cost basis)
        self._changed_while_down: list[tuple] = []

    async def initialize(self) -> None:
        """Initialize all components"""
        logger.info("Initializing Trading Bot...")

        self.config.load()

        # Load warmup hours from config if not set via CLI
        # Paper mode skips warmup
        kis_config = self.config.get_kis_config()
        if kis_config.get("paper_trading"):
            self._warmup.warmup_hours = 0
            logger.info("Paper mode: warmup disabled")
        elif self._warmup.warmup_hours == 0:
            self._warmup.warmup_hours = self.config.get("trading.warmup_hours", 0)
            logger.info(f"Warmup hours loaded from config: {self._warmup.warmup_hours}")

        # Ensure data directory exists
        self._data_dir.mkdir(exist_ok=True)

        # Initialize storage
        db_url = self.config.get("database.url", "sqlite+aiosqlite:///data/trading.db")
        self.storage = Storage(db_url)
        await self.storage.initialize()

        # Wire storage to warmup manager
        self._warmup.set_storage(self.storage)

        # Wire storage and config to dashboard for web API access
        self.dashboard.storage = self.storage
        self.dashboard.db_url = db_url

        # Share KIS config and auth token for symbol validation
        kis_config = self.config.get_kis_config()
        self.dashboard.kis_config = {
            "app_key": kis_config["app_key"],
            "app_secret": kis_config["app_secret"],
            "paper_trading": kis_config["paper_trading"],
        }

        # Initialize broker first (needed for account balance)
        await self._initialize_broker()
        assert self.broker is not None  # set by _initialize_broker() above

        # US-only bot: risk equity = USD overseas total eval, already
        # fetched into the dashboard by _initialize_broker above. If it's
        # 0 we FAIL SAFE — the equity-pct risk gates then reject every
        # order — rather than fall back to a phantom KRW figure that
        # silently disables all risk limits.
        risk_config = self.config.get_risk_config()
        limits = RiskLimits.from_config(risk_config)
        account_value = self.dashboard.balance_usd or Decimal("0")
        if account_value <= 0:
            logger.critical(
                "Account value is 0 — risk limits will reject ALL orders "
                "until a valid USD balance is available",
            )
        self.risk_manager = RiskManager(
            limits=limits,
            account_value=account_value,
        )
        self.dashboard.position_cap_pct = limits.max_position_pct * 100
        self.dashboard.daily_loss_limit_pct = limits.max_daily_loss_pct * 100
        logger.info(f"Risk manager initialized with account value: {account_value:,}")
        real_broker = getattr(
            self.broker, "_real_broker", self.broker,
        )
        if hasattr(real_broker, "_auth"):
            self.dashboard.kis_auth = real_broker._auth

        # Initialize notifier
        self._initialize_notifier()

        # Initialize strategy engine
        self.strategy_engine = StrategyEngine(
            event_bus=self.event_bus,
            broker=self.broker,
            notifier=self.notifier,
        )
        await self._load_strategies()
        # A fill's new ladder stage goes to the DB at once, not a tick later
        self.strategy_engine.on_position_changed = self._after_fill
        self.strategy_engine.prepare_bars = self.split_adjusted

        # Share strategy instances for live param updates
        self.dashboard.strategy_instances = (
            self.strategy_engine.get_strategies()
        )

        # Wire reload callback for web API hot reload. The loop travels with
        # it: the web server runs in its own thread with its own loop, and
        # reloading touches the broker, whose aiohttp session belongs to this
        # one. Reloading on the wrong loop fails mid-fetch.
        self.dashboard.reload_callback = (
            self.reload_strategies
        )
        self.dashboard.bot_loop = asyncio.get_running_loop()

        # Initialize order manager
        self.order_manager = OrderManager(
            event_bus=self.event_bus,
            broker=self.broker,
            risk_manager=self.risk_manager,
            storage=self.storage,
            is_trading_enabled=self._warmup.is_complete,
            notifier=self.notifier,
        )
        self.order_manager.on_unanswered = self.save_runtime_state

        # Initialize scheduler
        self.scheduler = TradingScheduler(interval_seconds=10, us_only=True)
        self.scheduler.add_callback(self.on_tick)
        self.dashboard.market_open_check = self.scheduler.is_market_open

        logger.info("Trading Bot initialized successfully")

    async def _after_fill(self, strategy, symbol: str) -> None:
        """What a fill changed goes to the database at once: the ladder
        stage, and the timers. A stop-out starts the re-entry wait, and the
        timers were only saved every 30 seconds — a crash inside that window
        came back free to buy the symbol again."""
        await self.persist_symbol_state(strategy, symbol)
        await self.save_runtime_state()

    async def _initialize_broker(self) -> None:
        """Initialize broker connection"""
        self.broker = create_broker(self.config, self.event_bus)
        await self.broker.connect()

        # Get account balances (populates dashboard.balance_usd/krw;
        # risk_manager equity is derived from balance_usd after this).
        try:
            await self._fetch_and_apply_balance(Market.KRX)

            # USD balance drives risk equity — a zero here means every
            # order is rejected (fail-safe), so retry before giving up.
            for attempt in range(3):
                try:
                    await self._fetch_and_apply_balance(Market.NASDAQ)
                except Exception as e:
                    logger.warning(
                        f"USD balance fetch failed "
                        f"(attempt {attempt + 1}/3): {e}"
                    )
                if self.dashboard.balance_usd > 0:
                    break
                await asyncio.sleep(2)

            if self.dashboard.balance_usd <= 0:
                logger.critical(
                    "USD balance still unavailable after retries — risk "
                    "equity will be 0 and ALL orders rejected until a "
                    "balance is obtained on a later tick",
                )

            logger.info(
                f"Account balance - KRW: {self.dashboard.balance_krw:,.0f}, "
                f"USD: {self.dashboard.balance_usd:,.2f}"
            )
        except Exception as e:
            logger.warning(f"Failed to get account balance: {e}")

    def _initialize_notifier(self) -> None:
        """Initialize Discord notifier"""
        discord_config = self.config.get_discord_config()
        if discord_config.get("enabled") and discord_config.get("webhook_url"):
            self.notifier = DiscordNotifier(
                webhook_url=discord_config["webhook_url"],
                enabled=True,
            )
            logger.info("Discord notifications enabled")
        else:
            self.notifier = DiscordNotifier(enabled=False)
            logger.info("Discord notifications disabled")

    async def _load_strategies(self) -> None:
        """Load strategies from DB (strategy_configs table)"""
        assert self.storage is not None
        configs = await self.storage.get_all_strategy_configs()

        if not configs:
            logger.info(
                "No strategies in DB. "
                "Create them via web UI."
            )
            self.dashboard.strategy_names = []
            return

        self.dashboard.strategy_names = [
            c["name"] for c in configs if c["enabled"]
        ]

        for cfg in configs:
            if not cfg["enabled"]:
                continue
            self._register_strategy_from_config(cfg)

    def _register_strategy_from_config(self, cfg: dict) -> None:
        """Create and register a strategy instance from DB config"""
        assert self.strategy_engine is not None
        try:
            if not extract_symbols(cfg["symbols"]):
                logger.warning(
                    f"No symbols for {cfg['name']}, skipping"
                )
                return

            strategy = build_strategy(cfg)
            self.strategy_engine.register_strategy(strategy)
            logger.info(
                f"Strategy loaded: {cfg['name']} "
                f"({len(strategy.symbols)} symbols)"
            )

        except Exception as e:
            logger.error(
                f"Failed to load strategy "
                f"{cfg['name']}: {e}"
            )

    async def reload_strategies(self) -> None:
        """Hot reload: rebuild strategies from DB (atomic swap).

        One at a time: a Settings save and the config sync loop can both
        ask, and two overlapping rebuilds would each fetch every symbol's
        history and swap in their own list.
        """
        async with self._reload_lock:
            await self._reload_strategies()

    async def _reload_strategies(self) -> None:
        assert self.storage is not None
        assert self.strategy_engine is not None
        assert self.broker is not None
        configs = await self.storage.get_all_strategy_configs()

        # Build comparison key for incremental reload
        old_strategies = {
            s.config_name or s.name: s
            for s in self.strategy_engine.get_strategies()
        }

        new_list = []
        new_names = []
        # Strategies whose saved config could not be applied this time
        failed: list[str] = []

        for cfg in configs:
            if not cfg["enabled"]:
                continue

            name = cfg["name"]
            new_names.append(name)

            # A strategy with no enabled symbols is a normal state now — the
            # create form makes one before any symbol is assigned. Build no
            # instance for it (build_strategy raises on empty symbol_markets),
            # the same skip the initial load does, instead of logging a reload
            # failure every cycle. The name still shows in the dashboard list,
            # which is also what the initial load does.
            if not extract_symbols(cfg["symbols"]):
                logger.info(f"No symbols for {name}, skipping")
                continue

            # Check if unchanged — reuse existing instance
            if (old := old_strategies.get(name)) and self._strategy_unchanged(old, cfg):
                new_list.append(old)
                continue

            # Changed or new — create fresh instance
            try:
                strategy = build_strategy(cfg)

                # Initialize new/changed strategy
                try:
                    historical_bars = {}
                    for symbol in strategy.symbols:
                        await asyncio.sleep(0.5)
                        bars = (
                            await self.broker.get_historical_bars(
                                symbol=symbol,
                                market=strategy.market_for(symbol),
                                days=strategy.history_window + 1,
                            )
                        )
                        historical_bars[symbol] = self.split_adjusted(
                            symbol, settled_bars(bars),
                        )
                    strategy.initialize(historical_bars)
                except Exception as e:
                    # An uninitialized strategy has no daily bars, so its RSI
                    # is None forever: it evaluates no signals while still
                    # showing up as active. Keep the running instance, which
                    # at least has a valid base, rather than swapping in one
                    # that cannot trade.
                    logger.error(
                        f"[{name}] Init failed, keeping the running "
                        f"instance: {e}"
                    )
                    failed.append(name)
                    if old is not None:
                        new_list.append(old)
                    continue

                new_list.append(strategy)
                logger.info(f"Strategy reloaded: {name}")

            except Exception as e:
                logger.error(
                    f"Failed to reload strategy {name}: {e}"
                )
                failed.append(name)

        # Fresh instances start with empty timers (re-entry / stop re-arm):
        # first from the instance of the same name, then symbol by symbol
        # (a renamed strategy, or one that was dropped and is back)
        previous = list(self.strategy_engine.get_strategies())
        # What the running instances know right now, fills included. Taken
        # after the last await: from here to the swap nothing else runs.
        known = known_states(previous)
        self.carry_strategy_timers(previous, new_list)
        self.rehome_strategy_timers(previous, new_list)

        # Atomic swap
        self.strategy_engine._strategies = new_list

        # Update dashboard
        self.dashboard.strategy_names = new_names
        self.dashboard.strategy_instances = new_list
        self._carry_positions(known, previous, new_list)

        logger.info(
            f"Strategies reloaded: {len(new_list)} active"
        )

        # The dashboard shows the saved settings either way, so a strategy
        # still running on its old ones has to be said out loud — and tried
        # again (the config sync loop does, see _reload_if_out_of_step).
        self._reload_retry_pending = bool(failed)
        if failed and self.notifier:
            await self.notifier.notify_account_error(
                error=(
                    f"전략 설정을 적용하지 못했습니다: {', '.join(failed)}. "
                    f"이전 설정으로 계속 매매하며 자동으로 다시 시도합니다."
                ),
            )

    def _carry_positions(self, known: dict, previous: list, current: list) -> None:
        """Give rebuilt instances the position state of the ones they replace.

        ``known`` is what the running instances held when they were swapped
        out. This used to come from the dashboard's rows instead, which are
        as old as the last balance query, and was written into every
        instance, unchanged ones included. A fill in between was undone: a
        first buy became zero shares (no stop loss, and the same rung bought
        again), a finished exit became shares nobody holds, and a fill seen
        in the balance before its order event was counted twice.

        A symbol the running strategies are out of stays out. Only one that
        no instance knew is read from what was parked or from the dashboard.
        """
        was_running = {id(s) for s in previous}
        carried = 0
        for strategy in current:
            if id(strategy) in was_running:
                continue
            for symbol in list(strategy.symbols):
                if (state := known.get(symbol)) is None and symbol in known:
                    self._parked_symbol_state.pop(symbol, None)
                    continue
                # Whoever held it a moment ago first, then what was parked
                # when it was last switched off, then the dashboard's record
                state = self._state_for_added_symbol(
                    symbol, {} if state is None else {symbol: state},
                )
                self._parked_symbol_state.pop(symbol, None)
                if apply_position_record(strategy, symbol, state):
                    carried += 1
        if carried:
            logger.info(f"Position state carried into {carried} rebuilt symbols")
        # Symbols that no instance trades any more: kept for their return
        trading = {symbol for s in current for symbol in s.symbols}
        for symbol, state in known.items():
            if symbol not in trading and state is not None:
                self._parked_symbol_state[symbol] = state

    def _strategy_unchanged(
        self, strategy, cfg: dict,
    ) -> bool:
        """Check if a strategy config matches the running instance"""
        return (
            sorted(strategy.symbols) == sorted(extract_symbols(cfg["symbols"]))
            and strategy.params == cfg["params"]
            and strategy.symbol_markets == extract_symbol_markets(cfg)
        )

    async def _reconcile_open_orders(self) -> None:
        """Reconcile orders left SUBMITTED/PARTIAL by a previous process.

        The broker is asked what became of each one. Those still open are
        handed back to the order manager and the engine, whose bookkeeping
        is memory-only: without that the duplicate guards cannot see them
        and their later fills are ignored. Those that filled while nothing
        was running are kept for _apply_fills_missed_while_down, which runs
        once the strategies have their state back.
        """
        assert self.storage is not None
        assert self.broker is not None
        self._orders_filled_while_down = []
        try:
            open_orders = await self.storage.get_open_orders()
            if not open_orders:
                return
            logger.info(
                f"Reconciling {len(open_orders)} open order(s) from DB"
            )
            changed = await self.broker.reconcile_open_orders(open_orders)
            for order in changed:
                await self.storage.save_order(order)

            still_open = (OrderStatus.SUBMITTED, OrderStatus.PARTIAL_FILLED)
            for order in open_orders:
                if order.market == Market.KRX:
                    continue  # the broker does not track domestic orders
                if order.status in still_open:
                    if self.order_manager:
                        self.order_manager.adopt_open_order(order)
                    if self.strategy_engine:
                        self.strategy_engine.adopt_open_order(order)
                elif (order.filled_quantity or 0) > 0:
                    # Finished while we were away. Fills are booked when an
                    # order ends, so this one never was — including any
                    # part that filled before the restart.
                    self._orders_filled_while_down.append(order)
        except Exception as e:
            logger.warning(f"Open-order reconciliation failed: {e!r}")

    async def _apply_fills_missed_while_down(self) -> None:
        """Give orders that filled during the downtime their consequences.

        The shares themselves arrive with the broker's positions. What does
        not is the ladder stage the fill used up — the saved stage is from
        before it, so the same rung would fire again — and the fill's row
        in the trade history.
        """
        orders = getattr(self, "_orders_filled_while_down", None) or []
        self._orders_filled_while_down = []
        for order in orders:
            try:
                complete = (order.filled_quantity or 0) >= (order.quantity or 0)
                if self.strategy_engine:
                    for strategy in self.strategy_engine.get_strategies():
                        if order.symbol in strategy.symbols:
                            mark_stage_used(
                                strategy, order.symbol, order.side.value,
                                order.metadata or {}, complete,
                                mostly=(order.filled_quantity or 0) * 2
                                >= (order.quantity or 0),
                            )
                            await self.persist_symbol_state(strategy, order.symbol)
                if self.order_manager:
                    await self.order_manager.account_missed_fill(order)
                logger.info(
                    f"[{order.symbol}] Order {order.order_id} filled while "
                    f"the bot was down ({order.filled_quantity}/"
                    f"{order.quantity}): stage and trade history updated"
                )
            except Exception as e:
                logger.warning(
                    f"Could not apply missed fill {order.order_id}: {e!r}"
                )

    async def _handle_session_transition(self) -> None:
        """React to US trading-session changes on each tick.

        - REGULAR→AFTER: kick the daily-bar confirmation poll once/day
          (RSI base slides only on KIS bar confirmation, not the clock).
        - Any change into a tradable session: cancel stale, unfilled
          orders (stop-loss, staged sell, buy) so the strategy re-emits
          them at the new session's price next tick (Phase 4 #7). Safe
          because stage advances and position resets are fill-driven —
          an unfilled order never buried a stage or dropped a position.
        """
        current = get_current_session(datetime.now())
        prev = self._last_session
        self._last_session = current

        if prev is None:
            # First tick of this process. Orders taken over from the last
            # one were priced for whatever session it placed them in; if
            # that session is over they are as stale as after a transition
            # this process watched, and nothing else would re-price them.
            if current != Session.CLOSED and self.order_manager:
                now = datetime.now()

                def from_an_earlier_session(order) -> bool:
                    placed = order.created_at
                    return (
                        placed is None
                        or placed.date() != now.date()
                        or get_current_session(placed) != current
                    )

                try:
                    await self.order_manager.cancel_stale_unfilled_orders(
                        only=from_an_earlier_session,
                    )
                except Exception as e:
                    logger.warning(f"Stale order cancel failed: {e}")
            return
        if prev == current:
            return

        if prev == Session.REGULAR and current == Session.AFTER:
            today = datetime.now().date()
            poll_running = (
                self._confirm_poll_task
                and not self._confirm_poll_task.done()
            )
            if self._confirm_poll_date != today and not poll_running:
                self._confirm_poll_date = today
                self._confirm_poll_task = asyncio.create_task(
                    self._run_daily_confirm_poll()
                )

        if current != Session.CLOSED and self.order_manager:
            try:
                await self.order_manager.cancel_stale_unfilled_orders()
            except Exception as e:
                logger.warning(f"Stale order cancel failed: {e}")

    async def _run_daily_confirm_poll(self) -> None:
        """After the regular session closes, poll KIS daily bars and slide
        each symbol's RSI base when its new confirmed bar appears.

        5-min interval, up to 30 min. A symbol whose new bar never appears
        keeps its previous-session base (no silent clock-based slide).
        """
        assert self.strategy_engine is not None
        assert self.broker is not None
        strategies = [
            s for s in self.strategy_engine.get_strategies()
            if hasattr(s, "confirm_daily_bar")
        ]
        pending = {
            (s, sym) for s in strategies for sym in s.symbols
        }
        if not pending:
            return
        logger.info(
            f"Daily-bar confirmation poll started ({len(pending)} symbols)"
        )

        for attempt in range(6):  # 6 × 5 min = 30 min
            done = set()
            for strategy, symbol in pending:
                try:
                    await asyncio.sleep(1)  # rate limit
                    bars = await self.broker.get_historical_bars(
                        symbol=symbol, market=strategy.market_for(symbol),
                        # The whole window, in the same one request: that is
                        # where a split or another adjustment shows
                        days=getattr(strategy, "history_window", 4) + 1,
                    )
                    bars = self.split_adjusted(symbol, [b for b in bars if has_price(b)])
                    if not bars:
                        continue
                    if self._replaced_adjusted_bars(strategy, symbol, bars):
                        done.add((strategy, symbol))
                        continue
                    # All of them, oldest first: a day whose bar never came
                    # stayed a hole in the RSI until the next restart
                    for bar in sorted(bars, key=lambda b: b.timestamp)[-5:-1]:
                        if self._on_todays_scale(symbol, bar):
                            strategy.confirm_daily_bar(symbol, bar)
                    # A split still to be taken over: its first close does not
                    # belong on top of bars that are on the old scale
                    if not self.price_is_held(symbol) and (
                        strategy.confirm_daily_bar(symbol, bars[-1]) == "appended"
                    ):
                        done.add((strategy, symbol))
                except Exception as e:
                    logger.warning(f"[{symbol}] confirm poll error: {e}")
            pending -= done
            if not pending:
                break
            if attempt < 5:
                await asyncio.sleep(300)  # retry in 5 min

        if pending:
            names = sorted(sym for _, sym in pending)
            logger.warning(
                f"Daily-bar confirmation incomplete after 30min: {names} "
                f"— RSI base kept at previous session (no silent slide)"
            )
        else:
            logger.info("Daily-bar confirmation poll complete (all slid)")

    def _on_todays_scale(self, symbol: str, bar) -> bool:
        """Whether a bar's close is anywhere near the last price seen."""
        last_tick = self.last_price_seen(symbol)
        close = getattr(bar, "close", None)
        if last_tick is None or not isinstance(close, Decimal):
            return True
        return last_tick / JUMP <= float(close) <= last_tick * JUMP

    def _replaced_adjusted_bars(self, strategy, symbol: str, bars: list) -> bool:
        """Load the broker's bars afresh when it has adjusted past ones. The
        adjusted day on top of old bars is a cliff in the RSI for weeks."""
        if not hasattr(strategy, "get_dataframe") or len(bars) < 6:
            return False
        ratio = bars_rescaled(strategy, symbol, bars)
        if ratio is None or not self._on_todays_scale(symbol, bars[-1]):
            return False
        closes = [float(b.close) for b in bars]
        if any(
            max(a / b, b / a) > JUMP and max(a / b, b / a) > 0.9 * max(ratio, 1 / ratio)
            for a, b in zip(closes, closes[1:])
        ):
            # The other way round: ours are adjusted already, the broker's
            # still have the cliff in them
            return False
        logger.warning(f"[{symbol}] Past bars were adjusted (×{1 / ratio:.4f}): reloaded")
        strategy.initialize({symbol: settled_bars(bars)})
        return True

    async def _config_sync_loop(self) -> None:
        """Reconcile strategy symbols from the DB regardless of market hours.

        The web UI runs in a separate thread with its own event loop and can
        reach the bot only through the shared DB. on_tick's reconciliation
        is gated behind is_market_open() (scheduler._run_loop), so symbol
        add/remove edits made while the market is closed never applied until
        the next session — only a restart (which reloads from the DB
        unconditionally) showed them. This loop polls every
        _config_sync_interval seconds so edits reflect within seconds,
        market open or not.
        """
        while self._running:
            try:
                await asyncio.sleep(self._config_sync_interval)
                if not self._running:
                    break
                await self._sync_enabled_symbols()
            except asyncio.CancelledError:
                break
            except Exception as e:
                logger.debug(f"Config sync loop error: {e}")

    async def start(self) -> None:
        """Start the bot"""
        assert self.strategy_engine is not None
        assert self.order_manager is not None
        assert self.scheduler is not None
        assert self.broker is not None
        if self._stopped:
            return
        logger.info("Starting Trading Bot...")
        self._running = True
        self._bot_start_time = datetime.now()

        await self._warmup.start()

        # Start components
        await self.event_bus.start()
        await self.strategy_engine.start()
        await self.order_manager.start()

        # Before any bars are loaded or prices looked at
        await self.load_price_guard()

        # Reconcile DB orders left open by a previous process before
        # sync_positions restores strategy state from the broker.
        await self.take_over_unanswered_orders()
        await self._reconcile_open_orders()

        # FIX-004: Sync positions BEFORE initialize so strategies know existing positions
        await self.strategy_engine.sync_positions()

        # Initialize strategies with historical data
        await self.strategy_engine.initialize()

        # Load historical data
        await self.load_current_positions()
        self.restore_strategy_state_from_positions()
        # The rows above are from before the last shutdown; where the broker
        # disagrees on what is held, the broker is right
        adjusted = self.reconcile_strategies_with_broker()
        own = {order.symbol for order in self._orders_filled_while_down}
        await self._apply_fills_missed_while_down()
        for symbol, *change in self._changed_while_down:
            # With an order of ours in it the difference is not all theirs
            if symbol not in own and (what := await self.book_outside_trades(symbol, *change)):
                adjusted.append(f"{symbol}:{what}")
        self._changed_while_down = []
        if adjusted and self.notifier:
            # Worth a look: it means something traded while the bot was down
            await self.notifier.send(
                "ℹ️ **[시작] 저장된 보유 상태를 증권사 잔고에 맞췄습니다**\n```\n"
                + "\n".join(adjusted[:15]) + "\n```",
            )
        # Timers, alert suppression, buy backoff, the activity feed, today's
        # risk counters and the ladder state of symbols switched off earlier
        self._state_restored = await self.load_runtime_state()
        await self.load_chart_history()
        await self.load_equity_history()
        await self.load_fills()

        # Calculate initial RSI values
        await self.update_initial_rsi()

        # Refresh broker positions into DB-backed dashboard state before the
        # scheduler's first market-hour tick.
        await self.update_dashboard_positions()

        if self._stopped:
            return  # told to stop while still starting: no ticks after that

        # Start scheduler
        await self.scheduler.start()

        # Dashboard status updater runs regardless of market hours (for warmup countdown)
        self._status_task = asyncio.create_task(self._status_loop())

        # Symbol reconciliation runs regardless of market hours so web-UI
        # symbol edits apply without a restart.
        self._config_sync_task = asyncio.create_task(self._config_sync_loop())
        self._runtime_state_task = asyncio.create_task(self._runtime_state_loop())
        self._retention_task = asyncio.create_task(self._retention_loop())
        if self.config.get("briefing.enabled", True) is not False:
            self._briefing_task = asyncio.create_task(self._briefing_loop())

        logger.info("Trading Bot started")
        logger.info(f"Paper trading: {self.broker.paper_trading}")
        strategy_names = [s.name for s in self.strategy_engine.get_strategies()]
        logger.info(f"Strategies: {strategy_names}")
        if self._warmup.warmup_hours > 0:
            logger.info(
                f"Warmup period: {self._warmup.warmup_hours} hours (trading after warmup)"
            )
        logger.info(f"Check interval: {self.scheduler.interval} seconds")

        # Send startup notification
        if self.notifier:
            await self.notifier.notify_startup(
                strategies=strategy_names,
                paper_trading=self.broker.paper_trading,
            )

        await self.update_dashboard_status()

    async def stop(self) -> None:
        """Stop the bot, and return when it has stopped.

        However often it is called: the signal handler starts it and the
        main program calls it again on its way out. That second call used to
        return at once, the process ended a second after SIGTERM, and every
        deploy cut the shutdown off — orders not cancelled at the broker, or
        cancelled without a word in the database, last fills not booked.
        """
        task = getattr(self, "_stop_task", None)
        if task is None:
            task = self._stop_task = asyncio.create_task(self._shut_down())
        await asyncio.shield(task)

    async def _shut_down(self) -> None:
        """The shutdown itself, once.

        Every step runs whatever happened to the ones before it. One cancel
        request that timed out used to end the whole shutdown there: fills
        still in the queue were not booked, the ladder state was not saved,
        and calling stop() again returned at once.
        """
        self._stopped = True

        logger.info("Stopping Trading Bot...")
        self._running = False

        async def step(what: str, make) -> None:
            try:
                await make()
            except Exception as e:
                logger.error(f"Shutdown: {what} failed: {e!r}")

        # Alongside: a slow Discord must not hold up the cancels
        notice = asyncio.create_task(
            step("shutdown notice", self.notifier.notify_shutdown),
        ) if self.notifier else None

        for name in (
            "_status_task", "_confirm_poll_task", "_config_sync_task",
            "_briefing_task", "_retention_task", "_runtime_state_task",
        ):
            if (task := getattr(self, name, None)) is not None:
                task.cancel()
                try:
                    await task
                except asyncio.CancelledError:
                    pass
                except Exception as e:
                    logger.warning(f"Shutdown: {name} ended with {e!r}")
        await self.save_runtime_state()

        if self.scheduler:
            await step("stopping the scheduler", self.scheduler.stop)

        if self.order_manager:
            await step("cancelling open orders", self.order_manager.stop)

        if self.strategy_engine:
            await step("stopping the strategies", self.strategy_engine.stop)

        # Finish what the cancels above produced before the bus goes away.
        # It used to be cut off mid-handler: an order partly filled when the
        # bot stopped was cancelled for the rest and its filled shares never
        # reached the trade history (no fill row, no realized P&L).
        await step("booking the last fills", lambda: self.event_bus.stop(drain={
            EventType.ORDER_FILLED, EventType.ORDER_PARTIAL_FILLED,
            EventType.ORDER_CANCELLED, EventType.ORDER_REJECTED,
        }))

        # Orders cancelled or filled while stopping have been handled by
        # now: save the ladder stages and timers as they finally stand
        if getattr(self, "_state_restored", True):
            await step("saving the ladder state", self.persist_all_symbol_states)
        await self.save_runtime_state()
        if self.order_manager:
            await step(
                "writing what was still waiting", lambda: self.order_manager.flush_unsaved(),
            )

        if self.broker:
            await step("disconnecting the broker", self.broker.disconnect)

        if self.storage:
            await step("closing the database", self.storage.close)

        if notice is not None:
            await asyncio.wait({notice}, timeout=5)
        if self.notifier:
            await step("closing the notifier", self.notifier.close)

        logger.info("Trading Bot stopped")

    async def _briefing_loop(self) -> None:
        """Send the rule-based daily briefing to Discord once a day."""
        assert self.storage is not None
        while self._running:
            try:
                now = datetime.now()
                if not await self._briefing_missed(now):
                    run_at = retention.next_run(now, daily_briefing.RUN_AT)
                    await asyncio.sleep((run_at - now).total_seconds())
                    if not self._running:
                        break
                self._briefed_on = datetime.now().date().isoformat()
                await self.send_daily_briefing()
                await self.storage.set_bot_state(
                    BRIEFING_KEY, datetime.now().date().isoformat(),
                )
            except asyncio.CancelledError:
                break
            except Exception as e:
                logger.error(f"Daily briefing failed: {e}")
                await asyncio.sleep(60)

    async def _briefing_missed(self, now: datetime) -> bool:
        """Whether today's briefing went by during a restart. Only for a few
        hours, and only when earlier ones are on record: a first start does
        not send one out of turn."""
        due = datetime.combine(now.date(), daily_briefing.RUN_AT)
        if not due <= now < due + BRIEFING_CATCH_UP:
            return False
        if getattr(self, "_briefed_on", None) == now.date().isoformat():
            return False    # sent, whether or not that could be written down
        assert self.storage is not None
        last = await self.storage.get_bot_state(BRIEFING_KEY)
        return last is not None and last < now.date().isoformat()

    async def send_daily_briefing(self) -> bool:
        """Build the briefing for the last 24h and send it. False when
        there was nothing to report (a weekend or holiday window) or no
        notifier."""
        if not self.notifier:
            return False
        briefing = await daily_briefing.collect_briefing(
            self.storage, self.dashboard, self.notifier,
        )
        if briefing.is_empty:
            logger.info("Daily briefing skipped: no fills or equity snapshots")
            return False
        return await self.notifier.send(
            daily_briefing.format_briefing(briefing), color=0x3498DB,
        )

    async def _retention_loop(self) -> None:
        """Fold old ticks and thin old equity snapshots once a day."""
        tick_days = int(self.config.get("retention.tick_days", retention.TICK_DAYS))
        equity_days = int(
            self.config.get("retention.equity_full_days", retention.EQUITY_FULL_DAYS)
        )
        while self._running:
            try:
                now = datetime.now()
                await asyncio.sleep((retention.next_run(now) - now).total_seconds())
                if not self._running or not self.storage:
                    break
                started = datetime.now()
                result = await retention.run_retention(
                    self.storage, tick_days=tick_days, equity_full_days=equity_days,
                )
                logger.info(
                    f"Retention: deleted {result['ticks_deleted']} ticks "
                    f"(older than {tick_days}d), {result['equity_deleted']} "
                    f"equity snapshots (older than {equity_days}d) in "
                    f"{(datetime.now() - started).total_seconds():.1f}s"
                )
            except asyncio.CancelledError:
                break
            except Exception as e:
                logger.error(f"Retention failed: {e}")

    async def _status_loop(self) -> None:
        """Update dashboard status every 60s regardless of market hours (keeps warmup countdown live).
        Exits automatically once warmup is complete — market-hours tick handler takes over."""
        while self._running:
            try:
                await asyncio.sleep(60)
                if not self._running:
                    break
                await self.update_dashboard_status()
                await self.broadcast_tick_update()
                # Stop looping once warmup is done; on_tick() handles updates during market hours
                if await self._warmup.is_complete():
                    break
            except asyncio.CancelledError:
                break
            except Exception as e:
                logger.debug(f"Status loop error: {e}")

    async def run(self) -> None:
        """Main run loop"""
        await self.initialize()
        await self.start()

        while self._running:
            await asyncio.sleep(1)
