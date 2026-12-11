"""HTTP surface, offline (yfinance monkeypatched, no network)."""

from __future__ import annotations

from datetime import datetime, timezone

import pandas as pd
import pytest
from fastapi.testclient import TestClient

from app.config import Settings
from app.main import create_app
from app.providers import yfinance_provider

START = "2024-01-02"
END = "2024-01-06"


def _yf_frame() -> pd.DataFrame:
    index = pd.DatetimeIndex(
        [pd.Timestamp(f"2024-01-0{day} 00:00", tz="America/New_York") for day in (2, 3, 4, 5)]
    )
    return pd.DataFrame(
        {
            "Open": [100.0, 101.0, 102.0, 103.0],
            "High": [101.0, 102.0, 103.0, 104.0],
            "Low": [99.0, 100.0, 101.0, 102.0],
            "Close": [100.5, 101.5, 102.5, 103.5],
            "Volume": [1000, 1100, 1200, 1300],
        },
        index=index,
    )


@pytest.fixture
def client(tmp_path, monkeypatch):
    monkeypatch.setattr(
        yfinance_provider, "_fetch_history_frame", lambda *a, **k: _yf_frame()
    )
    monkeypatch.setattr(
        yfinance_provider, "_fetch_actions_frame", lambda *a, **k: pd.DataFrame()
    )
    app = create_app(Settings(data_dir=tmp_path, provider_chain="yfinance"))
    with TestClient(app) as test_client:
        yield test_client


def test_history_reports_coverage_and_provenance(client):
    response = client.get(
        "/history", params={"symbol": "AAPL", "tf": "1d", "start": START, "end": END}
    )
    assert response.status_code == 200
    body = response.json()
    assert body["count"] == 4
    assert body["coverage_complete"] is True
    assert body["missing_ranges"] == []
    assert body["out_of_capability"] is None
    assert body["actions_status"] == "ok"
    candle = body["candles"][0]
    assert candle["adjustment_basis"] == "SPLIT_ADJUSTED"
    assert candle["is_delayed"] is True
    assert candle["fetched_at"] != candle["ts"]


def test_second_history_request_does_not_touch_the_provider(client, monkeypatch):
    calls = {"n": 0}

    def counting(*args, **kwargs):
        calls["n"] += 1
        return _yf_frame()

    client.get("/history", params={"symbol": "AAPL", "tf": "1d", "start": START, "end": END})
    monkeypatch.setattr(yfinance_provider, "_fetch_history_frame", counting)
    response = client.get(
        "/history", params={"symbol": "AAPL", "tf": "1d", "start": START, "end": END}
    )
    assert response.status_code == 200
    assert calls["n"] == 0


def test_quote_falls_back_to_cache_with_real_fetched_at(client, monkeypatch):
    client.get("/history", params={"symbol": "AAPL", "tf": "1d", "start": START, "end": END})

    def boom(symbol):
        raise KeyError("currentTradingPeriod")

    async def no_sleep(_seconds):
        return None

    monkeypatch.setattr(yfinance_provider, "_fetch_fast_info", boom)
    monkeypatch.setattr(yfinance_provider, "_fetch_quote_row", boom)
    monkeypatch.setattr(yfinance_provider.asyncio, "sleep", no_sleep)

    response = client.get("/quote", params={"symbol": "AAPL"})
    assert response.status_code == 200
    body = response.json()
    assert body["stale"] is True
    assert body["price"] == pytest.approx(103.5)
    # Provenance is the download time, not the bar's own timestamp.
    assert body["fetched_at"] != body["ts"]


def test_quote_without_cache_returns_stable_error(client, monkeypatch):
    def boom(symbol):
        raise KeyError("currentTradingPeriod")

    async def no_sleep(_seconds):
        return None

    monkeypatch.setattr(yfinance_provider, "_fetch_fast_info", boom)
    monkeypatch.setattr(yfinance_provider, "_fetch_quote_row", boom)
    monkeypatch.setattr(yfinance_provider.asyncio, "sleep", no_sleep)

    response = client.get("/quote", params={"symbol": "MSFT"})
    assert response.status_code == 503
    text = response.text
    assert "currentTradingPeriod" not in text
    assert response.json()["detail"]["code"] == "quote_unavailable"


def test_invalid_body_symbol_uses_the_standard_envelope(client):
    created = client.post("/watchlists", json={"name": "momo"})
    assert created.status_code == 201
    watchlist_id = created.json()["id"]

    response = client.post(
        f"/watchlists/{watchlist_id}/items", json={"symbol": "AA PL"}
    )
    assert response.status_code == 422
    detail = response.json()["detail"]
    assert isinstance(detail, dict), "must not be FastAPI's default error list"
    assert detail["code"] == "validation_error"
    assert "symbol" in detail["message"]


def test_history_rejects_an_invalid_symbol_with_json(client):
    response = client.get("/history", params={"symbol": "../etc/passwd"})
    assert response.status_code == 400
    assert response.json()["detail"]["code"] == "invalid_symbol"


def test_health_starts_without_keys(client):
    assert client.get("/health").json() == {"status": "ok"}
    providers = client.get("/health/providers").json()["providers"]
    by_name = {row["provider"]: row for row in providers}
    assert by_name["yfinance"]["enabled"] is True
    assert by_name["yfinance"]["adjustment_basis"] == "SPLIT_ADJUSTED"
