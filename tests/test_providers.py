"""Provider tests — no live network calls."""

from __future__ import annotations

from datetime import datetime, timedelta, timezone

import httpx
import pandas as pd
import pytest

from app.models import Timeframe
from app.providers.alpaca_provider import AlpacaProvider, TokenBucket
from app.providers.base import ProviderError
from app.providers.yfinance_provider import YFinanceProvider
from app.providers import yfinance_provider

START = datetime(2024, 1, 2, 14, 30, tzinfo=timezone.utc)
END = datetime(2024, 1, 2, 14, 33, tzinfo=timezone.utc)


def _bar(stamp: str, close: float) -> dict:
    return {"t": stamp, "o": close - 0.5, "h": close + 0.5, "l": close - 1.0, "c": close, "v": 1000, "n": 5, "vw": close}


def _mock_alpaca(handler) -> AlpacaProvider:
    return AlpacaProvider(
        "key-id",
        "secret",
        transport=httpx.MockTransport(handler),
        rate_limit_per_minute=200,
    )


async def test_alpaca_bars_are_normalized_to_utc_candles_and_paginated():
    requested_urls: list[str] = []

    def handler(request: httpx.Request) -> httpx.Response:
        requested_urls.append(str(request.url))
        if request.url.params.get("page_token") == "page-2":
            return httpx.Response(
                200,
                json={"bars": [_bar("2024-01-02T14:32:00Z", 101.0)], "symbol": "AAPL"},
            )
        return httpx.Response(
            200,
            json={
                "bars": [
                    _bar("2024-01-02T14:30:00Z", 100.0),
                    _bar("2024-01-02T14:31:00Z", 100.5),
                ],
                "symbol": "AAPL",
                "next_page_token": "page-2",
            },
        )

    provider = _mock_alpaca(handler)
    candles = await provider.get_candles("AAPL", Timeframe.M1, START, END)
    await provider.aclose()

    assert [candle.close for candle in candles] == [100.0, 100.5, 101.0]
    assert len(requested_urls) == 2
    assert all(candle.provider == "alpaca" for candle in candles)
    assert all(candle.is_delayed for candle in candles)
    assert all(candle.ts.tzinfo is not None for candle in candles)
    assert all(candle.ts.utcoffset() == timedelta(0) for candle in candles)
    assert candles[0].ts == datetime(2024, 1, 2, 14, 30, tzinfo=timezone.utc)
    # RAW data is requested, and the free IEX feed is used.
    assert "adjustment=raw" in requested_urls[0]
    assert "feed=iex" in requested_urls[0]


async def test_alpaca_snapshot_becomes_delayed_quote():
    def handler(request: httpx.Request) -> httpx.Response:
        return httpx.Response(
            200,
            json={
                "latestTrade": {"t": "2024-01-02T14:30:05Z", "p": 187.42},
                "dailyBar": {"o": 186.0, "h": 188.0, "l": 185.5, "c": 187.4, "v": 50000},
                "prevDailyBar": {"c": 186.2},
            },
        )

    provider = _mock_alpaca(handler)
    quote = await provider.get_quote("AAPL")
    await provider.aclose()

    assert quote.price == pytest.approx(187.42)
    assert quote.previous_close == pytest.approx(186.2)
    assert quote.is_delayed is True
    assert quote.ts.utcoffset() == timedelta(0)
    assert quote.provider == "alpaca"


async def test_alpaca_http_error_becomes_provider_error():
    def handler(request: httpx.Request) -> httpx.Response:
        return httpx.Response(500, text="boom")

    provider = _mock_alpaca(handler)
    with pytest.raises(ProviderError):
        await provider.get_candles("AAPL", Timeframe.D1, START, END)
    await provider.aclose()


async def test_token_bucket_throttles_to_configured_rate():
    now = [0.0]
    sleeps: list[float] = []

    async def fake_sleep(seconds: float) -> None:
        sleeps.append(seconds)
        now[0] += seconds

    bucket = TokenBucket(
        60, capacity=1, clock=lambda: now[0], sleep=fake_sleep  # 1 token/second
    )
    await bucket.acquire()
    await bucket.acquire()

    assert sleeps and sleeps[0] == pytest.approx(1.0)


def _yf_frame() -> pd.DataFrame:
    index = pd.DatetimeIndex(
        [
            pd.Timestamp("2024-01-02 00:00", tz="America/New_York"),
            pd.Timestamp("2024-01-03 00:00", tz="America/New_York"),
        ]
    )
    return pd.DataFrame(
        {
            "Open": [100.0, 102.0],
            "High": [101.0, 103.0],
            "Low": [99.0, 101.0],
            "Close": [100.5, 102.5],
            "Volume": [1000, 2000],
        },
        index=index,
    )


async def test_yfinance_candles_normalized_and_utc(monkeypatch):
    monkeypatch.setattr(
        yfinance_provider, "_fetch_history_frame", lambda *args, **kwargs: _yf_frame()
    )
    provider = YFinanceProvider()
    candles = await provider.get_candles("AAPL", Timeframe.D1, START, END)

    assert len(candles) == 2
    assert candles[0].provider == "yfinance"
    # 00:00 New York on a January day is 05:00 UTC.
    assert candles[0].ts == datetime(2024, 1, 2, 5, 0, tzinfo=timezone.utc)
    assert candles[0].close == pytest.approx(100.5)
    assert candles[1].volume == pytest.approx(2000)
    assert candles[0].ts.utcoffset() == timedelta(0)


async def test_yfinance_exceptions_become_provider_error(monkeypatch):
    def explode(*args, **kwargs):
        raise RuntimeError("Yahoo changed its HTML again")

    monkeypatch.setattr(yfinance_provider, "_fetch_history_frame", explode)
    monkeypatch.setattr(yfinance_provider, "_fetch_fast_info", explode)
    monkeypatch.setattr(yfinance_provider, "_fetch_actions_frame", explode)
    provider = YFinanceProvider()

    with pytest.raises(ProviderError):
        await provider.get_candles("AAPL", Timeframe.D1, START, END)
    with pytest.raises(ProviderError):
        await provider.get_quote("AAPL")
    with pytest.raises(ProviderError):
        await provider.get_corporate_actions("AAPL")


def test_yfinance_capabilities_document_intraday_limits():
    caps = YFinanceProvider().capabilities()
    assert caps.max_lookback_days[Timeframe.M1.value] == 7
    assert caps.max_lookback_days[Timeframe.M15.value] == 60
    assert caps.is_delayed is True
    assert "intraday" in caps.notes.lower()
    assert set(caps.supported_timeframes) == set(Timeframe)


def test_alpaca_provider_without_keys_is_disabled_not_crashing():
    provider = AlpacaProvider(None, None)
    assert provider.enabled is False
    assert provider.capabilities().supports_quotes is True
