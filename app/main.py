"""FastAPI app factory and shared runtime wiring.

``build_runtime`` is reused by ``scripts.backfill`` so the CLI and the API share
exactly one provider chain / storage layout.
"""

from __future__ import annotations

import asyncio
import json
import logging
import os
from contextlib import AsyncExitStack, asynccontextmanager, suppress
from dataclasses import dataclass
from pathlib import Path

from fastapi import FastAPI, Request
from fastapi.exceptions import RequestValidationError
from fastapi.responses import FileResponse, JSONResponse
from fastapi.staticfiles import StaticFiles

from app.api import (
    routes_alerts,
    routes_backtest,
    routes_drawings,
    routes_health,
    routes_history,
    routes_market,
    routes_news,
    routes_paper,
    routes_quote,
    routes_screen,
    routes_symbols,
    routes_watchlist,
)
from app.accounts import AccountStore
from app.auth import AuthConfig, install_auth
from app.config import Settings, get_settings
from app.profiles import ProfileState, build_profiles
from app.providers.alpaca_provider import AlpacaProvider
from app.providers.base import AllProvidersFailed, ProviderError
from app.providers.registry import ProviderRegistry, persist_health_factory
from app.providers.yfinance_provider import YFinanceProvider
from app.services.alert_delivery import DeliveryConfig
from app.services.alerts import alert_loop
from app.services.directory import Directory
from app.services.history import HistoryService
from app.services.market_meta import MarketMetaService
from app.services.quotes import QuoteService
from app.services.universe import Universe
from app.storage.candles import CandleStore, CorporateActionStore
from app.storage.state_db import StateDB

log = logging.getLogger(__name__)

WEB_DIR = Path(__file__).resolve().parent / "web"


def configure_logging(level: int = logging.INFO) -> None:
    """Give the app's loggers a handler.

    Uvicorn only configures its own loggers, so without this the
    ``upstream fetch`` INFO lines would be silently dropped.
    """
    logging.basicConfig(
        level=level,
        format="%(asctime)s %(levelname)s %(name)s %(message)s",
        force=False,
    )


@dataclass
class Runtime:
    settings: Settings
    store: CandleStore
    action_store: CorporateActionStore
    db: StateDB
    registry: ProviderRegistry
    history: HistoryService
    quotes: QuoteService
    profiles: dict[str, ProfileState]
    meta: MarketMetaService
    universe: Universe
    directory: Directory

    async def aclose(self) -> None:
        await self.registry.aclose()


MAX_REQUEST_BODY_BYTES = 2_000_000


class BodyLimitMiddleware:
    """Reject request bodies larger than a fixed limit with HTTP 413.

    Buffers up to the limit so a chunked upload without Content-Length cannot
    bypass the check. All API payloads are small JSON documents.
    """

    def __init__(self, app, *, max_bytes: int = MAX_REQUEST_BODY_BYTES):  # noqa: ANN001
        self.app = app
        self.max_bytes = max_bytes

    async def _reject(self, send) -> None:  # noqa: ANN001
        body = json.dumps(
            {
                "detail": {
                    "code": "payload_too_large",
                    "message": f"request body is larger than {self.max_bytes} bytes",
                }
            }
        ).encode("utf-8")
        await send(
            {
                "type": "http.response.start",
                "status": 413,
                "headers": [
                    (b"content-type", b"application/json"),
                    (b"content-length", str(len(body)).encode("ascii")),
                ],
            }
        )
        await send({"type": "http.response.body", "body": body})

    async def __call__(self, scope, receive, send) -> None:  # noqa: ANN001
        if scope["type"] != "http":
            await self.app(scope, receive, send)
            return
        for key, value in scope.get("headers", []):
            if key == b"content-length":
                try:
                    if int(value) > self.max_bytes:
                        await self._reject(send)
                        return
                except ValueError:
                    pass
        messages = []
        total = 0
        while True:
            message = await receive()
            messages.append(message)
            if message["type"] != "http.request":
                break
            total += len(message.get("body", b""))
            if total > self.max_bytes:
                await self._reject(send)
                return
            if not message.get("more_body", False):
                break
        index = 0

        async def replay():
            nonlocal index
            if index < len(messages):
                message = messages[index]
                index += 1
                return message
            return await receive()

        await self.app(scope, replay, send)


def build_runtime(settings: Settings | None = None) -> Runtime:
    settings = settings or get_settings()
    # A fresh mounted volume is empty; sqlite will not create parents for us.
    settings.data_dir.mkdir(parents=True, exist_ok=True)
    store = CandleStore(settings.data_dir)
    action_store = CorporateActionStore(settings.data_dir)
    # System-level state only (provider health). Per-profile data lives in
    # profiles/<slug>.db so a paper account or watchlist set cannot leak between
    # the two people using the terminal.
    db = StateDB(settings.data_dir / "state.db")

    providers = {
        "yfinance": YFinanceProvider(),
        "alpaca": AlpacaProvider(
            settings.alpaca_key_id,
            settings.alpaca_secret,
            feed=settings.alpaca_feed,
            rate_limit_per_minute=settings.alpaca_rate_limit_per_minute,
            timeout_seconds=settings.http_timeout_seconds,
        ),
    }

    registry = ProviderRegistry(
        providers,
        settings.chains(),
        failure_threshold=settings.breaker_failure_threshold,
        cooldown_seconds=settings.breaker_cooldown_seconds,
        health_sink=persist_health_factory(db),
    )
    history = HistoryService(store, registry, action_store=action_store)
    universe = Universe()
    directory = Directory(universe=universe)
    quotes = QuoteService(
        registry,
        store,
        ttl_seconds=settings.quote_cache_seconds,
        stale_seconds=settings.quote_stale_seconds,
    )
    profiles = build_profiles(
        settings.data_dir,
        quotes,
        history,
        recheck_seconds=settings.alert_expr_recheck_seconds,
        delivery_config=DeliveryConfig.from_settings(settings),
    )
    meta = MarketMetaService(universe, directory=directory)

    for name, provider in providers.items():
        if not provider.enabled:
            log.info("provider %s disabled (missing credentials)", name)

    return Runtime(
        settings=settings,
        store=store,
        action_store=action_store,
        db=db,
        registry=registry,
        history=history,
        quotes=quotes,
        profiles=profiles,
        meta=meta,
        universe=universe,
        directory=directory,
    )


def create_app(settings: Settings | None = None) -> FastAPI:
    configure_logging()
    runtime = build_runtime(settings)

    @asynccontextmanager
    async def lifespan(app: FastAPI):
        log.info(
            "terminal started: data_dir=%s chains=%s",
            runtime.settings.data_dir,
            runtime.settings.chains(),
        )
        alert_tasks = [
            asyncio.create_task(
                alert_loop(profile.alerts, runtime.settings.alert_poll_seconds),
                name=f"alert-evaluator-{slug}",
            )
            for slug, profile in runtime.profiles.items()
        ]
        # A mounted ASGI app gets no lifespan of its own; the MCP transport
        # opens a task group there, so start it alongside ours.
        async with AsyncExitStack() as stack:
            inner = getattr(app.state, "mcp_app", None)
            if inner is not None:
                await stack.enter_async_context(inner.router.lifespan_context(inner))
            try:
                yield
            finally:
                for task in alert_tasks:
                    task.cancel()
                for task in alert_tasks:
                    with suppress(asyncio.CancelledError):
                        await task
                await runtime.aclose()

    app = FastAPI(
        title="Tradeview",
        version="0.3.0",
        description=(
            "Personal trading terminal: charts across US, Xetra and LSE, a "
            "multi-exchange screener, watchlists, news, alerts and simulated "
            "paper trading. Free delayed data."
        ),
        lifespan=lifespan,
    )
    app.add_middleware(BodyLimitMiddleware, max_bytes=MAX_REQUEST_BODY_BYTES)

    app.state.runtime = runtime
    app.state.settings = runtime.settings
    app.state.store = runtime.store
    app.state.action_store = runtime.action_store
    app.state.db = runtime.db
    app.state.profiles = runtime.profiles
    app.state.registry = runtime.registry
    app.state.history_service = runtime.history
    app.state.history = runtime.history
    app.state.quote_service = runtime.quotes
    app.state.market_meta = runtime.meta
    app.state.universe = runtime.universe
    app.state.directory = runtime.directory

    app.include_router(routes_health.router)
    app.include_router(routes_history.router)
    app.include_router(routes_quote.router)
    app.include_router(routes_market.router)
    app.include_router(routes_symbols.router)
    app.include_router(routes_news.router)
    app.include_router(routes_watchlist.router)
    app.include_router(routes_paper.router)
    app.include_router(routes_alerts.router)
    app.include_router(routes_drawings.router)
    app.include_router(routes_backtest.router)
    app.include_router(routes_screen.router)

    @app.exception_handler(RequestValidationError)
    async def _validation_error(_: Request, exc: RequestValidationError) -> JSONResponse:
        """One envelope for every invalid request, including bad body fields.

        FastAPI's default is a 422 with a list of error objects, which contradicts
        the documented ``{"detail": {"code", "message"}}`` contract.
        """
        errors = exc.errors()
        first = errors[0] if errors else {}
        location = ".".join(
            str(part) for part in first.get("loc", ()) if part not in ("body", "query")
        )
        message = str(first.get("msg") or "invalid request")
        if location:
            message = f"{location}: {message}"
        return JSONResponse(
            status_code=422,
            content={"detail": {"code": "validation_error", "message": message}},
        )

    @app.exception_handler(AllProvidersFailed)
    async def _all_providers_failed(_: Request, exc: AllProvidersFailed) -> JSONResponse:
        return JSONResponse(
            status_code=503,
            content={"error": {"code": "upstream_unavailable", "message": str(exc)}},
        )

    @app.exception_handler(ProviderError)
    async def _provider_error(_: Request, exc: ProviderError) -> JSONResponse:
        return JSONResponse(
            status_code=503,
            content={"error": {"code": "provider_error", "message": str(exc)}},
        )

    if WEB_DIR.is_dir():
        app.mount("/static", StaticFiles(directory=WEB_DIR), name="static")

        @app.middleware("http")
        async def _revalidate_web_assets(request: Request, call_next):
            """Let the browser revalidate the shell and static files.

            Without this, heuristic caching can keep an old app.css/js after an
            update. ``no-cache`` still allows a cheap 304 via ETag.
            """
            response = await call_next(request)
            if request.url.path == "/" or request.url.path.startswith("/static/"):
                response.headers["Cache-Control"] = "no-cache"
            return response

        @app.get("/", include_in_schema=False)
        async def _index() -> FileResponse:
            return FileResponse(WEB_DIR / "index.html")

        @app.get("/favicon.svg", include_in_schema=False)
        async def _favicon() -> FileResponse:
            return FileResponse(WEB_DIR / "favicon.svg", media_type="image/svg+xml")

    settings = runtime.settings
    accounts = AccountStore(settings.data_dir / "accounts.db")
    install_auth(
        app,
        AuthConfig(
            token=settings.access_token,
            session_secret=settings.session_secret,
            session_ttl_seconds=int(settings.session_ttl_hours) * 3600,
            cookie_secure=settings.cookie_secure,
            bearer_tokens=(settings.mcp_token,) if settings.mcp_token else (),
            api_profile=settings.api_profile,
            accounts=accounts,
        ),
        # Claiming a profile opens its paper account with the starting balance.
        on_claim=lambda slug: app.state.profiles[slug].ensure_account(),
    )
    # Registered last: the gate sits at "/" and claims one path, so it must not
    # shadow routes declared after it.
    if settings.mcp_mount:
        _mount_mcp(app, settings)
    return app


def _public_hosts(settings: Settings) -> list[str]:
    """Hostnames this process may answer for over the MCP transport.

    The SDK validates the ``Host`` header to defeat DNS rebinding. Behind a
    proxy the header is the public hostname, so a deployed app has to declare
    it; naming only loopback makes every public request a 421.
    """
    hosts: list[str] = []
    raw = settings.public_host or ""
    hosts.extend(part.strip().lower() for part in raw.split(",") if part.strip())
    fly_app = os.environ.get("FLY_APP_NAME", "").strip().lower()
    if fly_app:
        hosts.append(f"{fly_app}.fly.dev")
    # Loopback stays allowed so local tooling keeps working.
    hosts.extend(["127.0.0.1", "localhost", "::1", "[::1]"])
    return list(dict.fromkeys(hosts))


def _mcp_asgi(settings: Settings):  # noqa: ANN202 - Starlette app
    """Build the MCP adapter's ASGI app for mounting at ``/mcp``."""
    from mcp.server.transport_security import TransportSecuritySettings

    from app.mcp.config import McpConfig
    from app.mcp.server import build_server

    config = McpConfig.from_env()
    # Inside the terminal, the adapter talks to this same process. The port has
    # to be the one this process actually bound, not the development default:
    # a hosted container listens on PORT=8080, and dialing 8000 would fail.
    port = os.environ.get("PORT", "8000").strip() or "8000"
    config.base_url = f"http://127.0.0.1:{port}"
    config.allow_writes = settings.mcp_allow_writes
    # Its HTTP calls cross this app's own auth gate, so carry the login secret.
    config.upstream_token = settings.access_token
    config.audit_path = Path(settings.data_dir) / "mcp-audit.jsonl"
    if settings.mcp_token:
        config.token = settings.mcp_token
    server, _context = build_server(config)

    allowed_hosts: list[str] = []
    allowed_origins: list[str] = []
    for host in _public_hosts(settings):
        # A proxied request may carry the bare host or host:port.
        allowed_hosts.extend([host, f"{host}:*"])
        allowed_origins.extend(
            [f"https://{host}", f"http://{host}", f"http://{host}:*"]
        )
    return server.streamable_http_app(
        streamable_http_path="/mcp",
        host="127.0.0.1",
        transport_security=TransportSecuritySettings(
            enable_dns_rebinding_protection=True,
            allowed_hosts=list(dict.fromkeys(allowed_hosts)),
            allowed_origins=list(dict.fromkeys(allowed_origins)),
        ),
    )


class _McpGate:
    """Route exactly ``/mcp`` to the adapter and 404 everything else.

    Mounting at ``/mcp`` makes Starlette strip the prefix and answer the bare
    path with a 307 to ``/mcp/``; MCP clients post to the URL they were given
    and should not have to follow a redirect. Sitting at the root and claiming
    only the one path keeps the public URL stable.
    """

    def __init__(self, inner):  # noqa: ANN001 - ASGI app
        self.inner = inner

    async def __call__(self, scope, receive, send):  # noqa: ANN001
        if scope["type"] not in ("http", "websocket"):
            await self.inner(scope, receive, send)
            return
        path = scope.get("path", "")
        if path == "/mcp" or path.startswith("/mcp/"):
            inner_scope = dict(scope)
            inner_scope["path"] = "/mcp"
            inner_scope["root_path"] = ""
            await self.inner(inner_scope, receive, send)
            return
        missing = JSONResponse(
            {"detail": {"code": "not_found", "message": f"No route for {path}"}},
            status_code=404,
        )
        await missing(scope, receive, send)


def _mount_mcp(app: FastAPI, settings: Settings) -> None:
    """Mount the MCP adapter so one host serves the chart and the tools."""
    try:
        inner = _mcp_asgi(settings)
    except Exception as exc:  # pragma: no cover - optional extra
        log.warning("MCP mount skipped: %s", exc)
        return
    # Mounted at the root (last, so declared routes win) and filtered by path.
    app.state.mcp_app = inner
    app.mount("/", _McpGate(inner))
    log.info("MCP adapter mounted at /mcp")


app = create_app()
