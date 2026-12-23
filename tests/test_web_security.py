"""What the dashboard does about requests it should not act on: another
site's, an unknown account's, text meant to run as script."""

import asyncio
import json
import re

import pytest
from fastapi.testclient import TestClient
from starlette.websockets import WebSocketDisconnect

from src.data.storage import Storage
from src.web import app as web_app
from src.web import security
from src.web.app import DashboardState

OWNER = {"x-auth-request-email": "owner@example.com"}
RSI = "src.strategy.builtin.rsi_mean_reversion.RSIMeanReversionStrategy"


@pytest.fixture
def site(tmp_path, monkeypatch):
    """The app behind its login gate (no bypass), one strategy, one symbol."""
    db_url = f"sqlite+aiosqlite:///{tmp_path / 'sec.db'}"

    async def seed():
        storage = Storage(db_url)
        await storage.initialize()
        await storage.create_strategy_config(
            name="rsi", class_path=RSI, market="nasdaq", params={},
            symbols=[{"symbol": "AAPL", "market": "nasdaq", "max_weight": 10.0}],
        )
        await storage.create_strategy_config(
            name="other", class_path=RSI, market="nasdaq", params={},
            symbols=[{"symbol": "MSFT", "market": "nasdaq", "max_weight": 10.0}],
        )
        await storage.close()

    asyncio.run(seed())
    state = DashboardState()
    state.db_url = db_url
    monkeypatch.setattr(web_app, "MOCK_MODE", False)
    monkeypatch.setattr(web_app, "dashboard_state", state)
    monkeypatch.setattr(web_app, "_fills_cache", {})
    for name in ("AUTH_ALLOWED_EMAILS", "AUTH_PROXY_SECRET"):
        monkeypatch.delenv(name, raising=False)
    return TestClient(web_app.create_app()), db_url


# ---------- who is asking ----------


def test_no_gate_header_no_entry(site):
    client, _ = site
    assert client.get("/api/status").status_code == 401
    assert client.get("/", follow_redirects=False).status_code == 302
    assert client.get("/api/status", headers=OWNER).status_code == 200


def test_allow_list_refuses_other_accounts(site, monkeypatch):
    client, _ = site
    monkeypatch.setenv("AUTH_ALLOWED_EMAILS", "Owner@Example.com, second@example.com")

    assert client.get("/api/status", headers=OWNER).status_code == 200
    assert client.get(
        "/api/status", headers={"x-auth-request-email": "someone@else.com"},
    ).status_code == 401


def test_proxy_secret_stops_a_header_written_by_hand(site, monkeypatch):
    """Anything that reaches the pod without passing the gate can write the
    e-mail header itself; it cannot know the gate's secret."""
    client, _ = site
    monkeypatch.setenv("AUTH_PROXY_SECRET", "s3cret-value")

    assert client.get("/api/status", headers=OWNER).status_code == 401
    assert client.get(
        "/api/status", headers={**OWNER, "x-auth-proxy-secret": "wrong"},
    ).status_code == 401
    assert client.get(
        "/api/status", headers={**OWNER, "x-auth-proxy-secret": "s3cret-value"},
    ).status_code == 200


@pytest.mark.parametrize("env, allowed", [
    ({"DASHBOARD_NO_AUTH": "1"}, True),
    ({"DASHBOARD_NO_AUTH": "1", "TRADING_MODE": "paper"}, True),
    ({"DASHBOARD_NO_AUTH": "1", "TRADING_MODE": "live"}, False),
    ({"DASHBOARD_NO_AUTH": "1", "TRADING_MODE": "LIVE"}, False),
    ({"DASHBOARD_NO_AUTH": "1", "TRADING_MODE": "live", "DASHBOARD_NO_AUTH_LIVE": "1"}, True),
    ({"DASHBOARD_NO_AUTH": "0", "TRADING_MODE": "paper"}, False),
    ({}, False),
])
def test_login_bypass_needs_a_second_switch_on_a_live_account(monkeypatch, env, allowed):
    for name in ("DASHBOARD_NO_AUTH", "TRADING_MODE", "DASHBOARD_NO_AUTH_LIVE"):
        monkeypatch.delenv(name, raising=False)
    for name, value in env.items():
        monkeypatch.setenv(name, value)

    assert security.auth_bypass_allowed() is allowed


# ---------- requests another site made the browser send ----------


CROSS = {**OWNER, "origin": "https://evil.example", "sec-fetch-site": "cross-site"}


def test_cross_site_state_changes_are_refused(site):
    """The login cookie lives at the gate, so these arrive signed in.
    Pausing trading or deleting a symbol took one hidden form elsewhere."""
    client, _ = site
    assert client.post("/api/trading/pause", headers=CROSS).status_code == 403
    assert client.delete("/api/symbols/1?symbol=AAPL", headers=CROSS).status_code == 403
    assert client.post(
        "/api/principal", headers=CROSS, json={"principal_usd": 5},
    ).status_code == 403
    # only the Origin header, as older browsers send it
    assert client.post(
        "/api/trading/pause", headers={**OWNER, "origin": "https://evil.example"},
    ).status_code == 403
    assert client.post(
        "/api/trading/pause", headers={**OWNER, "origin": "null"},
    ).status_code == 403


def test_the_dashboards_own_requests_pass(site):
    client, _ = site
    same = {**OWNER, "origin": "http://testserver", "sec-fetch-site": "same-origin"}
    assert client.post("/api/trading/pause", headers=same).status_code == 200
    assert client.post("/api/trading/resume", headers=same).status_code == 200
    # behind the gate the browser's origin is the public host
    proxied = {**OWNER, "origin": "https://berich.example.com", "x-forwarded-host": "berich.example.com"}
    assert client.post("/api/trading/resume", headers=proxied).status_code == 200
    # a script with no browser behind it has no Origin and no cookie to ride on
    assert client.post("/api/trading/resume", headers=OWNER).status_code == 200


def test_reading_is_not_affected_by_the_origin(site):
    client, _ = site
    assert client.get("/api/status", headers=CROSS).status_code == 200


def test_live_socket_refuses_other_sites(site):
    client, _ = site
    with client.websocket_connect("/ws", headers={**OWNER, "origin": "http://testserver"}) as ws:
        assert json.loads(ws.receive_text())["type"] == "init"
    with pytest.raises(WebSocketDisconnect):
        with client.websocket_connect("/ws", headers={**OWNER, "origin": "https://evil.example"}) as ws:
            ws.receive_text()
    with pytest.raises(WebSocketDisconnect):
        with client.websocket_connect("/ws") as ws:
            ws.receive_text()


# ---------- what the browser is told ----------


def test_every_response_carries_the_protective_headers(site):
    client, _ = site
    for path in ("/", "/api/status", "/static/style.css", "/healthz"):
        headers = client.get(path, headers=OWNER).headers
        assert headers["x-content-type-options"] == "nosniff", path
        assert headers["x-frame-options"] == "DENY", path
        assert headers["referrer-policy"] == "same-origin", path
        csp = headers["content-security-policy"]
        assert "frame-ancestors 'none'" in csp and "base-uri 'self'" in csp, path
        assert "connect-src 'self';" in csp or csp.endswith("connect-src 'self'"), path
        assert "ws:" not in csp, path


def test_account_data_is_not_left_in_shared_caches(site):
    client, _ = site
    assert client.get("/api/status", headers=OWNER).headers["cache-control"] == "private, no-store"
    assert client.get("/", headers=OWNER).headers["cache-control"] == "private, no-cache"
    assert "public" in client.get("/static/style.css").headers["cache-control"]


def test_hsts_only_over_https(site):
    client, _ = site
    assert "strict-transport-security" not in client.get("/healthz").headers
    assert "max-age=" in client.get(
        "/healthz", headers={"x-forwarded-proto": "https"},
    ).headers["strict-transport-security"]


def test_signing_out_clears_what_the_browser_kept(site):
    client, _ = site
    resp = client.get("/logout", follow_redirects=False)
    assert resp.status_code == 302
    assert '"cache"' in resp.headers["clear-site-data"]


# ---------- text that must not become script ----------


@pytest.mark.parametrize("symbols", [
    [{"symbol": "A');alert(1);//", "market": "nasdaq"}],
    [{"symbol": "<img src=x onerror=alert(1)>"}],
    [{"symbol": "NVDA", "market": "moon"}],
    [{"symbol": "NVDA", "max_weight": -5}],
    [{"symbol": "NVDA", "max_weight": "10"}],
    [{"symbol": "NVDA"}, {"symbol": "nvda"}],
    [{"symbol": "MSFT"}],                       # already in the other strategy
    [{"no_symbol": 1}],
    [42],
])
def test_a_strategys_symbol_list_is_checked(site, symbols):
    """It used to be stored as sent: a ticker with a quote in it ran as
    script on the Symbols page."""
    client, _ = site
    resp = client.put("/api/strategies/rsi", headers=OWNER, json={"symbols": symbols})
    assert resp.status_code == 400, resp.text

    created = client.post("/api/strategies", headers=OWNER, json={
        "name": "fresh", "class_path": RSI, "market": "nasdaq", "params": {},
        "symbols": symbols,
    })
    assert created.status_code == 400, created.text


def test_a_good_symbol_list_is_normalised(site):
    client, _ = site
    resp = client.put("/api/strategies/rsi", headers=OWNER, json={"symbols": [
        {"symbol": " aapl ", "market": "NASDAQ", "max_weight": 12, "enabled": 0,
         "sector": "  Tech <b>&</b> more ", "junk": {"x": 1}},
        "nvda",
    ]})

    assert resp.status_code == 200, resp.text
    assert resp.json()["strategy"]["symbols"] == [
        {"symbol": "AAPL", "market": "nasdaq", "max_weight": 12.0, "enabled": False,
         "sector": "Tech b&/b more"},
        {"symbol": "NVDA"},
    ]


def test_labels_lose_what_a_tag_is_made_of_and_keep_the_rest():
    assert security.clean_label("<img src=x onerror=alert(1)>") == "img src=x onerror=alert(1)"
    assert security.clean_label("Procter & Gamble") == "Procter & Gamble"
    assert security.clean_label("McDonald's\n\tCorp") == "McDonald's Corp"
    assert len(security.clean_label("x" * 100)) == 40
    assert security.clean_label(None) == ""


def test_inline_handlers_take_stored_text_as_data(site):
    """Rows written before the checks existed (or by hand) must not be able
    to break out of the page's inline scripts either."""
    client, db_url = site

    async def plant():
        storage = Storage(db_url)
        await storage.initialize()
        await storage.update_strategy_config("rsi", symbols=[
            {"symbol": "A');alert(1);//", "market": "nasdaq", "max_weight": 10.0},
        ])
        await storage.close()

    asyncio.run(plant())
    page = client.get("/symbols", headers=OWNER).text

    handlers = re.findall(r'on[a-z]+="([^"]*alert[^"]*)"', page)
    assert handlers
    for handler in handlers:
        # the ticker arrives as one JSON string; its quote cannot end it
        assert "&#34;A&#39;);alert(1);//&#34;" in handler or "\\u0027" in handler, handler
        assert "'A&#39;)" not in handler


def test_legacy_settings_route_checks_its_params(site):
    client, _ = site
    bad = client.post("/api/settings", headers=OWNER, json={
        "strategy_name": "rsi", "params": {"rsi_period": -5},
    })
    assert bad.status_code == 400
    ok = client.post("/api/settings", headers=OWNER, json={
        "strategy_name": "rsi", "params": {"rsi_period": 10},
    })
    assert ok.status_code == 200


def test_urls_only_take_things_shaped_like_tickers(site):
    client, _ = site
    assert client.get("/api/symbol/AAPL/history", headers=OWNER).status_code == 200
    assert client.get("/api/symbol/brk.b", headers=OWNER).json()["symbol"] == "BRK.B"
    for path in ("/api/symbol/%3Cscript%3E/history", "/api/symbol/A'B/daily", "/symbol/a%20b"):
        assert client.get(path, headers=OWNER).status_code == 404, path


def test_debug_seeders_stay_off_on_a_live_account(site, monkeypatch):
    client, _ = site
    monkeypatch.setenv("DEBUG", "true")
    monkeypatch.setenv("TRADING_MODE", "live")

    assert client.post("/api/debug/seed-positions", headers=OWNER).status_code == 404
    assert web_app.dashboard_state.debug_freeze is False


# ---------- outside the web app ----------


def test_env_values_with_yaml_syntax_survive_the_config_loader(tmp_path, monkeypatch):
    from src.utils.config import Config

    (tmp_path / "settings.yaml").write_text(
        'database:\n  url: "${DATABASE_URL}"\nlogging:\n  level: "${LOG_LEVEL}"\n'
    )
    password = 'p"a\\ss #1: {x}'
    monkeypatch.setenv("DATABASE_URL", f"mysql+aiomysql://u:{password}@db/q")
    monkeypatch.delenv("LOG_LEVEL", raising=False)

    config = Config(config_dir=str(tmp_path))
    config.load()

    assert config.get("database.url") == f"mysql+aiomysql://u:{password}@db/q"
    assert config.get("logging.level", "INFO") == "INFO"


@pytest.mark.asyncio
async def test_discord_messages_cannot_ping_and_are_cut_to_fit():
    from src.utils.notifier import DiscordNotifier

    sent = {}

    class _Resp:
        status = 204

        async def __aenter__(self):
            return self

        async def __aexit__(self, *exc):
            return False

    class _Session:
        closed = False

        def post(self, url, json=None):
            sent.update(json)
            return _Resp()

    notifier = DiscordNotifier(webhook_url="https://discord.invalid/hook")
    notifier._session = _Session()

    assert await notifier.send("@everyone " + "x" * 5000)

    assert sent["allowed_mentions"] == {"parse": []}
    assert len(sent["embeds"][0]["description"]) <= 4096


def test_an_unencrypted_execution_notice_is_dropped():
    """The socket is plain ws://; KIS always encrypts these, so a clear one
    did not come from KIS — and it would be applied to a live order."""
    from src.broker.kis.websocket import ALL_EXECUTION_TR_IDS, KISWebSocket

    ws = KISWebSocket.__new__(KISWebSocket)
    ws._cipher = {}
    tr_id = sorted(ALL_EXECUTION_TR_IDS)[0]

    assert ws._parse_execution_frame(f"0|{tr_id}|1|" + "^".join(["x"] * 30)) is None
