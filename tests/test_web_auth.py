"""Login is done by the Google gate (oauth2-proxy) in front of the app.

Requests that passed it carry X-Auth-Request-Email; anything else is unauthenticated.
"""

from fastapi.testclient import TestClient

from src.web import app as web_app

EMAIL = {"X-Auth-Request-Email": "me@example.com"}


def _client() -> TestClient:
    return TestClient(web_app.create_app(), follow_redirects=False)


def test_without_gate_header_pages_and_api_are_refused():
    client = _client()

    assert client.get("/").headers["location"] == "/login"
    assert client.get("/login").status_code == 401
    assert client.get("/api/status").status_code == 401


def test_with_gate_header_api_is_served():
    assert _client().get("/api/status", headers=EMAIL).status_code == 200


def test_empty_gate_header_is_refused():
    assert _client().get("/api/status", headers={"X-Auth-Request-Email": ""}).status_code == 401


def test_logout_signs_out_of_the_gate():
    response = _client().get("/logout", headers=EMAIL)

    assert response.status_code == 302
    assert response.headers["location"] == "/oauth2/sign_out?rd=/"


def test_password_login_is_gone():
    assert _client().post("/login", data={"username": "admin", "password": "x"}).status_code == 405


def test_healthz_needs_no_login():
    assert _client().get("/healthz").status_code == 200


def test_the_page_behind_a_missing_sign_in_offers_the_way_back():
    """It used to be one bare line of text with nothing to press."""
    resp = _client().get("/login")
    assert resp.status_code == 401
    assert resp.headers["content-type"].startswith("text/html")
    assert 'href="/oauth2/start?rd=/"' in resp.text
