"""POST /screen — evaluate one expression across a bounded symbol list.

This is the third consumer of the shared expression language, next to alerts and
the backtester. The browser sends the symbols it is currently looking at and the
rule; the server fetches completed bars per symbol and reports, for each one,
whether the rule is true on the latest closed bar.

Deliberately bounded: at most ``MAX_SYMBOLS`` symbols per request, evaluated with
a small concurrency limit over cached history. Screening a whole exchange is a
data problem, not an expression problem; asking for 5,000 symbols would just
queue 5,000 provider calls behind one HTTP request.
"""

from __future__ import annotations

import asyncio
from typing import Any, Literal

from fastapi import APIRouter, HTTPException, Request
from pydantic import BaseModel, Field, field_validator

from app.models import Timeframe, utc_now, validate_symbol
from app.providers.base import AllProvidersFailed
from app.services.alerts import completed_bars, expression_lookback
from app.services.expr import ExprError, evaluate_condition, validate_expression

router = APIRouter(tags=["screen"])

Resolution = Literal["1m", "5m", "15m", "30m", "1h", "1d"]

MAX_SYMBOLS = 50
CONCURRENCY = 4


class ScreenIn(BaseModel):
    symbols: list[str] = Field(min_length=1, max_length=MAX_SYMBOLS)
    expression: str = Field(min_length=1, max_length=400)
    timeframe: Resolution = "1d"

    @field_validator("symbols")
    @classmethod
    def _symbols(cls, values: list[str]) -> list[str]:
        seen: dict[str, None] = {}
        for value in values:
            seen[validate_symbol(value)] = None
        return list(seen)

    @field_validator("expression")
    @classmethod
    def _expression(cls, value: str) -> str:
        raw = value.strip()
        if not raw:
            raise ValueError("expression is empty")
        try:
            validate_expression(raw)
        except ExprError as exc:
            raise ValueError(str(exc)) from exc
        return raw


async def _evaluate_symbol(
    history: Any,
    symbol: str,
    expression: str,
    timeframe: Timeframe,
    start: Any,
    now: Any,
) -> dict[str, Any]:
    """One row of the screen; provider problems become row errors, not a 500."""
    try:
        result = await history.get_history(
            symbol, timeframe, start, now, adjusted=True
        )
    except AllProvidersFailed as exc:
        return {"symbol": symbol, "match": None, "error": "upstream_unavailable", "message": str(exc)}
    except ValueError as exc:
        return {"symbol": symbol, "match": None, "error": "invalid_request", "message": str(exc)}

    bars = completed_bars(result.candles, timeframe, now)
    if not bars:
        return {"symbol": symbol, "match": None, "error": "no_history", "message": "no completed bars"}

    try:
        outcome = evaluate_condition(expression, bars)
    except ExprError as exc:  # pragma: no cover - validated before the fan-out
        return {"symbol": symbol, "match": None, "error": "invalid_expression", "message": str(exc)}

    return {
        "symbol": symbol,
        "match": outcome.latest,
        "fires": outcome.fires,
        "value": outcome.value,
        "close": outcome.close,
        "bar_at": outcome.bar_ts.isoformat() if outcome.bar_ts else None,
        "bars": outcome.bars,
        "stale": bool(getattr(result, "stale", False)),
        "adjusted": bool(getattr(result, "adjusted", True)),
        "error": None,
    }


@router.post("/screen")
async def screen(payload: ScreenIn, request: Request) -> dict[str, Any]:
    history = getattr(request.app.state, "history_service", None)
    if history is None:  # pragma: no cover - always wired by create_app
        raise HTTPException(
            status_code=503,
            detail={"code": "unavailable", "message": "history service is not running"},
        )

    timeframe = Timeframe(payload.timeframe)
    now = utc_now()
    start = now - expression_lookback(timeframe)
    gate = asyncio.Semaphore(CONCURRENCY)

    async def one(symbol: str) -> dict[str, Any]:
        async with gate:
            return await _evaluate_symbol(
                history, symbol, payload.expression, timeframe, start, now
            )

    rows = await asyncio.gather(*(one(symbol) for symbol in payload.symbols))
    matched = [row["symbol"] for row in rows if row["match"] is True]
    return {
        "expression": payload.expression,
        "timeframe": payload.timeframe,
        "as_of": now.isoformat(),
        "requested": len(payload.symbols),
        "evaluated": sum(1 for row in rows if row["match"] is not None),
        "matched": matched,
        "rows": list(rows),
    }


__all__ = ["MAX_SYMBOLS", "ScreenIn", "router"]
