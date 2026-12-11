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
from app.services.markets import daily_stamp, market_for_symbol

log = logging.getLogger(__name__)

# Yahoo uses a dash for share classes; the app's canonical form uses a dot.
YAHOO_ALIASES: dict[str, str] = {"BRK.B": "BRK-B", "BF.B": "BF-B"}


def yahoo_symbol(symbol: str) -> str:
    return YAHOO_ALIASES.get(symbol.upper(), symbol.upper())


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

    ticker = yf.Ticker(yahoo_symbol(symbol))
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

    info = yf.Ticker(yahoo_symbol(symbol)).fast_info
    return {
        "price": info["last_price"],
        "previous_close": info["previous_close"],
        "open": info["open"],
        "high": info["day_high"],
        "low": info["day_low"],
        "volume": info["last_volume"],
    }


def _latest_daily_row(symbol: str) -> dict[str, float] | None:
    """Newest daily bar for venues where Yahoo's snapshot price is stale.

    ``fast_info.last_price`` for ``.KA`` tickers can point at a year-old print
    (OGDC.KA reported 131.87 while every bar said 291.62). The daily bar is the
    same series the chart draws, so prefer it outside the US.
    """
    import yfinance as yf

    try:
        frame = yf.Ticker(yahoo_symbol(symbol)).history(
            period="5d",
            interval="1d",
            auto_adjust=False,
            actions=False,
            raise_errors=False,
        )
    except Exception:  # noqa: BLE001 - keep the snapshot path as fallback
        return None
    if frame is None or frame.empty:
        return None
    row = frame.iloc[-1]
    close = row.get("Close")
    if close is None or pd.isna(close):
        return None
    return {
        "price": float(close),
        "open": _opt_float(row.get("Open")),
        "high": _opt_float(row.get("High")),
        "low": _opt_float(row.get("Low")),
        "volume": _opt_float(row.get("Volume")),
    }


def _fetch_actions_frame(symbol: str) -> pd.DataFrame:
    """Blocking corporate actions (dividends + splits). Isolated for tests."""
    import yfinance as yf

    return yf.Ticker(yahoo_symbol(symbol)).actions


def _fast_value(info: object, key: str) -> Any:
    try:
        return info[key]  # type: ignore[index]
    except Exception:  # noqa: BLE001 - FastInfo raises bare KeyError
        return None


def _fetch_quote_row(symbol: str) -> Quote | None:
    """Blocking snapshot for one ticker. Isolated so tests can monkeypatch it."""
    import yfinance as yf

    info = yf.Ticker(yahoo_symbol(symbol)).fast_info
    price = _fast_value(info, "last_price")
    venue = market_for_symbol(symbol)
    bar = _latest_daily_row(symbol) if venue.code != "US" else None
    if bar:
        price = bar["price"]
    if price is None:
        return None
    previous_close = _opt_float(_fast_value(info, "previous_close"))
    volume = _opt_float(_fast_value(info, "last_volume"))
    return Quote(
        symbol=symbol,
        price=float(price),
        previous_close=previous_close,
        open=bar["open"] if bar else _opt_float(_fast_value(info, "open")),
        high=bar["high"] if bar else _opt_float(_fast_value(info, "day_high")),
        low=bar["low"] if bar else _opt_float(_fast_value(info, "day_low")),
        volume=bar["volume"] if bar and bar["volume"] is not None else volume,
        ts=utc_now(),
        provider="yfinance",
        fetched_at=utc_now(),
        is_delayed=True,
        adjustment_basis=AdjustmentBasis.RAW,
        currency=venue.currency,
        market=venue.code,
    )


def _fetch_quote_rows(symbols: list[str], max_workers: int = 8) -> dict[str, Quote]:
    """Batch snapshots with a small thread pool (Yahoo is per-symbol here)."""
    from concurrent.futures import ThreadPoolExecutor

    results: dict[str, Quote] = {}

    def work(symbol: str) -> tuple[str, Quote | None, str | None]:
        try:
            return symbol, _fetch_quote_row(symbol), None
        except Exception as exc:  # noqa: BLE001 - one bad ticker must not kill the batch
            return symbol, None, f"{type(exc).__name__}: {exc}"

    workers = max(1, min(int(max_workers), 12, len(symbols) or 1))
    with ThreadPoolExecutor(max_workers=workers) as pool:
        for symbol, quote, error in pool.map(work, symbols):
            if quote is not None:
                results[symbol] = quote
            elif error:
                log.info("yfinance batch quote failed for %s: %s", symbol, error[:180])
    return results


def _frame_to_candles(
    frame: pd.DataFrame | None,
    symbol: str,
    timeframe: Timeframe,
    provider: str,
    is_delayed: bool,
    basis: AdjustmentBasis,
) -> list[Candle]:
    """Normalize a yfinance history frame into raw Candle models."""
    if frame is None or len(frame) == 0:
        return []

    fetched_at = utc_now()
    market = market_for_symbol(symbol)
    candles: list[Candle] = []
    for ts, row in frame.iterrows():
        stamp = pd.Timestamp(ts)
        if stamp.tzinfo is None:
            stamp = stamp.tz_localize("UTC")
        else:
            stamp = stamp.tz_convert("UTC")
        # Daily bars are stored at local midnight so the timestamp names the
        # trading day (Yahoo stamps them at the opening bell).
        candle_ts = (
            daily_stamp(market, stamp.to_pydatetime())
            if timeframe == Timeframe.D1
            else to_utc(stamp.to_pydatetime())
        )
        volume = row.get("Volume", 0)
        candles.append(
            Candle(
                symbol=symbol,
                ts=candle_ts,
                open=float(row["Open"]),
                high=float(row["High"]),
                low=float(row["Low"]),
                close=float(row["Close"]),
                volume=0.0 if pd.isna(volume) else float(volume),
                provider=provider,
                fetched_at=fetched_at,
                is_delayed=is_delayed,
                adjustment_basis=basis,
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
            # Yahoo already divides history for splits (and adjusts dividend
            # amounts). Verified live: NVDA 2024-03-05 was a $0.04 dividend and
            # Yahoo reports 0.004 after the 10:1 split; the 2024-06-05 close is
            # 122.44 rather than the ~1,224 actually traded.
            adjustment_basis=AdjustmentBasis.SPLIT_ADJUSTED,
            is_delayed=True,
            supports_quotes=True,
            supports_corporate_actions=True,
            notes=(
                "Unofficial Yahoo Finance wrapper; no SLA and it breaks. Prices and "
                "dividend amounts are SPLIT_ADJUSTED (never apply splits twice). "
                "Intraday "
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
            return _frame_to_candles(
                frame,
                symbol,
                timeframe,
                self.name,
                is_delayed=True,
                basis=AdjustmentBasis.SPLIT_ADJUSTED,
            )
        except Exception as exc:  # noqa: BLE001 - provider boundary
            raise ProviderError(self.name, f"get_candles failed: {exc}") from exc

    async def get_quote(self, symbol: str) -> Quote:
        """One retry, and never leak a raw dict key into the error message.

        ``fast_info`` intermittently raises ``KeyError('currentTradingPeriod')``
        when Yahoo's quote endpoint is throttled or partially available.
        """
        last_error: Exception | None = None
        for attempt in range(2):
            try:
                info = await asyncio.to_thread(_fetch_fast_info, symbol)
                price = info.get("price")
                venue = market_for_symbol(symbol)
                bar = (
                    await asyncio.to_thread(_latest_daily_row, symbol)
                    if venue.code != "US"
                    else None
                )
                if bar:
                    price = bar["price"]
                if price is None:
                    raise ValueError("snapshot had no last price")
                return Quote(
                    symbol=symbol,
                    price=float(price),
                    previous_close=_opt_float(info.get("previous_close")),
                    open=bar["open"] if bar else _opt_float(info.get("open")),
                    high=bar["high"] if bar else _opt_float(info.get("high")),
                    low=bar["low"] if bar else _opt_float(info.get("low")),
                    volume=(
                        bar["volume"]
                        if bar and bar["volume"] is not None
                        else _opt_float(info.get("volume"))
                    ),
                    ts=utc_now(),
                    provider=self.name,
                    fetched_at=utc_now(),
                    is_delayed=True,
                    adjustment_basis=AdjustmentBasis.RAW,
                    currency=venue.currency,
                    market=venue.code,
                )
            except (KeyError, TypeError, ValueError) as exc:
                last_error = exc
                if attempt == 0:
                    await asyncio.sleep(0.25)
            except Exception as exc:  # noqa: BLE001 - provider boundary
                log.info("yfinance quote failed for %s: %s", symbol, exc)
                raise ProviderError(
                    self.name, "get_quote failed: quote snapshot unavailable"
                ) from exc
        log.info("yfinance quote failed for %s after retry: %r", symbol, last_error)
        raise ProviderError(
            self.name, "get_quote failed: quote snapshot unavailable after retry"
        ) from last_error

    async def get_quotes(self, symbols: list[str], *, max_workers: int = 8) -> dict[str, Quote]:
        """Batch snapshots. Returns whatever succeeded; failures are omitted."""
        clean = [symbol for symbol in dict.fromkeys(symbols) if symbol]
        if not clean:
            return {}
        try:
            return await asyncio.to_thread(_fetch_quote_rows, clean, max_workers)
        except Exception as exc:  # noqa: BLE001 - provider boundary
            raise ProviderError(self.name, f"get_quotes failed: {exc}") from exc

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
                    adjustment_basis=AdjustmentBasis.SPLIT_ADJUSTED,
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
                    adjustment_basis=AdjustmentBasis.SPLIT_ADJUSTED,
                )
            )

    actions.sort(key=lambda action: action.ts)
    return actions
