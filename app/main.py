"""FastAPI app factory and shared runtime wiring.

``build_runtime`` is reused by ``scripts.backfill`` so the CLI and the API share
exactly one provider chain / storage layout.
"""

from __future__ import annotations

import logging
from contextlib import asynccontextmanager
from dataclasses import dataclass

from fastapi import FastAPI, Request
from fastapi.responses import JSONResponse

from app.api import routes_health, routes_history, routes_quote, routes_watchlist
from app.config import Settings, get_settings
from app.providers.alpaca_provider import AlpacaProvider
from app.providers.base import AllProvidersFailed, ProviderError
from app.providers.registry import ProviderRegistry, persist_health_factory
from app.providers.yfinance_provider import YFinanceProvider
from app.services.history import HistoryService
from app.storage.candles import CandleStore, CorporateActionStore
from app.storage.state_db import StateDB

log = logging.getLogger(__name__)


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

    async def aclose(self) -> None:
        await self.registry.aclose()


def build_runtime(settings: Settings | None = None) -> Runtime:
    settings = settings or get_settings()
    store = CandleStore(settings.data_dir)
    action_store = CorporateActionStore(settings.data_dir)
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
        try:
            yield
        finally:
            await runtime.aclose()

    app = FastAPI(
        title="Free-API Trading Terminal",
        version="0.1.0",
        description="Phase 1 backend: cached US equity history, quotes, watchlists.",
        lifespan=lifespan,
    )

    app.state.runtime = runtime
    app.state.settings = runtime.settings
    app.state.store = runtime.store
    app.state.action_store = runtime.action_store
    app.state.db = runtime.db
    app.state.registry = runtime.registry
    app.state.history_service = runtime.history

    app.include_router(routes_health.router)
    app.include_router(routes_history.router)
    app.include_router(routes_quote.router)
    app.include_router(routes_watchlist.router)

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

    return app


app = create_app()
