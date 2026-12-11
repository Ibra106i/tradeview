"""Headlines for a symbol, or market news when no symbol is supplied."""

from __future__ import annotations

from typing import Any

from fastapi import APIRouter, HTTPException, Query, Request

from app.models import validate_symbol

router = APIRouter(tags=["news"])


@router.get("/news")
async def get_news(
    request: Request,
    symbol: str | None = Query(None, description="Ticker; omit for market news"),
) -> dict[str, Any]:
    clean: str | None = None
    if symbol:
        try:
            clean = validate_symbol(symbol)
        except ValueError as exc:
            raise HTTPException(
                status_code=400, detail={"code": "invalid_symbol", "message": str(exc)}
            ) from exc
    items = await request.app.state.market_meta.news(clean)
    return {"symbol": clean or "MARKET", "items": items}
