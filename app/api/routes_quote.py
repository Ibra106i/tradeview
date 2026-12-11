"""GET /quote — delayed quote with cache fallback marked stale."""

from __future__ import annotations

from fastapi import APIRouter, HTTPException, Query, Request

from app.models import Quote, validate_symbol

router = APIRouter(tags=["quote"])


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

    quote = await request.app.state.quote_service.get_quote(symbol)
    if quote is None:
        raise HTTPException(
            status_code=503,
            detail={
                "code": "quote_unavailable",
                "message": f"no provider or cache could serve a quote for {symbol}",
            },
        )
    return quote
