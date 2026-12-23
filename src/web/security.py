"""Request checks and response headers shared by every dashboard route.

Login itself happens in front of the app (the Google gate). What is here is
what the app can still get wrong behind it: acting on a request another site
made the owner's browser send, trusting a header anyone inside the cluster
can write, storing text that later runs as script, and answering without the
headers that tell a browser to be careful.
"""

from __future__ import annotations

import hmac
import os
import re
from typing import Any, Mapping
from urllib.parse import urlsplit

SAFE_METHODS = frozenset({"GET", "HEAD", "OPTIONS"})

AUTH_EMAIL_HEADER = "x-auth-request-email"
PROXY_SECRET_HEADER = "x-auth-proxy-secret"


def _csv(value: str | None) -> frozenset[str]:
    return frozenset(
        part.strip().lower() for part in (value or "").split(",") if part.strip()
    )


def allowed_emails() -> frozenset[str]:
    """Accounts the app itself accepts (AUTH_ALLOWED_EMAILS, comma separated).
    Empty means "whoever the gate let through", as before."""
    return _csv(os.getenv("AUTH_ALLOWED_EMAILS"))


def proxy_secret() -> str:
    """A value only the gate knows (AUTH_PROXY_SECRET). When set, a request
    must carry it in x-auth-proxy-secret: the e-mail header alone can be
    written by anything that reaches the pod without passing the gate."""
    return os.getenv("AUTH_PROXY_SECRET", "")


def gate_passed(headers: Mapping[str, str]) -> str | None:
    """The signed-in e-mail if the request came through the login gate and
    is acceptable, else None."""
    email = (headers.get(AUTH_EMAIL_HEADER) or "").strip().lower()
    if not email:
        return None
    allowed = allowed_emails()
    if allowed and email not in allowed:
        return None
    secret = proxy_secret()
    if secret and not hmac.compare_digest(
        (headers.get(PROXY_SECRET_HEADER) or "").encode(), secret.encode(),
    ):
        return None
    return email


def auth_bypass_allowed() -> bool:
    """Whether DASHBOARD_NO_AUTH=1 is honoured.

    It is meant for local paper runs. With live trading the dashboard moves
    real money, so the bypass needs a second, explicit switch.
    """
    if os.getenv("DASHBOARD_NO_AUTH") != "1":
        return False
    live = os.getenv("TRADING_MODE", "paper").strip().lower() == "live"
    return not live or os.getenv("DASHBOARD_NO_AUTH_LIVE") == "1"


def _hosts(headers: Mapping[str, str]) -> set[str]:
    hosts = set()
    for name in ("host", "x-forwarded-host"):
        for part in (headers.get(name) or "").split(","):
            if part.strip():
                hosts.add(part.strip().lower())
    return hosts


def is_cross_site(headers: Mapping[str, str]) -> bool:
    """True when a browser reports that another site made this request.

    The login cookie lives at the gate, so a page on any other site can make
    the owner's browser send a request that arrives here fully signed in.
    Browsers label such requests: Sec-Fetch-Site, and Origin on anything
    that is not a plain navigation. A request with neither label is not
    from a browser page (curl, a script) and has no cookie to ride on.
    """
    site = (headers.get("sec-fetch-site") or "").strip().lower()
    if site in ("same-origin", "none"):
        return False
    if site == "cross-site":
        return True
    origin = (headers.get("origin") or "").strip().lower()
    if not origin:
        return False
    if origin == "null":
        return True
    return urlsplit(origin).netloc not in _hosts(headers)


# What a tag is made of, and control characters. Quotes and "&" stay:
# "Procter & Gamble" and "McDonald's" are names.
_TAG_CHARS = re.compile(r"[<>]")
_CONTROL_CHARS = re.compile(r"[\x00-\x1f\x7f]")


def clean_label(value: Any, limit: int = 40) -> str:
    """A short free-text label (sector, display name) made safe to store.

    The pages escape what they print, but these labels travel far — into
    attributes, inline handlers and scripts that build HTML — and one
    missed escape used to be enough. Without angle brackets a missed escape
    in HTML shows odd text instead of running it.
    """
    text = _CONTROL_CHARS.sub(" ", str(value or ""))
    text = _TAG_CHARS.sub("", text)
    return " ".join(text.split())[:limit]


def security_headers(*, https: bool) -> dict[str, str]:
    """Headers for every response (the CSP is set separately)."""
    headers = {
        "X-Content-Type-Options": "nosniff",
        "X-Frame-Options": "DENY",
        "Referrer-Policy": "same-origin",
        "Cross-Origin-Opener-Policy": "same-origin",
        "Cross-Origin-Resource-Policy": "same-origin",
        "Permissions-Policy": (
            "accelerometer=(), camera=(), geolocation=(), gyroscope=(), "
            "magnetometer=(), microphone=(), payment=(), usb=()"
        ),
    }
    if https:
        headers["Strict-Transport-Security"] = "max-age=31536000; includeSubDomains"
    return headers
