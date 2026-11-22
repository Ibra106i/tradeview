"""Liveness plus per-provider breaker state."""

from __future__ import annotations

from typing import Any

from fastapi import APIRouter, Request
from pydantic import BaseModel

router = APIRouter(tags=["health"])


class HealthOut(BaseModel):
    status: str


class ProvidersHealthOut(BaseModel):
    providers: list[dict[str, Any]]


@router.get("/health", response_model=HealthOut)
async def health() -> HealthOut:
    return HealthOut(status="ok")


@router.get("/health/providers", response_model=ProvidersHealthOut)
async def providers_health(request: Request) -> ProvidersHealthOut:
    registry = request.app.state.registry
    return ProvidersHealthOut(providers=registry.health())
