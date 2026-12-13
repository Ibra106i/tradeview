"""Single-user access control for the terminal.

The terminal is personal, so this is one shared secret rather than an account
system: a browser exchanges the secret for a signed, HttpOnly session cookie and
scripted clients (like the MCP adapter) send it as ``Authorization: Bearer``.

Design notes:

* No secret is ever hardcoded. When ``access_token`` is unset the app stays open
  on loopback and refuses to serve a public bind, so an accidental deploy cannot
  publish an unauthenticated terminal.
* The cookie is an HMAC-signed payload with an expiry, signed by a key derived
  from the token. Possession of the cookie is therefore not enough to forge one,
  and rotating the token invalidates every existing session.
* Comparisons use :func:`hmac.compare_digest`; login attempts are rate limited
  per client address so a public URL cannot be brute forced cheaply.
"""

from __future__ import annotations

import base64
import hashlib
import hmac
import json
import time
from dataclasses import dataclass, field

from fastapi import Request
from fastapi.responses import HTMLResponse, JSONResponse, RedirectResponse
from starlette.middleware.base import BaseHTTPMiddleware
from starlette.responses import Response

COOKIE_NAME = "tv_session"

# Routes reachable without a session. The login page needs its own styling,
# which is inline, so no static asset has to be public.
PUBLIC_PATHS: frozenset[str] = frozenset({"/login", "/logout", "/health", "/favicon.svg"})

# Login throttling: a wrong token costs an attacker an increasing wait.
MAX_ATTEMPTS = 8
ATTEMPT_WINDOW_SECONDS = 300.0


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
    # sign-in uses ``token``; a separate script token can be rotated on its own.
    bearer_tokens: tuple[str, ...] = ()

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

    def cookie_value(self, now: float | None = None) -> str:
        issued = int(now if now is not None else time.time())
        payload = {"exp": issued + int(self.session_ttl_seconds), "iat": issued}
        body = _b64(json.dumps(payload, separators=(",", ":")).encode("utf-8"))
        signature = _b64(hmac.new(self.signing_key(), body.encode("ascii"), hashlib.sha256).digest())
        return f"{body}.{signature}"

    def cookie_valid(self, value: str | None, now: float | None = None) -> bool:
        if not value or "." not in value:
            return False
        body, _, signature = value.partition(".")
        expected = _b64(hmac.new(self.signing_key(), body.encode("ascii"), hashlib.sha256).digest())
        if not hmac.compare_digest(signature, expected):
            return False
        try:
            payload = json.loads(_unb64(body))
            return int(payload["exp"]) > int(now if now is not None else time.time())
        except (ValueError, KeyError, TypeError):
            return False

    def token_matches(self, provided: str | None) -> bool:
        if not self.enabled or not provided:
            return False
        return hmac.compare_digest(provided, str(self.token))

    def bearer_matches(self, provided: str | None) -> bool:
        """True for the login token or any configured script token."""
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
    """Sliding window of failed logins, keyed by client address."""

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
<meta name="viewport" content="width=device-width, initial-scale=1">
<meta name="robots" content="noindex">
<title>Tradeview · sign in</title>
<style>
  :root { color-scheme: dark; }
  * { box-sizing: border-box; }
  body {
    margin: 0; min-height: 100vh; display: grid; place-items: center;
    background: #0b0d10; color: #e7e3d8;
    font: 14px/1.5 ui-sans-serif, system-ui, -apple-system, "Segoe UI", sans-serif;
    padding: 24px;
  }
  .card {
    width: 100%; max-width: 340px; background: #121519;
    border: 1px solid #242a31; border-radius: 14px; padding: 26px 24px;
    box-shadow: 0 24px 60px -30px #000;
  }
  .brand { display: flex; align-items: center; gap: 9px; margin-bottom: 20px; }
  .mark { width: 26px; height: 26px; border-radius: 7px; background: linear-gradient(145deg,#d8b25a,#8a6a24); }
  .brand b { font-size: 15px; letter-spacing: .01em; }
  h1 { font-size: 15px; font-weight: 600; margin: 0 0 4px; }
  p { margin: 0 0 18px; color: #8b939c; font-size: 12.5px; }
  label { display: block; font-size: 11px; text-transform: uppercase; letter-spacing: .06em; color: #8b939c; margin-bottom: 6px; }
  input {
    width: 100%; padding: 10px 12px; border-radius: 9px; border: 1px solid #2b323a;
    background: #0b0d10; color: #e7e3d8; font: inherit; letter-spacing: .04em;
  }
  input:focus { outline: 2px solid #d8b25a55; border-color: #d8b25a; }
  button {
    width: 100%; margin-top: 14px; padding: 10px 12px; border: 0; border-radius: 9px;
    background: linear-gradient(180deg,#e0bd6b,#c39a3d); color: #191408;
    font: inherit; font-weight: 650; cursor: pointer;
  }
  button:disabled { opacity: .55; cursor: progress; }
  .err { min-height: 18px; margin-top: 12px; color: #e0675f; font-size: 12.5px; }
</style>
</head>
<body>
  <form class="card" method="post" action="/login" id="form">
    <div class="brand"><span class="mark"></span><b>Tradeview</b></div>
    <h1>Sign in</h1>
    <p>This terminal is private. Enter your access token.</p>
    <label for="token">Access token</label>
    <input id="token" name="token" type="password" autocomplete="current-password"
           autofocus spellcheck="false" required>
    <button type="submit" id="go">Unlock</button>
    <div class="err" id="err" role="alert"></div>
  </form>
<script>
  // Submit in place so a wrong token does not lose the typed value or reload the shell.
  document.getElementById('form').addEventListener('submit', async (event) => {
    event.preventDefault();
    const err = document.getElementById('err');
    const button = document.getElementById('go');
    const token = document.getElementById('token').value;
    button.disabled = true;
    err.textContent = '';
    try {
      const res = await fetch('/login', {
        method: 'POST',
        headers: { 'Content-Type': 'application/json' },
        body: JSON.stringify({ token }),
      });
      if (res.ok) { location.replace('/'); return; }
      const body = await res.json().catch(() => ({}));
      err.textContent = body?.detail?.message || 'That token was not accepted.';
      document.getElementById('token').select();
    } catch {
      err.textContent = 'Network error. Try again.';
    } finally {
      button.disabled = false;
    }
  });
</script>
</body>
</html>
"""


def login_page() -> HTMLResponse:
    return HTMLResponse(LOGIN_PAGE, headers={"Cache-Control": "no-store"})


def wants_json(request: Request) -> bool:
    """An API caller expects JSON; a browser expects the sign-in page."""
    if request.url.path.startswith("/mcp"):
        return True
    accept = request.headers.get("accept", "")
    if "text/html" in accept and "application/json" not in accept:
        return False
    return True


class AuthMiddleware(BaseHTTPMiddleware):
    """Gate every route except the public set.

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
            return await call_next(request)

        path = request.url.path
        if path in PUBLIC_PATHS:
            return await call_next(request)

        if self.config.cookie_valid(request.cookies.get(COOKIE_NAME)):
            return await call_next(request)

        provided = self.config.bearer(request.headers.get("authorization"))
        if self.config.bearer_matches(provided):
            return await call_next(request)

        if request.method in ("GET", "HEAD") and not wants_json(request):
            return RedirectResponse("/login", status_code=302)

        return JSONResponse(
            status_code=401,
            content={"error": {"code": "unauthorized", "message": "Sign in or send a bearer token"}},
            headers={"WWW-Authenticate": 'Bearer realm="tradeview"'},
        )


def _client(request: Request) -> str:
    forwarded = request.headers.get("fly-client-ip") or request.headers.get("x-forwarded-for")
    if forwarded:
        return forwarded.split(",")[0].strip()
    return request.client.host if request.client else "unknown"


def install_auth(app, config: AuthConfig) -> None:  # noqa: ANN001 - FastAPI app
    """Register the sign-in routes and, when a token is set, the gate."""

    @app.get("/login", include_in_schema=False)
    async def _login_form() -> Response:
        return login_page()

    @app.post("/login", include_in_schema=False)
    async def _login(request: Request) -> Response:
        now = time.time()
        client = _client(request)
        if not config.enabled:
            return JSONResponse(
                status_code=503,
                content={"detail": {"code": "auth_disabled", "message": "No access token configured"}},
            )
        if app.state.auth_attempts.blocked(client, now):
            retry = int(ATTEMPT_WINDOW_SECONDS)
            return JSONResponse(
                status_code=429,
                content={
                    "detail": {
                        "code": "too_many_attempts",
                        "message": f"Too many attempts. Try again in {retry // 60} minutes.",
                    }
                },
                headers={"Retry-After": str(retry)},
            )

        token = ""
        content_type = request.headers.get("content-type", "")
        if "application/json" in content_type:
            try:
                body = await request.json()
                token = str((body or {}).get("token") or "")
            except (ValueError, AttributeError):
                token = ""
        else:
            form = await request.form()
            token = str(form.get("token") or "")

        if not config.token_matches(token):
            app.state.auth_attempts.fail(client, now)
            remaining = MAX_ATTEMPTS - len(app.state.auth_attempts.hits.get(client, ()))
            return JSONResponse(
                status_code=401,
                content={
                    "detail": {
                        "code": "invalid_token",
                        "message": "That token was not accepted."
                        + (f" {remaining} attempts left." if 0 < remaining <= 3 else ""),
                    }
                },
            )

        app.state.auth_attempts.succeed(client)
        response = JSONResponse({"status": "ok"}, headers={"Cache-Control": "no-store"})
        response.set_cookie(
            COOKIE_NAME,
            config.cookie_value(now),
            max_age=int(config.session_ttl_seconds),
            httponly=True,
            secure=config.cookie_secure,
            samesite="lax",
            path="/",
        )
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
