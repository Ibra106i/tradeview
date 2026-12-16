"""Chart-drawing API backed by the signed-in profile's sqlite file.

The browser keeps a localStorage copy for instant paint and offline use. On
first contact for a symbol the server has ``initialized: false``, the browser
uploads its local list, and from then on the server copy wins.
"""

from __future__ import annotations

import json
from typing import Any, Literal

from fastapi import APIRouter, HTTPException, Query, Request, status
from pydantic import BaseModel, Field, field_validator

from app.models import utc_now, validate_symbol
from app.profiles import for_request

router = APIRouter(tags=["drawings"])

Adjust = Literal["adj", "raw"]
DRAWING_TYPES = frozenset(
    {"trend", "hline", "rect", "fib", "channel", "pitchfork", "brush", "text"}
)
MAX_DRAWINGS = 500
MAX_DRAWING_BYTES = 200_000


class DrawingsIn(BaseModel):
    drawings: list[dict[str, Any]] = Field(default_factory=list, max_length=MAX_DRAWINGS)

    @field_validator("drawings")
    @classmethod
    def _shapes(cls, value: list[dict[str, Any]]) -> list[dict[str, Any]]:
        seen: set[str] = set()
        for item in value:
            if not isinstance(item, dict):
                raise ValueError("each drawing must be an object")
            drawing_id = item.get("id")
            if not isinstance(drawing_id, str) or not (1 <= len(drawing_id) <= 64):
                raise ValueError("each drawing needs an id of 1 to 64 characters")
            if drawing_id in seen:
                raise ValueError(f"duplicate drawing id {drawing_id!r}")
            seen.add(drawing_id)
            if item.get("type") not in DRAWING_TYPES:
                raise ValueError(f"unknown drawing type {item.get('type')!r}")
            if len(json.dumps(item, ensure_ascii=False)) > MAX_DRAWING_BYTES:
                raise ValueError(f"drawing {drawing_id!r} is too large")
        return value


def _clean_symbol(symbol: str) -> str:
    try:
        return validate_symbol(symbol)
    except ValueError as exc:
        raise HTTPException(
            status_code=422,
            detail={"code": "invalid_symbol", "message": str(exc)},
        ) from exc


def _store(request: Request):
    """Drawings belong to the signed-in profile."""
    return for_request(request).drawing_store


@router.get("/drawings/{symbol}")
async def get_drawings(
    symbol: str,
    request: Request,
    adjust: Adjust = Query(default="adj"),
) -> dict[str, Any]:
    store = _store(request)
    payload = store.get(_clean_symbol(symbol), adjust)
    payload["as_of"] = utc_now().isoformat()
    return payload


@router.put("/drawings/{symbol}")
async def put_drawings(
    symbol: str,
    payload: DrawingsIn,
    request: Request,
    adjust: Adjust = Query(default="adj"),
) -> dict[str, Any]:
    store = _store(request)
    saved = store.replace(_clean_symbol(symbol), adjust, payload.drawings)
    saved["as_of"] = utc_now().isoformat()
    return saved


@router.delete("/drawings/{symbol}")
async def clear_drawings(
    symbol: str,
    request: Request,
    adjust: Adjust = Query(default="adj"),
) -> dict[str, Any]:
    store = _store(request)
    saved = store.replace(_clean_symbol(symbol), adjust, [])
    saved["as_of"] = utc_now().isoformat()
    return saved


__all__ = ["DRAWING_TYPES", "MAX_DRAWINGS", "router"]
