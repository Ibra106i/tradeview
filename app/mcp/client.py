"""Async HTTP client for the local Terminal API.

The adapter never touches providers or storage directly. One place translates
transport failures into the stable codes agents understand, so every tool gets
the same behaviour.
"""

from __future__ import annotations

import asyncio
import time
from typing import Any
from urllib.parse import urlsplit

import httpx

from app.mcp.config import McpConfig


def _start_command(base_url: str) -> str:
    """The command that would start the terminal this client expects.

    The hint has to name the port the client actually dials: telling an agent to
    start :8000 when ``TRADEVIEW_BASE_URL`` points at :8013 sends it chasing a
    process that would not fix the error.
    """
    parts = urlsplit(base_url)
    port = parts.port or (443 if parts.scheme == "https" else 80)
    return f"uvicorn app.main:app --port {port}"


class TerminalError(Exception):
    """Base class for errors that become ``isError`` tool results."""

    code = "terminal_error"

    def __init__(self, message: str, *, code: str | None = None, details: Any = None):
        super().__init__(message)
        if code:
            self.code = code
        self.details = details


class TerminalNotRunning(TerminalError):
    code = "terminal_not_running"


class ResponseTooLarge(TerminalError):
    code = "response_too_large"


class ApiError(TerminalError):
    """The Terminal answered with its documented error envelope."""

    def __init__(
        self,
        message: str,
        *,
        code: str = "api_error",
        status: int | None = None,
        details: Any = None,
    ):
        super().__init__(message, code=code, details=details)
        self.status = status


class TokenBucket:
    """Small async token bucket. One process, one upstream, five calls a second."""

    def __init__(self, rate: float, capacity: float | None = None):
        self.rate = max(0.1, float(rate))
        self.capacity = max(1.0, capacity if capacity is not None else self.rate)
        self._tokens = self.capacity
        self._updated = time.monotonic()
        self._lock = asyncio.Lock()

    async def acquire(self) -> None:
        async with self._lock:
            while True:
                now = time.monotonic()
                elapsed = now - self._updated
                self._updated = now
                self._tokens = min(self.capacity, self._tokens + elapsed * self.rate)
                if self._tokens >= 1:
                    self._tokens -= 1
                    return
                await asyncio.sleep((1 - self._tokens) / self.rate)


def _error_from_payload(status: int, payload: Any) -> ApiError:
    code = f"http_{status}"
    message = f"Terminal API returned HTTP {status}"
    if isinstance(payload, dict):
        envelope = payload.get("detail") or payload.get("error") or payload
        if isinstance(envelope, dict):
            code = str(envelope.get("code") or code)
            message = str(envelope.get("message") or message)
        elif isinstance(envelope, str):
            message = envelope
    return ApiError(message, code=code, status=status, details=payload)


class TerminalClient:
    def __init__(
        self,
        config: McpConfig | None = None,
        *,
        transport: httpx.AsyncBaseTransport | None = None,
    ):
        self.config = config or McpConfig.from_env()
        self._bucket = TokenBucket(self.config.rps)
        headers = {}
        if self.config.upstream_token:
            headers["authorization"] = f"Bearer {self.config.upstream_token}"
        self._http = httpx.AsyncClient(
            base_url=self.config.base_url,
            timeout=self.config.timeout_seconds,
            headers=headers,
            transport=transport,
        )

    async def aclose(self) -> None:
        await self._http.aclose()

    async def request(
        self,
        method: str,
        path: str,
        *,
        params: dict[str, Any] | None = None,
        json: dict[str, Any] | None = None,
        retry: bool = True,
    ) -> dict[str, Any]:
        await self._bucket.acquire()
        try:
            response = await self._http.request(method, path, params=params, json=json)
        except (httpx.ConnectError, httpx.ConnectTimeout, httpx.ReadError) as exc:
            raise TerminalNotRunning(
                f"cannot reach the Terminal at {self.config.base_url}; start it with "
                f"`{_start_command(self.config.base_url)}`",
                details=str(exc),
            ) from exc
        except httpx.HTTPError as exc:
            raise ApiError(f"HTTP transport error: {exc}", code="transport_error") from exc

        if response.status_code == 503 and retry:
            # The provider chain has a breaker; one short retry rides out a blip.
            await asyncio.sleep(0.15)
            return await self.request(
                method, path, params=params, json=json, retry=False
            )

        raw = response.content
        if len(raw) > self.config.max_upstream_bytes:
            raise ResponseTooLarge(
                f"response is {len(raw)} bytes; the upstream cap is {self.config.max_upstream_bytes}"
            )

        try:
            payload = response.json() if raw else {}
        except ValueError:
            # A non-JSON error page must still surface as ``http_<status>``; only a
            # successful response with a non-JSON body is a protocol violation.
            payload = None

        if response.status_code >= 400:
            raise _error_from_payload(response.status_code, payload)
        if payload is None:
            raise ApiError(
                "Terminal returned a non-JSON payload",
                code="invalid_response",
                status=response.status_code,
            )
        if not isinstance(payload, dict):
            raise ApiError("Terminal returned a non-object JSON payload", code="invalid_response")
        return payload

    async def get(self, path: str, **params: Any) -> dict[str, Any]:
        clean = {key: value for key, value in params.items() if value is not None}
        return await self.request("GET", path, params=clean or None)

    async def post(self, path: str, body: dict[str, Any] | None = None) -> dict[str, Any]:
        return await self.request("POST", path, json=body or {})

    async def patch(self, path: str, body: dict[str, Any]) -> dict[str, Any]:
        return await self.request("PATCH", path, json=body)

    async def delete(self, path: str, body: dict[str, Any] | None = None) -> dict[str, Any]:
        return await self.request("DELETE", path, json=body)


__all__ = [
    "ApiError",
    "ResponseTooLarge",
    "TerminalClient",
    "TerminalError",
    "TerminalNotRunning",
    "TokenBucket",
]
