"""GET /history"""

from __future__ import annotations

from datetime import datetime, timedelta
from typing import Any

from fastapi import APIRouter, HTTPException, Query, Request
from pydantic import BaseModel

from app.models import Candle, Timeframe, to_utc, utc_now, validate_symbol
from app.providers.base import AllProvidersFailed

router = APIRouter(tags=["history"])


class HistoryResponse(BaseModel):
    symbol: str
    timeframe: Timeframe
    adjusted: bool
    stale: bool
    count: int
    providers: list[str]
    start: datetime
    end: datetime
    candles: list[Candle]
    # True when every NYSE session in the provider-capable part of the request
    # has at least one cached bar.
    coverage_complete: bool
    # Session windows inside the request with no cached bar, after the fetch.
    missing_ranges: list[tuple[datetime, datetime]]
    # The part of the request older than the provider's capability floor. It was
    # deliberately not requested and is never marked covered.
    out_of_capability: tuple[datetime, datetime] | None = None
    # ok / stale / unavailable (adjusted requests), not_requested otherwise.
    actions_status: str = "ok"
    actions_applied: list[dict[str, Any]] = []


@router.get("/history", response_model=HistoryResponse)
async def get_history(
    request: Request,
    symbol: str = Query(..., description="Ticker, e.g. AAPL or BRK.B"),
    tf: Timeframe = Query(Timeframe.D1, description="Bar size"),
    start: datetime | None = Query(None, description="ISO datetime; defaults per timeframe"),
    end: datetime | None = Query(None, description="ISO datetime; defaults to now"),
    adjusted: bool = Query(True, description="Apply split/dividend adjustment at read time"),
) -> HistoryResponse:
    try:
        symbol = validate_symbol(symbol)
    except ValueError as exc:
        raise HTTPException(
            status_code=400, detail={"code": "invalid_symbol", "message": str(exc)}
        ) from exc

    resolved_end = to_utc(end or utc_now())
    resolved_start = to_utc(start) if start is not None else resolved_end - timedelta(
        days=tf.default_span_days
    )

    if resolved_start >= resolved_end:
        raise HTTPException(
            status_code=400,
            detail={
                "code": "invalid_range",
                "message": "start must be strictly before end",
            },
        )

    service = request.app.state.history_service
    try:
        result = await service.get_history(
            symbol=symbol,
            timeframe=tf,
            start=resolved_start,
            end=resolved_end,
            adjusted=adjusted,
        )
    except AllProvidersFailed as exc:
        raise HTTPException(
            status_code=503,
            detail={"code": "upstream_unavailable", "message": str(exc)},
        ) from exc
    except ValueError as exc:
        raise HTTPException(
            status_code=400, detail={"code": "invalid_request", "message": str(exc)}
        ) from exc

    return HistoryResponse(
        symbol=result.symbol,
        timeframe=result.timeframe,
        adjusted=result.adjusted,
        stale=result.stale,
        count=len(result.candles),
        providers=result.providers,
        start=result.start,
        end=result.end,
        candles=result.candles,
        coverage_complete=result.coverage_complete,
        missing_ranges=result.missing_ranges,
        out_of_capability=result.out_of_capability,
        actions_status=result.actions_status,
        actions_applied=result.actions_applied,
    )
