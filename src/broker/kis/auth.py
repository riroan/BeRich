import asyncio
import weakref

import aiohttp
from datetime import datetime, timedelta
import logging

logger = logging.getLogger(__name__)

# The socket key is asked for again after this long. KIS documents a day; a
# key kept for the life of the process would then be refused on the first
# reconnect after that, and every one following it.
WEBSOCKET_KEY_TTL = timedelta(hours=6)

# KIS issues one access token a minute
TOKEN_MIN_AGE = timedelta(seconds=60)


class KISAuth:
    """KIS API Authentication Manager"""

    def __init__(
        self,
        app_key: str,
        app_secret: str,
        account_no: str,
        base_url: str,
    ):
        self.app_key = app_key
        self.app_secret = app_secret
        self.account_no = account_no
        self.base_url = base_url

        self._access_token: str | None = None
        self._token_expires_at: datetime | None = None
        self._websocket_key: str | None = None
        self._websocket_key_at: datetime | None = None
        # KIS gives out one token a minute: two tasks that both find it
        # expired must not both ask, the second would be refused
        # One for each event loop: the bot and the web server share this
        # object from two threads, and a lock belongs to the loop it was
        # first waited on in
        self._login_locks: weakref.WeakKeyDictionary[
            asyncio.AbstractEventLoop, asyncio.Lock
        ] = weakref.WeakKeyDictionary()
        self._login_at: datetime | None = None

    def _login_lock(self) -> asyncio.Lock:
        return self._login_locks.setdefault(asyncio.get_running_loop(), asyncio.Lock())

    @property
    def access_token(self) -> str | None:
        return self._access_token

    @property
    def is_authenticated(self) -> bool:
        """Check if currently authenticated"""
        if not self._access_token:
            return False
        if self._token_expires_at is None or datetime.now() >= self._token_expires_at:
            return False
        return True

    async def authenticate(self, session: aiohttp.ClientSession) -> None:
        """Get OAuth access token"""
        endpoint = "/oauth2/tokenP"

        body = {
            "grant_type": "client_credentials",
            "appkey": self.app_key,
            "appsecret": self.app_secret,
        }

        async with session.post(f"{self.base_url}{endpoint}", json=body) as resp:
            if resp.status != 200:
                text = await resp.text()
                raise Exception(f"Authentication failed: {text}")

            data = await resp.json()
            self._access_token = data["access_token"]
            self._login_at = datetime.now()
            expires_in = int(data.get("expires_in", 86400))
            self._token_expires_at = datetime.now() + timedelta(seconds=expires_in - 60)

            logger.info("KIS authentication successful")

    def forget_websocket_key(self) -> None:
        """Ask for a new one next time: the server turned this one down."""
        self._websocket_key = None

    async def get_websocket_key(self, session: aiohttp.ClientSession) -> str:
        """Get WebSocket approval key"""
        if (
            self._websocket_key
            and self._websocket_key_at is not None
            and datetime.now() - self._websocket_key_at < WEBSOCKET_KEY_TTL
        ):
            return self._websocket_key

        endpoint = "/oauth2/Approval"

        body = {
            "grant_type": "client_credentials",
            "appkey": self.app_key,
            "secretkey": self.app_secret,
        }

        async with session.post(f"{self.base_url}{endpoint}", json=body) as resp:
            if resp.status != 200:
                text = await resp.text()
                raise Exception(f"WebSocket key request failed: {text}")

            data = await resp.json()
            self._websocket_key = data["approval_key"]
            self._websocket_key_at = datetime.now()
            return self._websocket_key

    async def ensure_authenticated(self, session: aiohttp.ClientSession) -> None:
        """Ensure valid authentication, refresh if needed"""
        if self.is_authenticated:
            return
        async with self._login_lock():
            if not self.is_authenticated:
                await self.authenticate(session)

    async def renew(
        self, session: aiohttp.ClientSession, refused: str | None,
    ) -> None:
        """Replace a token KIS turned down, unless another task already has,
        or the last login is less than a minute old (KIS would refuse)."""
        async with self._login_lock():
            if self._access_token is not None and self._access_token != refused:
                return
            if (
                self._access_token is not None and self._login_at is not None
                and datetime.now() - self._login_at < TOKEN_MIN_AGE
            ):
                return
            self.invalidate()
            await self.authenticate(session)

    def invalidate(self) -> None:
        """Force token invalidation (triggers re-auth on next call)"""
        self._access_token = None
        self._token_expires_at = None

    def get_headers(self, tr_id: str) -> dict:
        """Get API request headers"""
        return {
            "content-type": "application/json; charset=utf-8",
            "authorization": f"Bearer {self._access_token}",
            "appkey": self.app_key,
            "appsecret": self.app_secret,
            "tr_id": tr_id,
            "custtype": "P",
        }

    def get_hash_key(self, session: aiohttp.ClientSession, body: dict) -> str:
        """Get hash key for order requests (if needed)"""
        # KIS requires hash key for certain order requests
        # Implementation depends on specific requirements
        pass
