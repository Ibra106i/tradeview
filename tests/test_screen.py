"""POST /screen: one expression across a bounded symbol list.

The interesting behaviour is not the grammar (covered by tests/test_expr.py) but
the contract: rows stay in request order, one provider failure cannot take down
the request, the forming bar is excluded, and the list is capped.
"""

from __future__ import annotations

from datetime import datetime, timedelta, timezone
from types import SimpleNamespace

import pytest
from fastapi.testclient import TestClient

from app.config import Settings
from app.main import create_app
from app.models import Candle
from app.providers.base import AllProvidersFailed


def series(symbol: str, closes: list[float], *, end: datetime) -> list[Candle]:
    out = []
    for index, close in enumerate(closes):
        ts = end - timedelta(days=len(closes) - 1 - index)
        out.append(
            Candle(
                symbol=symbol,
                provider="test",
                ts=ts,
                open=close,
                high=close + 0.5,
                low=close - 0.5,
                close=close,
                volume=1_000.0,
            )
        )
    return out


class FakeHistory:
    def __init__(self, data: dict[str, object]):
        self.data = data
        self.calls: list[str] = []

    async def get_history(self, symbol, timeframe, start, end, adjusted=True):
        self.calls.append(symbol)
        value = self.data[symbol]
        if isinstance(value, Exception):
            raise value
        return SimpleNamespace(
            candles=value, providers=("test",), adjusted=True, stale=False
        )


@pytest.fixture()
def client(tmp_path):
    app = create_app(Settings(data_dir=tmp_path, provider_chain="yfinance"))
    with TestClient(app) as test_client:
        yield test_client


def _today() -> datetime:
    return datetime.now(timezone.utc).replace(hour=5, minute=0, second=0, microsecond=0)


def _post(client, **body):
    return client.post("/screen", json=body)


def test_expression_is_validated_before_any_work(client):
    client.app.state.history_service = FakeHistory({})
    response = _post(client, symbols=["AAPL"], expression="close")
    assert response.status_code == 422
    detail = response.json()["detail"]
    message = detail["message"] if isinstance(detail, dict) else detail[0]["msg"]
    assert "comparison" in message


def test_symbol_list_is_required_and_capped(client):
    client.app.state.history_service = FakeHistory({})
    assert _post(client, symbols=[], expression="close > 1").status_code == 422
    too_many = [f"S{i}" for i in range(51)]
    assert _post(client, symbols=too_many, expression="close > 1").status_code == 422


def test_symbols_are_upper_cased_and_deduplicated(client):
    now = _today()
    history = FakeHistory({"AAPL": series("AAPL", [100 + i for i in range(40)], end=now)})
    client.app.state.history_service = history
    response = _post(client, symbols=["aapl", "AAPL", "aapl"], expression="close > 0")
    assert response.status_code == 200
    body = response.json()
    assert [row["symbol"] for row in body["rows"]] == ["AAPL"]
    assert body["requested"] == 1
    assert history.calls == ["AAPL"]


def test_matches_follow_the_rule_and_keep_request_order(client):
    now = _today()
    rising = series("RISING", [100 + i for i in range(40)], end=now)
    falling = series("FALLING", [200 - i for i in range(40)], end=now)
    client.app.state.history_service = FakeHistory({"RISING": rising, "FALLING": falling})

    response = _post(
        client,
        symbols=["FALLING", "RISING"],
        expression="close > sma(close, 5)",
    )
    assert response.status_code == 200
    body = response.json()
    assert [row["symbol"] for row in body["rows"]] == ["FALLING", "RISING"]
    assert body["matched"] == ["RISING"]
    assert body["evaluated"] == 2
    by_symbol = {row["symbol"]: row for row in body["rows"]}
    assert by_symbol["RISING"]["match"] is True
    assert by_symbol["FALLING"]["match"] is False
    # The series ends "today", so the last bar is still forming and excluded:
    # the judged close is the previous one (138), not 139.
    assert by_symbol["RISING"]["close"] == pytest.approx(138.0)


def test_the_forming_bar_is_not_judged(client):
    now = _today()
    closes = [100 + i for i in range(39)]
    completed = series("AAPL", closes, end=now - timedelta(days=1))
    forming = Candle(
        symbol="AAPL", provider="test", ts=now.replace(hour=14),
        open=1.0, high=1.0, low=1.0, close=1.0, volume=1.0,
    )
    client.app.state.history_service = FakeHistory({"AAPL": completed + [forming]})

    response = _post(client, symbols=["AAPL"], expression="close > sma(close, 5)")
    assert response.status_code == 200
    row = response.json()["rows"][0]
    assert row["match"] is True
    assert row["bars"] == len(completed)


def test_one_provider_failure_becomes_a_row_error_not_a_500(client):
    now = _today()
    good = series("MSFT", [100 + i for i in range(40)], end=now)
    boom = AllProvidersFailed("candles", [])
    client.app.state.history_service = FakeHistory({"MSFT": good, "BROKEN": boom})

    response = _post(client, symbols=["BROKEN", "MSFT"], expression="close > 0")
    assert response.status_code == 200
    body = response.json()
    broken, ok = body["rows"]
    assert broken["symbol"] == "BROKEN"
    assert broken["match"] is None
    assert broken["error"] == "upstream_unavailable"
    assert ok["match"] is True
    assert body["matched"] == ["MSFT"]
    assert body["evaluated"] == 1


def test_a_flat_symbol_still_produces_a_judgement(client):
    # Enough bars for the rule to be defined, but never true.
    now = _today()
    flat = series("FLAT", [100.0] * 40, end=now)
    client.app.state.history_service = FakeHistory({"FLAT": flat})
    response = _post(client, symbols=["FLAT"], expression="close > sma(close, 5) + 1")
    assert response.status_code == 200
    assert response.json()["rows"][0]["match"] is False


class CachedHistory(FakeHistory):
    """Cached-only scan: only symbols in `cached` exist; no provider calls."""

    def __init__(self, cached):
        super().__init__({})
        self.cached = cached

    async def get_history(self, *args, **kwargs):  # pragma: no cover - must not run
        raise AssertionError("cached scan must not call get_history")

    async def get_cached_history(self, symbol, timeframe, start, end, adjusted=True):
        if symbol not in self.cached:
            return None
        return SimpleNamespace(
            candles=self.cached[symbol], providers=("cache",), adjusted=True, stale=True
        )


def test_cached_only_scan_accepts_a_large_list(client):
    now = _today()
    cached = {}
    for index in range(60):
        closes = [100 + index + i for i in range(40)]
        cached[f"S{index:03d}"] = series(f"S{index:03d}", closes, end=now)
    history = CachedHistory(cached)
    client.app.state.history_service = history

    # 51+ symbols are rejected without cached_only...
    symbols = list(cached)
    assert _post(client, symbols=symbols, expression="close > sma(close, 5)").status_code == 422

    # ...and accepted in cached-only mode, with no provider calls.
    response = _post(
        client,
        symbols=symbols,
        expression="close > sma(close, 5)",
        cached_only=True,
    )
    assert response.status_code == 200
    body = response.json()
    assert body["cached_only"] is True
    assert body["requested"] == 60
    assert body["evaluated"] == 60
    assert len(body["matched"]) == 60
    # Large scans return matched rows only, keeping the response small.
    assert len(body["rows"]) == 60


def test_cached_scan_reports_uncached_symbols_without_failing(client):
    now = _today()
    rising = series("RISING", [100 + i for i in range(40)], end=now)
    history = CachedHistory({"RISING": rising})
    client.app.state.history_service = history

    response = _post(
        client,
        symbols=["RISING", "MISSING"],
        expression="close > sma(close, 5)",
        cached_only=True,
    )
    assert response.status_code == 200
    body = response.json()
    assert body["requested"] == 2
    assert body["evaluated"] == 1
    assert body["matched"] == ["RISING"]
    assert body["errors"] == {"not_cached": 1}
    assert {row["symbol"]: row["error"] for row in body["rows"]}["MISSING"] == "not_cached"


def test_market_scan_requires_cached_only(client):
    response = _post(client, market="US", expression="close > 1")
    assert response.status_code == 422
    empty = _post(client, expression="close > 1")
    assert empty.status_code == 422


class SyncCachedHistory(FakeHistory):
    """Synchronous cached-only reader, like the real HistoryService."""

    def __init__(self, cached):
        super().__init__({})
        self.cached = cached
        self.threads: list = []

    async def get_history(self, *args, **kwargs):  # pragma: no cover - must not run
        raise AssertionError("cached scan must not call get_history")

    def get_cached_history(self, symbol, timeframe, start, end, adjusted=True):
        import threading

        self.threads.append(threading.current_thread())
        if symbol not in self.cached:
            return None
        return SimpleNamespace(
            candles=self.cached[symbol], providers=("cache",), adjusted=True, stale=True
        )


def test_cached_scan_runs_on_a_worker_thread(client):
    now = _today()
    history = SyncCachedHistory(
        {"AAPL": series("AAPL", [100 + i for i in range(40)], end=now)}
    )
    client.app.state.history_service = history
    response = _post(
        client, symbols=["AAPL"], expression="close > sma(close, 5)", cached_only=True
    )
    assert response.status_code == 200
    assert response.json()["matched"] == ["AAPL"]
    assert len(history.threads) == 1
    # The reader runs on the default executor, not on the event-loop thread.
    assert "asyncio" in history.threads[0].name.lower()


def test_real_cached_history_is_synchronous():
    import inspect

    from app.services.history import HistoryService

    assert not inspect.iscoroutinefunction(HistoryService.get_cached_history)
