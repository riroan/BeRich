"""Discord notification system"""

import aiohttp
import re
from datetime import datetime, timedelta
from decimal import Decimal

import logging

from src.utils.scheduler import daytime_tag

logger = logging.getLogger(__name__)

# Color constants
COLOR_GREEN = 0x2ECC71    # Success, Buy
COLOR_RED = 0xE74C3C      # Error, Stop Loss
COLOR_ORANGE = 0xE67E22   # Warning
COLOR_BLUE = 0x3498DB     # Info, Sell profit
COLOR_PURPLE = 0x9B59B6   # System
COLOR_GRAY = 0x95A5A6     # Neutral
COLOR_YELLOW = 0xF1C40F   # Caution


# How long the same failure alert stays quiet after it was sent. A stop-loss
# that keeps failing means losses are growing, so it repeats much sooner.
REPEAT_WINDOW = timedelta(hours=6)
STOP_LOSS_REPEAT_WINDOW = timedelta(minutes=15)
ACCOUNT_ERROR_REPEAT_WINDOW = timedelta(hours=1)


def failure_signature(reason: str, code: str | None = None) -> str:
    """What makes two failures 'the same'.

    The broker's error code when there is one; otherwise the message with
    numbers masked, so '1,234,567원 초과' and '1,200,000원 초과' match.
    """
    if code:
        return f"code:{code}"
    text = re.sub(r"\d[\d,.]*", "#", str(reason))
    return re.sub(r"\s+", " ", text).strip()


class DiscordNotifier:
    """Discord webhook notifier for trading alerts"""

    def __init__(self, webhook_url: str | None = None, enabled: bool = True):
        self.webhook_url = webhook_url
        self.enabled = enabled and bool(webhook_url)
        self._session: aiohttp.ClientSession | None = None
        # key -> {"sent_at", "suppressed", "last_seen"}; see send_throttled
        self._throttle: dict[tuple, dict] = {}

    async def _get_session(self) -> aiohttp.ClientSession:
        """Get or create aiohttp session"""
        if self._session is None or self._session.closed:
            # Alerts are sent from inside the trading path; a slow Discord
            # must not hold up the next order for aiohttp's five minutes
            self._session = aiohttp.ClientSession(
                timeout=aiohttp.ClientTimeout(total=10, connect=5),
            )
        return self._session

    async def close(self) -> None:
        """Close the session"""
        if self._session and not self._session.closed:
            await self._session.close()

    async def send_throttled(
        self,
        key: tuple,
        message: str,
        color: int,
        window: timedelta = REPEAT_WINDOW,
        now: datetime | None = None,
    ) -> bool:
        """Send ``message`` unless the same ``key`` was sent within ``window``.

        Repeats inside the window are only counted. The first repeat after
        it closes is sent with a line saying how many were held back.
        """
        now = now or datetime.now()
        state = self._throttle.get(key)
        if state is not None and now - state["sent_at"] < window:
            state["suppressed"] += 1
            state["last_seen"] = now
            logger.debug(f"Alert suppressed ({state['suppressed']}x): {key}")
            return False
        if state is not None and state["suppressed"]:
            hours = window.total_seconds() / 3600
            span = f"{hours:g}시간" if hours >= 1 else f"{window.total_seconds() / 60:g}분"
            message += (
                f"\n지난 {span} 동안 같은 알림 {state['suppressed']}회 생략"
                f" (마지막 {state['last_seen']:%H:%M})"
            )
        self._throttle[key] = {"sent_at": now, "suppressed": 0, "last_seen": now}
        return await self.send(message, color=color)

    def reset_throttle(self, *prefix) -> None:
        """Forget alerts whose key starts with ``prefix`` — e.g. once an
        order for that symbol goes through, the next failure is news."""
        n = len(prefix)
        for key in [k for k in self._throttle if k[:n] == prefix]:
            del self._throttle[key]

    async def send(self, message: str, color: int = 0x3498DB) -> bool:
        """Send a message to Discord

        Args:
            message: Message content
            color: Embed color (hex)

        Returns:
            True if sent successfully
        """
        if not self.enabled:
            return False

        try:
            session = await self._get_session()

            # Discord refuses an embed description over 4096 characters and
            # the whole alert would be lost
            if len(message) > 4000:
                message = message[:3990] + "\n…"
            embed = {
                "description": message,
                "color": color,
                "timestamp": datetime.utcnow().isoformat(),
                "footer": {"text": "BeRich Trading Bot"},
            }

            # Broker and user text end up in these messages: never let any
            # of it ping the channel
            payload = {"embeds": [embed], "allowed_mentions": {"parse": []}}

            async with session.post(self.webhook_url, json=payload) as resp:
                if resp.status == 204:
                    logger.debug("Discord notification sent")
                    return True
                else:
                    text = await resp.text()
                    logger.warning(f"Discord notification failed: {resp.status} {text}")
                    return False

        except Exception as e:
            logger.error(f"Failed to send Discord notification: {e}")
            return False

    async def notify_buy_signal(
        self,
        symbol: str,
        price: Decimal,
        quantity: int,
        rsi: float,
        stage: int,
        total_stages: int,
    ) -> bool:
        """Notify buy signal"""
        value = price * quantity
        message = (
            f"**BUY SIGNAL**\n"
            f"```\n"
            f"Symbol   : {symbol}\n"
            f"Price    : {price:,.0f}\n"
            f"Quantity : {quantity:,}\n"
            f"Value    : {value:,.0f}\n"
            f"RSI      : {rsi:.1f}\n"
            f"Stage    : {stage}/{total_stages}\n"
            f"```"
        )
        return await self.send(message, color=0x2ECC71)  # Green

    async def notify_sell_signal(
        self,
        symbol: str,
        price: Decimal,
        quantity: int,
        rsi: float,
        pnl_pct: float,
        reason: str,
    ) -> bool:
        """Notify sell signal"""
        value = price * quantity
        emoji = "+" if pnl_pct >= 0 else ""
        message = (
            f"**SELL SIGNAL**\n"
            f"```\n"
            f"Symbol   : {symbol}\n"
            f"Price    : {price:,.0f}\n"
            f"Quantity : {quantity:,}\n"
            f"Value    : {value:,.0f}\n"
            f"RSI      : {rsi:.1f}\n"
            f"PnL      : {emoji}{pnl_pct:.1f}%\n"
            f"Reason   : {reason}\n"
            f"```"
        )
        # Red for loss, Orange for stop loss, Blue for profit taking
        if "stop_loss" in reason:
            color = 0xE74C3C  # Red
        elif pnl_pct < 0:
            color = 0xE67E22  # Orange
        else:
            color = 0x3498DB  # Blue

        return await self.send(message, color=color)

    async def notify_order_submitted(
        self,
        symbol: str,
        side: str,
        price: Decimal,
        quantity: int,
    ) -> bool:
        """Notify order submitted"""
        value = price * quantity
        emoji = "BUY" if side.lower() == "buy" else "SELL"
        message = (
            f"**ORDER SUBMITTED**\n"
            f"```\n"
            f"Action   : {emoji}\n"
            f"Symbol   : {symbol}\n"
            f"Price    : {price:,.0f}\n"
            f"Quantity : {quantity:,}\n"
            f"Value    : {value:,.0f}\n"
            f"```"
        )
        color = 0x2ECC71 if side.lower() == "buy" else 0xE74C3C
        return await self.send(message, color=color)

    async def notify_order_filled(
        self,
        symbol: str,
        side: str,
        price: Decimal,
        quantity: int,
        pnl: Decimal | None = None,
    ) -> bool:
        """Notify order filled"""
        value = price * quantity
        emoji = "BUY" if side.lower() == "buy" else "SELL"
        pnl_str = f"\nPnL      : {pnl:+,.0f}" if pnl is not None else ""
        message = (
            f"**ORDER FILLED**\n"
            f"```\n"
            f"Action   : {emoji}\n"
            f"Symbol   : {symbol}\n"
            f"Price    : {price:,.0f}\n"
            f"Quantity : {quantity:,}\n"
            f"Value    : {value:,.0f}{pnl_str}\n"
            f"```"
        )
        color = 0x2ECC71 if side.lower() == "buy" else 0xE74C3C
        return await self.send(message, color=color)

    async def notify_error(self, error: str, context: str = "") -> bool:
        """Notify error"""
        message = (
            f"**ERROR**\n"
            f"```\n"
            f"Context: {context}\n"
            f"Error  : {error}\n"
            f"```"
        )
        return await self.send(message, color=0xE74C3C)  # Red

    async def notify_startup(self, strategies: list[str], paper_trading: bool) -> bool:
        """Notify bot startup"""
        mode = "PAPER" if paper_trading else "REAL"
        strategy_list = "\n".join(f"  - {s}" for s in strategies)
        message = (
            f"**BOT STARTED**\n"
            f"```\n"
            f"Mode       : {mode}\n"
            f"Strategies :\n{strategy_list}\n"
            f"```"
        )
        return await self.send(message, color=0x9B59B6)  # Purple

    async def notify_shutdown(self) -> bool:
        """Notify bot shutdown"""
        message = "**BOT STOPPED**"
        return await self.send(message, color=COLOR_GRAY)

    # ==================== 1. Trade Execution Notifications ====================

    async def notify_buy_executed(
        self,
        symbol: str,
        price: Decimal,
        quantity: int,
        rsi: float,
        stage: int,
        total_stages: int,
        market: str = "USD",
        submitted: bool = False,
    ) -> bool:
        """Notify buy order submitted (submitted=True) or actually filled"""
        stage_text = f"{stage}차 매수" if stage > 0 else "매수"
        title = f"{stage_text} 주문 접수" if submitted else f"{stage_text} 체결"
        price_label = "예상가" if submitted else "체결가"
        price_fmt = f"${price:,.2f}" if market != "KRX" else f"{price:,.0f}원"

        amount_line = ""
        if not submitted:
            value = price * quantity
            value_fmt = f"${value:,.2f}" if market != "KRX" else f"{value:,.0f}원"
            amount_line = f"금액     : {value_fmt}\n"

        message = (
            f"**{daytime_tag()}[{symbol}] {title}**\n"
            f"```\n"
            f"{price_label}   : {price_fmt}\n"
            f"수량     : {quantity:,}주\n"
            f"{amount_line}"
            f"RSI      : {rsi:.1f}\n"
            f"단계     : {stage}/{total_stages}\n"
            f"```"
        )
        return await self.send(message, color=COLOR_GREEN)

    async def notify_sell_executed(
        self,
        symbol: str,
        price: Decimal,
        quantity: int,
        rsi: float,
        pnl: Decimal,
        pnl_pct: float,
        stage: int,
        total_stages: int,
        is_partial: bool = False,
        market: str = "USD",
        submitted: bool = False,
    ) -> bool:
        """Notify sell order submitted (submitted=True) or actually filled"""
        if is_partial:
            stage_text = f"{stage}차 부분 매도"
        else:
            stage_text = "전량 매도"
        title = f"{stage_text} 주문 접수" if submitted else f"{stage_text} 체결"
        price_label = "예상가" if submitted else "체결가"
        price_fmt = f"${price:,.2f}" if market != "KRX" else f"{price:,.0f}원"

        amount_line = ""
        pnl_line = ""
        if not submitted:
            value = price * quantity
            value_fmt = f"${value:,.2f}" if market != "KRX" else f"{value:,.0f}원"
            pnl_fmt = f"${pnl:+,.2f}" if market != "KRX" else f"{pnl:+,.0f}원"
            amount_line = f"금액     : {value_fmt}\n"
            pnl_line = f"수익     : {pnl_fmt} ({pnl_pct:+.1f}%)\n"

        message = (
            f"**{daytime_tag()}[{symbol}] {title}**\n"
            f"```\n"
            f"{price_label}   : {price_fmt}\n"
            f"수량     : {quantity:,}주\n"
            f"{amount_line}"
            f"RSI      : {rsi:.1f}\n"
            f"{pnl_line}"
            f"단계     : {stage}/{total_stages}\n"
            f"```"
        )
        color = COLOR_GREEN if pnl >= 0 else COLOR_ORANGE
        return await self.send(message, color=color)

    async def notify_stop_loss_executed(
        self,
        symbol: str,
        price: Decimal,
        quantity: int,
        pnl: Decimal,
        pnl_pct: float,
        market: str = "USD",
        submitted: bool = False,
    ) -> bool:
        """Notify stop loss submitted (submitted=True) or executed - HIGH PRIORITY"""
        title = "손절 주문 접수" if submitted else "손절 실행"
        price_label = "예상가" if submitted else "체결가"
        price_fmt = f"${price:,.2f}" if market != "KRX" else f"{price:,.0f}원"

        detail_lines = ""
        if not submitted:
            value = price * quantity
            value_fmt = f"${value:,.2f}" if market != "KRX" else f"{value:,.0f}원"
            pnl_fmt = f"${pnl:+,.2f}" if market != "KRX" else f"{pnl:+,.0f}원"
            detail_lines = (
                f"금액     : {value_fmt}\n"
                f"손실     : {pnl_fmt} ({pnl_pct:+.1f}%)\n"
            )

        message = (
            f"🚨 **{daytime_tag()}[{symbol}] {title}** 🚨\n"
            f"```\n"
            f"{price_label}   : {price_fmt}\n"
            f"수량     : {quantity:,}주\n"
            f"{detail_lines}"
            f"```"
        )
        return await self.send(message, color=COLOR_RED)

    # ==================== 2. Risk Alerts ====================

    async def notify_stop_loss_imminent(
        self,
        symbol: str,
        current_pnl_pct: float,
        stop_loss_pct: float,
        distance_pct: float,
    ) -> bool:
        """Notify stop loss is imminent"""
        message = (
            f"⚠️ **[{symbol}] 손절 임박**\n"
            f"```\n"
            f"현재 손익  : {current_pnl_pct:+.1f}%\n"
            f"손절 기준  : {stop_loss_pct:.1f}%\n"
            f"남은 거리  : {distance_pct:.1f}%\n"
            f"```"
        )
        return await self.send(message, color=COLOR_ORANGE)

    async def notify_portfolio_loss_threshold(
        self,
        total_pnl_pct: float,
        threshold_pct: float,
    ) -> bool:
        """Notify portfolio total loss reached threshold"""
        message = (
            f"🚨 **포트폴리오 손실 경고** 🚨\n"
            f"```\n"
            f"전체 손익  : {total_pnl_pct:+.1f}%\n"
            f"경고 기준  : {threshold_pct:.1f}%\n"
            f"```"
        )
        return await self.send(message, color=COLOR_RED)

    async def notify_position_concentration(
        self,
        symbol: str,
        current_ratio: float,
        limit_ratio: float,
    ) -> bool:
        """Notify position concentration exceeded"""
        message = (
            f"⚠️ **[{symbol}] 비중 초과**\n"
            f"```\n"
            f"현재 비중  : {current_ratio:.1f}%\n"
            f"설정 한도  : {limit_ratio:.1f}%\n"
            f"```"
        )
        return await self.send(message, color=COLOR_ORANGE)

    async def notify_consecutive_losses(
        self,
        loss_count: int,
        total_loss: Decimal,
        market: str = "USD",
    ) -> bool:
        """Notify consecutive losses"""
        loss_fmt = f"${total_loss:,.2f}" if market != "KRX" else f"{total_loss:,.0f}원"
        message = (
            f"⚠️ **연속 손실 경고**\n"
            f"```\n"
            f"연속 손실  : {loss_count}회\n"
            f"누적 손실  : {loss_fmt}\n"
            f"```"
        )
        return await self.send(message, color=COLOR_ORANGE)

    async def notify_low_cash_ratio(
        self,
        cash_ratio: float,
        min_ratio: float,
    ) -> bool:
        """Notify cash ratio too low"""
        message = (
            f"⚠️ **매수에 쓸 수 있는 돈이 계좌의 {min_ratio:.0f}% 아래입니다**\n"
            f"```\n"
            f"주문가능금액 : 계좌의 {cash_ratio:.1f}%\n"
            f"새 매수는 남은 돈만큼만 나갑니다.\n"
            f"```"
        )
        # Kept over a restart: until it recovers, it is the same news
        return await self.send_throttled(
            ("low_cash",), message, COLOR_YELLOW, window=timedelta(days=7),
        )

    # ==================== 3. System Alerts ====================

    async def notify_order_failed(
        self,
        symbol: str,
        side: str,
        reason: str,
        code: str | None = None,
        stop_loss: bool = False,
    ) -> bool:
        """Notify order failed - HIGH PRIORITY.

        The same failure (symbol, side, reason) is sent once and then held
        back for REPEAT_WINDOW — a rejected buy was re-sent every minute
        and so was its alert. Failed stop-losses repeat sooner.
        """
        action = "매수" if side.lower() == "buy" else "매도"
        message = (
            f"🚨 **{daytime_tag()}[주문 실패] {symbol} {action}**\n"
            f"```\n"
            f"사유: {reason}\n"
            f"```"
        )
        return await self.send_throttled(
            ("order_failed", symbol, side.lower(), failure_signature(reason, code)),
            message, COLOR_RED,
            window=STOP_LOSS_REPEAT_WINDOW if stop_loss else REPEAT_WINDOW,
        )

    def reset_order_failures(self, symbol: str, side: str) -> None:
        self.reset_throttle("order_failed", symbol, side.lower())

    async def notify_data_fetch_failed(
        self,
        symbol: str,
        error: str,
        retry_count: int = 0,
    ) -> bool:
        """Notify price data fetch failed"""
        retry_info = f"\n재시도: {retry_count}회" if retry_count > 0 else ""
        # The first line says what happened; a database error goes on for a
        # screen with the statement and its parameters
        what = (error.strip().splitlines() or ["알 수 없음"])[0][:200]
        message = (
            f"⚠️ **[시세 오류] {symbol}**\n"
            f"```\n"
            f"오류: {what}{retry_info}\n"
            f"```"
        )
        return await self.send_throttled(
            ("data_fetch", symbol, failure_signature(error)),
            message, COLOR_ORANGE,
        )

    async def notify_broker_outage(self, since: datetime, error: str) -> bool:
        """KIS answers nothing: one message for the whole outage."""
        what = (error.strip().splitlines() or [""])[0][:200]
        reason = f"마지막 오류: {what}\n" if what else ""
        return await self.send(
            f"🚨 **[시스템 오류] KIS 응답 없음**\n"
            f"```\n"
            f"시작: {since:%H:%M}\n{reason}"
            f"응답이 돌아올 때까지 손절을 포함한 모든 주문이 나가지 않습니다.\n"
            f"```",
            color=COLOR_RED,
        )

    async def notify_broker_recovered(self, since: datetime, now: datetime) -> bool:
        # Longer than this and the market was closed in between, when nothing
        # is asked: how long it was really down is not known
        minutes = max(int((now - since).total_seconds() // 60), 1)
        lasted = (
            f"{since:%H:%M}부터 약 {minutes}분 동안 응답이 없었습니다."
            if minutes < 180 else f"{since:%m-%d %H:%M}에 끊긴 응답이 돌아왔습니다."
        )
        return await self.send(
            f"✅ **[시스템] KIS 응답 복구**\n"
            f"```\n{lasted}\n```",
            color=COLOR_GREEN,
        )

    async def notify_data_delay(
        self,
        delay_minutes: int,
    ) -> bool:
        """Notify significant data delay"""
        message = (
            f"🚨 **[시스템 오류] 시세 업데이트 지연**\n"
            f"```\n"
            f"지연 시간: {delay_minutes}분\n"
            f"```"
        )
        return await self.send(message, color=COLOR_RED)

    async def notify_strategy_error(
        self,
        strategy_name: str,
        error: str,
    ) -> bool:
        """Notify strategy execution error"""
        message = (
            f"🚨 **[전략 오류] {strategy_name}**\n"
            f"```\n"
            f"오류: {error}\n"
            f"```"
        )
        # A strategy that fails does so again on the next tick, ten seconds
        # later: one alert per error, then a count
        return await self.send_throttled(
            ("strategy_error", strategy_name, str(error)[:120]),
            message, color=COLOR_RED,
        )

    async def notify_auth_expired(self) -> bool:
        """Notify API authentication expired - HIGH PRIORITY"""
        message = (
            "🚨 **[API 오류] 인증 토큰 만료**\n"
            "```\n"
            "API 재인증이 필요합니다.\n"
            "```"
        )
        return await self.send(message, color=COLOR_RED)

    async def notify_account_error(
        self,
        error: str,
    ) -> bool:
        """Notify account query failed"""
        message = (
            f"🚨 **[계좌 오류] 조회 실패**\n"
            f"```\n"
            f"오류: {error}\n"
            f"```"
        )
        return await self.send_throttled(
            ("account_error", failure_signature(error)),
            message, COLOR_RED, window=ACCOUNT_ERROR_REPEAT_WINDOW,
        )

    async def notify_scheduler_stopped(
        self,
        last_run: datetime | None = None,
    ) -> bool:
        """Notify scheduler not working"""
        last_run_str = f"{last_run:%Y-%m-%d %H:%M:%S}" if last_run else "알 수 없음"
        message = (
            f"🚨 **[시스템 오류] 스케줄러 중단**\n"
            f"```\n"
            f"마지막 실행: {last_run_str}\n"
            f"```"
        )
        return await self.send(message, color=COLOR_RED)

    async def notify_system_recovered(
        self,
        issue: str,
    ) -> bool:
        """Notify system recovered from error"""
        message = (
            f"✅ **[시스템 복구] {issue}**\n"
            f"```\n"
            f"정상 작동 중\n"
            f"```"
        )
        return await self.send(message, color=COLOR_GREEN)
