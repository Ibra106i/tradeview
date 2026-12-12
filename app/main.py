"""FastAPI app factory and shared runtime wiring.

``build_runtime`` is reused by ``scripts.backfill`` so the CLI and the API share
exactly one provider chain / storage layout.
"""

from __future__ import annotations

import asyncio
import logging
from contextlib import asynccontextmanager, suppress
from dataclasses import dataclass
from pathlib import Path

from fastapi import FastAPI, Request
from fastapi.exceptions import RequestValidationError
from fastapi.responses import FileResponse, JSONResponse
from fastapi.staticfiles import StaticFiles

from app.api import (
    routes_alerts,
    routes_backtest,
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
from app.config import Settings, get_settings
from app.providers.alpaca_provider import AlpacaProvider
from app.providers.base import AllProvidersFailed, ProviderError
from app.providers.registry import ProviderRegistry, persist_health_factory
from app.providers.yfinance_provider import YFinanceProvider
from app.services.alerts import AlertService, alert_loop
from app.services.directory import Directory
from app.services.history import HistoryService
from app.services.market_meta import MarketMetaService
from app.services.paper import PaperService
from app.services.quotes import QuoteService
from app.services.universe import Universe
from app.storage.alerts import AlertStore
from app.storage.candles import CandleStore, CorporateActionStore
from app.storage.paper import PaperStore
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
    paper: PaperService
    alert_store: AlertStore
    alerts: AlertService
    meta: MarketMetaService
    universe: Universe
    directory: Directory

    async def aclose(self) -> None:
        await self.registry.aclose()


def build_runtime(settings: Settings | None = None) -> Runtime:
    settings = settings or get_settings()
    store = CandleStore(settings.data_dir)
    action_store = CorporateActionStore(settings.data_dir)
    db = StateDB(settings.data_dir / "state.db")
    paper_store = PaperStore(settings.data_dir / "state.db")
    alert_store = AlertStore(settings.data_dir / "state.db")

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
    paper = PaperService(paper_store, quotes)
    alerts = AlertService(
        alert_store,
        quotes,
        history=history,
        recheck_seconds=settings.alert_expr_recheck_seconds,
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
        paper=paper,
        alert_store=alert_store,
        alerts=alerts,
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
        alert_task = asyncio.create_task(
            alert_loop(runtime.alerts, runtime.settings.alert_poll_seconds),
            name="alert-evaluator",
        )
        try:
            yield
        finally:
            alert_task.cancel()
            with suppress(asyncio.CancelledError):
                await alert_task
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

    app.state.runtime = runtime
    app.state.settings = runtime.settings
    app.state.store = runtime.store
    app.state.action_store = runtime.action_store
    app.state.db = runtime.db
    app.state.registry = runtime.registry
    app.state.history_service = runtime.history
    app.state.history = runtime.history
    app.state.quote_service = runtime.quotes
    app.state.paper_service = runtime.paper
    app.state.alert_store = runtime.alert_store
    app.state.alert_service = runtime.alerts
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

    return app


app = create_app()
