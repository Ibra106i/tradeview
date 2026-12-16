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
MAX_TOTAL_BYTES = 1_000_000
MAX_DEPTH = 8
MAX_BRUSH_POINTS = 2000
ALLOWED_KEYS = frozenset(
    {
        "id", "type", "tf", "scope", "visible",
        "p", "p1", "p2", "p3",
        "t", "t1", "t2", "t3",
        "text", "points",
    }
)
POINT_KEYS = frozenset({"t", "p"})


def _check_depth(value: Any, limit: int = MAX_DEPTH) -> None:
    stack: list[tuple[Any, int]] = [(value, 1)]
    while stack:
        node, depth = stack.pop()
        if depth > limit:
            raise ValueError(f"drawing data is nested deeper than {limit} levels")
        if isinstance(node, dict):
            children = node.values()
        elif isinstance(node, list):
            children = node
        else:
            continue
        for child in children:
            if isinstance(child, (dict, list)):
                stack.append((child, depth + 1))


class DrawingsIn(BaseModel):
    drawings: list[dict[str, Any]] = Field(default_factory=list, max_length=MAX_DRAWINGS)

    @field_validator("drawings")
    @classmethod
    def _shapes(cls, value: list[dict[str, Any]]) -> list[dict[str, Any]]:
        seen: set[str] = set()
        total = 0
        for item in value:
            if not isinstance(item, dict):
                raise ValueError("each drawing must be an object")
            extra = set(item) - ALLOWED_KEYS
            if extra:
                raise ValueError(
                    "unknown drawing field(s): " + ", ".join(sorted(extra))
                )
            _check_depth(item)
            drawing_id = item.get("id")
            if not isinstance(drawing_id, str) or not (1 <= len(drawing_id) <= 64):
                raise ValueError("each drawing needs an id of 1 to 64 characters")
            if drawing_id in seen:
                raise ValueError(f"duplicate drawing id {drawing_id!r}")
            seen.add(drawing_id)
            if item.get("type") not in DRAWING_TYPES:
                raise ValueError(f"unknown drawing type {item.get('type')!r}")
            if item.get("type") == "brush":
                points = item.get("points")
                if not isinstance(points, list):
                    raise ValueError("brush drawing needs a points list")
                if len(points) > MAX_BRUSH_POINTS:
                    raise ValueError(
                        f"brush drawing has more than {MAX_BRUSH_POINTS} points"
                    )
                for point in points:
                    if not isinstance(point, dict) or set(point) - POINT_KEYS:
                        raise ValueError("brush points may only contain t and p")
            try:
                encoded = json.dumps(item, ensure_ascii=False, allow_nan=False)
            except (TypeError, ValueError, RecursionError) as exc:
                raise ValueError(f"drawing {drawing_id!r} is not valid JSON data") from exc
            size = len(encoded.encode("utf-8"))
            if size > MAX_DRAWING_BYTES:
                raise ValueError(f"drawing {drawing_id!r} is too large")
            total += size
            if total > MAX_TOTAL_BYTES:
                raise ValueError(
                    f"drawings payload is larger than {MAX_TOTAL_BYTES} bytes"
                )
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
