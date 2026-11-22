"""yfinance provider.

yfinance is an unofficial scraper of Yahoo Finance and breaks regularly, so every
call is wrapped: blocking work runs in a thread and *all* exceptions become
``ProviderError``.
"""

from __future__ import annotations

import asyncio
import logging
from datetime import datetime
from typing import Any

import pandas as pd

from app.models import (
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

# Documented, deliberately conservative limits. Yahoo's real limits shift without notice.
MAX_LOOKBACK_DAYS: dict[str, int] = {
    Timeframe.M1.value: 7,
    Timeframe.M5.value: 60,
    Timeframe.M15.value: 60,
    Timeframe.H1.value: 60,
    Timeframe.D1.value: 365 * 20,
}


def _fetch_history_frame(
    symbol: str,
    interval: str,
    start: datetime,
    end: datetime,
) -> pd.DataFrame:
    """Blocking yfinance call. Isolated so tests can monkeypatch it."""
    import yfinance as yf

    ticker = yf.Ticker(symbol)
    try:
        return ticker.history(
            start=start,
            end=end,
            interval=interval,
            auto_adjust=False,
            actions=False,
            raise_errors=False,
        )
    except (TypeError, ValueError):
        # Older yfinance builds reject tz-aware bounds; retry with naive UTC strings.
        return ticker.history(
            start=start.strftime("%Y-%m-%d %H:%M:%S"),
            end=end.strftime("%Y-%m-%d %H:%M:%S"),
            interval=interval,
            auto_adjust=False,
            actions=False,
            raise_errors=False,
        )


def _fetch_fast_info(symbol: str) -> dict[str, Any]:
    """Blocking best-effort snapshot. Isolated so tests can monkeypatch it."""
    import yfinance as yf

    info = yf.Ticker(symbol).fast_info
    return {
        "price": info["last_price"],
        "previous_close": info["previous_close"],
        "open": info["open"],
        "high": info["day_high"],
        "low": info["day_low"],
        "volume": info["last_volume"],
    }


def _fetch_actions_frame(symbol: str) -> pd.DataFrame:
    """Blocking corporate actions (dividends + splits). Isolated for tests."""
    import yfinance as yf

    return yf.Ticker(symbol).actions


def _frame_to_candles(
    frame: pd.DataFrame | None, symbol: str, provider: str, is_delayed: bool
) -> list[Candle]:
    """Normalize a yfinance history frame into raw Candle models."""
    if frame is None or len(frame) == 0:
        return []

    fetched_at = utc_now()
    candles: list[Candle] = []
    for ts, row in frame.iterrows():
        stamp = pd.Timestamp(ts)
        if stamp.tzinfo is None:
            # Daily bars can come back date-only; treat as UTC midnight.
            stamp = stamp.tz_localize("UTC")
        else:
            stamp = stamp.tz_convert("UTC")
        volume = row.get("Volume", 0)
        candles.append(
            Candle(
                symbol=symbol,
                ts=to_utc(stamp.to_pydatetime()),
                open=float(row["Open"]),
                high=float(row["High"]),
                low=float(row["Low"]),
                close=float(row["Close"]),
                volume=0.0 if pd.isna(volume) else float(volume),
                provider=provider,
                fetched_at=fetched_at,
                is_delayed=is_delayed,
            )
        )
    candles.sort(key=lambda candle: candle.ts)
    return candles


class YFinanceProvider(MarketDataProvider):
    name = "yfinance"
    enabled = True

    def capabilities(self) -> ProviderCapabilities:
        return ProviderCapabilities(
            name=self.name,
            supported_timeframes=list(Timeframe),
            max_lookback_days=dict(MAX_LOOKBACK_DAYS),
            is_delayed=True,
            supports_quotes=True,
            supports_corporate_actions=True,
            notes=(
                "Unofficial Yahoo Finance wrapper; no SLA and it breaks. Intraday "
                "history is shallow (~7 days for 1m, ~60 days for 5m/15m/1h), so "
                "intraday data must accumulate locally over time. Quotes are "
                "delayed/indicative and may be missing outside market hours."
            ),
        )

    async def get_candles(
        self, symbol: str, timeframe: Timeframe, start: datetime, end: datetime
    ) -> list[Candle]:
        try:
            frame = await asyncio.to_thread(
                _fetch_history_frame,
                symbol,
                timeframe.yfinance_interval,
                to_utc(start),
                to_utc(end),
            )
            return _frame_to_candles(frame, symbol, self.name, is_delayed=False)
        except Exception as exc:  # noqa: BLE001 - provider boundary
            raise ProviderError(self.name, f"get_candles failed: {exc}") from exc

    async def get_quote(self, symbol: str) -> Quote:
        try:
            info = await asyncio.to_thread(_fetch_fast_info, symbol)
            price = info.get("price")
            if price is None:
                raise ValueError("empty fast_info")
            return Quote(
                symbol=symbol,
                price=float(price),
                previous_close=_opt_float(info.get("previous_close")),
                open=_opt_float(info.get("open")),
                high=_opt_float(info.get("high")),
                low=_opt_float(info.get("low")),
                volume=_opt_float(info.get("volume")),
                ts=utc_now(),
                provider=self.name,
                fetched_at=utc_now(),
                is_delayed=True,
            )
        except Exception as exc:  # noqa: BLE001 - provider boundary
            raise ProviderError(self.name, f"get_quote failed: {exc}") from exc

    async def get_corporate_actions(self, symbol: str) -> list[CorporateAction]:
        try:
            frame = await asyncio.to_thread(_fetch_actions_frame, symbol)
            return _frame_to_actions(frame, symbol, self.name)
        except Exception as exc:  # noqa: BLE001 - provider boundary
            raise ProviderError(self.name, f"get_corporate_actions failed: {exc}") from exc


def _opt_float(value: Any) -> float | None:
    try:
        if value is None or pd.isna(value):
            return None
        return float(value)
    except (TypeError, ValueError):
        return None


def _frame_to_actions(
    frame: pd.DataFrame | None, symbol: str, provider: str
) -> list[CorporateAction]:
    if frame is None or len(frame) == 0:
        return []

    fetched_at = utc_now()
    actions: list[CorporateAction] = []
    for ts, row in frame.iterrows():
        stamp = pd.Timestamp(ts)
        if stamp.tzinfo is None:
            stamp = stamp.tz_localize("UTC")
        else:
            stamp = stamp.tz_convert("UTC")
        effective = to_utc(stamp.to_pydatetime())

        split = row.get("Stock Splits", 0)
        if split is not None and not pd.isna(split) and float(split) > 0:
            actions.append(
                CorporateAction(
                    symbol=symbol,
                    ts=effective,
                    action_type="split",
                    ratio=float(split),
                    provider=provider,
                    fetched_at=fetched_at,
                    is_delayed=False,
                )
            )

        dividend = row.get("Dividends", 0)
        if dividend is not None and not pd.isna(dividend) and float(dividend) > 0:
            actions.append(
                CorporateAction(
                    symbol=symbol,
                    ts=effective,
                    action_type="dividend",
                    cash_amount=float(dividend),
                    provider=provider,
                    fetched_at=fetched_at,
                    is_delayed=False,
                )
            )

    actions.sort(key=lambda action: action.ts)
    return actions
