"""Price-alert API backed by sqlite.

Alerts are evaluated by ``AlertService`` on a background loop, so they fire
while no browser tab is open. Each alert picks its delivery channels: in-app
(always available), email (when SMTP is configured on the server) and webhook
(with a per-alert URL). Fired events queue delivery rows that ``AlertDelivery``
sends, retries and logs. ``delivery`` on a row is the comma-joined channel list.
"""

from __future__ import annotations

import time
from typing import Any, Literal
from urllib.parse import urlsplit

from fastapi import APIRouter, HTTPException, Query, Request, status
from pydantic import BaseModel, Field, field_validator, model_validator

from app.models import Timeframe, utc_now, validate_symbol
from app.services.alert_delivery import CHANNELS, mask_text_urls, mask_webhook_target
from app.services.alerts import (
    CONDITIONS,
    completed_bars,
    expression_lookback,
    parse_expiration,
)
from app.services.expr import ExprError, evaluate_condition, validate_expression
from app.profiles import for_request
from app.storage.alerts import AlertNotFound

router = APIRouter(tags=["alerts"])

Condition = Literal["cross", "cross_up", "cross_down", "greater", "less"]
Resolution = Literal["1m", "5m", "15m", "30m", "1h", "1d"]
Kind = Literal["price", "drawing", "indicator", "expression"]
Channel = Literal["in_app", "email", "webhook"]
DELIVERY = "in_app"
TEST_RATE_LIMIT = 20
TEST_RATE_WINDOW_SECONDS = 60.0


class _RateLimiter:
    def __init__(self, limit: int, window: float):
        self.limit = limit
        self.window = window
        self._hits: dict[str, list[float]] = {}

    def allow(self, key: str) -> tuple[bool, float]:
        now = time.monotonic()
        cutoff = now - self.window
        hits = [stamp for stamp in self._hits.get(key, []) if stamp > cutoff]
        if len(hits) >= self.limit:
            self._hits[key] = hits
            return False, max(0.0, self.window - (now - hits[0]))
        hits.append(now)
        self._hits[key] = hits
        return True, 0.0


def _limiter(request: Request) -> _RateLimiter:
    limiter = getattr(request.app.state, "alert_rate_limiter", None)
    if limiter is None:
        limiter = _RateLimiter(TEST_RATE_LIMIT, TEST_RATE_WINDOW_SECONDS)
        request.app.state.alert_rate_limiter = limiter
    return limiter


def _enforce_rate(request: Request, action: str) -> None:
    """Small per-profile limit for endpoints that send or retry deliveries."""
    profile = for_request(request).slug
    allowed, retry_after = _limiter(request).allow(f"{profile}:{action}")
    if allowed:
        return
    seconds = max(1, int(retry_after) + 1)
    raise HTTPException(
        status_code=status.HTTP_429_TOO_MANY_REQUESTS,
        detail={
            "code": "rate_limited",
            "message": f"too many {action} requests; try again in {seconds} seconds",
        },
        headers={"Retry-After": str(seconds)},
    )


def _clean_channels(raw: Any, webhook_url: Any) -> tuple[list[str], str | None]:
    channels: list[str] = []
    for item in raw or []:
        if item not in CHANNELS:
            raise ValueError(f"channel must be one of {', '.join(CHANNELS)}")
        if item not in channels:
            channels.append(item)
    if not channels:
        raise ValueError("channels must contain at least one channel")
    url = webhook_url.strip() if isinstance(webhook_url, str) and webhook_url.strip() else None
    if url:
        try:
            parts = urlsplit(url)
            valid = bool(parts.hostname) and parts.scheme.lower() in ("http", "https")
            credentials = parts.username is not None or parts.password is not None
        except ValueError as exc:
            raise ValueError("webhook_url is not a valid URL") from exc
        if not valid:
            raise ValueError("webhook_url must start with http:// or https:// and include a host")
        if credentials:
            raise ValueError("webhook_url must not include credentials")
    if "webhook" in channels and not url:
        raise ValueError("webhook_url is required when webhook delivery is selected")
    return channels, url


def _mask_delivery(row: dict[str, Any]) -> dict[str, Any]:
    masked = dict(row)
    if masked.get("channel") == "webhook" and masked.get("target"):
        masked["target"] = mask_webhook_target(masked["target"])
    if masked.get("last_error"):
        masked["last_error"] = mask_text_urls(masked["last_error"])
    return masked


def _delivery_summary(rows: list[dict[str, Any]]) -> str:
    seen: set[str] = set()
    for row in rows:
        channels = row.get("channels") or []
        if channels:
            seen.update(str(item) for item in channels)
        elif row.get("channel"):
            seen.add(str(row["channel"]))
    if not seen:
        return DELIVERY
    ordered = [name for name in CHANNELS if name in seen]
    return ",".join(ordered) or DELIVERY


class AlertCreate(BaseModel):
    symbol: str = Field(min_length=1, max_length=32)
    # A price (or drawn) level needs `price`; an indicator alert carries its
    # condition in `expression`, which the server evaluates.
    price: float | None = Field(default=None, gt=0)
    condition: Condition = "cross"
    kind: Kind = "price"
    expression: str | None = Field(default=None, max_length=2000)
    cooldown_seconds: int = Field(default=0, ge=0, le=86_400)
    name: str | None = Field(default=None, max_length=120)
    message: str | None = Field(default=None, max_length=500)
    resolution: Resolution = "1m"
    expiration: str | None = Field(default=None, max_length=40)
    auto_deactivate: bool | None = None
    channels: list[Channel] = Field(default_factory=lambda: ["in_app"], max_length=len(CHANNELS))
    webhook_url: str | None = Field(default=None, max_length=500)

    @field_validator("symbol")
    @classmethod
    def _symbol(cls, value: str) -> str:
        return validate_symbol(value)

    @model_validator(mode="after")
    def _shape(self) -> "AlertCreate":
        expression_kind = self.kind in ("indicator", "expression")
        if expression_kind:
            raw = (self.expression or "").strip()
            if not raw:
                raise ValueError("expression is required for indicator alerts")
            try:
                validate_expression(raw)
            except ExprError as exc:
                raise ValueError(str(exc)) from exc
            self.expression = raw
        elif self.price is None:
            raise ValueError("price is required for price and drawing alerts")
        if self.auto_deactivate is None:
            # A level is a one-shot event; an indicator condition keeps watching.
            self.auto_deactivate = not expression_kind
        cleaned, url = _clean_channels(self.channels, self.webhook_url)
        self.channels = cleaned  # type: ignore[assignment]
        self.webhook_url = url
        return self


class AlertUpdate(BaseModel):
    name: str | None = Field(default=None, max_length=120)
    message: str | None = Field(default=None, max_length=500)
    expiration: str | None = Field(default=None, max_length=40)
    resolution: Resolution | None = None
    auto_deactivate: bool | None = None
    expression: str | None = Field(default=None, max_length=2000)
    cooldown_seconds: int | None = Field(default=None, ge=0, le=86_400)
    channels: list[Channel] | None = Field(default=None, max_length=len(CHANNELS))
    webhook_url: str | None = Field(default=None, max_length=500)


class DeliveryRetry(BaseModel):
    event_ids: list[int] | None = Field(default=None, max_length=500)


class AlertPreview(BaseModel):
    symbol: str = Field(min_length=1, max_length=32)
    expression: str = Field(min_length=1, max_length=2000)
    resolution: Resolution = "1m"

    @field_validator("symbol")
    @classmethod
    def _symbol(cls, value: str) -> str:
        return validate_symbol(value)


class AlertIds(BaseModel):
    alert_ids: list[int] = Field(min_length=1, max_length=500)


def _translate(exc: AlertNotFound) -> HTTPException:
    return HTTPException(
        status_code=status.HTTP_404_NOT_FOUND,
        detail={"code": "not_found", "message": str(exc)},
    )


def _store(request: Request):
    """Alerts belong to the signed-in profile."""
    return for_request(request).alert_store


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
        "delivery": _delivery_summary(rows),
        "channels": list(CHANNELS),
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
    return {**row, "evaluated_by": "server"}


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
    if "expression" in changes:
        raw = changes["expression"]
        expression = raw.strip() if isinstance(raw, str) else ""
        if not expression:
            raise HTTPException(
                status_code=400,
                detail={"code": "invalid_expression", "message": "expression is empty"},
            )
        try:
            validate_expression(expression)
        except ExprError as exc:
            raise HTTPException(
                status_code=400,
                detail={"code": "invalid_expression", "message": str(exc)},
            ) from exc
        changes["expression"] = expression
    try:
        current = store.get(alert_id)
    except AlertNotFound as exc:
        raise _translate(exc) from exc
    if "channels" in changes or "webhook_url" in changes:
        raw_channels = changes.get("channels", current.get("channels") or ["in_app"])
        raw_url = changes.get("webhook_url", current.get("webhook_url"))
        try:
            cleaned, url = _clean_channels(raw_channels, raw_url)
        except ValueError as exc:
            raise HTTPException(
                status_code=400,
                detail={"code": "invalid_argument", "message": str(exc)},
            ) from exc
        changes["channels"] = cleaned
        changes["webhook_url"] = url
    try:
        return store.update(alert_id, changes)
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


@router.post("/alerts/preview")
async def preview_alert(payload: AlertPreview, request: Request) -> dict[str, Any]:
    """Evaluate an expression against current history without saving it.

    The manager UI calls this to show the latest value and whether the
    condition is true right now, so a typo is caught before the alert exists.
    """
    try:
        validate_expression(payload.expression)
    except ExprError as exc:
        raise HTTPException(
            status_code=400,
            detail={"code": "invalid_expression", "message": str(exc)},
        ) from exc

    history = getattr(request.app.state, "history_service", None)
    if history is None:  # pragma: no cover - always wired by create_app
        raise HTTPException(
            status_code=503,
            detail={"code": "unavailable", "message": "history service is not running"},
        )
    timeframe = Timeframe(payload.resolution)
    now = utc_now()
    result = await history.get_history(
        payload.symbol,
        timeframe,
        now - expression_lookback(timeframe),
        now,
        adjusted=True,
    )
    bars = completed_bars(result.candles, timeframe, now)
    if not bars:
        return {
            "valid": True,
            "symbol": payload.symbol,
            "expression": payload.expression,
            "resolution": payload.resolution,
            "fires": False,
            "latest": None,
            "previous": None,
            "value": None,
            "close": None,
            "bar_at": None,
            "bars": 0,
            "as_of": now.isoformat(),
        }
    try:
        outcome = evaluate_condition(payload.expression, bars)
    except ExprError as exc:  # pragma: no cover - validated above
        raise HTTPException(
            status_code=400,
            detail={"code": "invalid_expression", "message": str(exc)},
        ) from exc
    return {
        "valid": True,
        "symbol": payload.symbol,
        "expression": payload.expression,
        "resolution": payload.resolution,
        "fires": outcome.fires,
        "latest": outcome.latest,
        "previous": outcome.previous,
        "value": outcome.value,
        "close": outcome.close,
        "bar_at": outcome.bar_ts.isoformat() if outcome.bar_ts else None,
        "bars": outcome.bars,
        "as_of": now.isoformat(),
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
        "delivery": _delivery_summary(events),
        "as_of": utc_now().isoformat(),
    }


@router.get("/alerts/channels")
async def alert_channels(request: Request) -> dict[str, Any]:
    """Which delivery channels this server can send on right now."""
    profile = for_request(request)
    delivery = profile.alerts.delivery
    config = delivery.config if delivery is not None else None
    status = config.channel_status() if config is not None else [
        {"channel": "in_app", "available": True, "configured": True}
    ]
    return {
        "channels": status,
        "max_attempts": int(getattr(config, "max_attempts", 3)),
        "retry_seconds": float(getattr(config, "retry_seconds", 0.0)),
        "as_of": utc_now().isoformat(),
    }


@router.get("/alerts/deliveries")
async def alert_deliveries(
    request: Request,
    days: int = Query(default=7, ge=1, le=90),
    alert_id: int | None = Query(default=None, ge=1),
    limit: int = Query(default=200, ge=1, le=1000),
) -> dict[str, Any]:
    store = _store(request)
    rows = [_mask_delivery(row) for row in store.deliveries(days=days, alert_id=alert_id, limit=limit)]
    return {
        "deliveries": rows,
        "count": len(rows),
        "days": days,
        "as_of": utc_now().isoformat(),
    }


@router.post("/alerts/deliveries/retry")
async def retry_deliveries(payload: DeliveryRetry, request: Request) -> dict[str, Any]:
    _enforce_rate(request, "delivery retry")
    profile = for_request(request)
    store = profile.alert_store
    retried = store.retry_deliveries(payload.event_ids)
    delivery = profile.alerts.delivery
    attempted = await delivery.process_pending() if delivery is not None else []
    return {
        "retried": retried,
        "attempted": len(attempted),
        "deliveries": [_mask_delivery(row) for row in store.deliveries(days=7, limit=200)],
        "as_of": utc_now().isoformat(),
    }


@router.post("/alerts/{alert_id}/test")
async def test_alert_delivery(alert_id: int, request: Request) -> dict[str, Any]:
    _enforce_rate(request, "alert test")
    profile = for_request(request)
    store = profile.alert_store
    try:
        alert = store.get(alert_id)
    except AlertNotFound as exc:
        raise _translate(exc) from exc
    delivery = profile.alerts.delivery
    if delivery is None:  # pragma: no cover - always wired by build_profiles
        raise HTTPException(
            status_code=503,
            detail={"code": "unavailable", "message": "delivery service is not running"},
        )
    results = await delivery.send_test(alert)
    results = [_mask_delivery(item) for item in results]
    return {
        "alert_id": alert_id,
        "results": results,
        "delivered": all(item.get("status") == "delivered" for item in results),
        "as_of": utc_now().isoformat(),
    }


__all__ = ["CONDITIONS", "router"]
