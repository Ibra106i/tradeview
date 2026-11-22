"""GET /quote — live quote with cache fallback marked stale."""

from __future__ import annotations

from fastapi import APIRouter, HTTPException, Query, Request

from app.models import Quote, Timeframe, validate_symbol
from app.providers.base import AllProvidersFailed

router = APIRouter(tags=["quote"])

# Most granular first: the freshest cached close we have is the best fallback.
_FALLBACK_TIMEFRAMES = (Timeframe.M1, Timeframe.M5, Timeframe.M15, Timeframe.H1, Timeframe.D1)


@router.get("/quote", response_model=Quote)
async def get_quote(
    request: Request,
    symbol: str = Query(..., description="Ticker, e.g. AAPL"),
) -> Quote:
    try:
        symbol = validate_symbol(symbol)
    except ValueError as exc:
        raise HTTPException(
            status_code=400, detail={"code": "invalid_symbol", "message": str(exc)}
        ) from exc

    registry = request.app.state.registry
    try:
        return await registry.get_quote(symbol)
    except AllProvidersFailed as exc:
        cached = _cached_quote(request, symbol)
        if cached is not None:
            return cached
        raise HTTPException(
            status_code=503,
            detail={
                "code": "quote_unavailable",
                "message": f"no provider or cache could serve a quote for {symbol}: {exc}",
            },
        ) from exc


def _cached_quote(request: Request, symbol: str) -> Quote | None:
    store = request.app.state.store
    for timeframe in _FALLBACK_TIMEFRAMES:
        frame = store.read(symbol, timeframe)
        if frame.empty:
            continue
        row = frame.iloc[-1]
        return Quote(
            symbol=symbol,
            price=float(row["close"]),
            ts=row["ts"].to_pydatetime(),
            open=float(row["open"]),
            high=float(row["high"]),
            low=float(row["low"]),
            volume=float(row["volume"]),
            provider=str(row["provider"]),
            fetched_at=row["ts"].to_pydatetime(),
            is_delayed=True,
            stale=True,
        )
    return None
