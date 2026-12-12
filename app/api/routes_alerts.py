"""Price-alert API backed by sqlite.

Alerts are evaluated by ``AlertService`` on a background loop, so they fire
while no browser tab is open. Every payload states ``delivery: "in_app"``:
there is no email, push or webhook channel, and events carry ``delivered:
false`` instead of claiming otherwise.
"""

from __future__ import annotations

from typing import Any, Literal

from fastapi import APIRouter, HTTPException, Query, Request, status
from pydantic import BaseModel, Field, field_validator

from app.models import utc_now, validate_symbol
from app.services.alerts import CONDITIONS, parse_expiration
from app.storage.alerts import AlertNotFound

router = APIRouter(tags=["alerts"])

Condition = Literal["cross", "cross_up", "cross_down", "greater", "less"]
Resolution = Literal["1m", "5m", "15m", "30m", "1h", "1d"]
DELIVERY = "in_app"


class AlertCreate(BaseModel):
    symbol: str = Field(min_length=1, max_length=32)
    price: float = Field(gt=0)
    condition: Condition = "cross"
    name: str | None = Field(default=None, max_length=120)
    message: str | None = Field(default=None, max_length=500)
    resolution: Resolution = "1m"
    expiration: str | None = Field(default=None, max_length=40)
    auto_deactivate: bool = True

    @field_validator("symbol")
    @classmethod
    def _symbol(cls, value: str) -> str:
        return validate_symbol(value)


class AlertUpdate(BaseModel):
    name: str | None = Field(default=None, max_length=120)
    message: str | None = Field(default=None, max_length=500)
    expiration: str | None = Field(default=None, max_length=40)
    resolution: Resolution | None = None
    auto_deactivate: bool | None = None


class AlertIds(BaseModel):
    alert_ids: list[int] = Field(min_length=1, max_length=500)


def _translate(exc: AlertNotFound) -> HTTPException:
    return HTTPException(
        status_code=status.HTTP_404_NOT_FOUND,
        detail={"code": "not_found", "message": str(exc)},
    )


def _store(request: Request):
    return request.app.state.alert_store


@router.get("/alerts")
async def list_alerts(
    request: Request,
    symbol: str | None = Query(default=None),
    active: bool | None = Query(default=None),
    ids: str | None = Query(default=None, description="Comma-separated alert ids"),
) -> dict[str, Any]:
    store = _store(request)
    clean_symbol = validate_symbol(symbol) if symbol else None
    parsed_ids: list[int] | None = None
    if ids:
        try:
            parsed_ids = [int(part) for part in ids.split(",") if part.strip()]
        except ValueError as exc:
            raise HTTPException(
                status_code=400,
                detail={"code": "invalid_argument", "message": "ids must be integers"},
            ) from exc
    rows = store.list(symbol=clean_symbol, active=active, ids=parsed_ids)
    return {
        "alerts": rows,
        "count": len(rows),
        "delivery": DELIVERY,
        "as_of": utc_now().isoformat(),
    }


@router.post("/alerts", status_code=status.HTTP_201_CREATED)
async def create_alert(payload: AlertCreate, request: Request) -> dict[str, Any]:
    store = _store(request)
    try:
        expires = parse_expiration(payload.expiration)
    except ValueError as exc:
        raise HTTPException(
            status_code=400,
            detail={"code": "invalid_argument", "message": str(exc)},
        ) from exc
    row = store.create(
        {
            **payload.model_dump(exclude={"expiration"}),
            "expires_at": expires,
        }
    )
    return {**row, "delivery": DELIVERY, "evaluated_by": "server"}


@router.patch("/alerts/{alert_id}")
async def update_alert(
    alert_id: int, payload: AlertUpdate, request: Request
) -> dict[str, Any]:
    store = _store(request)
    changes = payload.model_dump(exclude_unset=True)
    if not changes:
        raise HTTPException(
            status_code=400,
            detail={"code": "invalid_argument", "message": "no fields to update"},
        )
    if "expiration" in changes:
        try:
            changes["expires_at"] = parse_expiration(changes.pop("expiration"))
        except ValueError as exc:
            raise HTTPException(
                status_code=400,
                detail={"code": "invalid_argument", "message": str(exc)},
            ) from exc
    try:
        return {**store.update(alert_id, changes), "delivery": DELIVERY}
    except AlertNotFound as exc:
        raise _translate(exc) from exc


@router.delete("/alerts")
async def delete_alerts(payload: AlertIds, request: Request) -> dict[str, Any]:
    store = _store(request)
    deleted = store.delete(payload.alert_ids)
    return {"deleted": deleted, "alert_ids": payload.alert_ids, "delivery": DELIVERY}


@router.post("/alerts/stop")
async def stop_alerts(payload: AlertIds, request: Request) -> dict[str, Any]:
    store = _store(request)
    updated = store.set_active(payload.alert_ids, False)
    return {
        "updated": updated,
        "alert_ids": payload.alert_ids,
        "active": False,
        "alerts": store.list(ids=payload.alert_ids),
    }


@router.post("/alerts/restart")
async def restart_alerts(payload: AlertIds, request: Request) -> dict[str, Any]:
    store = _store(request)
    updated = store.set_active(payload.alert_ids, True)
    return {
        "updated": updated,
        "alert_ids": payload.alert_ids,
        "active": True,
        "alerts": store.list(ids=payload.alert_ids),
    }


@router.get("/alerts/log")
async def alerts_log(
    request: Request,
    days: int = Query(default=7, ge=1, le=90),
    symbol: str | None = Query(default=None),
    limit: int = Query(default=100, ge=1, le=1000),
) -> dict[str, Any]:
    store = _store(request)
    clean_symbol = validate_symbol(symbol) if symbol else None
    events = store.events(days=days, symbol=clean_symbol, limit=limit)
    return {
        "events": events,
        "count": len(events),
        "days": days,
        "delivery": DELIVERY,
        "as_of": utc_now().isoformat(),
    }


__all__ = ["CONDITIONS", "router"]
