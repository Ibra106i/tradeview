"""Quote cache and batch fan-out.

Yahoo is fast enough per symbol but a watchlist refresh must not issue 30 separate
HTTP calls from the browser. This service keeps a short-lived per-symbol cache,
asks the registry for one batch first, then fills any holes individually and finally
falls back to the best cached candle when every provider is down.

Quotes are delayed by nature on the free feeds. ``is_delayed`` travels with every
row so the UI can say so honestly.
"""

from __future__ import annotations

import asyncio
import logging
import time
from datetime import datetime
from typing import Any, Callable

import pandas as pd

from app.models import AdjustmentBasis, Quote, Timeframe, utc_now
from app.providers.base import AllProvidersFailed
from app.providers.registry import ProviderRegistry
from app.storage.candles import CandleStore

log = logging.getLogger(__name__)

_FALLBACK_TIMEFRAMES = (Timeframe.M1, Timeframe.M5, Timeframe.M15, Timeframe.M30, Timeframe.H1, Timeframe.D1)
_MAX_CONCURRENT_SINGLE = 6


class QuoteService:
    def __init__(
        self,
        registry: ProviderRegistry,
        store: CandleStore,
        *,
        ttl_seconds: float = 10.0,
        stale_seconds: float = 900.0,
        clock: Callable[[], float] = time.monotonic,
    ):
        self.registry = registry
        self.store = store
        self.ttl_seconds = max(1.0, float(ttl_seconds))
        self.stale_seconds = max(self.ttl_seconds, float(stale_seconds))
        self._clock = clock
        self._cache: dict[str, tuple[float, Quote]] = {}
        self._lock = asyncio.Lock()

    # ------------------------------------------------------------------ public
    async def get_quotes(self, symbols: list[str]) -> tuple[dict[str, Quote], dict[str, str], datetime]:
        ordered = list(dict.fromkeys(symbols))
        now = self._clock()
        result: dict[str, Quote] = {}
        missing: list[str] = []

        for symbol in ordered:
            cached = self._cache.get(symbol)
            if cached is not None and now - cached[0] <= self.ttl_seconds:
                result[symbol] = cached[1]
            else:
                missing.append(symbol)

        errors: dict[str, str] = {}
        if missing:
            async with self._lock:
                # Another request may have filled the cache while we waited.
                fresh_now = self._clock()
                still_missing: list[str] = []
                for symbol in missing:
                    cached = self._cache.get(symbol)
                    if cached is not None and fresh_now - cached[0] <= self.ttl_seconds:
                        result[symbol] = cached[1]
                    else:
                        still_missing.append(symbol)

                if still_missing:
                    batch = await self.registry.get_quotes(still_missing)
                    stamp = self._clock()
                    for symbol, quote in batch.items():
                        self._cache[symbol] = (stamp, quote)
                        result[symbol] = quote
                    remaining = [symbol for symbol in still_missing if symbol not in batch]
                    if remaining:
                        filled, failures = await self._fill_individually(remaining)
                        result.update(filled)
                        errors.update(failures)

        # Serve a stale cache entry rather than a hard failure when possible.
        for symbol in ordered:
            if symbol in result:
                continue
            cached = self._cache.get(symbol)
            if cached is not None and self._clock() - cached[0] <= self.stale_seconds:
                result[symbol] = cached[1].model_copy(update={"stale": True})
                continue
            fallback = self.cached_candle_quote(symbol)
            if fallback is not None:
                result[symbol] = fallback
                errors.setdefault(symbol, "served from candle cache")
            else:
                errors.setdefault(symbol, "no quote available")

        ordered_result = {symbol: result[symbol] for symbol in ordered if symbol in result}
        return ordered_result, errors, utc_now()

    async def get_quote(self, symbol: str) -> Quote | None:
        quotes, _errors, _ts = await self.get_quotes([symbol])
        return quotes.get(symbol)

    # ----------------------------------------------------------------- private
    async def _fill_individually(self, symbols: list[str]) -> tuple[dict[str, Quote], dict[str, str]]:
        semaphore = asyncio.Semaphore(_MAX_CONCURRENT_SINGLE)
        filled: dict[str, Quote] = {}
        failures: dict[str, str] = {}

        async def one(symbol: str) -> None:
            async with semaphore:
                try:
                    quote = await self.registry.get_quote(symbol)
                except AllProvidersFailed as exc:
                    failures[symbol] = str(exc)
                    return
                except Exception as exc:  # noqa: BLE001 - keep the batch alive
                    failures[symbol] = f"{type(exc).__name__}: {exc}"
                    return
                self._cache[symbol] = (self._clock(), quote)
                filled[symbol] = quote

        await asyncio.gather(*(one(symbol) for symbol in symbols))
        return filled, failures

    def cached_candle_quote(self, symbol: str) -> Quote | None:
        for timeframe in _FALLBACK_TIMEFRAMES:
            try:
                frame = self.store.read(symbol, timeframe)
            except Exception:  # noqa: BLE001 - schema errors must not break quotes
                continue
            if frame.empty:
                continue
            row = frame.iloc[-1]
            fetched_raw = row.get("fetched_at")
            fetched_at = (
                fetched_raw.to_pydatetime(warn=False)
                if fetched_raw is not None and not pd.isna(fetched_raw)
                else row["ts"].to_pydatetime()
            )
            basis = str(row.get("adjustment_basis") or AdjustmentBasis.RAW.value)
            return Quote(
                symbol=symbol,
                price=float(row["close"]),
                ts=row["ts"].to_pydatetime(),
                open=float(row["open"]),
                high=float(row["high"]),
                low=float(row["low"]),
                volume=float(row["volume"]),
                provider=str(row["provider"]),
                fetched_at=fetched_at,
                is_delayed=True,
                adjustment_basis=AdjustmentBasis(basis),
                stale=True,
            )
        return None

    def invalidate(self, symbol: str | None = None) -> None:
        if symbol is None:
            self._cache.clear()
        else:
            self._cache.pop(symbol.upper(), None)

    def stats(self) -> dict[str, Any]:
        return {
            "cached_symbols": len(self._cache),
            "ttl_seconds": self.ttl_seconds,
        }


__all__ = ["QuoteService"]
