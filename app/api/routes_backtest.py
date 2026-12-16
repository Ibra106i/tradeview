"""POST /backtest — run a two-expression strategy over cached history.

The endpoint is stateless: it fetches the requested window, drops the forming
bar, simulates, and returns stats plus equity and trades. Nothing is persisted
and nothing is executed; the payload says ``simulated: true``.
"""

from __future__ import annotations

from datetime import timedelta
from typing import Any, Literal

from fastapi import APIRouter, HTTPException, Request, status
from pydantic import BaseModel, Field, field_validator, model_validator

from app.models import Timeframe, utc_now, validate_symbol
from app.providers.base import AllProvidersFailed
from app.services.alerts import completed_bars
from app.services.backtest import BacktestError, run_backtest
from app.services.expr import ExprError, validate_expression

router = APIRouter(tags=["backtest"])

Resolution = Literal["1m", "5m", "15m", "30m", "1h", "1d"]


class BacktestIn(BaseModel):
    symbol: str = Field(min_length=1, max_length=32)
    timeframe: Resolution = "1d"
    entry: str = Field(min_length=1, max_length=2000)
    exit: str = Field(min_length=1, max_length=2000)
    lookback_days: int = Field(default=730, ge=5, le=3650)
    initial_cash: float = Field(default=10_000.0, gt=0, le=100_000_000)
    position_pct: float = Field(default=100.0, gt=0, le=100)
    fees_bps: float = Field(default=0.0, ge=0, le=1000)
    slippage_bps: float = Field(default=0.0, ge=0, le=1000)

    @field_validator("symbol")
    @classmethod
    def _symbol(cls, value: str) -> str:
        return validate_symbol(value)

    @model_validator(mode="after")
    def _rules(self) -> "BacktestIn":
        for name in ("entry", "exit"):
            raw = getattr(self, name).strip()
            if not raw:
                raise ValueError(f"{name} expression is empty")
            try:
                validate_expression(raw)
            except ExprError as exc:
                raise ValueError(f"{name}: {exc}") from exc
            setattr(self, name, raw)
        return self


@router.post("/backtest")
async def run(payload: BacktestIn, request: Request) -> dict[str, Any]:
    history = getattr(request.app.state, "history_service", None)
    if history is None:  # pragma: no cover - always wired by create_app
        raise HTTPException(
            status_code=503,
            detail={"code": "unavailable", "message": "history service is not running"},
        )

    timeframe = Timeframe(payload.timeframe)
    end = utc_now()
    start = end - timedelta(days=payload.lookback_days)
    try:
        result = await history.get_history(
            payload.symbol, timeframe, start, end, adjusted=True
        )
    except AllProvidersFailed as exc:
        raise HTTPException(
            status_code=status.HTTP_503_SERVICE_UNAVAILABLE,
            detail={"code": "upstream_unavailable", "message": str(exc)},
        ) from exc
    except ValueError as exc:
        raise HTTPException(
            status_code=400,
            detail={"code": "invalid_request", "message": str(exc)},
        ) from exc

    candles = completed_bars(result.candles, timeframe, end)
    if len(candles) < 3:
        raise HTTPException(
            status_code=400,
            detail={
                "code": "insufficient_history",
                "message": (
                    "not enough completed bars for this window; "
                    "try a longer lookback or a smaller timeframe"
                ),
            },
        )
    try:
        run_result = run_backtest(
            candles,
            entry=payload.entry,
            exit=payload.exit,
            initial_cash=payload.initial_cash,
            position_pct=payload.position_pct,
            fees_bps=payload.fees_bps,
            slippage_bps=payload.slippage_bps,
            timeframe=timeframe,
        )
    except BacktestError as exc:
        raise HTTPException(
            status_code=400,
            detail={"code": "invalid_backtest", "message": str(exc)},
        ) from exc

    run_result["providers"] = list(result.providers)
    run_result["adjusted"] = bool(result.adjusted)
    run_result["stale"] = bool(result.stale)
    return run_result
