"""Static universe, per-market directory, symbol search and company profiles."""

from __future__ import annotations

from typing import Any

from fastapi import APIRouter, HTTPException, Query, Request

from app.models import validate_symbol

router = APIRouter(tags=["symbols"])


@router.get("/symbols")
async def list_symbols(
    request: Request,
    type: str | None = Query(None, description="stock or etf"),
    market: str | None = Query(None, description="US, DE, L, HK, KA or TW (full exchange listing)"),
    q: str = Query("", max_length=64, description="Filter symbol or name"),
    limit: int = Query(1000, ge=1, le=10000),
    offset: int = Query(0, ge=0),
) -> dict[str, Any]:
    directory = getattr(request.app.state, "directory", None)
    if market:
        if directory is None:
            raise HTTPException(
                status_code=503,
                detail={"code": "directory_unavailable", "message": "symbol directory not loaded"},
            )
        info = directory.market(market)
        rows = directory.list(market, kind=type, query=q, limit=limit, offset=offset)
        if info is None or rows is None:
            raise HTTPException(
                status_code=404,
                detail={"code": "unknown_market", "message": f"no directory for market {market!r}"},
            )
        total, page = rows
        return {
            "market": info.market,
            "label": info.label,
            "count": total,
            "symbols": [row.as_dict() for row in page],
        }

    universe = request.app.state.universe
    rows = universe.all()
    if type:
        wanted = type.strip().lower()
        rows = [row for row in rows if row.type == wanted]
    return {
        "count": len(rows),
        "symbols": [row.as_dict() for row in rows[:limit]],
    }


@router.get("/symbols/markets")
async def list_markets(request: Request) -> dict[str, Any]:
    directory = getattr(request.app.state, "directory", None)
    return {"markets": directory.markets() if directory is not None else []}


@router.get("/symbols/search")
async def search_symbols(
    request: Request,
    q: str = Query("", max_length=64),
    limit: int = Query(12, ge=1, le=30),
) -> dict[str, Any]:
    meta = request.app.state.market_meta
    results = await meta.search(q, limit=limit)
    return {"query": q, "results": results}


@router.get("/symbols/{symbol}")
async def symbol_info(symbol: str, request: Request) -> dict[str, Any]:
    try:
        clean = validate_symbol(symbol)
    except ValueError as exc:
        raise HTTPException(
            status_code=400, detail={"code": "invalid_symbol", "message": str(exc)}
        ) from exc
    info = None
    directory = getattr(request.app.state, "directory", None)
    if directory is not None:
        info = directory.get(clean)
    if info is None:
        info = request.app.state.universe.get(clean)
    if info is None:
        return {
            "symbol": clean,
            "name": clean,
            "type": "stock",
            "exchange": "US",
            "sector": None,
            "industry": None,
            "category": None,
            "market_cap": None,
            "currency": "USD",
            "market": "US",
        }
    return info.as_dict()


@router.get("/profile/{symbol}")
async def profile(symbol: str, request: Request) -> dict[str, Any]:
    try:
        clean = validate_symbol(symbol)
    except ValueError as exc:
        raise HTTPException(
            status_code=400, detail={"code": "invalid_symbol", "message": str(exc)}
        ) from exc
    return await request.app.state.market_meta.profile(clean)
