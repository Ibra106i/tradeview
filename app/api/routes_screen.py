"""POST /screen — evaluate one expression across a bounded symbol list.

This is the third consumer of the shared expression language, next to alerts and
the backtester. The browser sends the symbols it is currently looking at and the
rule; the server fetches completed bars per symbol and reports, for each one,
whether the rule is true on the latest closed bar.

Live mode is bounded: at most ``MAX_SYMBOLS`` symbols per request, evaluated with
a small concurrency limit. Bulk scan mode (``cached_only=true``) reads only the
local parquet cache, never calls a provider, and accepts up to ``MAX_SCAN``
symbols, so a whole exchange can be screened without queuing thousands of
upstream calls behind one request. Symbols with no cached bars come back as
``not_cached`` row errors.
"""

from __future__ import annotations

import asyncio
import inspect
from typing import Any, Literal

from fastapi import APIRouter, HTTPException, Request
from pydantic import BaseModel, Field, field_validator, model_validator

from app.models import Timeframe, utc_now, validate_symbol
from app.providers.base import AllProvidersFailed
from app.services.alerts import completed_bars, expression_lookback
from app.services.expr import ExprError, evaluate_condition, validate_expression

router = APIRouter(tags=["screen"])

Resolution = Literal["1m", "5m", "15m", "30m", "1h", "1d"]

MAX_SYMBOLS = 50
MAX_SCAN = 10_000
CONCURRENCY = 4
MAX_ROWS_RETURNED = 500


class ScreenIn(BaseModel):
    symbols: list[str] = Field(default_factory=list, max_length=MAX_SCAN)
    expression: str = Field(min_length=1, max_length=2000)
    timeframe: Resolution = "1d"
    # cached_only: read only local parquet, no provider calls, larger symbol cap.
    cached_only: bool = False
    # market: scan one venue's whole directory (requires cached_only).
    market: str | None = Field(default=None, max_length=8)

    @field_validator("symbols")
    @classmethod
    def _symbols(cls, values: list[str]) -> list[str]:
        seen: dict[str, None] = {}
        for value in values:
            seen[validate_symbol(value)] = None
        return list(seen)

    @model_validator(mode="after")
    def _bounds(self) -> "ScreenIn":
        if not self.symbols and not self.market:
            raise ValueError("provide symbols or a market")
        if len(self.symbols) > MAX_SYMBOLS and not self.cached_only:
            raise ValueError(
                f"at most {MAX_SYMBOLS} symbols without cached_only=true"
            )
        if self.market and not self.cached_only:
            raise ValueError("market scans require cached_only=true")
        return self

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


async def _cached_history(
    history: Any, symbol: str, timeframe: Timeframe, start: Any, now: Any
) -> Any:
    """Read the local cache on a worker thread.

    ``get_cached_history`` is synchronous and reads parquet with pandas, so it
    must not run on the event loop. A test double may still be async; awaiting
    its result keeps both shapes working.
    """
    result = await asyncio.to_thread(
        history.get_cached_history, symbol, timeframe, start, now, adjusted=True
    )
    if inspect.isawaitable(result):
        result = await result
    return result


async def _evaluate_symbol(
    history: Any,
    symbol: str,
    expression: str,
    timeframe: Timeframe,
    start: Any,
    now: Any,
    *,
    cached_only: bool = False,
) -> dict[str, Any]:
    """One row of the screen; provider problems become row errors, not a 500."""
    try:
        if cached_only:
            result = await _cached_history(history, symbol, timeframe, start, now)
            if result is None:
                return {
                    "symbol": symbol,
                    "match": None,
                    "error": "not_cached",
                    "message": "no cached bars in range",
                }
        else:
            result = await history.get_history(
                symbol, timeframe, start, now, adjusted=True
            )
    except AllProvidersFailed as exc:
        return {"symbol": symbol, "match": None, "error": "upstream_unavailable", "message": str(exc)}
    except ValueError as exc:
        return {"symbol": symbol, "match": None, "error": "invalid_request", "message": str(exc)}

    bars = await asyncio.to_thread(completed_bars, result.candles, timeframe, now)
    if not bars:
        return {"symbol": symbol, "match": None, "error": "no_history", "message": "no completed bars"}

    try:
        outcome = await asyncio.to_thread(evaluate_condition, expression, bars)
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

    symbols = list(payload.symbols)
    if payload.market:
        directory = getattr(request.app.state, "directory", None)
        listed = directory.list(payload.market, limit=MAX_SCAN) if directory else None
        if listed is None:
            raise HTTPException(
                status_code=404,
                detail={
                    "code": "unknown_market",
                    "message": f"no directory for market {payload.market!r}",
                },
            )
        _total, page = listed
        seen: dict[str, None] = {row.symbol: None for row in page}
        for symbol in symbols:
            seen[symbol] = None
        symbols = list(seen)

    timeframe = Timeframe(payload.timeframe)
    now = utc_now()
    start = now - expression_lookback(timeframe)
    gate = asyncio.Semaphore(CONCURRENCY)

    async def one(symbol: str) -> dict[str, Any]:
        async with gate:
            return await _evaluate_symbol(
                history,
                symbol,
                payload.expression,
                timeframe,
                start,
                now,
                cached_only=payload.cached_only,
            )

    rows = await asyncio.gather(*(one(symbol) for symbol in symbols))
    matched = [row["symbol"] for row in rows if row["match"] is True]
    errors: dict[str, int] = {}
    for row in rows:
        if row.get("error"):
            key = str(row["error"])
            errors[key] = errors.get(key, 0) + 1
    # A bulk scan returns matched rows only, capped, so the response stays small.
    returned = list(rows) if len(symbols) <= MAX_SYMBOLS else [
        row for row in rows if row["match"] is True or row.get("error")
    ][:MAX_ROWS_RETURNED]
    return {
        "expression": payload.expression,
        "timeframe": payload.timeframe,
        "cached_only": payload.cached_only,
        "market": payload.market,
        "as_of": now.isoformat(),
        "requested": len(symbols),
        "evaluated": sum(1 for row in rows if row["match"] is not None),
        "matched": matched,
        "errors": errors,
        "rows": returned,
    }


__all__ = ["MAX_SCAN", "MAX_SYMBOLS", "ScreenIn", "router"]
