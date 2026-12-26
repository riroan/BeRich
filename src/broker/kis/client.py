import aiohttp
import asyncio
from collections.abc import AsyncIterator, Iterable
from datetime import datetime, timedelta
from decimal import Decimal, ROUND_HALF_EVEN
from zoneinfo import ZoneInfo
import logging
import time

from src.core.types import (
    Market,
    Order,
    Position,
    Quote,
    Bar,
    OrderStatus,
    OrderSide,
)
from src.core.events import EventBus, Event, EventType
from src.core.exceptions import BrokerError, OrderError, OrderOutcomeUnknown
from src.utils.scheduler import Session, get_current_session
from .auth import KISAuth
from .mapper import KISMapper, _first_num
from .websocket import KISWebSocket

logger = logging.getLogger("TradingBot")

# KIS US daytime-trading (주간거래) constants. Verified against the KIS
# 해외주식 미국주간주문 spec (official open-trading-api repo, 2026-06):
# daytime is limit-only (ORD_DVSN 00). Paper mode never reaches these
# (PaperBroker simulates fills), so they execute only on the live path.
_KIS_DAYTIME_ORDER_ENDPOINT = "/uapi/overseas-stock/v1/trading/daytime-order"
_KIS_DAYTIME_BUY_TR = "TTTS6036U"
_KIS_DAYTIME_SELL_TR = "TTTS6037U"
# 미국주간정정취소 [v1_해외주식-027]. A daytime order is cancelled through
# its own endpoint; the regular one (order-rvsecncl) does not take it.
# Checked against koreainvestment/open-trading-api, examples_llm/
# overseas_stock/daytime_order_rvsecncl (2026-12).
_KIS_DAYTIME_CANCEL_ENDPOINT = "/uapi/overseas-stock/v1/trading/daytime-order-rvsecncl"
_KIS_DAYTIME_CANCEL_TR = "TTTS6038U"
_KIS_REGULAR_CANCEL_ENDPOINT = "/uapi/overseas-stock/v1/trading/order-rvsecncl"
_MAX_ORDER_PAGES = 10
# An order has to be this old before "no open quantity" is believed
_DEAD_ORDER_MIN_AGE = timedelta(seconds=60)
_HTTP_TIMEOUT = aiohttp.ClientTimeout(total=20, connect=8)
# Failures that happen before a request leaves: the broker never saw it
_NEVER_SENT = tuple(
    cls for cls in (
        aiohttp.ClientConnectorError,
        getattr(aiohttp, "ConnectionTimeoutError", None),
    ) if cls is not None
)
# KIS's gateway could not pass a request on or bring the answer back; the
# order may have got through all the same ("GW/OPS 라우팅 중 오류")
_GATEWAY_LOST = frozenset({"EGW00202", "EGW00203"})


class _UnusableAnswer(Exception):
    """KIS answered an order request without saying what became of it."""


# How recent an order has to be to be the one that just went unanswered
_UNANSWERED_ORDER_WINDOW = timedelta(minutes=10)


def _placed_at(row: dict) -> datetime | None:
    """When an order was placed, in Korean time. None when the row does not
    say, or says something that cannot be (KIS mixes the two clocks)."""
    day = str(row.get("dmst_ord_dt") or "").strip()
    clock = str(row.get("thco_ord_tmd") or "").strip()
    try:
        at = datetime.strptime(day + clock[:6], "%Y%m%d%H%M%S")
    except ValueError:
        return None
    now = datetime.now()
    return at if now - timedelta(days=4) < at <= now + timedelta(minutes=5) else None


def _placed_just_now(row: dict, now: datetime | None = None) -> bool:
    """Whether an order row's time of day is within the last few minutes.

    KIS gives the time as HHMMSS without saying in which zone on every
    account type, so both Korean and New York time are accepted. A row
    with no readable time is not ruled out by this check.
    """
    raw = str(row.get("thco_ord_tmd") or row.get("ord_tmd") or "").strip()
    digits = "".join(ch for ch in raw if ch.isdigit())[:6]
    if len(digits) < 6:
        return True
    try:
        placed = int(digits[:2]) * 3600 + int(digits[2:4]) * 60 + int(digits[4:6])
    except ValueError:
        return True
    now = now or datetime.now()
    window = _UNANSWERED_ORDER_WINDOW.total_seconds()
    # The bot's clock is Korean time (TZ=Asia/Seoul), as everywhere else
    new_york = now.replace(tzinfo=ZoneInfo("Asia/Seoul")).astimezone(
        ZoneInfo("America/New_York"),
    )
    for clock in (now, new_york):
        seconds = clock.hour * 3600 + clock.minute * 60 + clock.second
        gap = abs(seconds - placed)
        if min(gap, 86400 - gap) <= window:
            return True
    return False


def _token_refused(error: BrokerError) -> bool:
    """KIS turned the access token down: expired (EGW00123) or no longer
    valid (EGW00121 "유효하지 않은 token", after a login elsewhere). Only the
    first was recognised, and with the second nothing worked — stop losses
    included — until the token's own 24 hours ran out."""
    if getattr(error, "code", None) in ("EGW00121", "EGW00123"):
        return True
    text = str(error)
    return "만료" in text or ("유효하지 않은" in text and "token" in text.lower())


def _format_overseas_price(price: Decimal | None) -> str:
    # KIS overseas tick size: 0.01 for ≥$1, 0.0001 for <$1
    if not price:
        return "0"
    tick = Decimal("0.01") if price >= 1 else Decimal("0.0001")
    return str(price.quantize(tick, rounding=ROUND_HALF_EVEN))


def _marketable_limit_price(
    price: Decimal, side: OrderSide, buffer: float,
) -> Decimal:
    """Marketable limit: price through the market by ``buffer`` so the
    order fills near-immediately while capping slippage. BUY pays up,
    SELL gives up. Used instead of a raw market order so a stop-loss
    reliably executes without unbounded slippage.
    """
    if side == OrderSide.BUY:
        factor = Decimal(str(1 + buffer))
    else:
        factor = Decimal(str(1 - buffer))
    return price * factor


# Overseas US 현재가 조회 venue(EXCD) — 세션별.
# 주간거래(DAY_MARKET, 미국 완전 휴장)만 확장 'B' venue(BAQ/BAY/BAA)로 조회한다.
# 정규 NAS/NYS/AMS의 'last'는 미국 정규+장외(프리·애프터마켓)를 반영하지만, 한국
# 낮의 주간거래 시간엔 미국이 닫혀 직전 정규 종가에 고정된다. 반대로 'B' venue는
# 주간거래 전용이라 PRE/AFTER(미국 장외 거래 시간)엔 닫혀 종가에 고정된다.
# → 주간거래엔 B, 그 외(REGULAR/PRE/AFTER)엔 정규 코드를 써야 양쪽 다 라이브.
_EXCD_REGULAR = {Market.NYSE: "NYS", Market.NASDAQ: "NAS", Market.AMEX: "AMS"}
_EXCD_EXTENDED = {Market.NYSE: "BAY", Market.NASDAQ: "BAQ", Market.AMEX: "BAA"}


def _overseas_quote_excd(market: Market, session: Session) -> str:
    """현재가 조회용 EXCD 코드. 주간거래만 확장 'B' 코드, 그 외엔 정규 코드."""
    table = _EXCD_EXTENDED if session == Session.DAY_MARKET else _EXCD_REGULAR
    return table.get(market, table[Market.NASDAQ])


def _canon_odno(odno: str | None) -> str:
    """KIS ODNO is sometimes zero-padded, sometimes not. Canonicalize
    (strip leading zeros) for matching; keep the raw value for API calls.
    """
    return (odno or "").lstrip("0") or "0"


def _fill_numbers(row: dict) -> tuple[int, int, Decimal]:
    """(filled quantity, open quantity, average fill price) of an order row.

    _first_num falls through "0"/empty to the next key — a bare
    `a or b or "0"` chain stops on the truthy string "0".
    """
    return (
        int(row.get("ft_ccld_qty", "0") or "0"),
        int(row.get("nccs_qty", "0") or "0"),
        Decimal(_first_num(row, "ft_ccld_unpr3", "avg_prvs")),
    )


class KISBroker:
    """Korea Investment & Securities API Client"""

    # API Base URLs
    BASE_URL_REAL = "https://openapi.koreainvestment.com:9443"
    BASE_URL_PAPER = "https://openapivts.koreainvestment.com:29443"

    def __init__(
        self,
        event_bus: EventBus,
        app_key: str,
        app_secret: str,
        account_no: str,
        paper_trading: bool = True,
        hts_id: str = "",
        slippage_buffer: float = 0.01,
    ):
        self.event_bus = event_bus
        self.paper_trading = paper_trading
        self._slippage_buffer = slippage_buffer
        self.base_url = self.BASE_URL_PAPER if paper_trading else self.BASE_URL_REAL

        self._auth = KISAuth(
            app_key=app_key,
            app_secret=app_secret,
            account_no=account_no,
            base_url=self.base_url,
        )
        self._session: aiohttp.ClientSession | None = None
        self._websocket: KISWebSocket | None = None
        self._mapper = KISMapper()
        self._connected = False
        self._orders: dict[str, Order] = {}
        # Orders this process placed through the daytime (주간거래) endpoint
        self._daytime_order_ids: set[str] = set()
        # Orders whose state is being re-read after an execution notice
        self._notice_checks: dict[str, asyncio.Task] = {}
        self._notice_again: dict[str, bool] = {}
        # Orders whose cancel KIS accepted but whose final filled quantity
        # could not be read yet
        self._cancel_accepted: set[str] = set()

        self._hts_id = hts_id
        self._exec_listener_task: asyncio.Task | None = None
        self._exec_poll_task: asyncio.Task | None = None
        self._stopping = False

    @property
    def is_connected(self) -> bool:
        return self._connected

    @property
    def account_no(self) -> str:
        return self._auth.account_no

    async def connect(self) -> None:
        """Connect to KIS API"""
        # aiohttp's default lets one request hang for five minutes, with the
        # tick loop (stop losses included) waiting behind it
        self._session = aiohttp.ClientSession(timeout=_HTTP_TIMEOUT)
        await self._auth.authenticate(self._session)

        # Initialize WebSocket
        self._websocket = KISWebSocket(
            auth=self._auth,
            event_bus=self.event_bus,
            base_url=self.base_url,
            paper_trading=self.paper_trading,
        )

        self._connected = True
        logger.info(f"KIS broker connected (paper_trading={self.paper_trading})")

        await self.event_bus.publish(
            Event(
                event_type=EventType.BROKER_CONNECTED,
                data={"broker": "KIS", "paper_trading": self.paper_trading},
                timestamp=datetime.now(),
                source="KISBroker",
            )
        )

        # REST polling fallback always runs — it only needs account_no +
        # order_id. Real-time WS execution notices additionally need the
        # HTS ID (used as the subscribe tr_key), so the listener stays gated.
        self._stopping = False
        self._exec_poll_task = asyncio.create_task(
            self._open_orders_poller(),
        )
        if self._hts_id:
            self._exec_listener_task = asyncio.create_task(
                self._execution_listener(),
            )
            logger.info("Execution WS listener + REST poller started")
        else:
            logger.warning(
                "KIS_HTS_ID not set — real-time WS execution notices "
                "disabled; fills detected via 5-min REST polling only",
            )

    async def disconnect(self) -> None:
        """Disconnect from KIS API"""
        self._stopping = True
        for task in (self._exec_listener_task, self._exec_poll_task):
            if task and not task.done():
                task.cancel()
                try:
                    await task
                except (asyncio.CancelledError, Exception):
                    pass
        self._exec_listener_task = None
        self._exec_poll_task = None
        for task in list(self._notice_checks.values()):
            task.cancel()
        self._notice_checks.clear()

        if self._websocket:
            await self._websocket.disconnect()
        if self._session:
            await self._session.close()
        self._connected = False
        logger.info("KIS broker disconnected")

    # ==================== Account ====================

    async def get_account_balance(self, market: Market = Market.KRX) -> dict:
        """Get account balance"""
        await self._auth.ensure_authenticated(self._session)

        if market == Market.KRX:
            return await self._retry_on_token_expiry(
                self._get_domestic_balance,
            )
        else:
            return await self._retry_on_token_expiry(
                self._get_overseas_balance,
            )

    async def _get_domestic_balance(self) -> dict:
        """Get domestic stock balance"""
        tr_id = "VTTC8434R" if self.paper_trading else "TTTC8434R"
        endpoint = "/uapi/domestic-stock/v1/trading/inquire-balance"
        headers = self._auth.get_headers(tr_id)
        logger.debug(f"Fetching domestic balance with tr_id={tr_id}")

        params = {
            "CANO": self._auth.account_no[:8],
            "ACNT_PRDT_CD": self._auth.account_no[9:],
            "AFHR_FLPR_YN": "N",
            "OFL_YN": "",
            "INQR_DVSN": "02",
            "UNPR_DVSN": "01",
            "FUND_STTL_ICLD_YN": "N",
            "FNCG_AMT_AUTO_RDPT_YN": "N",
            "PRCS_DVSN": "00",
            "CTX_AREA_FK100": "",
            "CTX_AREA_NK100": "",
        }

        async with self._session.get(
            f"{self.base_url}{endpoint}", headers=headers, params=params
        ) as resp:
            data = await resp.json()
            logger.info(f"Domestic balance API response: rt_cd={data.get('rt_cd')}, msg={data.get('msg1')}")

            if data.get("rt_cd") != "0":
                raise BrokerError(f"Failed to get balance: {data.get('msg1')}")

            output2_list = data.get("output2", [])
            output2 = output2_list[0] if output2_list else {}
            logger.debug(f"Domestic balance output2: {output2}")
            return {
                "total_eval": Decimal(output2.get("tot_evlu_amt", "0") or "0"),
                "cash": Decimal(output2.get("dnca_tot_amt", "0") or "0"),
            }

    async def _get_overseas_balance(self) -> dict:
        """Get overseas stock balance including cash"""
        # Use 해외주식 체결기준현재잔고 API for complete balance info
        tr_id = "VTRP6504R" if self.paper_trading else "CTRP6504R"
        endpoint = "/uapi/overseas-stock/v1/trading/inquire-present-balance"
        headers = self._auth.get_headers(tr_id)

        params = {
            "CANO": self._auth.account_no[:8],
            "ACNT_PRDT_CD": self._auth.account_no[9:],
            "WCRC_FRCR_DVSN_CD": "02",  # 02: 외화
            "NATN_CD": "840",  # 미국
            "TR_MKET_CD": "00",  # 전체
            "INQR_DVSN_CD": "00",  # 전체
        }

        async with self._session.get(
            f"{self.base_url}{endpoint}", headers=headers, params=params
        ) as resp:
            data = await resp.json()
            logger.info(f"Overseas balance API response: rt_cd={data.get('rt_cd')}, msg={data.get('msg1')}, keys={list(data.keys())}")

            if data.get("rt_cd") != "0":
                # Fallback to old API if this one fails
                logger.warning(f"Overseas balance API failed, trying fallback: {data.get('msg1')}")
                return await self._get_overseas_balance_fallback()

            output1 = data.get("output1", [])  # Stock positions
            output2 = data.get("output2", [])  # Currency balances
            output3 = data.get("output3", {})  # Summary
            logger.info(f"Overseas balance output1 count: {len(output1)}")
            # Full balance blocks: useful when debugging, not on every poll
            logger.debug(f"Overseas balance output2: {output2}")
            logger.debug(f"Overseas balance output3: {output3}")

            # output2 is a list of currency balances, get USD balance
            # frcr_dncl_amt_2: 외화예수금액 (USD cash, 결제기준)
            # frcr_sll/buy_amt_smtl: 미결제 매도/매수금액 — 예수금은 결제
            # 기준이라 매도 대금이 T+n 동안 빠져 있다. KIS가 그 미결제분을
            # 직접 주므로 체결 이력으로 재구성하지 않는다.
            usd_cash = Decimal("0")
            unsettled = Decimal("0")
            unsettled_buys = Decimal("0")
            if output2 and isinstance(output2, list):
                for currency_balance in output2:
                    if currency_balance.get("crcy_cd") == "USD":
                        usd_cash = Decimal(currency_balance.get("frcr_dncl_amt_2", "0") or "0")
                        unsettled_buys = Decimal(
                            currency_balance.get("frcr_buy_amt_smtl", "0") or "0"
                        )
                        unsettled = (
                            Decimal(currency_balance.get("frcr_sll_amt_smtl", "0") or "0")
                            - unsettled_buys
                        )
                        break

            # Stock eval comes from the output3 summary, NOT a per-row output1
            # sum: CTRP6504R's output1 does not carry evlu_amt, so the old loop
            # always produced 0 and the dashboard's Invested was pinned at $0
            # every tick. The authoritative USD total is evlu_amt_smtl.
            summary = output3[0] if isinstance(output3, list) and output3 else output3
            if not isinstance(summary, dict):
                summary = {}
            stock_eval = Decimal(summary.get("evlu_amt_smtl", "0") or "0")

            logger.info(f"Account balance - USD cash: {usd_cash:,.2f}, stocks: {stock_eval:,.2f}")

            # total_eval is execution basis (체결기준): unsettled sale proceeds
            # are already yours, so they belong in account value. "cash" stays
            # settlement basis — that is what is actually spendable today, and
            # order sizing caps on it.
            return {
                "total_eval": usd_cash + stock_eval + unsettled,
                "cash": usd_cash,
                "unsettled": unsettled,
                "unsettled_buys": unsettled_buys,
                **await self._get_overseas_buying_power(),
            }

    async def _get_overseas_buying_power(self) -> dict:
        """USD amount an order can spend now (해외주식 매수가능금액조회).

        Unlike the settlement-basis 예수금, KIS nets in unsettled buys and
        sells. The query is per symbol and price, but the amount is not:
        any NASDAQ symbol at a nominal price reads the account-wide figure.

        Returns ``buying_power`` (ovrs_ord_psbl_amt, the orderable total)
        and its two parts for display: ``buying_power_cash``
        (ord_psbl_frcr_amt, orderable 외화 예수금) and
        ``buying_power_proceeds`` (sll_ruse_psbl_amt, unsettled sale
        proceeds a buy may reuse). Each is None when it can't be read.
        """
        unknown: dict = {
            "buying_power": None,
            "buying_power_cash": None,
            "buying_power_proceeds": None,
        }
        tr_id = "VTTS3007R" if self.paper_trading else "TTTS3007R"
        endpoint = "/uapi/overseas-stock/v1/trading/inquire-psamount"
        params = {
            "CANO": self._auth.account_no[:8],
            "ACNT_PRDT_CD": self._auth.account_no[9:],
            "OVRS_EXCG_CD": "NASD",
            "OVRS_ORD_UNPR": "1",
            "ITEM_CD": "AAPL",
        }
        if self._session is None:
            return unknown
        try:
            async with self._session.get(
                f"{self.base_url}{endpoint}",
                headers=self._auth.get_headers(tr_id),
                params=params,
            ) as resp:
                data = await resp.json()
        except Exception as e:
            logger.warning(f"Overseas buying power query failed: {e}")
            return unknown

        output = data.get("output") if data.get("rt_cd") == "0" else None
        if not isinstance(output, dict):
            logger.warning(
                f"Overseas buying power unavailable: {data.get('msg1')}"
            )
            return unknown
        logger.debug(f"Overseas buying power output: {output}")

        def _amount(key: str) -> Decimal | None:
            value = output.get(key)
            try:
                return Decimal(value) if value not in (None, "") else None
            except ArithmeticError:
                return None

        return {
            "buying_power": _amount("ovrs_ord_psbl_amt"),
            "buying_power_cash": _amount("ord_psbl_frcr_amt"),
            "buying_power_proceeds": _amount("sll_ruse_psbl_amt"),
        }

    async def _get_overseas_balance_fallback(self) -> dict:
        """Fail-safe when the present-balance API is unavailable.

        The legacy inquire-balance TR gives no reliable USD cash/total,
        so the old fallback returned zeros — which overwrote a good
        balance with 0 and tripped the "USD balance unavailable → reject
        ALL orders" fail-safe. Raise instead: the caller's handler logs
        the failure and KEEPS the last known-good balance.
        """
        raise BrokerError(
            "Overseas present-balance API failed; no reliable USD "
            "cash/total fallback — keeping last-known balance"
        )

    # ==================== Positions ====================

    async def get_positions(self, market: Market = Market.KRX) -> list[Position]:
        """Get current positions"""
        await self._auth.ensure_authenticated(self._session)

        if market == Market.KRX:
            return await self._retry_on_token_expiry(
                self._get_domestic_positions,
            )
        else:
            return await self._retry_on_token_expiry(
                self._get_overseas_positions, market,
            )

    async def _get_domestic_positions(self) -> list[Position]:
        """Get domestic stock positions"""
        tr_id = "VTTC8434R" if self.paper_trading else "TTTC8434R"
        endpoint = "/uapi/domestic-stock/v1/trading/inquire-balance"
        headers = self._auth.get_headers(tr_id)

        params = {
            "CANO": self._auth.account_no[:8],
            "ACNT_PRDT_CD": self._auth.account_no[9:],
            "AFHR_FLPR_YN": "N",
            "OFL_YN": "",
            "INQR_DVSN": "02",
            "UNPR_DVSN": "01",
            "FUND_STTL_ICLD_YN": "N",
            "FNCG_AMT_AUTO_RDPT_YN": "N",
            "PRCS_DVSN": "00",
            "CTX_AREA_FK100": "",
            "CTX_AREA_NK100": "",
        }

        async with self._session.get(
            f"{self.base_url}{endpoint}", headers=headers, params=params
        ) as resp:
            data = await resp.json()

            if data.get("rt_cd") != "0":
                raise BrokerError(f"Failed to get positions: {data.get('msg1')}")

            positions = []
            for item in data.get("output1", []):
                if int(item.get("hldg_qty", "0")) > 0:
                    positions.append(self._mapper.map_domestic_position(item))

            return positions

    async def _get_overseas_positions(self, market: Market) -> list[Position]:
        """Get overseas stock positions"""
        tr_id = "VTTS3012R" if self.paper_trading else "TTTS3012R"
        endpoint = "/uapi/overseas-stock/v1/trading/inquire-balance"
        headers = self._auth.get_headers(tr_id)

        exchange_map = {
            Market.NYSE: "NYSE",
            Market.NASDAQ: "NASD",
            Market.AMEX: "AMEX",
        }

        params = {
            "CANO": self._auth.account_no[:8],
            "ACNT_PRDT_CD": self._auth.account_no[9:],
            "OVRS_EXCG_CD": exchange_map.get(market, "NASD"),
            "TR_CRCY_CD": "USD",
            "CTX_AREA_FK200": "",
            "CTX_AREA_NK200": "",
        }

        async with self._session.get(
            f"{self.base_url}{endpoint}", headers=headers, params=params
        ) as resp:
            data = await resp.json()

            if data.get("rt_cd") != "0":
                raise BrokerError(f"Failed to get overseas positions: {data.get('msg1')}")

            output1 = data.get("output1", []) or []
            summary = [
                {
                    "pdno": i.get("ovrs_pdno") or i.get("pdno"),
                    "cblc": i.get("ovrs_cblc_qty"),
                    "ccld": i.get("ccld_qty"),
                }
                for i in output1
            ]
            logger.info(
                f"Overseas positions [{market.value}] "
                f"count={len(output1)} items={summary}",
            )

            # Map first, then filter on the mapper's qty — the mapper is
            # the single source of truth for KIS field fallback. Parsing
            # qty here too risked the same truthy-"0" short-circuit and
            # could drop a just-filled (unsettled) position.
            positions = [
                pos
                for item in output1
                if (pos := self._mapper.map_overseas_position(item, market))
                .quantity > 0
                and pos.market == market
            ]

            return positions

    # ==================== Orders ====================

    async def submit_order(self, order: Order) -> str:
        """Submit an order"""
        await self._auth.ensure_authenticated(self._session)

        if order.market == Market.KRX:
            return await self._retry_on_token_expiry(
                self._submit_domestic_order, order,
            )

        # US: route by the current session. Daytime (주간거래) uses a
        # dedicated TR/endpoint; pre/regular/after all go through the
        # regular overseas endpoint with ORD_DVSN 00 (KIS routes by time).
        session = get_current_session(datetime.now())
        submit = (
            self._submit_overseas_day_order if session == Session.DAY_MARKET
            else self._submit_overseas_order
        )
        try:
            return await self._retry_on_token_expiry(submit, order)
        except (asyncio.TimeoutError, aiohttp.ClientError, _UnusableAnswer) as e:
            if isinstance(e, _NEVER_SENT):
                raise  # no connection was made: KIS has not seen the order
            # Sent, but the answer did not arrive. KIS may well have taken
            # the order; treating this as a failure had the same order sent
            # again a minute later. Look for it before saying anything.
            logger.warning(
                f"No answer from KIS for {order.side.value} {order.symbol} "
                f"x{order.quantity} ({e!r}); looking for the order"
            )
            try:
                if (order_id := await self.find_submitted_order(order)):
                    return order_id
            except Exception as lookup_error:
                logger.warning(f"Order lookup failed: {lookup_error!r}")
            raise OrderOutcomeUnknown(
                f"KIS did not answer the {order.side.value} order for "
                f"{order.symbol}; it may have been placed"
            ) from e

    async def find_submitted_order(
        self, order: Order, known_ids: tuple = (),
        placed_at: datetime | None = None,
    ) -> str | None:
        """Find, at KIS, the order whose submission got no answer.

        A match is an order this process does not know yet, for the same
        symbol, side, quantity and limit price, placed within the last few
        minutes — or around ``placed_at``, for one from before a restart.
        When found it is taken over — given its number, tracked,
        announced as submitted — and the number is returned.
        """
        if order.market == Market.KRX or not order.price or self._session is None:
            return None
        limit = Decimal(_format_overseas_price(_marketable_limit_price(
            order.price, order.side, self._slippage_buffer,
        )))
        known = {_canon_odno(k) for k in [*self._orders, *known_ids]}
        side_code = "02" if order.side == OrderSide.BUY else "01"

        for row in await self._recent_order_rows(order.symbol, order.market):
            odno = str(row.get("odno") or "").strip()
            if not odno or _canon_odno(odno) in known:
                continue
            if str(row.get("pdno") or "").strip().upper() != order.symbol.upper():
                continue
            if str(row.get("sll_buy_dvsn_cd") or "").strip() != side_code:
                continue
            try:
                quantity = int(Decimal(str(row.get("ft_ord_qty") or "0")))
                price = Decimal(_first_num(row, "ft_ord_unpr3"))
            except ArithmeticError:
                continue
            if quantity != order.quantity or (price and price != limit):
                continue
            if not _placed_just_now(row, placed_at):
                continue
            order.order_id = odno
            order.status = OrderStatus.SUBMITTED
            self._orders[odno] = order
            logger.warning(
                f"Found the unanswered order at KIS: {odno} "
                f"({order.side.value} {order.symbol} x{order.quantity})"
            )
            await self._emit_order_event(order)
            return odno
        return None

    async def orders_of_others(
        self, symbol: str, market: Market, known_ids: Iterable[str],
    ) -> list[dict]:
        """Filled orders of the last days that are not ours: sent in the KIS
        app or by another program. Newest first, each with its number, side,
        filled quantity, average price and time (Korean, None if unclear)."""
        known = {_canon_odno(k) for k in [*self._orders, *known_ids]}
        found = []
        # Over a weekend: a sale just before Friday's close shows on Monday
        for row in await self._recent_order_rows(symbol, market, days=4):
            number = str(row.get("odno") or "").strip()
            if not number or _canon_odno(number) in known:
                continue
            if str(row.get("pdno") or "").strip().upper() != symbol.upper():
                continue
            side = {"01": "sell", "02": "buy"}.get(str(row.get("sll_buy_dvsn_cd") or "").strip())
            filled, _, price = _fill_numbers(row)
            if side is None or filled <= 0 or price <= 0:
                continue
            found.append({
                "order_id": number, "side": side, "quantity": filled,
                "price": price, "at": _placed_at(row),
            })
        # KIS lists the newest first; those without a usable time stay behind
        return sorted(found, key=lambda o: o["at"] or datetime.min, reverse=True)

    async def _recent_order_rows(
        self, symbol: str, market: Market, days: int = 1,
    ) -> list[dict]:
        """One symbol's orders of today and the ``days`` before it."""
        return await self._retry_on_token_expiry(
            self._order_rows, symbol, market, datetime.now() - timedelta(days=days),
        )

    async def _order_rows(
        self, symbol: str, market: Market, since: datetime, order_id: str = "",
    ) -> list[dict]:
        """KIS's rows for one symbol's orders since a day (inquire-ccnl).

        The answer comes in pages, and KIS does not search by order number:
        the row wanted can be on any of them.
        """
        assert self._session is not None
        tr_id = "VTTS3035R" if self.paper_trading else "TTTS3035R"
        exchange_map = {
            Market.NYSE: "NYSE",
            Market.NASDAQ: "NASD",
            Market.AMEX: "AMEX",
        }
        params = {
            "CANO": self._auth.account_no[:8],
            "ACNT_PRDT_CD": self._auth.account_no[9:],
            "PDNO": symbol,
            "ORD_STRT_DT": since.strftime("%Y%m%d"),
            "ORD_END_DT": datetime.now().strftime("%Y%m%d"),
            "SLL_BUY_DVSN": "00",
            "CCLD_NCCS_DVSN": "00",
            "OVRS_EXCG_CD": exchange_map.get(market, "NASD"),
            "SORT_SQN": "DS",
            "ORD_DT": "",
            "ORD_GNO_BRNO": "",
            "ODNO": order_id,
            "CTX_AREA_FK200": "",
            "CTX_AREA_NK200": "",
        }
        rows: list[dict] = []
        headers = self._auth.get_headers(tr_id)
        for _ in range(_MAX_ORDER_PAGES):
            async with self._session.get(
                f"{self.base_url}/uapi/overseas-stock/v1/trading/inquire-ccnl",
                headers=headers, params=params,
            ) as resp:
                data = await resp.json()
                more = getattr(resp, "headers", None) or {}
                more = more.get("tr_cont")
            if data.get("rt_cd") != "0":
                raise BrokerError(
                    f"inquire-ccnl rt_cd={data.get('rt_cd')} "
                    f"msg={data.get('msg1')}"
                )
            rows += [r for r in (data.get("output") or []) if isinstance(r, dict)]
            if more not in ("F", "M"):
                break
            headers = {**headers, "tr_cont": "N"}
            params = {
                **params,
                "CTX_AREA_FK200": str(data.get("ctx_area_fk200") or ""),
                "CTX_AREA_NK200": str(data.get("ctx_area_nk200") or ""),
            }
        return rows

    @staticmethod
    async def _order_number(resp, order: Order, what: str) -> str:
        """The order number in KIS's answer to an order request.

        Raises OrderError when KIS says no, and _UnusableAnswer when the
        answer does not say either way: an empty or cut-off body, "accepted"
        without a number, or a gateway that lost the request on its way in.
        Those passed for refusals, and the same order went out again a
        minute later although KIS had taken the first.
        """
        try:
            data = await resp.json()
        except ValueError as e:     # not JSON, or only part of it
            raise _UnusableAnswer(f"unreadable: {e}") from e
        if not isinstance(data, dict):
            raise _UnusableAnswer(f"no content: {data!r}")

        result = str(data.get("rt_cd") or "").strip()
        code = data.get("msg_cd")
        if result == "0":
            output = data.get("output")
            number = output.get("ODNO") if isinstance(output, dict) else None
            if not number:
                raise _UnusableAnswer("accepted, but without an order number")
            return str(number)
        if not result or code in _GATEWAY_LOST:
            raise _UnusableAnswer(f"{code}: {data.get('msg1')}")
        order.status = OrderStatus.REJECTED
        raise OrderError(f"{what} rejected: {data.get('msg1')}", code=code)

    async def _submit_domestic_order(self, order: Order) -> str:
        """Submit domestic stock order"""
        if order.side == OrderSide.BUY:
            tr_id = "VTTC0802U" if self.paper_trading else "TTTC0802U"
        else:
            tr_id = "VTTC0801U" if self.paper_trading else "TTTC0801U"

        endpoint = "/uapi/domestic-stock/v1/trading/order-cash"
        headers = self._auth.get_headers(tr_id)

        body = {
            "CANO": self._auth.account_no[:8],
            "ACNT_PRDT_CD": self._auth.account_no[9:],
            "PDNO": order.symbol,
            "ORD_DVSN": self._mapper.get_domestic_order_type_code(order.order_type),
            "ORD_QTY": str(order.quantity),
            "ORD_UNPR": str(order.price) if order.price else "0",
        }

        async with self._session.post(
            f"{self.base_url}{endpoint}", headers=headers, json=body
        ) as resp:
            order_id = await self._order_number(resp, order, "Order")

        order.order_id = order_id
        order.status = OrderStatus.SUBMITTED
        self._orders[order_id] = order

        await self._emit_order_event(order)
        logger.info(f"Order submitted: {order_id} {order.side.value} {order.symbol}")
        return order_id

    async def _submit_overseas_order(self, order: Order) -> str:
        """Submit overseas US order (pre / regular / after sessions).

        Per the KIS 해외주식 주문 doc, pre/regular/after all use this one
        endpoint with ORD_DVSN ``00`` (지정가) — KIS routes by submission
        time. There is no plain market code for overseas (the scheme is
        00/31/32/33/34/35/36, no ``01``), so a priceless order is rejected.
        """
        if order.side == OrderSide.BUY:
            tr_id = "VTTT1002U" if self.paper_trading else "TTTT1002U"
        else:
            tr_id = "VTTT1006U" if self.paper_trading else "TTTT1006U"

        endpoint = "/uapi/overseas-stock/v1/trading/order"
        headers = self._auth.get_headers(tr_id)

        exchange_map = {
            Market.NYSE: "NYSE",
            Market.NASDAQ: "NASD",
            Market.AMEX: "AMEX",
        }

        # Marketable limit: KIS overseas market orders are unreliable
        # (venue/session restricted), so submit a limit priced through
        # the market by _slippage_buffer. Fills near-immediately yet a
        # stop-loss can't slip beyond the buffer.
        if not order.price:
            raise OrderError(
                f"Overseas order for {order.symbol} requires a limit price "
                f"(overseas has no plain market order type)"
            )
        limit_price = _marketable_limit_price(
            order.price, order.side, self._slippage_buffer,
        )
        ord_dvsn = "00"  # 지정가 (limit) — pre/regular/after all use 00

        body = {
            "CANO": self._auth.account_no[:8],
            "ACNT_PRDT_CD": self._auth.account_no[9:],
            "OVRS_EXCG_CD": exchange_map.get(order.market, "NASD"),
            "PDNO": order.symbol,
            "ORD_QTY": str(order.quantity),
            "OVRS_ORD_UNPR": _format_overseas_price(limit_price),
            "ORD_SVR_DVSN_CD": "0",
            "ORD_DVSN": ord_dvsn,
        }

        async with self._session.post(
            f"{self.base_url}{endpoint}", headers=headers, json=body
        ) as resp:
            order_id = await self._order_number(resp, order, "Overseas order")

        order.order_id = order_id
        order.status = OrderStatus.SUBMITTED
        self._orders[order_id] = order

        await self._emit_order_event(order)
        logger.info(f"Overseas order submitted: {order_id}")
        return order_id

    async def _submit_overseas_day_order(self, order: Order) -> str:
        """Submit a US daytime (주간거래) order.

        TR/endpoint verified against the KIS 미국주간주문 spec. Daytime is
        limit-only (ORD_DVSN 00), so a priceless order is rejected. Paper
        mode never reaches here (PaperBroker simulates fills) and 모의투자
        does not support 주간거래, so it fails clearly if attempted.
        """
        if self.paper_trading:
            # 모의투자 generally does not support 주간거래; fail clearly.
            raise OrderError(
                "Daytime (주간거래) orders are not supported in paper mode"
            )

        tr_id = (
            _KIS_DAYTIME_BUY_TR if order.side == OrderSide.BUY
            else _KIS_DAYTIME_SELL_TR
        )
        headers = self._auth.get_headers(tr_id)

        exchange_map = {
            Market.NYSE: "NYSE",
            Market.NASDAQ: "NASD",
            Market.AMEX: "AMEX",
        }

        if not order.price:
            raise OrderError(
                f"Daytime order for {order.symbol} requires a limit price"
            )
        limit_price = _marketable_limit_price(
            order.price, order.side, self._slippage_buffer,
        )

        body = {
            "CANO": self._auth.account_no[:8],
            "ACNT_PRDT_CD": self._auth.account_no[9:],
            "OVRS_EXCG_CD": exchange_map.get(order.market, "NASD"),
            "PDNO": order.symbol,
            "ORD_QTY": str(order.quantity),
            "OVRS_ORD_UNPR": _format_overseas_price(limit_price),
            "ORD_SVR_DVSN_CD": "0",
            "ORD_DVSN": "00",  # limit
        }

        async with self._session.post(
            f"{self.base_url}{_KIS_DAYTIME_ORDER_ENDPOINT}",
            headers=headers, json=body,
        ) as resp:
            order_id = await self._order_number(resp, order, "Daytime order")

        order.order_id = order_id
        order.status = OrderStatus.SUBMITTED
        self._orders[order_id] = order
        self._daytime_order_ids.add(order_id)

        await self._emit_order_event(order)
        logger.info(f"Daytime order submitted: {order_id}")
        return order_id

    # Fee allowance on top of the limit price when checking a buy against
    # cash (KIS online US fee is 0.25%; a little more covers rounding)
    BUY_FEE_ALLOWANCE = 0.003

    @property
    def buy_cost_factor(self) -> float:
        """Cash a buy must have per unit of quoted price.

        A buy goes out as a limit _slippage_buffer above the quote and the
        account has to cover that price plus the fee, so the order manager
        sizes cash-bound buys with this factor instead of the bare quote.
        """
        return (1 + self._slippage_buffer) * (1 + self.BUY_FEE_ALLOWANCE)

    async def cancel_order(self, order_id: str, market: Market = Market.KRX) -> bool:
        """Cancel an order"""
        await self._auth.ensure_authenticated(self._session)

        if market == Market.KRX:
            return await self._cancel_domestic_order(order_id)
        else:
            return await self._cancel_overseas_order(order_id, market)

    async def _cancel_domestic_order(self, order_id: str) -> bool:
        """Cancel domestic order"""
        tr_id = "VTTC0803U" if self.paper_trading else "TTTC0803U"
        endpoint = "/uapi/domestic-stock/v1/trading/order-rvsecncl"
        headers = self._auth.get_headers(tr_id)

        if not (order := self._orders.get(order_id)):
            return False

        body = {
            "CANO": self._auth.account_no[:8],
            "ACNT_PRDT_CD": self._auth.account_no[9:],
            "KRX_FWDG_ORD_ORGNO": "",
            "ORGN_ODNO": order_id,
            "ORD_DVSN": "00",
            "RVSE_CNCL_DVSN_CD": "02",
            "ORD_QTY": str(order.quantity - order.filled_quantity),
            "ORD_UNPR": "0",
            "QTY_ALL_ORD_YN": "Y",
        }

        async with self._session.post(
            f"{self.base_url}{endpoint}", headers=headers, json=body
        ) as resp:
            data = await resp.json()

            if data.get("rt_cd") == "0":
                order.status = OrderStatus.CANCELLED
                await self._emit_order_event(order)
                logger.info(f"Order cancelled: {order_id}")
                return True

            return False

    async def _cancel_overseas_order(self, order_id: str, market: Market) -> bool:
        """Cancel an overseas order, through the endpoint it was placed on.

        Daytime (주간거래) orders have their own cancel API. Sending them to
        the regular one failed without a word, and the order then sat in the
        order manager's in-flight guard — blocking every later signal on
        that side of the symbol, stop losses included — until the 24-hour
        expiry. If the first endpoint refuses, the other is tried; if both
        do, the order's real state is asked for at once.
        """
        if not (order := self._orders.get(order_id)):
            return False
        if order_id in self._cancel_accepted:
            # Asked for and granted earlier; only its final count is missing
            return await self._finish_cancel(order)

        if self.paper_trading:
            routes = ["regular"]  # 모의투자 has no 주간거래
        elif order_id in self._daytime_order_ids:
            routes = ["daytime", "regular"]
        elif get_current_session(datetime.now()) == Session.DAY_MARKET:
            # Placed by an earlier process (the flag is memory-only): the
            # session we are in is the best guess, the other is the fallback
            routes = ["daytime", "regular"]
        else:
            routes = ["regular", "daytime"]

        for route in routes:
            try:
                ok, message = await self._retry_on_token_expiry(
                    self._send_overseas_cancel, order, market, route,
                )
            except BrokerError as e:        # the login, twice
                ok, message = False, str(e)
            if ok:
                return await self._finish_cancel(order)
            logger.warning(
                f"Cancel of {order_id} ({order.symbol}) via the {route} "
                f"endpoint refused: {message}"
            )

        # Not cancellable usually means it is no longer open (filled, dead
        # with its session, cancelled elsewhere). Find out now rather than
        # at the next 5-minute poll.
        try:
            await self._poll_overseas_order(order)
        except Exception as e:
            logger.warning(f"Status check after failed cancel of {order_id}: {e!r}")
        return order.status == OrderStatus.CANCELLED

    # The order query can trail an accepted cancel by a moment
    CANCEL_CHECK_DELAYS = (0.0, 1.0, 2.0)

    async def _finish_cancel(self, order: Order) -> bool:
        """Close an order whose cancel was accepted, with what it had filled.

        The cancel only stops the rest. Shares that filled before it may not
        have been noticed yet (the poll runs every five minutes), and closing
        the order without asking lost them: no fill row, no P&L, and a
        strategy that never learned it holds them — so no stop loss either.

        Returns True when the order ended cancelled, False when it turns out
        to have filled in full or KIS could not be asked. In the last case
        the order stays open here and a check keeps running in the background.
        """
        oid = order.order_id or ""
        before = order.filled_quantity or 0
        answered = False
        for delay in self.CANCEL_CHECK_DELAYS:
            if delay:
                await asyncio.sleep(delay)
            try:
                row = await self._overseas_order_row(order)
            except Exception as e:
                logger.warning(f"Fill check after cancelling {oid} failed: {e!r}")
                continue
            answered = True
            if row is None:
                continue
            filled, still_open, price = _fill_numbers(row)
            if filled > (order.filled_quantity or 0):
                order.filled_quantity = filled
                if price > 0:
                    order.filled_avg_price = price
            if still_open == 0 or filled >= order.quantity:
                break

        if not answered:
            self._cancel_accepted.add(oid)
            self._check_after_notice(order, closing=True)
            return False

        self._cancel_accepted.discard(oid)
        self._daytime_order_ids.discard(oid)
        if order.status not in (OrderStatus.SUBMITTED, OrderStatus.PARTIAL_FILLED):
            # The poll or a notice got there while we were asking
            return order.status == OrderStatus.CANCELLED
        filled = order.filled_quantity or 0
        if filled >= order.quantity:
            order.status = OrderStatus.FILLED
            await self._emit_order_event(order)
            return False
        if filled > before:
            # The strategy takes shares from fill events, not from a cancel
            order.status = OrderStatus.PARTIAL_FILLED
            await self._emit_order_event(order)
        order.status = OrderStatus.CANCELLED
        await self._emit_order_event(order)
        return True

    def order_limit_price(self, order: Order) -> Decimal | None:
        """The limit a US order was sent with. ``order.price`` is the quote
        it was priced from, not the limit itself."""
        if not order.price or order.market == Market.KRX:
            return order.price
        return _marketable_limit_price(
            order.price, order.side, self._slippage_buffer,
        )

    async def _send_overseas_cancel(
        self, order: Order, market: Market, route: str,
    ) -> tuple[bool, str]:
        """One cancel request. Returns (accepted, broker message)."""
        exchange_map = {
            Market.NYSE: "NYSE",
            Market.NASDAQ: "NASD",
            Market.AMEX: "AMEX",
        }
        body = {
            "CANO": self._auth.account_no[:8],
            "ACNT_PRDT_CD": self._auth.account_no[9:],
            "OVRS_EXCG_CD": exchange_map.get(market, "NASD"),
            "PDNO": order.symbol,
            "ORGN_ODNO": order.order_id,
            "RVSE_CNCL_DVSN_CD": "02",
            "ORD_QTY": str(order.quantity - (order.filled_quantity or 0)),
            "OVRS_ORD_UNPR": "0",
        }
        if route == "daytime":
            endpoint = _KIS_DAYTIME_CANCEL_ENDPOINT
            tr_id = _KIS_DAYTIME_CANCEL_TR
            body.update({
                "CTAC_TLNO": "",
                "MGCO_APTM_ODNO": "",
                "ORD_SVR_DVSN_CD": "0",
            })
        else:
            endpoint = _KIS_REGULAR_CANCEL_ENDPOINT
            tr_id = "VTTT1004U" if self.paper_trading else "TTTT1004U"

        async with self._session.post(
            f"{self.base_url}{endpoint}",
            headers=self._auth.get_headers(tr_id), json=body,
        ) as resp:
            data = await resp.json()
        if data.get("rt_cd") == "0":
            return True, str(data.get("msg1") or "")
        message = str(data.get("msg1") or data.get("msg_cd") or "")
        refused = OrderError(message, code=data.get("msg_cd"))
        if _token_refused(refused):
            raise refused       # says nothing about the order: log in again
        return False, message

    # ==================== Market Data ====================

    async def _retry_on_token_expiry(self, func, *args, **kwargs):
        """Log in again and repeat the call once when KIS refuses the token."""
        token = self._auth.access_token
        try:
            return await func(*args, **kwargs)
        except BrokerError as e:
            if not _token_refused(e):
                raise
            logger.info(f"Token refused, logging in again: {e}")
            try:
                await self._auth.renew(self._session, token)
            except (asyncio.TimeoutError, aiohttp.ClientError) as login:
                # The call itself was refused; only the login got no answer
                raise BrokerError(f"Login failed: {login!r}") from login
            return await func(*args, **kwargs)

    async def get_current_price(self, symbol: str, market: Market = Market.KRX) -> Decimal:
        """Get current price for a symbol"""
        await self._auth.ensure_authenticated(self._session)

        if market == Market.KRX:
            return await self._retry_on_token_expiry(
                self._get_domestic_price, symbol,
            )
        else:
            return await self._retry_on_token_expiry(
                self._get_overseas_price, symbol, market,
            )

    async def _get_domestic_price(self, symbol: str) -> Decimal:
        """Get domestic stock current price"""
        tr_id = "FHKST01010100"
        endpoint = "/uapi/domestic-stock/v1/quotations/inquire-price"
        headers = self._auth.get_headers(tr_id)

        params = {
            "FID_COND_MRKT_DIV_CODE": "J",
            "FID_INPUT_ISCD": symbol,
        }

        async with self._session.get(
            f"{self.base_url}{endpoint}", headers=headers, params=params
        ) as resp:
            data = await resp.json()

            if data.get("rt_cd") != "0":
                raise BrokerError(f"Failed to get price: {data.get('msg1')}")

            return Decimal(data["output"]["stck_prpr"])

    async def _get_overseas_price(self, symbol: str, market: Market) -> Decimal:
        """Get overseas stock current price.

        EXCD는 세션별로 다르다: 주간거래(DAY_MARKET)만 BAQ/BAY/BAA,
        그 외(정규/프리/애프터)는 NAS/NYS/AMS. 주간거래 시간엔 미국 정규
        venue가 닫혀 NAS의 'last'가 종가에 고정되므로 B venue를 써야 한다.
        """
        tr_id = "HHDFS00000300"
        endpoint = "/uapi/overseas-price/v1/quotations/price"
        headers = self._auth.get_headers(tr_id)

        session = get_current_session(datetime.now())
        params = {
            "AUTH": "",
            "EXCD": _overseas_quote_excd(market, session),
            "SYMB": symbol,
        }

        async with self._session.get(
            f"{self.base_url}{endpoint}", headers=headers, params=params
        ) as resp:
            data = await resp.json()

            if data.get("rt_cd") != "0":
                raise BrokerError(f"Failed to get overseas price: {data.get('msg1')}")

            price_str = data["output"].get("last", "")
            if not price_str or price_str == "0":
                logger.warning(f"No price data for {symbol}, API response: {data.get('output', {})}")
                raise BrokerError(f"No price data for {symbol}")

            return Decimal(price_str)

    async def get_historical_bars(
        self,
        symbol: str,
        market: Market = Market.KRX,
        days: int = 100,
    ) -> list[Bar]:
        """Get historical OHLCV data"""
        await self._auth.ensure_authenticated(self._session)

        if market == Market.KRX:
            return await self._retry_on_token_expiry(
                self._get_domestic_bars, symbol, days,
            )
        else:
            return await self._retry_on_token_expiry(
                self._get_overseas_bars, symbol, market, days,
            )

    async def _get_domestic_bars(self, symbol: str, days: int) -> list[Bar]:
        """Get domestic stock historical bars"""
        tr_id = "FHKST01010400"
        endpoint = "/uapi/domestic-stock/v1/quotations/inquire-daily-price"
        headers = self._auth.get_headers(tr_id)

        params = {
            "FID_COND_MRKT_DIV_CODE": "J",
            "FID_INPUT_ISCD": symbol,
            "FID_PERIOD_DIV_CODE": "D",
            "FID_ORG_ADJ_PRC": "0",
        }

        async with self._session.get(
            f"{self.base_url}{endpoint}", headers=headers, params=params
        ) as resp:
            data = await resp.json()

            if data.get("rt_cd") != "0":
                raise BrokerError(f"Failed to get bars: {data.get('msg1')}")

            bars = []
            for item in data.get("output", [])[:days]:
                try:
                    bars.append(self._mapper.map_domestic_bar(item, symbol))
                except Exception:
                    continue

            return list(reversed(bars))

    async def _get_overseas_bars(
        self, symbol: str, market: Market, days: int
    ) -> list[Bar]:
        """Get overseas stock historical bars"""
        tr_id = "HHDFS76240000"
        endpoint = "/uapi/overseas-price/v1/quotations/dailyprice"
        headers = self._auth.get_headers(tr_id)

        exchange_map = {
            Market.NYSE: "NYS",
            Market.NASDAQ: "NAS",
            Market.AMEX: "AMS",
        }

        params = {
            "AUTH": "",
            "EXCD": exchange_map.get(market, "NAS"),
            "SYMB": symbol,
            "GUBN": "0",
            "BYMD": "",
            "MODP": "1",
        }

        async with self._session.get(
            f"{self.base_url}{endpoint}", headers=headers, params=params
        ) as resp:
            data = await resp.json()

            if data.get("rt_cd") != "0":
                raise BrokerError(f"Failed to get overseas bars: {data.get('msg1')}")

            bars = []
            for item in data.get("output2", [])[:days]:
                try:
                    bars.append(self._mapper.map_overseas_bar(item, symbol, market))
                except Exception:
                    continue

            return list(reversed(bars))

    # ==================== WebSocket ====================

    async def subscribe_quotes(
        self, symbols: list[str], market: Market = Market.KRX
    ) -> AsyncIterator[Quote]:
        """Subscribe to real-time quotes"""
        if not self._websocket:
            raise BrokerError("WebSocket not initialized")

        await self._websocket.connect(self._session)

        for symbol in symbols:
            await self._websocket.subscribe(symbol, market)

        async for quote in self._websocket.receive():
            yield quote

    # ==================== Helpers ====================

    async def _emit_order_event(self, order: Order) -> None:
        """Emit order status event"""
        event_map = {
            OrderStatus.SUBMITTED: EventType.ORDER_SUBMITTED,
            OrderStatus.FILLED: EventType.ORDER_FILLED,
            OrderStatus.PARTIAL_FILLED: EventType.ORDER_PARTIAL_FILLED,
            OrderStatus.CANCELLED: EventType.ORDER_CANCELLED,
            OrderStatus.REJECTED: EventType.ORDER_REJECTED,
        }

        if (event_type := event_map.get(order.status)):
            await self.event_bus.publish(
                Event(
                    event_type=event_type,
                    data=order,
                    timestamp=datetime.now(),
                    source="KISBroker",
                )
            )

    # ============== Execution-notice listener + polling ==============

    async def _execution_listener(self) -> None:
        """Supervisor: hold WS connection open, dispatch execution notices.

        Auto-reconnects with exponential backoff (1s → 60s cap). The backoff
        resets after a connection that held: resetting it when the subscribe
        request went out meant a second-by-second retry against a server
        that hangs up right after. Cancelled cleanly via ``disconnect()``.
        """
        backoff = 1.0
        while not self._stopping:
            started = time.monotonic()
            try:
                await self._websocket.connect(self._session)
                await self._websocket.subscribe_executions(self._hts_id)
                async for notice in self._websocket.receive_executions():
                    try:
                        await self._apply_execution_notice(notice)
                    except Exception:
                        logger.exception(
                            "Failed to apply execution notice",
                        )
            except asyncio.CancelledError:
                break
            except Exception as e:
                if time.monotonic() - started >= 60:
                    backoff = 1.0
                logger.warning(
                    f"Execution WS listener error: {e!r} "
                    f"(retry in {backoff:.0f}s)",
                )

            # Tear down before retrying to ensure clean state
            try:
                if self._websocket:
                    await self._websocket.disconnect()
            except Exception:
                pass

            if self._stopping:
                break
            try:
                await asyncio.sleep(backoff)
            except asyncio.CancelledError:
                break
            backoff = min(backoff * 2, 60.0)

    def _find_order_by_odno(self, odno: str):
        """Match an order by ODNO, tolerant of KIS zero-padding."""
        if (order := self._orders.get(odno)) is not None:
            return order
        target = _canon_odno(odno)
        for oid, o in self._orders.items():
            if _canon_odno(oid) == target:
                return o
        return None

    async def _apply_execution_notice(self, notice) -> None:
        """Translate ExecutionNotice → order.status update + ORDER_FILLED."""
        order = self._find_order_by_odno(notice.order_no)
        if not order:
            logger.debug(
                f"Execution notice for unknown order_no={notice.order_no}; "
                f"likely placed outside the bot",
            )
            return

        if order.market != Market.KRX:
            # Overseas: the notice is a prompt to look, not the fact itself.
            # The socket is plain ws:// (KIS has no TLS endpoint), so what a
            # frame says is not applied to a live order; the order's state
            # is read from the HTTPS API, which is also where quantity and
            # average price come from on the polling path.
            self._check_after_notice(
                order, closing=notice.is_rejected or notice.revise_cancel == "2",
            )
            return

        if notice.is_rejected:
            order.status = OrderStatus.REJECTED
        elif notice.revise_cancel == "2":
            order.status = OrderStatus.CANCELLED
        elif notice.is_filled and notice.qty > 0:
            prev_q = order.filled_quantity or 0
            prev_avg = order.filled_avg_price or Decimal("0")
            order.filled_quantity = prev_q + notice.qty
            # Keep filled_avg_price as the CUMULATIVE average (the REST
            # poller already does), so downstream avg-cost math is the
            # same whether a fill is detected via WS or polling.
            order.filled_avg_price = (
                (prev_avg * prev_q + notice.price * notice.qty)
                / order.filled_quantity
            )
            if order.filled_quantity >= order.quantity:
                order.status = OrderStatus.FILLED
            else:
                order.status = OrderStatus.PARTIAL_FILLED
        else:
            # accepted-only (CNTG_YN=N, no fill); nothing to emit
            return

        logger.info(
            f"Order {notice.order_no} {notice.symbol} → "
            f"{order.status.value} (qty={notice.qty}, price={notice.price})",
        )
        await self._emit_order_event(order)

    # The order-status query can trail the notice by a moment
    NOTICE_CHECK_DELAYS = (0.0, 2.0, 5.0, 15.0)

    def _check_after_notice(self, order: Order, closing: bool) -> None:
        """Start (or extend) the status check a notice asked for. One check
        per order at a time; a notice arriving meanwhile makes it go round
        again instead of starting a second one."""
        oid = order.order_id or ""
        running = self._notice_checks.get(oid)
        if running is not None and not running.done():
            self._notice_again[oid] = self._notice_again.get(oid, False) or closing
            return
        self._notice_checks[oid] = asyncio.create_task(
            self._confirm_notice(order, closing),
        )

    async def _confirm_notice(self, order: Order, closing: bool) -> None:
        oid = order.order_id or ""
        open_states = (OrderStatus.SUBMITTED, OrderStatus.PARTIAL_FILLED)
        try:
            while True:
                for delay in self.NOTICE_CHECK_DELAYS:
                    if delay:
                        await asyncio.sleep(delay)
                    if order.status not in open_states:
                        return
                    try:
                        changed = await self._query_overseas_fill(
                            order, notified_closed=closing,
                        )
                    except Exception as e:
                        logger.warning(f"Status check for {oid} failed: {e!r}")
                        continue
                    if changed:
                        logger.info(
                            f"Order {oid} {order.symbol} → {order.status.value} "
                            f"(filled {order.filled_quantity}/{order.quantity} "
                            f"@ {order.filled_avg_price}) after a notice",
                        )
                        await self._emit_order_event(order)
                        break
                if oid not in self._notice_again:
                    return
                closing = self._notice_again.pop(oid)
        except asyncio.CancelledError:
            pass
        finally:
            self._notice_again.pop(oid, None)
            if self._notice_checks.get(oid) is asyncio.current_task():
                self._notice_checks.pop(oid, None)

    async def _open_orders_poller(self) -> None:
        """Periodic REST fallback for orders the WS listener may have missed.

        Runs every 5 minutes. Cheaper than the WS path and idempotent — if
        the WS already updated the order, the order won't be in `stuck` and
        the poll skips it.
        """
        POLL_INTERVAL = 300
        while not self._stopping:
            try:
                await asyncio.sleep(POLL_INTERVAL)
            except asyncio.CancelledError:
                break
            try:
                await self._sync_open_orders()
            except Exception as e:
                logger.warning(f"Open orders polling failed: {e!r}")

    async def _sync_open_orders(self) -> None:
        stuck = [
            o for o in self._orders.values()
            if o.status in (
                OrderStatus.SUBMITTED, OrderStatus.PARTIAL_FILLED,
            )
        ]
        if not stuck:
            return
        logger.info(f"Polling KIS for {len(stuck)} open order(s)")
        for order in stuck:
            try:
                if order.market == Market.KRX:
                    # Domestic polling not implemented (KRX strategy disabled)
                    continue
                await self._poll_overseas_order(order)
            except Exception as e:
                logger.warning(
                    f"Poll failed for {order.order_id}: {e!r}",
                )

    # KIS overseas orders are day orders — none survives 24h. An order
    # this old with no new fills is dead at the broker even if no
    # cancel/expiry notice ever reached us (KIS sends none for expiry).
    ORDER_EXPIRY = timedelta(hours=24)

    def _dead_at_broker(
        self, order: Order, row: dict, notified_closed: bool = False,
    ) -> bool:
        """True when KIS shows the order with nothing left open and not
        fully filled — rejected, cancelled, or dropped with its session.

        Such an order used to stay "submitted" here for 24 hours. Three
        things must hold before it is believed, because calling a live
        order dead would let the same rung be ordered twice:
        the row says outright that the open quantity (nccs_qty) is 0; the
        order is not brand new; and either the row names a rejection or
        cancellation, or the session the order was placed in is over.
        """
        raw_open = row.get("nccs_qty")
        if raw_open is None or str(raw_open).strip() == "":
            return False
        if order.order_id in self._cancel_accepted:
            notified_closed = True
        try:
            if int(str(raw_open).strip()) != 0:
                return False
        except ValueError:
            return False
        if (order.filled_quantity or 0) >= (order.quantity or 0):
            return False
        now = datetime.now()
        status_text = str(row.get("prcs_stat_name") or "")
        reject_code = str(row.get("rjct_rson") or "").strip().strip("0")
        refused = (
            bool(reject_code) or "거부" in status_text or "취소" in status_text
            or order.order_id in self._cancel_accepted
        )
        if notified_closed and refused:
            # KIS said so twice: a notice that the order was rejected or
            # cancelled, and this row. No need to wait out the minimum age.
            logger.info(
                f"Order {order.order_id} ({order.symbol}) rejected or cancelled "
                f"at KIS (status '{status_text}', reject '{reject_code}')"
            )
            return True
        if order.created_at is None or now - order.created_at < _DEAD_ORDER_MIN_AGE:
            return False
        session_over = (
            order.created_at.date() != now.date()
            or get_current_session(order.created_at) != get_current_session(now)
        )
        if not (refused or session_over):
            return False
        logger.info(
            f"[POLL] Order {order.order_id} ({order.symbol}) has no open "
            f"quantity at KIS (status '{status_text}', reject '{reject_code}', "
            f"filled {order.filled_quantity or 0}/{order.quantity}) → cancelled"
        )
        return True

    def _is_expired(self, order: Order) -> bool:
        """True when an open order can no longer be live at KIS."""
        return (
            order.created_at is not None
            and datetime.now() - order.created_at > self.ORDER_EXPIRY
        )

    async def _poll_overseas_order(self, order: Order) -> None:
        """Live poll: query one open order and emit ORDER_* on change"""
        try:
            advanced = await self._query_overseas_fill(order)
        except Exception:
            # A query that keeps failing must not keep a dead order alive
            if not self._is_expired(order):
                raise
            advanced = False
        if advanced:
            logger.info(
                f"[POLL] Order {order.order_id} → {order.status.value} "
                f"(filled {order.filled_quantity}/{order.quantity} "
                f"@ {order.filled_avg_price})",
            )
            await self._emit_order_event(order)
        elif self._is_expired(order):
            # Terminal path for orders KIS silently let die: without it
            # the order stays SUBMITTED forever and the in-flight guard
            # blocks every new same-side signal for the symbol.
            order.status = OrderStatus.CANCELLED
            logger.info(
                f"[POLL] Order {order.order_id} ({order.symbol}) placed "
                f"{order.created_at} never filled and is past expiry → "
                f"cancelled",
            )
            await self._emit_order_event(order)

    ASK_AGAIN_PAUSES = (1, 2, 4)
    # For all orders together. No stop loss is watched while the start waits
    RECONCILE_SECONDS = 30.0

    async def _ask_again(self, query, *args):
        """A query worth a few tries: one failed answer at the start must
        not decide what the bot believes it holds."""
        for pause in self.ASK_AGAIN_PAUSES:
            try:
                return await query(*args)
            except Exception as e:
                logger.warning(f"{e!r}; asking again in {pause}s")
                await asyncio.sleep(pause)
        return await query(*args)

    async def reconcile_open_orders(
        self, orders: list[Order],
    ) -> list[Order]:
        """One-shot startup reconciliation for orders left open by a
        previous process.

        Historical fills are detected and returned to the caller for
        DB persistence, but NOT emitted as ORDER_FILLED — the strategy
        position is restored independently via sync_positions(), so
        replaying the fill through the event path would double-count.
        Orders that are still genuinely open are registered into the
        live poller set so this session keeps tracking them.
        """
        changed: list[Order] = []
        still_open = (OrderStatus.SUBMITTED, OrderStatus.PARTIAL_FILLED)
        deadline = time.monotonic() + self.RECONCILE_SECONDS
        for order in orders:
            if order.market == Market.KRX:
                continue  # domestic polling not implemented
            try:
                if await asyncio.wait_for(
                    self._ask_again(self._query_overseas_fill, order),
                    max(deadline - time.monotonic(), 1.0),
                ):
                    changed.append(order)
                elif self._is_expired(order):
                    # Dead at KIS (day orders never survive 24h): mark
                    # terminal so it's persisted and never re-enters the
                    # poller set. Fills win — the query above ran first.
                    order.status = OrderStatus.CANCELLED
                    changed.append(order)
            except Exception as e:
                logger.warning(
                    f"Reconcile failed for {order.order_id}: {e!r}",
                )
                # The positions read next may or may not hold its fills
                order.baseline_unknown = True
            # Every order that is still open is tracked from here on,
            # whatever the query said. Two kinds used to be left out — one
            # that had partly filled while the bot was down, and one whose
            # query failed — while the order manager took both over: never
            # polled, impossible to cancel, they blocked every later signal
            # on that side of the symbol (stop losses included) until the
            # next restart.
            if order.order_id and order.status in still_open:
                self._orders[order.order_id] = order
            elif order.order_id:
                # Found unanswered a moment ago, it is in here as open under
                # an object of its own: the poller would book it once more
                self._orders.pop(order.order_id, None)
        if changed:
            logger.info(
                f"Reconciled {len(changed)} stale order(s) to terminal "
                f"state at startup",
            )
        return changed

    async def _query_overseas_fill(
        self, order: Order, notified_closed: bool = False,
    ) -> bool:
        """Read one order's state at KIS and apply it.

        Mutates ``order`` (filled_quantity / filled_avg_price / status)
        in place and returns True iff the order advanced. Pure query —
        emits no event, so it is safe to call during startup
        reconciliation as well as from the live poller.

        Raises when KIS does not answer or refuses. That is not "nothing
        new": taken for it, an order past its day was written off with
        fills nobody had asked about.
        """
        row = await self._overseas_order_row(order)
        if row is None:
            logger.debug(
                f"Order {order.order_id} not in inquire-ccnl response",
            )
            return False

        filled, still_open, price = _fill_numbers(row)
        if filled <= (order.filled_quantity or 0):
            if self._dead_at_broker(order, row, notified_closed):
                order.status = OrderStatus.CANCELLED
                self._daytime_order_ids.discard(order.order_id or "")
                self._cancel_accepted.discard(order.order_id or "")
                return True
            # Read now: whatever fills from here on is new
            order.baseline_unknown = False
            return False  # nothing new

        order.filled_quantity = filled
        if price > 0:
            order.filled_avg_price = price
        if still_open == 0 and filled >= order.quantity:
            order.status = OrderStatus.FILLED
        else:
            order.status = OrderStatus.PARTIAL_FILLED
        return True

    async def _overseas_order_row(self, order: Order) -> dict | None:
        """KIS's row for one order (overseas inquire-ccnl), None when the
        answer does not list it. Raises BrokerError when KIS refuses."""
        # From the day before the order: its date at KIS is New York's, and
        # one placed after midnight in Korea is still on the day before. With
        # the Korean date such an order was never found, and its fills never
        # reached the strategy unless a live notice brought them.
        since = (order.created_at or datetime.now()) - timedelta(days=1)
        rows = await self._retry_on_token_expiry(
            self._order_rows, order.symbol, order.market, since, order.order_id or "",
        )
        same = [
            row for row in rows
            if _canon_odno(row.get("odno")) == _canon_odno(order.order_id)
        ]
        # A number can come back on another day: the newest row is this one
        return max(same, key=lambda r: str(r.get("ord_dt") or ""), default=None)
