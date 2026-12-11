"""Quotes, market clock, movers and sector performance."""

from __future__ import annotations

from typing import Any

from fastapi import APIRouter, HTTPException, Query, Request
from pydantic import BaseModel

from app.models import Quote, validate_symbol
from app.services.markets import market_for_code, market_status_for

router = APIRouter(tags=["market"])

MAX_BATCH = 100

# Liquid sector/thematic ETFs used as honest proxies for a heatmap. They are real,
# tradable ETFs, so the same quotes power the chart when a tile is clicked.
SECTOR_PROXIES: list[tuple[str, str]] = [
    ("XLK", "Technology"),
    ("XLF", "Financials"),
    ("XLE", "Energy"),
    ("XLV", "Health Care"),
    ("XLI", "Industrials"),
    ("XLY", "Consumer Disc."),
    ("XLP", "Consumer Staples"),
    ("XLU", "Utilities"),
    ("XLB", "Materials"),
    ("XLRE", "Real Estate"),
    ("XLC", "Communication"),
    ("SMH", "Semiconductors"),
]

INDEX_PROXIES: list[tuple[str, str]] = [
    ("SPY", "S&P 500"),
    ("QQQ", "Nasdaq 100"),
    ("DIA", "Dow 30"),
    ("IWM", "Russell 2000"),
    ("GLD", "Gold"),
    ("TLT", "20Y Treasury"),
]


class QuotesOut(BaseModel):
    as_of: str
    quotes: dict[str, Quote]
    errors: dict[str, str] = {}


class MarketStatusOut(BaseModel):
    status: str
    label: str
    is_open: bool
    is_trading_day: bool
    session_date: str
    now: str
    now_et: str
    timezone: str
    open: str | None = None
    close: str | None = None
    pre_open: str | None = None
    post_close: str | None = None
    previous_close_session: str | None = None
    next_event: dict[str, Any] | None = None
    now_local: str | None = None
    market: str | None = None
    market_label: str | None = None
    currency: str | None = None
    holiday_calendar: bool | None = None


@router.get("/quotes", response_model=QuotesOut)
async def get_quotes(
    request: Request,
    symbols: str = Query(..., description="Comma separated tickers, max 100"),
) -> QuotesOut:
    raw = [part.strip() for part in symbols.split(",") if part.strip()]
    if not raw:
        raise HTTPException(
            status_code=400, detail={"code": "no_symbols", "message": "symbols is empty"}
        )
    if len(raw) > MAX_BATCH:
        raise HTTPException(
            status_code=400,
            detail={"code": "too_many_symbols", "message": f"at most {MAX_BATCH} symbols"},
        )
    cleaned: list[str] = []
    for item in raw:
        try:
            cleaned.append(validate_symbol(item))
        except ValueError as exc:
            raise HTTPException(
                status_code=400, detail={"code": "invalid_symbol", "message": str(exc)}
            ) from exc

    service = request.app.state.quote_service
    quotes, errors, as_of = await service.get_quotes(cleaned)
    return QuotesOut(
        as_of=as_of.isoformat(), quotes=quotes, errors=errors
    )


@router.get("/market/status", response_model=MarketStatusOut)
async def get_market_status(market: str | None = Query(None, description="Venue code: US, DE, L, HK, KA, TW")) -> MarketStatusOut:
    info = market_for_code(market)
    if info is None:
        raise HTTPException(
            status_code=400,
            detail={"code": "unknown_market", "message": f"unknown market {market!r}"},
        )
    return MarketStatusOut(**market_status_for(info))


@router.get("/market/movers")
async def get_movers(request: Request) -> dict[str, Any]:
    meta = request.app.state.market_meta
    return await meta.movers()


@router.get("/market/sectors")
async def get_sectors(request: Request) -> dict[str, Any]:
    quotes, _errors, as_of = await request.app.state.quote_service.get_quotes(
        [symbol for symbol, _name in SECTOR_PROXIES]
    )
    rows = []
    for symbol, name in SECTOR_PROXIES:
        quote = quotes.get(symbol)
        rows.append(
            {
                "symbol": symbol,
                "name": name,
                "price": quote.price if quote else None,
                "change_percent": quote.change_percent if quote else None,
                "stale": quote.stale if quote else True,
            }
        )
    indexes, _index_errors, _ = await request.app.state.quote_service.get_quotes(
        [symbol for symbol, _name in INDEX_PROXIES]
    )
    return {
        "as_of": as_of.isoformat(),
        "sectors": rows,
        "indexes": [
            {
                "symbol": symbol,
                "name": name,
                "price": indexes[symbol].price if symbol in indexes else None,
                "change_percent": indexes[symbol].change_percent if symbol in indexes else None,
                "stale": indexes[symbol].stale if symbol in indexes else True,
            }
            for symbol, name in INDEX_PROXIES
        ],
    }
