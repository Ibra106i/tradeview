"""Watchlist CRUD backed by sqlite."""

from __future__ import annotations

from fastapi import APIRouter, HTTPException, Request, Response, status
from pydantic import BaseModel, Field, field_validator

from app.models import validate_symbol
from app.profiles import for_request
from app.storage.state_db import (
    DuplicateWatchlist,
    DuplicateWatchlistItem,
    WatchlistNotFound,
)

router = APIRouter(tags=["watchlists"])


class WatchlistCreate(BaseModel):
    name: str = Field(min_length=1, max_length=64)
    description: str | None = Field(default=None, max_length=280)

    @field_validator("name")
    @classmethod
    def _clean(cls, value: str) -> str:
        clean = value.strip()
        if not clean:
            raise ValueError("name must not be empty")
        return clean


class WatchlistUpdate(BaseModel):
    name: str | None = Field(default=None, min_length=1, max_length=64)
    description: str | None = Field(default=None, max_length=280)

    @field_validator("name")
    @classmethod
    def _clean(cls, value: str | None) -> str | None:
        if value is None:
            return None
        clean = value.strip()
        if not clean:
            raise ValueError("name must not be empty")
        return clean


class WatchlistItemCreate(BaseModel):
    symbol: str

    @field_validator("symbol")
    @classmethod
    def _normalize(cls, value: str) -> str:
        return validate_symbol(value)


class WatchlistOut(BaseModel):
    id: int
    name: str
    description: str | None = None
    items: list[str]


class WatchlistListOut(BaseModel):
    watchlists: list[WatchlistOut]


@router.get("/watchlists", response_model=WatchlistListOut)
async def list_watchlists(request: Request) -> WatchlistListOut:
    db = for_request(request).db
    return WatchlistListOut(watchlists=db.list_watchlists())


@router.get("/watchlists/{watchlist_id}", response_model=WatchlistOut)
async def get_watchlist(watchlist_id: int, request: Request) -> WatchlistOut:
    db = for_request(request).db
    try:
        return WatchlistOut(**db.get_watchlist(watchlist_id))
    except WatchlistNotFound as exc:
        raise HTTPException(
            status_code=404, detail={"code": "not_found", "message": str(exc)}
        ) from exc


@router.post(
    "/watchlists", response_model=WatchlistOut, status_code=status.HTTP_201_CREATED
)
async def create_watchlist(payload: WatchlistCreate, request: Request) -> WatchlistOut:
    db = for_request(request).db
    try:
        created = db.create_watchlist(payload.name, payload.description)
    except DuplicateWatchlist as exc:
        raise HTTPException(
            status_code=409, detail={"code": "duplicate_watchlist", "message": str(exc)}
        ) from exc
    except ValueError as exc:
        raise HTTPException(
            status_code=400, detail={"code": "invalid_watchlist", "message": str(exc)}
        ) from exc
    return WatchlistOut(**created)


@router.post("/watchlists/{watchlist_id}/items", response_model=WatchlistOut)
async def add_item(
    watchlist_id: int, payload: WatchlistItemCreate, request: Request
) -> WatchlistOut:
    db = for_request(request).db
    try:
        return WatchlistOut(**db.add_item(watchlist_id, payload.symbol))
    except WatchlistNotFound as exc:
        raise HTTPException(
            status_code=404, detail={"code": "not_found", "message": str(exc)}
        ) from exc
    except DuplicateWatchlistItem as exc:
        raise HTTPException(
            status_code=409, detail={"code": "duplicate_item", "message": str(exc)}
        ) from exc


@router.delete("/watchlists/{watchlist_id}/items/{symbol}", response_model=WatchlistOut)
async def remove_item(
    watchlist_id: int, symbol: str, request: Request, response: Response
) -> WatchlistOut:
    try:
        clean_symbol = validate_symbol(symbol)
    except ValueError as exc:
        raise HTTPException(
            status_code=400, detail={"code": "invalid_symbol", "message": str(exc)}
        ) from exc

    db = for_request(request).db
    try:
        return WatchlistOut(**db.remove_item(watchlist_id, clean_symbol))
    except WatchlistNotFound as exc:
        raise HTTPException(
            status_code=404, detail={"code": "not_found", "message": str(exc)}
        ) from exc


@router.patch("/watchlists/{watchlist_id}", response_model=WatchlistOut)
async def rename_watchlist(
    watchlist_id: int, payload: WatchlistUpdate, request: Request
) -> WatchlistOut:
    if payload.name is None and payload.description is None:
        raise HTTPException(
            status_code=400,
            detail={"code": "invalid_watchlist", "message": "provide name or description"},
        )
    db = for_request(request).db
    try:
        return WatchlistOut(
            **db.update_watchlist(
                watchlist_id, name=payload.name, description=payload.description
            )
        )
    except WatchlistNotFound as exc:
        raise HTTPException(
            status_code=404, detail={"code": "not_found", "message": str(exc)}
        ) from exc
    except DuplicateWatchlist as exc:
        raise HTTPException(
            status_code=409, detail={"code": "duplicate_watchlist", "message": str(exc)}
        ) from exc
    except ValueError as exc:
        raise HTTPException(
            status_code=400, detail={"code": "invalid_watchlist", "message": str(exc)}
        ) from exc


@router.delete("/watchlists/{watchlist_id}", status_code=status.HTTP_204_NO_CONTENT)
async def delete_watchlist(watchlist_id: int, request: Request) -> Response:
    db = for_request(request).db
    try:
        db.delete_watchlist(watchlist_id)
    except WatchlistNotFound as exc:
        raise HTTPException(
            status_code=404, detail={"code": "not_found", "message": str(exc)}
        ) from exc
    return Response(status_code=status.HTTP_204_NO_CONTENT)
