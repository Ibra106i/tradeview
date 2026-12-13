"""Profile sign-in: cookie signatures, registration, login, bearer and the gate."""

from __future__ import annotations

import base64
import json
import time

import pytest
from fastapi import FastAPI
from fastapi.responses import PlainTextResponse
from fastapi.testclient import TestClient

from app.accounts import AccountStore
from app.auth import COOKIE_NAME, AuthConfig, _Attempts, install_auth
from scripts.serve import check_exposure, resolve_host, resolve_port

TOKEN = "test-token-abcdefghijklmnop"
PASSWORD = "correct horse battery"
BROWSER = {
    "accept": "text/html,application/xhtml+xml,application/xml;q=0.9,*/*;q=0.8",
}


def build_app(tmp_path, *, token: str | None = TOKEN, api_profile: str = "ibrahim"):
    app = FastAPI()
    claimed: list[str] = []

    @app.get("/")
    async def index() -> PlainTextResponse:
        return PlainTextResponse("shell")

    @app.get("/history")
    async def history() -> PlainTextResponse:
        return PlainTextResponse("data")

    store = AccountStore(tmp_path / "accounts.db")
    install_auth(
        app,
        AuthConfig(
            token=token,
            session_ttl_seconds=3600,
            cookie_secure=False,
            api_profile=api_profile,
            accounts=store,
        ),
        on_claim=claimed.append,
    )
    return app, store, claimed


def register(client: TestClient, profile: str, username: str, password: str = PASSWORD):
    return client.post(
        "/register", json={"profile": profile, "username": username, "password": password}
    )


def sign_in(client: TestClient, profile: str, username: str, password: str = PASSWORD):
    return client.post(
        "/login", json={"profile": profile, "username": username, "password": password}
    )


def payload_of(cookie: str) -> dict:
    body, _, signature = cookie.partition(".")
    padded = body + "=" * (-len(body) % 4)
    return json.loads(base64.urlsafe_b64decode(padded))


def resign(payload: dict, signature: str) -> str:
    raw = json.dumps(payload, separators=(",", ":")).encode("utf-8")
    body = base64.urlsafe_b64encode(raw).decode("ascii").rstrip("=")
    return f"{body}.{signature}"


# --------------------------------------------------------------------- cookies
def test_cookie_round_trips_and_expires():
    config = AuthConfig(token=TOKEN, session_ttl_seconds=60)
    value = config.cookie_value("johnny", now=1_000)
    assert config.cookie_profile(value, now=1_030) == "johnny"
    assert config.cookie_profile(value, now=1_061) is None


def test_a_forged_cookie_is_rejected():
    config = AuthConfig(token=TOKEN)
    good = config.cookie_value("ibrahim")
    body, _, signature = good.partition(".")
    tampered = f"{body[:-2]}XY.{signature}"
    assert config.cookie_profile(tampered) is None
    # Re-sign with a different key: still invalid.
    other = AuthConfig(token="a-different-token").cookie_value("ibrahim")
    assert config.cookie_profile(other) is None


def test_a_session_cannot_be_edited_into_the_other_profile():
    config = AuthConfig(token=TOKEN, session_ttl_seconds=3600)
    cookie = config.cookie_value("ibrahim")
    payload = payload_of(cookie)
    signature = cookie.partition(".")[2]
    assert payload["p"] == "ibrahim"
    edited = resign({**payload, "p": "johnny"}, signature)
    assert config.cookie_profile(edited) is None


def test_an_unknown_profile_in_the_payload_is_rejected():
    config = AuthConfig(token=TOKEN)
    body = base64.urlsafe_b64encode(
        json.dumps({"p": "intruder", "exp": int(time.time()) + 60, "iat": 0}).encode()
    ).decode().rstrip("=")
    import hashlib
    import hmac

    signature = base64.urlsafe_b64encode(
        hmac.new(config.signing_key(), body.encode(), hashlib.sha256).digest()
    ).decode().rstrip("=")
    assert config.cookie_profile(f"{body}.{signature}") is None


def test_rotating_the_token_invalidates_sessions():
    cookie = AuthConfig(token="old-token").cookie_value("ibrahim")
    assert AuthConfig(token="new-token").cookie_profile(cookie) is None


def test_bearer_parsing_is_strict():
    config = AuthConfig(token=TOKEN)
    assert config.token_matches("token-abcdefghijklmnop") is False
    assert config.token_matches(TOKEN) is True
    assert config.token_matches(None) is False
    assert config.bearer(f"Bearer {TOKEN}") == TOKEN
    assert config.bearer(f"bearer {TOKEN}") == TOKEN
    assert config.bearer(f"Basic {TOKEN}") is None
    assert config.bearer("Bearer ") is None


# ------------------------------------------------------------------------ gate
def test_requests_without_a_session_are_redirected_or_rejected(tmp_path):
    client = TestClient(build_app(tmp_path)[0])
    page = client.get("/", headers=BROWSER, follow_redirects=False)
    assert page.status_code == 302
    assert page.headers["location"] == "/login"

    api = client.get("/history", headers={"accept": "application/json"}, follow_redirects=False)
    assert api.status_code == 401
    assert api.json()["error"]["code"] == "unauthorized"
    assert api.headers["www-authenticate"].startswith("Bearer")


def test_the_sign_in_page_lists_both_profiles(tmp_path):
    client = TestClient(build_app(tmp_path)[0])
    page = client.get("/login")
    assert page.status_code == 200
    assert "Choose your profile" in page.text
    assert "Ibrahim" in page.text and "Johnny" in page.text

    listed = client.get("/auth/profiles").json()["profiles"]
    assert [p["slug"] for p in listed] == ["ibrahim", "johnny"]
    assert all(p["claimed"] is False for p in listed)


# ------------------------------------------------------------------ registration
def test_claiming_a_profile_creates_the_login_and_seeds_it(tmp_path):
    client = TestClient(build_app(tmp_path)[0])
    response = register(client, "ibrahim", "ibrahim")
    assert response.status_code == 201
    body = response.json()
    assert body["profile"] == "ibrahim"
    assert body["redirect"] == "/#paper"

    cookie = response.cookies.get(COOKIE_NAME)
    assert cookie and payload_of(cookie)["p"] == "ibrahim"
    set_cookie = response.headers["set-cookie"].lower()
    assert "httponly" in set_cookie and "samesite=lax" in set_cookie

    # The new session is usable immediately.
    assert client.get("/").text == "shell"
    me = client.get("/auth/me").json()
    assert me["profile"] == "ibrahim"
    assert me["display"] == "Ibrahim"
    assert me["username"] == "ibrahim"


def test_the_seed_callback_runs_once_with_the_claimed_profile(tmp_path):
    app, _, claimed = build_app(tmp_path)
    client = TestClient(app)
    register(client, "johnny", "johnny")
    assert claimed == ["johnny"]


def test_a_profile_cannot_be_claimed_twice(tmp_path):
    client = TestClient(build_app(tmp_path)[0])
    assert register(client, "ibrahim", "ibrahim").status_code == 201
    again = register(client, "ibrahim", "someoneelse")
    assert again.status_code == 409
    assert again.json()["detail"]["code"] == "profile_claimed"
    # 409 is not a credential failure, so it does not throttle the client.
    assert sign_in(client, "ibrahim", "ibrahim").status_code == 200


def test_a_username_cannot_be_shared_between_profiles(tmp_path):
    client = TestClient(build_app(tmp_path)[0])
    register(client, "ibrahim", "ibrahim")
    taken = register(client, "johnny", "IBRAHIM")
    assert taken.status_code == 409
    assert taken.json()["detail"]["code"] == "username_taken"


def test_weak_passwords_and_bad_usernames_are_refused(tmp_path):
    client = TestClient(build_app(tmp_path)[0])
    assert register(client, "ibrahim", "ibrahim", "short").status_code == 400
    assert register(client, "ibrahim", "x", PASSWORD).status_code == 400
    assert register(client, "intruder", "intruder").status_code == 400
    assert client.get("/auth/profiles").json()["profiles"][0]["claimed"] is False


# ------------------------------------------------------------------------- login
def test_login_requires_the_username_registered_for_that_profile(tmp_path):
    client = TestClient(build_app(tmp_path)[0])
    register(client, "ibrahim", "ibrahim")
    register(client, "johnny", "johnny")
    client.cookies.clear()

    wrong = sign_in(client, "ibrahim", "johnny")
    assert wrong.status_code == 401
    assert wrong.json()["detail"]["code"] == "invalid_credentials"
    assert sign_in(client, "ibrahim", "ibrahim", "wrong password").status_code == 401
    assert sign_in(client, "johnny", "johnny").status_code == 200
    assert client.get("/auth/me").json()["profile"] == "johnny"


def test_a_cookie_for_an_unclaimed_profile_is_not_enough(tmp_path):
    app, store, _ = build_app(tmp_path)
    store.register("ibrahim", "ibrahim", PASSWORD)
    client = TestClient(app)
    cookie = app.state.auth_config.cookie_value("johnny")
    client.cookies.set(COOKIE_NAME, cookie)
    assert client.get("/history", headers={"accept": "application/json"}).status_code == 401


def test_bearer_access_acts_as_the_configured_api_profile(tmp_path):
    app, store, _ = build_app(tmp_path, api_profile="johnny")
    store.register("ibrahim", "ibrahim", PASSWORD)
    store.register("johnny", "johnny", PASSWORD)
    client = TestClient(app)
    headers = {"authorization": f"Bearer {TOKEN}"}
    assert client.get("/history", headers=headers).status_code == 200
    assert client.get("/auth/me", headers=headers).json()["profile"] == "johnny"
    assert client.get("/history", headers={"authorization": "Bearer nope"}).status_code == 401


def test_logout_clears_the_cookie(tmp_path):
    client = TestClient(build_app(tmp_path)[0])
    register(client, "ibrahim", "ibrahim")
    response = client.get("/logout", follow_redirects=False)
    assert response.status_code == 302
    client.cookies.clear()
    assert client.get("/history", headers={"accept": "application/json"}).status_code == 401


def test_repeated_failures_are_throttled(tmp_path):
    client = TestClient(build_app(tmp_path)[0])
    register(client, "ibrahim", "ibrahim")
    client.cookies.clear()
    for _ in range(8):
        assert sign_in(client, "ibrahim", "ibrahim", "wrong").status_code == 401
    blocked = sign_in(client, "ibrahim", "ibrahim", "wrong")
    assert blocked.status_code == 429
    assert blocked.json()["detail"]["code"] == "too_many_attempts"
    assert sign_in(client, "ibrahim", "ibrahim").status_code == 429


def test_attempt_window_prunes():
    attempts = _Attempts()
    attempts.fail("1.2.3.4", now=100.0)
    assert attempts.blocked("1.2.3.4", now=110.0) is False
    assert attempts.blocked("1.2.3.4", now=100.0 + 301) is False
    assert attempts.hits == {}


def test_an_unset_token_leaves_a_local_process_open(tmp_path):
    app, store, _ = build_app(tmp_path, token=None)
    client = TestClient(app)
    assert client.get("/").text == "shell"
    # Nothing can be claimed or entered until a token is configured.
    assert register(client, "ibrahim", "ibrahim").status_code == 503
    assert sign_in(client, "ibrahim", "ibrahim").status_code == 503
    # With no token there is no session, so /auth/me falls back to the API profile.
    store.register("ibrahim", "ibrahim", PASSWORD)
    assert client.get("/auth/me").json()["profile"] == "ibrahim"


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
    assert settings.api_profile == "ibrahim"
    # Blank strings become None so an empty env var cannot mean "open".
    assert Settings(_env_file=None, access_token="   ").access_token is None


def test_cookie_expiry_matches_configured_ttl():
    config = AuthConfig(token=TOKEN, session_ttl_seconds=90)
    now = time.time()
    assert config.cookie_profile(config.cookie_value("ibrahim", now), now=now + 80) == "ibrahim"
    assert config.cookie_profile(config.cookie_value("ibrahim", now), now=now + 95) is None


def test_a_script_bearer_token_grants_access(tmp_path):
    app = FastAPI()

    @app.get("/history")
    async def history() -> PlainTextResponse:
        return PlainTextResponse("data")

    store = AccountStore(tmp_path / "accounts.db")
    install_auth(
        app,
        AuthConfig(
            token=TOKEN,
            bearer_tokens=("script-token",),
            cookie_secure=False,
            accounts=store,
        ),
    )
    client = TestClient(app)
    assert client.get("/history", headers={"authorization": "Bearer script-token"}).status_code == 200
    assert client.get("/history", headers={"authorization": f"Bearer {TOKEN}"}).status_code == 200
    assert client.get("/history", headers={"authorization": "Bearer nope"}).status_code == 401
    # A script token is not a password: there is no account to sign in to.
    assert sign_in(client, "ibrahim", "ibrahim").status_code == 401
