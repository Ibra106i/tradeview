"""Profile sign-in for the terminal.

There are exactly two profiles (see :mod:`app.accounts`). Each is claimed once
with a username and password, and after that every visit requires those
credentials. A browser holds a signed, HttpOnly session cookie naming the
profile; scripted clients (MCP, curl) send ``Authorization: Bearer`` and act as
the profile named by ``TRADEVIEW_API_PROFILE``.

Design notes:

* Passwords are salted scrypt digests, never stored or logged in clear.
* The cookie is an HMAC-signed payload (profile + expiry). The profile is inside
  the signature, so a session cannot be edited to become the other profile, and
  rotating the session secret signs everyone out.
* Comparisons use :func:`hmac.compare_digest`; attempts are rate limited per
  client address so a public URL cannot be brute forced cheaply.
* When no access token is configured the app stays open on loopback only and
  refuses a public bind, so an accidental deploy cannot publish an open terminal.
"""

from __future__ import annotations

import base64
import hashlib
import hmac
import json
import logging
import time
from dataclasses import dataclass, field
from typing import Callable

from fastapi import Request
from fastapi.responses import HTMLResponse, JSONResponse, RedirectResponse
from starlette.middleware.base import BaseHTTPMiddleware
from starlette.responses import Response

from app.accounts import (
    AccountStore,
    InvalidUsername,
    PROFILE_BY_SLUG,
    PROFILES,
    ProfileClaimed,
    UsernameTaken,
    WeakPassword,
)

log = logging.getLogger(__name__)

COOKIE_NAME = "tv_session"

# Routes reachable without a session. The sign-in page carries its own inline
# styling, so no static asset has to be public.
PUBLIC_PATHS: frozenset[str] = frozenset(
    {"/login", "/register", "/logout", "/health", "/favicon.svg", "/auth/profiles"}
)

# Failed sign-ins allowed per client before a cooldown.
MAX_ATTEMPTS = 8
ATTEMPT_WINDOW_SECONDS = 300.0

MAX_PASSWORD_LENGTH = 256


def _b64(raw: bytes) -> str:
    return base64.urlsafe_b64encode(raw).decode("ascii").rstrip("=")


def _unb64(text: str) -> bytes:
    padding = "=" * (-len(text) % 4)
    return base64.urlsafe_b64decode(text + padding)


@dataclass(slots=True)
class AuthConfig:
    """Resolved access policy for one process."""

    token: str | None = None
    session_secret: str | None = None
    session_ttl_seconds: int = 60 * 60 * 24 * 14
    cookie_secure: bool = True
    # Extra secrets accepted as ``Authorization: Bearer`` only. The browser
    # sign-in uses a password; a script token can be rotated on its own.
    bearer_tokens: tuple[str, ...] = ()
    # Which profile a bearer request acts as (MCP, scripts, curl).
    api_profile: str = "ibrahim"
    accounts: AccountStore | None = None

    @property
    def enabled(self) -> bool:
        return bool(self.token)

    def signing_key(self) -> bytes:
        """Key for cookie signatures.

        Derived from the explicit secret when present, otherwise from the access
        token, so a single setting is enough to run.
        """
        material = self.session_secret or f"tradeview-session:{self.token}"
        return hashlib.sha256(material.encode("utf-8")).digest()

    def cookie_value(self, profile: str, now: float | None = None) -> str:
        issued = int(now if now is not None else time.time())
        payload = {"p": profile, "exp": issued + int(self.session_ttl_seconds), "iat": issued}
        body = _b64(json.dumps(payload, separators=(",", ":")).encode("utf-8"))
        signature = _b64(hmac.new(self.signing_key(), body.encode("ascii"), hashlib.sha256).digest())
        return f"{body}.{signature}"

    def cookie_profile(self, value: str | None, now: float | None = None) -> str | None:
        """The signed profile, or ``None`` for a missing, forged or expired cookie."""
        if not value or "." not in value:
            return None
        body, _, signature = value.partition(".")
        expected = _b64(hmac.new(self.signing_key(), body.encode("ascii"), hashlib.sha256).digest())
        if not hmac.compare_digest(signature, expected):
            return None
        try:
            payload = json.loads(_unb64(body))
            if int(payload["exp"]) <= int(now if now is not None else time.time()):
                return None
            profile = str(payload.get("p") or "")
            return profile if profile in PROFILE_BY_SLUG else None
        except (ValueError, KeyError, TypeError):
            return None

    def cookie_valid(self, value: str | None, now: float | None = None) -> bool:
        return self.cookie_profile(value, now) is not None

    def token_matches(self, provided: str | None) -> bool:
        if not self.enabled or not provided:
            return False
        return hmac.compare_digest(provided, str(self.token))

    def bearer_matches(self, provided: str | None) -> bool:
        """True for the access token or any configured script token."""
        if not provided:
            return False
        for candidate in (self.token, *self.bearer_tokens):
            if candidate and hmac.compare_digest(provided, str(candidate)):
                return True
        return False

    def bearer(self, header: str | None) -> str | None:
        if not header:
            return None
        scheme, _, value = header.partition(" ")
        if scheme.lower() != "bearer":
            return None
        return value.strip() or None


@dataclass
class _Attempts:
    """Sliding window of failed sign-ins, keyed by client address."""

    hits: dict[str, list[float]] = field(default_factory=dict)

    def prune(self, now: float) -> None:
        cutoff = now - ATTEMPT_WINDOW_SECONDS
        for key in list(self.hits):
            kept = [stamp for stamp in self.hits[key] if stamp >= cutoff]
            if kept:
                self.hits[key] = kept
            else:
                del self.hits[key]

    def blocked(self, client: str, now: float) -> bool:
        self.prune(now)
        return len(self.hits.get(client, ())) >= MAX_ATTEMPTS

    def fail(self, client: str, now: float) -> None:
        self.hits.setdefault(client, []).append(now)

    def succeed(self, client: str) -> None:
        self.hits.pop(client, None)


LOGIN_PAGE = """<!doctype html>
<html lang="en">
<head>
<meta charset="utf-8">
<meta name="viewport" content="width=device-width, initial-scale=1, viewport-fit=cover">
<meta name="robots" content="noindex">
<meta name="theme-color" content="#070a08">
<title>Tradeview · sign in</title>
<style>
  :root { color-scheme: dark; --gold: #d8b25a; --line: #242a31; }
  * { box-sizing: border-box; }
  body {
    margin: 0; min-height: 100vh; display: grid; place-items: center;
    background: radial-gradient(900px 480px at 50% -10%, #141b17 0%, #0b0d10 55%, #070a08 100%);
    color: #e7e3d8; padding: 28px 20px;
    font: 14px/1.5 ui-sans-serif, system-ui, -apple-system, "Segoe UI", sans-serif;
  }
  .wrap { width: 100%; max-width: 560px; }
  .brand { display: flex; align-items: center; gap: 10px; justify-content: center; }
  .mark { width: 30px; height: 30px; border-radius: 9px; background: linear-gradient(145deg,#f3dfa4,#d8b25a 55%,#3f9d72); }
  .brand b { font-size: 16px; letter-spacing: .01em; }
  .sub { text-align: center; color: #8b939c; font-size: 12.5px; margin: 10px 0 26px; }
  .cards { display: grid; grid-template-columns: 1fr 1fr; gap: 12px; }
  @media (max-width: 520px) { .cards { grid-template-columns: 1fr; } }
  .card {
    text-align: left; cursor: pointer; width: 100%; color: inherit; font: inherit;
    background: #10141a; border: 1px solid var(--line); border-radius: 14px;
    padding: 16px; display: flex; align-items: center; gap: 12px;
    transition: border-color .16s, transform .16s, background .16s;
  }
  .card:hover, .card:focus-visible { border-color: #3a444f; background: #12171e; transform: translateY(-1px); outline: none; }
  .avatar {
    width: 42px; height: 42px; flex: none; border-radius: 12px; display: grid; place-items: center;
    font-weight: 700; font-size: 17px; color: #0b0d10;
  }
  .card-name { font-weight: 640; font-size: 14.5px; }
  .card-state { font-size: 11.5px; color: #8b939c; margin-top: 2px; }
  .card-state.ready { color: #6fbf9c; }
  .panel { margin-top: 16px; background: #10141a; border: 1px solid var(--line); border-radius: 14px; padding: 20px; }
  .back { background: none; border: 0; color: #8b939c; font: inherit; font-size: 12px; cursor: pointer; padding: 0 0 14px; }
  .back:hover { color: #e7e3d8; }
  .who { display: flex; align-items: center; gap: 12px; margin-bottom: 16px; }
  h1 { font-size: 15px; margin: 0; font-weight: 640; }
  .hint { margin: 2px 0 0; color: #8b939c; font-size: 12px; }
  label { display: block; font-size: 11px; text-transform: uppercase; letter-spacing: .06em; color: #8b939c; margin: 12px 0 6px; }
  input {
    width: 100%; padding: 10px 12px; border-radius: 9px; border: 1px solid #2b323a;
    background: #0b0d10; color: #e7e3d8; font: inherit;
  }
  input:focus { outline: 2px solid #d8b25a55; border-color: var(--gold); }
  button.submit {
    width: 100%; margin-top: 16px; padding: 10px 12px; border: 0; border-radius: 9px;
    background: linear-gradient(180deg,#e0bd6b,#c39a3d); color: #191408;
    font: inherit; font-weight: 650; cursor: pointer;
  }
  button.submit:disabled { opacity: .55; cursor: progress; }
  .err { min-height: 18px; margin-top: 10px; color: #e0675f; font-size: 12.5px; }
  footer { text-align: center; color: #5f666d; font-size: 11px; margin-top: 22px; }
  [hidden] { display: none !important; }
</style>
</head>
<body>
  <div class="wrap">
    <div class="brand"><span class="mark"></span><b>Tradeview</b></div>
    <p class="sub">Choose your profile to continue</p>

    <div class="cards" id="cards"></div>

    <form class="panel" id="panel" hidden novalidate>
      <button type="button" class="back" id="back">← All profiles</button>
      <div class="who">
        <span class="avatar" id="avatar"></span>
        <div><h1 id="title"></h1><p class="hint" id="hint"></p></div>
      </div>
      <label for="username">Username</label>
      <input id="username" name="username" autocomplete="username" spellcheck="false" required>
      <label for="password">Password</label>
      <input id="password" name="password" type="password" autocomplete="current-password" required>
      <div id="confirmWrap" hidden>
        <label for="confirm">Confirm password</label>
        <input id="confirm" name="confirm" type="password" autocomplete="new-password">
      </div>
      <button class="submit" id="go" type="submit">Sign in</button>
      <div class="err" id="err" role="alert"></div>
    </form>

    <footer>Private terminal · simulated trading · delayed data</footer>
  </div>
<script>
  const PROFILES = __PROFILES__;
  let selected = null;

  const $ = (id) => document.getElementById(id);

  function renderCards() {
    $('cards').innerHTML = PROFILES.map((p) => `
      <button class="card" type="button" data-slug="${p.slug}" style="border-color:${p.claimed ? '#2c3540' : '#242a31'}">
        <span class="avatar" style="background:linear-gradient(145deg, ${p.accent}, ${p.accent}99)">${p.initial}</span>
        <span>
          <span class="card-name">${p.name}</span>
          <span class="card-state ${p.claimed ? 'ready' : ''}">${p.claimed ? 'Set up · sign in' : 'Not set up yet'}</span>
        </span>
      </button>`).join('');
    document.querySelectorAll('[data-slug]').forEach((card) => {
      card.addEventListener('click', () => choose(card.dataset.slug));
    });
  }

  function choose(slug) {
    selected = PROFILES.find((p) => p.slug === slug);
    $('cards').hidden = true;
    $('panel').hidden = false;
    $('err').textContent = '';
    $('title').textContent = `Welcome, ${selected.name}`;
    $('hint').textContent = selected.claimed
      ? 'Sign in with the username and password you chose.'
      : 'This profile is unclaimed. Pick a username and password — you will use them every time.';
    $('go').textContent = selected.claimed ? 'Sign in' : 'Claim profile';
    $('confirmWrap').hidden = selected.claimed;
    $('password').autocomplete = selected.claimed ? 'current-password' : 'new-password';
    $('avatar').textContent = selected.initial;
    $('avatar').style.background = `linear-gradient(145deg, ${selected.accent}, ${selected.accent}99)`;
    $('username').value = '';
    $('password').value = '';
    $('confirm').value = '';
    ($('username').focus());
  }

  $('back').addEventListener('click', () => {
    selected = null;
    $('panel').hidden = true;
    $('cards').hidden = false;
    $('err').textContent = '';
  });

  $('panel').addEventListener('submit', async (event) => {
    event.preventDefault();
    if (!selected) return;
    const err = $('err');
    err.textContent = '';
    const username = $('username').value.trim();
    const password = $('password').value;
    if (!selected.claimed && password !== $('confirm').value) {
      err.textContent = 'The two passwords do not match.';
      return;
    }
    $('go').disabled = true;
    try {
      const res = await fetch(selected.claimed ? '/login' : '/register', {
        method: 'POST',
        headers: { 'Content-Type': 'application/json' },
        body: JSON.stringify({ profile: selected.slug, username, password }),
      });
      const body = await res.json().catch(() => ({}));
      if (res.ok) { location.replace(body.redirect || '/'); return; }
      err.textContent = body?.detail?.message || 'That did not work. Try again.';
      if (res.status === 409) selected.claimed = true;
      $('password').select();
    } catch {
      err.textContent = 'Network error. Try again.';
    } finally {
      $('go').disabled = false;
    }
  });

  renderCards();
</script>
</body>
</html>
"""


def login_page(accounts: AccountStore | None) -> HTMLResponse:
    """Render the profile picker with current claim state baked in."""
    claimed = accounts.claimed() if accounts else {p.slug: False for p in PROFILES}
    payload = [
        {
            "slug": p.slug,
            "name": p.name,
            "initial": p.initial,
            "accent": p.accent,
            "claimed": bool(claimed.get(p.slug)),
        }
        for p in PROFILES
    ]
    html = LOGIN_PAGE.replace("__PROFILES__", json.dumps(payload))
    return HTMLResponse(html, headers={"Cache-Control": "no-store"})


def wants_json(request: Request) -> bool:
    """An API caller expects JSON; a browser expects the sign-in page."""
    if request.url.path.startswith("/mcp"):
        return True
    accept = request.headers.get("accept", "")
    if "text/html" in accept and "application/json" not in accept:
        return False
    return True


class AuthMiddleware(BaseHTTPMiddleware):
    """Gate every route except the public set, and stamp the profile.

    A request passes if it carries a valid session cookie *or* a matching bearer
    token. Browsers get a redirect to the sign-in page; API and MCP callers get a
    JSON 401 with a ``WWW-Authenticate`` header.
    """

    def __init__(self, app, config: AuthConfig):  # noqa: ANN001 - ASGI app
        super().__init__(app)
        self.config = config
        self.attempts = _Attempts()

    async def dispatch(self, request: Request, call_next):  # noqa: ANN001
        if not self.config.enabled:
            request.state.profile = self.config.api_profile
            return await call_next(request)

        path = request.url.path
        if path in PUBLIC_PATHS or path.startswith("/static/css/login"):
            return await call_next(request)

        profile = self.config.cookie_profile(request.cookies.get(COOKIE_NAME))
        if profile and self._account_exists(profile):
            request.state.profile = profile
            return await call_next(request)

        provided = self.config.bearer(request.headers.get("authorization"))
        if self.config.bearer_matches(provided):
            request.state.profile = self.config.api_profile
            return await call_next(request)

        if request.method in ("GET", "HEAD") and not wants_json(request):
            return RedirectResponse("/login", status_code=302)

        return JSONResponse(
            status_code=401,
            content={"error": {"code": "unauthorized", "message": "Sign in or send a bearer token"}},
            headers={"WWW-Authenticate": 'Bearer realm="tradeview"'},
        )

    def _account_exists(self, profile: str) -> bool:
        if self.config.accounts is None:
            return True
        return self.config.accounts.get(profile) is not None


def _client(request: Request) -> str:
    forwarded = request.headers.get("fly-client-ip") or request.headers.get("x-forwarded-for")
    if forwarded:
        return forwarded.split(",")[0].strip()
    return request.client.host if request.client else "unknown"


def _fail(request: Request, config: AuthConfig, message: str) -> JSONResponse:
    now = time.time()
    client = _client(request)
    request.app.state.auth_attempts.fail(client, now)
    remaining = MAX_ATTEMPTS - len(request.app.state.auth_attempts.hits.get(client, ()))
    return JSONResponse(
        status_code=401,
        content={
            "detail": {
                "code": "invalid_credentials",
                "message": message
                + (f" {remaining} attempts left." if 0 < remaining <= 3 else ""),
            }
        },
    )


def _set_session(response: Response, config: AuthConfig, profile: str) -> None:
    response.set_cookie(
        COOKIE_NAME,
        config.cookie_value(profile),
        max_age=int(config.session_ttl_seconds),
        httponly=True,
        secure=config.cookie_secure,
        samesite="lax",
        path="/",
    )


def _payload(body: dict) -> tuple[str, str, str]:
    profile = str((body or {}).get("profile") or "").strip().lower()
    username = str((body or {}).get("username") or "").strip()
    password = str((body or {}).get("password") or "")
    return profile, username, password


def install_auth(
    app,  # noqa: ANN001 - FastAPI app
    config: AuthConfig,
    *,
    on_claim: Callable[[str], object] | None = None,
) -> None:
    """Register the sign-in routes and, when a token is set, the gate."""

    accounts = config.accounts

    def _accounts_unavailable() -> JSONResponse:
        return JSONResponse(
            status_code=503,
            content={"detail": {"code": "auth_disabled", "message": "Sign-in is not configured"}},
        )

    @app.get("/login", include_in_schema=False)
    async def _login_form() -> Response:
        return login_page(accounts)

    @app.get("/auth/profiles", include_in_schema=False)
    async def _profiles() -> JSONResponse:
        claimed = accounts.claimed() if accounts else {p.slug: False for p in PROFILES}
        return JSONResponse(
            {
                "profiles": [
                    {
                        "slug": p.slug,
                        "name": p.name,
                        "initial": p.initial,
                        "accent": p.accent,
                        "claimed": bool(claimed.get(p.slug)),
                    }
                    for p in PROFILES
                ]
            },
            headers={"Cache-Control": "no-store"},
        )

    @app.get("/auth/me", include_in_schema=False)
    async def _me(request: Request) -> Response:
        if accounts is None:
            return _accounts_unavailable()
        profile = getattr(request.state, "profile", None) or config.api_profile
        account = accounts.get(profile)
        if account is None:
            return JSONResponse(
                status_code=401,
                content={"detail": {"code": "unauthorized", "message": "Not signed in"}},
            )
        return JSONResponse(
            {
                "profile": account.profile,
                "display": PROFILE_BY_SLUG[profile].name,
                "username": account.username,
                "created_at": account.created_at,
            },
            headers={"Cache-Control": "no-store"},
        )

    @app.post("/register", include_in_schema=False)
    async def _register(request: Request) -> Response:
        if not config.enabled:
            return _accounts_unavailable()
        if accounts is None:
            return _accounts_unavailable()
        now = time.time()
        client = _client(request)
        if app.state.auth_attempts.blocked(client, now):
            return JSONResponse(
                status_code=429,
                content={
                    "detail": {
                        "code": "too_many_attempts",
                        "message": "Too many attempts. Try again in 5 minutes.",
                    }
                },
                headers={"Retry-After": str(int(ATTEMPT_WINDOW_SECONDS))},
            )
        try:
            body = await request.json()
        except ValueError:
            body = {}
        profile, username, password = _payload(body)
        if len(password) > MAX_PASSWORD_LENGTH:
            return JSONResponse(
                status_code=400,
                content={"detail": {"code": "weak_password", "message": "Password is too long"}},
            )
        try:
            account = accounts.register(profile, username, password)
        except (ProfileClaimed, UsernameTaken) as exc:
            # Not a credential failure: do not count it against the throttle.
            return JSONResponse(
                status_code=409,
                content={"detail": {"code": exc.code, "message": str(exc)}},
            )
        except (WeakPassword, InvalidUsername) as exc:
            return JSONResponse(
                status_code=400,
                content={"detail": {"code": exc.code, "message": str(exc)}},
            )

        app.state.auth_attempts.succeed(client)
        if on_claim is not None:
            try:
                on_claim(account.profile)
            except Exception:  # noqa: BLE001 - a ledger failure must not lose the login
                log.exception("could not seed the paper account for %s", account.profile)
        response = JSONResponse(
            {
                "status": "ok",
                "profile": account.profile,
                "username": account.username,
                "redirect": "/#paper",
            },
            status_code=201,
            headers={"Cache-Control": "no-store"},
        )
        _set_session(response, config, account.profile)
        return response

    @app.post("/login", include_in_schema=False)
    async def _login(request: Request) -> Response:
        if not config.enabled:
            return _accounts_unavailable()
        if accounts is None:
            return _accounts_unavailable()
        now = time.time()
        client = _client(request)
        if app.state.auth_attempts.blocked(client, now):
            return JSONResponse(
                status_code=429,
                content={
                    "detail": {
                        "code": "too_many_attempts",
                        "message": "Too many attempts. Try again in 5 minutes.",
                    }
                },
                headers={"Retry-After": str(int(ATTEMPT_WINDOW_SECONDS))},
            )
        try:
            body = await request.json()
        except ValueError:
            body = {}
        profile, username, password = _payload(body)
        if profile not in PROFILE_BY_SLUG:
            return _fail(request, config, "Choose a profile to sign in.")
        account = accounts.verify(profile, username, password)
        if account is None:
            return _fail(request, config, "That username or password is not correct.")

        app.state.auth_attempts.succeed(client)
        accounts.touch_login(account.profile)
        response = JSONResponse(
            {"status": "ok", "profile": account.profile, "username": account.username, "redirect": "/"},
            headers={"Cache-Control": "no-store"},
        )
        _set_session(response, config, account.profile)
        return response

    @app.get("/logout", include_in_schema=False)
    async def _logout() -> Response:
        response = RedirectResponse("/login", status_code=302)
        response.delete_cookie(COOKIE_NAME, path="/")
        return response

    app.state.auth_config = config
    app.state.auth_attempts = _Attempts()
    if config.enabled:
        app.add_middleware(AuthMiddleware, config=config)
