"""Backtester: fill timing, cost accounting, metrics and the HTTP contract.

The engine is hand-checkable, so these tests use tiny series with round numbers
and reproduce the arithmetic explicitly rather than snapshotting output.
"""

from __future__ import annotations

from datetime import datetime, timedelta, timezone

import pytest
from fastapi.testclient import TestClient

from app.config import Settings
from app.main import create_app
from app.models import Candle, Timeframe
from app.services.backtest import BacktestError, run_backtest

BASE = datetime(2026, 1, 5, 14, 30, tzinfo=timezone.utc)


def bars(closes, opens=None, *, step=timedelta(days=1)) -> list[Candle]:
    """Daily bars; open defaults to close so hand arithmetic stays simple."""
    out = []
    for index, close in enumerate(closes):
        opened = close if opens is None else opens[index]
        out.append(
            Candle(
                symbol="TEST",
                provider="test",
                ts=BASE + step * index,
                open=opened,
                high=max(opened, close) + 0.5,
                low=min(opened, close) - 0.5,
                close=close,
                volume=1_000.0,
            )
        )
    return out


def test_entry_fills_at_next_open_and_metrics_match_a_calculator():
    # close > 11 turns true on bar 2 (12); buy at bar 3's open (12).
    # close < 10 turns true on bar 4 (9); sell at bar 5's open (9).
    result = run_backtest(
        bars([10, 10, 12, 12, 9, 9]),
        entry="close > 11",
        exit="close < 10",
        initial_cash=1_000,
    )

    assert len(result["trades"]) == 1
    trade = result["trades"][0]
    assert trade["entry_price"] == 12.0
    assert trade["exit_price"] == 9.0
    assert trade["exit_reason"] == "signal"
    assert trade["bars"] == 2
    assert trade["qty"] == pytest.approx(1_000 / 12, rel=1e-6)
    assert trade["pnl"] == pytest.approx(-250.0, abs=1e-6)
    assert trade["return_pct"] == pytest.approx(-25.0)

    stats = result["stats"]
    assert stats["final_equity"] == pytest.approx(750.0)
    assert stats["total_return_pct"] == pytest.approx(-25.0)
    assert stats["buy_hold_return_pct"] == pytest.approx(-10.0)
    assert stats["max_drawdown_pct"] == pytest.approx(25.0)
    assert stats["trades"] == 1
    assert stats["wins"] == 0
    assert stats["losses"] == 1
    assert stats["win_rate_pct"] == 0.0
    assert stats["profit_factor"] == 0.0
    assert stats["exposure_pct"] == pytest.approx(33.3, abs=0.1)
    assert stats["bars_in_market"] == 2
    assert stats["fees_paid"] == 0.0


def test_fees_and_slippage_are_charged_on_both_sides():
    initial = 1_000.0
    fee_rate = 0.01
    slip = 0.01
    result = run_backtest(
        bars([10, 10, 12, 12, 9, 9]),
        entry="close > 11",
        exit="close < 10",
        initial_cash=initial,
        fees_bps=100,
        slippage_bps=100,
    )
    trade = result["trades"][0]

    entry_fill = 12 * (1 + slip)
    notional = initial / (1 + fee_rate)
    qty = notional / entry_fill
    entry_fee = notional * fee_rate
    exit_fill = 9 * (1 - slip)
    proceeds = qty * exit_fill
    exit_fee = proceeds * fee_rate
    pnl = (exit_fill - entry_fill) * qty - entry_fee - exit_fee
    final_cash = initial - notional - entry_fee + proceeds - exit_fee

    assert trade["entry_price"] == pytest.approx(entry_fill, abs=1e-3)
    assert trade["exit_price"] == pytest.approx(exit_fill, abs=1e-3)
    assert trade["qty"] == pytest.approx(qty, rel=1e-6)
    assert trade["pnl"] == pytest.approx(pnl, abs=0.02)
    assert trade["fees"] == pytest.approx(entry_fee + exit_fee, abs=0.02)
    assert result["stats"]["final_equity"] == pytest.approx(final_cash, abs=0.02)
    assert result["stats"]["fees_paid"] == pytest.approx(entry_fee + exit_fee, abs=0.02)
    # Costs must make the same trade worse than the frictionless -25%.
    assert trade["return_pct"] < -25


def test_a_signal_on_the_last_bar_does_not_look_ahead_into_a_fill():
    result = run_backtest(
        bars([10, 10, 10, 20]),
        entry="close > 15",
        exit="close < 5",
        initial_cash=1_000,
    )
    assert result["trades"] == []
    assert result["stats"]["total_return_pct"] == 0.0
    assert result["stats"]["exposure_pct"] == 0.0


def test_open_position_is_closed_at_the_last_close():
    result = run_backtest(
        bars([10, 12, 12, 9]),
        entry="close > 11",
        exit="close < 5",
        initial_cash=1_000,
    )
    assert len(result["trades"]) == 1
    trade = result["trades"][0]
    assert trade["exit_reason"] == "end_of_data"
    assert trade["exit_price"] == 9.0
    assert trade["pnl"] == pytest.approx((9 - 12) * (1_000 / 12), abs=1e-6)
    # The trade is included, so the summary is complete rather than open-ended.
    assert result["stats"]["trades"] == 1


def test_partial_position_size_keeps_cash_idle():
    result = run_backtest(
        bars([10, 10, 10, 12, 12, 12]),
        entry="close > 9",
        exit="close < 5",
        initial_cash=1_000,
        position_pct=50,
    )
    trade = result["trades"][0]
    assert trade["qty"] == pytest.approx(500 / 10, rel=1e-6)
    # Entry signal on bar 0, fill at bar 1's open (10); end close 12.
    assert trade["pnl"] == pytest.approx(100.0, abs=1e-6)
    assert result["stats"]["final_equity"] == pytest.approx(1_100.0, abs=1e-6)


def test_indicator_expression_signals_drive_the_same_engine():
    # A smooth rise above a 3-bar average then a fall below it.
    result = run_backtest(
        bars([10, 11, 12, 13, 12, 11, 10, 9]),
        entry="close > sma(close, 3)",
        exit="close < sma(close, 3)",
        initial_cash=1_000,
    )
    assert result["stats"]["trades"] >= 1
    assert result["stats"]["final_equity"] > 0
    assert result["equity"][0]["ts"] == BASE.isoformat()
    assert result["equity"][-1]["ts"] == (BASE + timedelta(days=7)).isoformat()


@pytest.mark.parametrize(
    "kwargs",
    [
        {"entry": "close > 1", "exit": "close < 1", "initial_cash": 0},
        {"entry": "close > 1", "exit": "close < 1", "position_pct": 0},
        {"entry": "close > 1", "exit": "close < 1", "fees_bps": 2000},
        {"entry": "close", "exit": "close < 1"},
        {"entry": "close >", "exit": "close < 1"},
        {"entry": " ", "exit": "close < 1"},
    ],
)
def test_invalid_runs_are_rejected(kwargs):
    payload = {"entry": "close > 1", "exit": "close < 1"}
    payload.update(kwargs)
    with pytest.raises(BacktestError):
        run_backtest(bars([10, 11, 12]), **payload)


def test_too_few_bars_is_rejected():
    with pytest.raises(BacktestError, match="at least 3"):
        run_backtest(bars([10, 11]), entry="close > 1", exit="close < 1")


# ------------------------------------------------------------------ HTTP route
class FakeHistory:
    def __init__(self, candles):
        self.candles = list(candles)
        self.calls = []

    async def get_history(self, symbol, timeframe, start, end, adjusted=True):
        self.calls.append((symbol, timeframe, start, end))
        from types import SimpleNamespace

        return SimpleNamespace(
            candles=list(self.candles),
            providers=["fake"],
            adjusted=True,
            stale=False,
        )


@pytest.fixture
def client(tmp_path):
    app = create_app(Settings(data_dir=tmp_path, provider_chain="yfinance"))
    with TestClient(app) as test_client:
        yield test_client


def _completed_daily(count=40):
    now = datetime.now(timezone.utc).replace(microsecond=0)
    out = []
    for index in range(count):
        close = 100 + index
        out.append(
            Candle(
                symbol="AAPL",
                provider="fake",
                ts=now - timedelta(days=count - index),
                open=close - 1,
                high=close + 1,
                low=close - 2,
                close=close,
                volume=1_000.0,
            )
        )
    return out


def test_api_runs_a_strategy_and_returns_curve_and_trades(client):
    client.app.state.history_service = FakeHistory(_completed_daily())
    response = client.post(
        "/backtest",
        json={
            "symbol": "aapl",
            "timeframe": "1d",
            "entry": "close > sma(close, 5)",
            "exit": "close < sma(close, 5)",
            "lookback_days": 90,
            "initial_cash": 5_000,
        },
    )
    assert response.status_code == 200
    body = response.json()
    assert body["symbol"] == "AAPL"
    assert body["simulated"] is True
    assert body["prices_delayed"] is True
    assert body["providers"] == ["fake"]
    assert body["period"]["bars"] == 40
    assert body["stats"]["initial_cash"] == 5_000
    assert body["stats"]["trades"] >= 1
    assert len(body["equity"]) >= 2
    assert body["params"]["entry"] == "close > sma(close, 5)"
    assert body["timeframe"] == "1d"


def test_api_rejects_bad_rules_and_thin_history(client):
    client.app.state.history_service = FakeHistory(_completed_daily(2))
    thin = client.post(
        "/backtest",
        json={"symbol": "AAPL", "entry": "close > 1", "exit": "close < 1"},
    )
    assert thin.status_code == 400
    assert thin.json()["detail"]["code"] == "insufficient_history"

    bad = client.post(
        "/backtest",
        json={"symbol": "AAPL", "entry": "close", "exit": "close < 1"},
    )
    assert bad.status_code == 422

    broken = client.post(
        "/backtest",
        json={"symbol": "AAPL", "entry": "rsi(14) >", "exit": "close < 1"},
    )
    assert broken.status_code == 422


def test_api_defaults_lookback_per_request_and_drops_the_forming_bar(client):
    candles = _completed_daily()
    # Add a forming bar dated today, which must not be simulated.
    candles.append(
        Candle(
            symbol="AAPL",
            provider="fake",
            ts=datetime.now(timezone.utc).replace(microsecond=0),
            open=999,
            high=1000,
            low=998,
            close=999,
            volume=1_000.0,
        )
    )
    history = FakeHistory(candles)
    client.app.state.history_service = history
    response = client.post(
        "/backtest",
        json={"symbol": "AAPL", "entry": "close > 1", "exit": "close < 1"},
    )
    assert response.status_code == 200
    body = response.json()
    assert body["period"]["bars"] == len(candles) - 1
    assert body["stats"]["initial_cash"] == 10_000
    # The route asked for the default two years.
    _symbol, _tf, start, end = history.calls[0]
    assert (end - start).days == 730
