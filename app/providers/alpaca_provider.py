"""Alpaca market data provider (REST via httpx, no SDK).

Free "Basic" plan facts (verified against docs.alpaca.markets, see NOTES.md):
  * equities feed = ``iex`` only (a single venue)
  * history since 2016-01-01, and timestamps within the latest 15 minutes are refused
  * 200 requests/minute per account

The limiter uses a deliberately small burst capacity: with capacity equal to the
whole per-minute budget, an idle client could spend 200 tokens instantly and then
another 200 over the following minute, i.e. ~2x the documented limit in a rolling
minute. Small capacity + continuous refill keeps any 60 s window at or under the
limit.

When ``ALPACA_KEY_ID``/``ALPACA_SECRET`` are absent the provider registers as
disabled instead of crashing.
"""

from __future__ import annotations

import asyncio
import logging
import time
from datetime import datetime, timezone
from typing import Any, Awaitable, Callable

import httpx

from app.models import (
    AdjustmentBasis,
    Candle,
    CorporateAction,
    ProviderCapabilities,
    Quote,
    Timeframe,
    to_utc,
    utc_now,
)
from app.providers.base import MarketDataProvider, ProviderError

log = logging.getLogger(__name__)

BASE_URL = "https://data.alpaca.markets"
# Documented floor for every Alpaca historical endpoint, expressed as a date.
HISTORY_START = datetime(2016, 1, 1, tzinfo=timezone.utc)
_BAR_PAGE_LIMIT = 10_000
# Small enough that burst + refill cannot exceed the per-minute budget.
MAX_BURST = 5.0


class TokenBucket:
    """Async token bucket so we never exceed Alpaca's per-minute quota."""

    def __init__(
        self,
        rate_per_minute: int,
        *,
        capacity: float | None = None,
        clock: Callable[[], float] = time.monotonic,
        sleep: Callable[[float], Awaitable[None]] = asyncio.sleep,
    ):
        if rate_per_minute <= 0:
            raise ValueError("rate_per_minute must be positive")
        self.rate_per_second = rate_per_minute / 60.0
        self.capacity = float(
            capacity if capacity is not None else min(MAX_BURST, float(rate_per_minute))
        )
        self._tokens = self.capacity
        self._updated = clock()
        self._clock = clock
        self._sleep = sleep
        self._lock = asyncio.Lock()

    @property
    def tokens(self) -> float:
        return self._tokens

    def _refill(self) -> None:
        now = self._clock()
        elapsed = max(0.0, now - self._updated)
        self._updated = now
        self._tokens = min(self.capacity, self._tokens + elapsed * self.rate_per_second)

    async def acquire(self, tokens: float = 1.0) -> None:
        async with self._lock:
            while True:
                self._refill()
                # Float refill can land a hair below 1.0 (e.g. 0.3s * 200/60),
                # which would otherwise loop forever on microscopic sleeps.
                if self._tokens >= tokens - 1e-9:
                    self._tokens = max(0.0, self._tokens - tokens)
                    return
                deficit = tokens - self._tokens
                await self._sleep(deficit / self.rate_per_second + 1e-6)


class AlpacaProvider(MarketDataProvider):
    name = "alpaca"

    def __init__(
        self,
        key_id: str | None,
        secret: str | None,
        *,
        feed: str = "iex",
        rate_limit_per_minute: int = 200,
        timeout_seconds: float = 20.0,
        transport: httpx.AsyncBaseTransport | None = None,
    ):
        self._key_id = key_id
        self._secret = secret
        self.feed = feed or "iex"
        self.enabled = bool(key_id and secret)
        self._limiter = TokenBucket(rate_limit_per_minute)
        self._timeout = timeout_seconds
        self._transport = transport
        self._client: httpx.AsyncClient | None = None

    # ------------------------------------------------------------------ http
    def _get_client(self) -> httpx.AsyncClient:
        if self._client is None:
            self._client = httpx.AsyncClient(
                base_url=BASE_URL,
                timeout=self._timeout,
                transport=self._transport,
                headers={
                    "APCA-API-KEY-ID": self._key_id or "",
                    "APCA-API-SECRET-KEY": self._secret or "",
                    "Accept": "application/json",
                },
            )
        return self._client

    async def aclose(self) -> None:
        if self._client is not None:
            await self._client.aclose()
            self._client = None

    async def _get(self, path: str, params: dict[str, Any]) -> dict[str, Any]:
        if not self.enabled:
            raise ProviderError(self.name, "provider disabled (missing API keys)", retryable=False)
        await self._limiter.acquire()
        try:
            response = await self._get_client().get(path, params=params)
        except httpx.HTTPError as exc:
            raise ProviderError(self.name, f"transport error: {exc}") from exc

        if response.status_code == 429:
            raise ProviderError(self.name, "rate limited by Alpaca (HTTP 429)")
        if response.status_code >= 400:
            snippet = response.text[:200] if response.text else ""
            raise ProviderError(
                self.name,
                f"HTTP {response.status_code}: {snippet}",
                retryable=response.status_code >= 500,
            )
        try:
            return response.json()
        except ValueError as exc:
            raise ProviderError(self.name, "response was not JSON") from exc

    # ------------------------------------------------------------ interface
    def capabilities(self) -> ProviderCapabilities:
        return ProviderCapabilities(
            name=self.name,
            supported_timeframes=list(Timeframe),
            max_lookback_days={},
            history_start=HISTORY_START,
            # adjustment=raw is requested below, so nothing is pre-adjusted.
            adjustment_basis=AdjustmentBasis.RAW,
            is_delayed=True,
            supports_quotes=True,
            supports_corporate_actions=True,
            notes=(
                "Free Basic plan: IEX feed only (a single venue, not consolidated), "
                "history from 2016-01-01, most recent 15 minutes unavailable, "
                "200 REST calls/minute with a small burst window."
            ),
        )

    async def get_candles(
        self, symbol: str, timeframe: Timeframe, start: datetime, end: datetime
    ) -> list[Candle]:
        params: dict[str, Any] = {
            "timeframe": timeframe.alpaca_timeframe,
            "start": to_utc(start).isoformat().replace("+00:00", "Z"),
            "end": to_utc(end).isoformat().replace("+00:00", "Z"),
            "limit": _BAR_PAGE_LIMIT,
            "adjustment": "raw",
            "feed": self.feed,
        }

        fetched_at = utc_now()
        collected: list[dict[str, Any]] = []
        page_token: str | None = None
        try:
            while True:
                page_params = dict(params)
                if page_token:
                    page_params["page_token"] = page_token
                payload = await self._get(f"/v2/stocks/{symbol}/bars", page_params)
                collected.extend(payload.get("bars") or [])
                page_token = payload.get("next_page_token")
                if not page_token:
                    break
        except ProviderError:
            raise
        except Exception as exc:  # noqa: BLE001 - provider boundary
            raise ProviderError(self.name, f"get_candles failed: {exc}") from exc

        candles = [
            Candle(
                symbol=symbol,
                ts=_parse_ts(bar["t"], self.name),
                open=float(bar["o"]),
                high=float(bar["h"]),
                low=float(bar["l"]),
                close=float(bar["c"]),
                volume=float(bar.get("v") or 0.0),
                provider=self.name,
                fetched_at=fetched_at,
                is_delayed=True,
                adjustment_basis=AdjustmentBasis.RAW,
            )
            for bar in collected
        ]
        candles.sort(key=lambda candle: candle.ts)
        return candles

    async def get_quote(self, symbol: str) -> Quote:
        payload = await self._get(f"/v2/stocks/{symbol}/snapshot", {"feed": self.feed})
        trade = payload.get("latestTrade") or {}
        minute = payload.get("minuteBar") or {}
        daily = payload.get("dailyBar") or {}
        prev = payload.get("prevDailyBar") or {}

        price = trade.get("p") or minute.get("c") or daily.get("c")
        if price is None:
            raise ProviderError(self.name, f"snapshot for {symbol} had no price")
        stamp = trade.get("t") or minute.get("t") or daily.get("t")

        return Quote(
            symbol=symbol,
            price=float(price),
            ts=_parse_ts(stamp, self.name) if stamp else utc_now(),
            open=_opt_float(daily.get("o")),
            high=_opt_float(daily.get("h")),
            low=_opt_float(daily.get("l")),
            previous_close=_opt_float(prev.get("c")),
            volume=_opt_float(daily.get("v")),
            provider=self.name,
            fetched_at=utc_now(),
            is_delayed=True,
            adjustment_basis=AdjustmentBasis.RAW,
        )

    async def get_corporate_actions(self, symbol: str) -> list[CorporateAction]:
        payload = await self._get(
            "/v1/corporate-actions",
            {
                "symbols": symbol,
                "types": "forward_split,reverse_split,cash_dividend",
                "limit": 1000,
            },
        )
        block = payload.get("corporate_actions") or {}
        fetched_at = utc_now()
        actions: list[CorporateAction] = []

        for kind in ("forward_splits", "reverse_splits"):
            for item in block.get(kind) or []:
                new_rate = _opt_float(item.get("new_rate"))
                old_rate = _opt_float(item.get("old_rate"))
                if not new_rate or not old_rate:
                    continue
                effective = item.get("ex_date") or item.get("process_date")
                if not effective:
                    continue
                actions.append(
                    CorporateAction(
                        symbol=symbol,
                        ts=_parse_ts(effective, self.name),
                        action_type="split",
                        ratio=new_rate / old_rate,
                        provider=self.name,
                        fetched_at=fetched_at,
                        is_delayed=False,
                        adjustment_basis=AdjustmentBasis.RAW,
                    )
                )

        for item in block.get("cash_dividends") or []:
            amount = _opt_float(item.get("rate"))
            effective = item.get("ex_date")
            if not amount or not effective:
                continue
            actions.append(
                CorporateAction(
                    symbol=symbol,
                    ts=_parse_ts(effective, self.name),
                    action_type="dividend",
                    cash_amount=amount,
                    provider=self.name,
                    fetched_at=fetched_at,
                    is_delayed=False,
                    adjustment_basis=AdjustmentBasis.RAW,
                )
            )

        actions.sort(key=lambda action: action.ts)
        return actions


def _parse_ts(raw: Any, provider: str) -> datetime:
    if not isinstance(raw, str):
        raise ProviderError(provider, f"unparseable timestamp {raw!r}", retryable=False)
    text = raw.replace("Z", "+00:00")
    try:
        return to_utc(datetime.fromisoformat(text))
    except ValueError as exc:
        raise ProviderError(provider, f"unparseable timestamp {raw!r}", retryable=False) from exc


def _opt_float(value: Any) -> float | None:
    try:
        if value is None:
            return None
        return float(value)
    except (TypeError, ValueError):
        return None
