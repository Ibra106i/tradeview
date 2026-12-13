"""Paper-trading API: account, orders, positions, fills and performance.

Every response is a simulation over delayed quotes. Nothing here places a real
order, and the payloads say so with ``simulated`` / ``prices_delayed``.
"""

from __future__ import annotations

from typing import Any, Literal

from fastapi import APIRouter, HTTPException, Query, Request, status
from pydantic import BaseModel, Field, field_validator

from app.profiles import for_request
from app.services.paper import NoPaperAccount, PaperError, PaperOrderNotFound
from app.storage.paper import PaperConflict, PaperNotFound

router = APIRouter(tags=["paper"])


class AccountCreate(BaseModel):
    starting_cash: float = Field(default=100_000.0, gt=0, le=100_000_000)
    base_currency: str = Field(default="USD", min_length=3, max_length=3)

    @field_validator("base_currency")
    @classmethod
    def _upper(cls, value: str) -> str:
        return value.upper()


class ResetIn(BaseModel):
    confirm: Literal[True]
    starting_cash: float | None = Field(default=None, gt=0, le=100_000_000)


class FundsIn(BaseModel):
    amount: float = Field(description="Positive deposits, negative withdrawals")
    note: str | None = Field(default=None, max_length=120)


class OrderIn(BaseModel):
    symbol: str = Field(min_length=1, max_length=24)
    side: Literal["buy", "sell"]
    order_type: Literal["market", "limit", "stop", "stop_limit"] = "market"
    qty: float | None = Field(default=None, gt=0, le=1_000_000)
    notional: float | None = Field(default=None, gt=0, le=100_000_000)
    limit_price: float | None = Field(default=None, gt=0)
    stop_price: float | None = Field(default=None, gt=0)
    tif: Literal["day", "gtc"] = "day"
    take_profit: float | None = Field(default=None, gt=0)
    stop_loss: float | None = Field(default=None, gt=0)
    client_order_id: str | None = Field(default=None, min_length=8, max_length=64)
    # Replay: fill at the historical bar the user was looking at instead of the
    # live delayed quote. Fills are labelled `replay` so the ledger stays honest.
    replay_price: float | None = Field(default=None, gt=0)


def _error(exc: Exception, code: str, status_code: int) -> HTTPException:
    return HTTPException(
        status_code=status_code, detail={"code": code, "message": str(exc)}
    )


def _translate(exc: Exception) -> HTTPException:
    if isinstance(exc, PaperError):
        return _error(exc, exc.code, exc.status_code)
    if isinstance(exc, PaperConflict):
        return _error(exc, "paper_conflict", status.HTTP_409_CONFLICT)
    if isinstance(exc, PaperNotFound):
        return _error(exc, "not_found", status.HTTP_404_NOT_FOUND)
    return _error(exc, "paper_error", status.HTTP_400_BAD_REQUEST)


def _service(request: Request):
    """The signed-in profile's ledger, so two accounts never share fills."""
    return for_request(request).paper


@router.get("/paper/account")
async def get_account(request: Request) -> dict[str, Any]:
    service = _service(request)
    try:
        return await service.overview()
    except NoPaperAccount as exc:
        raise _translate(exc) from exc


@router.post("/paper/account", status_code=status.HTTP_201_CREATED)
async def create_account(payload: AccountCreate, request: Request) -> dict[str, Any]:
    service = _service(request)
    try:
        service.create_account(payload.starting_cash, payload.base_currency)
        return await service.overview()
    except (PaperError, PaperConflict) as exc:
        raise _translate(exc) from exc


@router.post("/paper/account/reset")
async def reset_account(payload: ResetIn, request: Request) -> dict[str, Any]:
    service = _service(request)
    try:
        service.reset_account(payload.starting_cash)
        return await service.overview()
    except (PaperError, PaperNotFound) as exc:
        raise _translate(exc) from exc


@router.post("/paper/account/funds")
async def funds(payload: FundsIn, request: Request) -> dict[str, Any]:
    service = _service(request)
    try:
        service.deposit(payload.amount)
        return await service.overview()
    except (PaperError, PaperNotFound) as exc:
        raise _translate(exc) from exc


@router.get("/paper/account/funds")
async def list_funds(request: Request) -> dict[str, Any]:
    service = _service(request)
    try:
        return {"flows": service.cash_flows()}
    except NoPaperAccount as exc:
        raise _translate(exc) from exc


@router.post("/paper/orders", status_code=status.HTTP_201_CREATED)
async def submit_order(payload: OrderIn, request: Request) -> dict[str, Any]:
    service = _service(request)
    try:
        return await service.submit(payload.model_dump())
    except (PaperError, PaperConflict, PaperNotFound) as exc:
        raise _translate(exc) from exc


@router.post("/paper/positions/{symbol}/close")
async def close_position(symbol: str, request: Request) -> dict[str, Any]:
    service = _service(request)
    try:
        return await service.close_position(symbol)
    except ValueError as exc:
        raise _error(exc, "invalid_symbol", status.HTTP_400_BAD_REQUEST) from exc
    except (PaperError, PaperConflict, PaperNotFound) as exc:
        raise _translate(exc) from exc


@router.get("/paper/orders")
async def list_orders(
    request: Request,
    status_filter: str | None = Query(default=None, alias="status"),
    symbol: str | None = None,
    limit: int = Query(default=200, ge=1, le=1000),
) -> dict[str, Any]:
    service = _service(request)
    try:
        rows = service.orders(
            status=status_filter,
            symbol=symbol.upper() if symbol else None,
            limit=limit,
        )
        return {"orders": rows}
    except (PaperError, PaperNotFound) as exc:
        raise _translate(exc) from exc


@router.get("/paper/orders/{order_id}")
async def get_order(order_id: int, request: Request) -> dict[str, Any]:
    service = _service(request)
    try:
        return service.order(order_id)
    except PaperNotFound as exc:
        raise _translate(PaperOrderNotFound(str(exc))) from exc
    except PaperError as exc:
        raise _translate(exc) from exc


@router.delete("/paper/orders/{order_id}")
async def cancel_order(order_id: int, request: Request) -> dict[str, Any]:
    service = _service(request)
    try:
        return service.cancel(order_id)
    except PaperNotFound as exc:
        raise _translate(PaperOrderNotFound(str(exc))) from exc
    except PaperError as exc:
        raise _translate(exc) from exc


@router.get("/paper/positions")
async def list_positions(request: Request) -> dict[str, Any]:
    service = _service(request)
    try:
        overview = await service.overview()
    except NoPaperAccount as exc:
        raise _translate(exc) from exc
    return {
        "positions": overview["positions"],
        "positions_value": overview["positions_value"],
        "as_of": overview["as_of"],
        "simulated": True,
        "prices_delayed": True,
    }


@router.get("/paper/fills")
async def list_fills(
    request: Request,
    symbol: str | None = None,
    limit: int = Query(default=200, ge=1, le=1000),
) -> dict[str, Any]:
    service = _service(request)
    try:
        rows = service.fills(symbol=symbol.upper() if symbol else None, limit=limit)
        return {"fills": rows}
    except NoPaperAccount as exc:
        raise _translate(exc) from exc


@router.get("/paper/performance")
async def performance(
    request: Request,
    window: Literal["1m", "3m", "1y", "all"] = "all",
) -> dict[str, Any]:
    service = _service(request)
    try:
        return await service.performance(window)
    except NoPaperAccount as exc:
        raise _translate(exc) from exc


@router.post("/paper/mark")
async def mark(request: Request) -> dict[str, Any]:
    """Force reconciliation and a snapshot, then return the fresh account."""
    service = _service(request)
    try:
        overview = await service.overview()
    except NoPaperAccount as exc:
        raise _translate(exc) from exc
    return {"ok": True, "equity": overview["equity"], "as_of": overview["as_of"]}
