"""Single-user access control: cookie signatures, bearer auth and the gate."""

from __future__ import annotations

import time

import pytest
from fastapi import FastAPI
from fastapi.responses import PlainTextResponse
from fastapi.testclient import TestClient

from app.auth import (
    COOKIE_NAME,
    AuthConfig,
    _Attempts,
    install_auth,
)
from scripts.serve import check_exposure, resolve_host, resolve_port

TOKEN = "test-token-abcdefghijklmnop"


def build_client(token: str | None = TOKEN, secure: bool = False) -> TestClient:
    app = FastAPI()

    @app.get("/")
    async def index() -> PlainTextResponse:
        return PlainTextResponse("shell")

    @app.get("/history")
    async def history() -> PlainTextResponse:
        return PlainTextResponse("data")

    install_auth(
        app,
        AuthConfig(token=token, session_ttl_seconds=3600, cookie_secure=secure),
    )
    return TestClient(app)


# --------------------------------------------------------------------- config
def test_cookie_round_trips_and_expires():
    config = AuthConfig(token=TOKEN, session_ttl_seconds=60)
    value = config.cookie_value(now=1_000)
    assert config.cookie_valid(value, now=1_030)
    assert not config.cookie_valid(value, now=1_061)


def test_a_forged_cookie_is_rejected():
    config = AuthConfig(token=TOKEN)
    good = config.cookie_value()
    body, _, signature = good.partition(".")
    # Flip the payload (later expiry) but keep the old signature.
    tampered = f"{body[:-2]}XY.{signature}"
    assert not config.cookie_valid(tampered)
    # Re-sign with a different key: still invalid.
    other = AuthConfig(token="a-different-token").cookie_value()
    assert not config.cookie_valid(other)


def test_rotating_the_token_invalidates_sessions():
    old = AuthConfig(token="old-token")
    cookie = old.cookie_value()
    assert AuthConfig(token="new-token").cookie_valid(cookie) is False


def test_bearer_parsing_is_strict():
    config = AuthConfig(token=TOKEN)
    assert config.token_matches("token-abcdefghijklmnop") is False
    assert config.token_matches(TOKEN) is True
    assert config.token_matches(None) is False
    assert config.bearer(f"Bearer {TOKEN}") == TOKEN
    assert config.bearer(f"bearer {TOKEN}") == TOKEN
    assert config.bearer(f"Basic {TOKEN}") is None
    assert config.bearer("Bearer ") is None


# ----------------------------------------------------------------------- gate
BROWSER = {
    "accept": "text/html,application/xhtml+xml,application/xml;q=0.9,*/*;q=0.8",
}


def test_requests_without_a_session_are_redirected_or_rejected():
    client = build_client()
    # A browser navigation is sent to the sign-in page.
    page = client.get("/", headers=BROWSER, follow_redirects=False)
    assert page.status_code == 302
    assert page.headers["location"] == "/login"

    # A programmatic caller (including fetch, which sends */*) gets JSON.
    api = client.get("/history", headers={"accept": "application/json"}, follow_redirects=False)
    assert api.status_code == 401
    assert api.json()["error"]["code"] == "unauthorized"
    assert api.headers["www-authenticate"].startswith("Bearer")

    wildcard = client.get("/history", headers={"accept": "*/*"}, follow_redirects=False)
    assert wildcard.status_code == 401
    assert wildcard.json()["error"]["code"] == "unauthorized"


def test_health_and_login_stay_public():
    client = build_client()
    assert client.get("/login").status_code == 200
    assert "Access token" in client.get("/login").text
    assert client.get("/", headers=BROWSER, follow_redirects=False).status_code == 302


def test_login_sets_an_httponly_cookie_then_grants_access():
    client = build_client()
    bad = client.post("/login", json={"token": "wrong"})
    assert bad.status_code == 401
    assert bad.json()["detail"]["code"] == "invalid_token"

    ok = client.post("/login", json={"token": TOKEN})
    assert ok.status_code == 200
    cookie = ok.cookies.get(COOKIE_NAME)
    assert cookie
    set_cookie = ok.headers["set-cookie"].lower()
    assert "httponly" in set_cookie
    assert "samesite=lax" in set_cookie

    client.cookies.set(COOKIE_NAME, cookie)
    assert client.get("/history").text == "data"
    assert client.get("/").text == "shell"


def test_form_login_works_for_a_browser_without_javascript():
    client = build_client()
    response = client.post("/login", data={"token": TOKEN})
    assert response.status_code == 200
    assert response.cookies.get(COOKIE_NAME)


def test_bearer_token_grants_access_without_a_cookie():
    client = build_client()
    authed = client.get("/history", headers={"authorization": f"Bearer {TOKEN}"})
    assert authed.status_code == 200
    wrong = client.get("/history", headers={"authorization": "Bearer nope"})
    assert wrong.status_code == 401


def test_logout_clears_the_cookie():
    client = build_client()
    client.cookies.set(COOKIE_NAME, AuthConfig(token=TOKEN).cookie_value())
    response = client.get("/logout", follow_redirects=False)
    assert response.status_code == 302
    client.cookies.clear()
    assert client.get("/history", headers={"accept": "application/json"}).status_code == 401


def test_an_unset_token_leaves_a_local_process_open():
    client = build_client(token=None)
    assert client.get("/").text == "shell"
    # But there is nothing to sign in with, and the endpoint says so.
    assert client.post("/login", json={"token": ""}).status_code == 503


def test_repeated_failures_are_throttled():
    client = build_client()
    for _ in range(8):
        assert client.post("/login", json={"token": "wrong"}).status_code == 401
    blocked = client.post("/login", json={"token": "wrong"})
    assert blocked.status_code == 429
    assert blocked.json()["detail"]["code"] == "too_many_attempts"
    # Even the correct token is refused while the window is open.
    assert client.post("/login", json={"token": TOKEN}).status_code == 429


def test_attempt_window_prunes():
    attempts = _Attempts()
    attempts.fail("1.2.3.4", now=100.0)
    assert attempts.blocked("1.2.3.4", now=110.0) is False
    assert attempts.blocked("1.2.3.4", now=100.0 + 301) is False
    assert attempts.hits == {}


# ------------------------------------------------------------------ deployment
def test_exposure_guard_refuses_a_public_bind(monkeypatch):
    monkeypatch.delenv("TRADEVIEW_ACCESS_TOKEN", raising=False)
    check_exposure("127.0.0.1")
    check_exposure("localhost")
    with pytest.raises(SystemExit) as exc:
        check_exposure("0.0.0.0")
    assert "TRADEVIEW_ACCESS_TOKEN" in str(exc.value)

    monkeypatch.setenv("TRADEVIEW_ACCESS_TOKEN", "x" * 40)
    check_exposure("0.0.0.0")


def test_port_and_host_resolution(monkeypatch):
    monkeypatch.delenv("PORT", raising=False)
    assert resolve_port() == 8000
    monkeypatch.setenv("PORT", "8080")
    assert resolve_port() == 8080
    monkeypatch.setenv("PORT", "nope")
    with pytest.raises(SystemExit):
        resolve_port()
    monkeypatch.setenv("PORT", "99999")
    with pytest.raises(SystemExit):
        resolve_port()
    monkeypatch.delenv("HOST", raising=False)
    assert resolve_host() == "127.0.0.1"


def test_session_ttl_defaults_to_two_weeks():
    from app.config import Settings

    settings = Settings(_env_file=None)
    assert settings.session_ttl_hours == 336
    assert settings.access_token is None
    # Blank strings become None so an empty env var cannot mean "open".
    assert Settings(_env_file=None, access_token="   ").access_token is None


def test_cookie_expiry_matches_configured_ttl():
    config = AuthConfig(token=TOKEN, session_ttl_seconds=90)
    now = time.time()
    assert config.cookie_valid(config.cookie_value(now), now=now + 80)
    assert not config.cookie_valid(config.cookie_value(now), now=now + 95)


def test_a_script_bearer_token_grants_access_but_cannot_sign_in():
    """A separate MCP token works on the API without becoming the login secret."""
    app = FastAPI()

    @app.get("/history")
    async def history() -> PlainTextResponse:
        return PlainTextResponse("data")

    install_auth(
        app,
        AuthConfig(token=TOKEN, bearer_tokens=("script-token",), cookie_secure=False),
    )
    client = TestClient(app)
    assert client.get("/history", headers={"authorization": "Bearer script-token"}).status_code == 200
    assert client.get("/history", headers={"authorization": f"Bearer {TOKEN}"}).status_code == 200
    assert client.get("/history", headers={"authorization": "Bearer nope"}).status_code == 401
    # The script token is not a login credential.
    assert client.post("/login", json={"token": "script-token"}).status_code == 401
