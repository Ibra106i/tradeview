"""Production entry point: run the terminal and refuse to expose it open.

``uvicorn app.main:app`` trusts whoever calls it. This wrapper adds the one check
that matters when the process is reachable from the internet: a non-loopback
bind requires ``TRADEVIEW_ACCESS_TOKEN``, so a misconfigured deploy fails loudly
instead of publishing an unauthenticated trading terminal.

    python -m scripts.serve
    HOST=0.0.0.0 PORT=8080 python -m scripts.serve
"""

from __future__ import annotations

import os
import sys

import uvicorn

LOOPBACK = {"127.0.0.1", "::1", "localhost"}


def resolve_host() -> str:
    return os.environ.get("HOST", "127.0.0.1").strip() or "127.0.0.1"


def resolve_port() -> int:
    raw = os.environ.get("PORT", "8000").strip() or "8000"
    try:
        port = int(raw)
    except ValueError:
        raise SystemExit(f"PORT must be an integer, got {raw!r}") from None
    if not 1 <= port <= 65535:
        raise SystemExit(f"PORT out of range: {port}")
    return port


def access_token() -> str:
    """The configured login secret, under either accepted name."""
    for name in ("TRADEVIEW_ACCESS_TOKEN", "ACCESS_TOKEN"):
        value = os.environ.get(name, "").strip()
        if value:
            return value
    return ""


def check_exposure(host: str) -> None:
    """Refuse a public bind with no access token."""
    if host in LOOPBACK:
        return
    if not access_token():
        raise SystemExit(
            "refusing to bind %s without TRADEVIEW_ACCESS_TOKEN; "
            "set a long random token (for example: python -c \"import secrets;"
            "print(secrets.token_urlsafe(32))\")" % host
        )
    if os.environ.get("COOKIE_SECURE", "true").strip().lower() in {"0", "false", "no"}:
        print("warning: COOKIE_SECURE=false on a public bind leaks the session cookie", file=sys.stderr)


def main() -> None:
    host = resolve_host()
    port = resolve_port()
    check_exposure(host)
    uvicorn.run(
        "app.main:app",
        host=host,
        port=port,
        proxy_headers=True,
        forwarded_allow_ips="*",
        log_level=os.environ.get("LOG_LEVEL", "info"),
    )


if __name__ == "__main__":
    main()
