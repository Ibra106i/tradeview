"""HTTP surface for paper trading, with injected quotes and a fixed clock."""

from __future__ import annotations

from datetime import datetime, timezone

import pytest
from fastapi.testclient import TestClient

from app.config import Settings
from app.main import create_app
from app.services.paper import PaperService
from app.storage.paper import PaperStore

OPEN_NOW = datetime(2026, 6, 9, 14, 0, tzinfo=timezone.utc)


class FakeQuotes:
    def __init__(self, prices):
        self.prices = prices

    async def get_quotes(self, symbols):
        from app.models import Quote

        quotes = {}
        errors = {}
        for symbol in symbols:
            if symbol in self.prices:
                quotes[symbol] = Quote(
                    symbol=symbol, price=self.prices[symbol], ts=OPEN_NOW, provider="fake"
                )
            else:
                errors[symbol] = "no quote"
        return quotes, errors, OPEN_NOW


@pytest.fixture
def client(tmp_path):
    app = create_app(Settings(data_dir=tmp_path, provider_chain="yfinance"))
    app.state.paper_service = PaperService(
        PaperStore(tmp_path / "state.db"),
        FakeQuotes({"AAPL": 100.0, "MSFT": 200.0}),
        clock=lambda: OPEN_NOW,
    )
    with TestClient(app) as test_client:
        yield test_client


def test_account_missing_returns_404(client):
    response = client.get("/paper/account")
    assert response.status_code == 404
    assert response.json()["detail"]["code"] == "no_account"


def test_create_account_and_read_overview(client):
    created = client.post("/paper/account", json={"starting_cash": 50_000})
    assert created.status_code == 201
    body = created.json()
    assert body["equity"] == 50_000
    assert body["cash"] == 50_000
    assert body["simulated"] is True

    again = client.post("/paper/account", json={"starting_cash": 1})
    assert again.status_code == 409
    assert again.json()["detail"]["code"] == "paper_conflict"


def test_order_round_trip(client):
    client.post("/paper/account", json={"starting_cash": 10_000})
    submitted = client.post(
        "/paper/orders",
        json={"symbol": "aapl", "side": "buy", "order_type": "market", "qty": 5},
    )
    assert submitted.status_code == 201
    order = submitted.json()
    assert order["symbol"] == "AAPL"
    assert order["status"] == "filled"

    positions = client.get("/paper/positions").json()
    assert positions["positions"][0]["symbol"] == "AAPL"

    fills = client.get("/paper/fills").json()["fills"]
    assert len(fills) == 1

    working = client.get("/paper/orders", params={"status": "working"}).json()
    assert working["orders"] == []


def test_rejected_order_keeps_reason(client):
    client.post("/paper/account", json={"starting_cash": 100})
    response = client.post(
        "/paper/orders",
        json={"symbol": "AAPL", "side": "buy", "order_type": "market", "qty": 100},
    )
    assert response.status_code == 201
    order = response.json()
    assert order["status"] == "rejected"
    assert "insufficient_cash" in order["reject_reason"]


def test_reset_requires_confirmation(client):
    client.post("/paper/account", json={"starting_cash": 1_000})
    bad = client.post("/paper/account/reset", json={})
    assert bad.status_code == 422
    assert bad.json()["detail"]["code"] == "validation_error"

    good = client.post("/paper/account/reset", json={"confirm": True, "starting_cash": 2_000})
    assert good.status_code == 200
    assert good.json()["cash"] == 2_000


def test_invalid_order_body_uses_error_envelope(client):
    client.post("/paper/account", json={"starting_cash": 1_000})
    response = client.post("/paper/orders", json={"symbol": "AAPL", "side": "hold"})
    assert response.status_code == 422
    assert response.json()["detail"]["code"] == "validation_error"


def test_performance_after_trade(client):
    client.post("/paper/account", json={"starting_cash": 10_000})
    client.post(
        "/paper/orders",
        json={"symbol": "AAPL", "side": "buy", "order_type": "market", "qty": 5},
    )
    payload = client.get("/paper/performance", params={"window": "1m"}).json()
    assert payload["stats"]["closed_trades"] == 0
    assert payload["points"][-1]["equity"] > 0


def test_deposit_and_withdraw(client):
    client.post("/paper/account", json={"starting_cash": 10_000})
    added = client.post("/paper/account/funds", json={"amount": 5_000, "note": "top up"})
    assert added.status_code == 200
    assert added.json()["cash"] == 15_000
    assert added.json()["total_pnl"] == 0

    removed = client.post("/paper/account/funds", json={"amount": -2_000})
    assert removed.status_code == 200
    assert removed.json()["cash"] == 13_000

    flows = client.get("/paper/account/funds").json()["flows"]
    assert [flow["amount"] for flow in flows] == [-2_000, 5_000]


def test_withdrawal_above_cash_is_rejected(client):
    client.post("/paper/account", json={"starting_cash": 1_000})
    response = client.post("/paper/account/funds", json={"amount": -5_000})
    assert response.status_code == 400
    assert response.json()["detail"]["code"] == "paper_error"


def test_order_with_brackets_creates_oco_children(client):
    client.post("/paper/account", json={"starting_cash": 10_000})
    order = client.post(
        "/paper/orders",
        json={
            "symbol": "AAPL", "side": "buy", "order_type": "market", "qty": 2,
            "take_profit": 130, "stop_loss": 80,
        },
    ).json()
    assert order["status"] == "filled"

    positions = client.get("/paper/positions").json()["positions"]
    assert positions[0]["take_profit"] == 130
    assert positions[0]["stop_loss"] == 80

    orders = client.get("/paper/orders", params={"status": "working"}).json()["orders"]
    assert len(orders) == 2
    assert {row["side"] for row in orders} == {"sell"}
    assert len({row["oco_group"] for row in orders}) == 1


def test_close_position_endpoint(client):
    client.post("/paper/account", json={"starting_cash": 10_000})
    client.post(
        "/paper/orders",
        json={"symbol": "AAPL", "side": "buy", "order_type": "market", "qty": 3},
    )
    response = client.post("/paper/positions/AAPL/close")
    assert response.status_code == 200
    body = response.json()
    assert body["side"] == "sell" and body["status"] == "filled"
    assert client.get("/paper/positions").json()["positions"] == []


def test_close_position_without_a_position_is_400(client):
    client.post("/paper/account", json={"starting_cash": 10_000})
    response = client.post("/paper/positions/AAPL/close")
    assert response.status_code == 400
    assert "no open position" in response.json()["detail"]["message"]


def test_bracket_must_surround_entry(client):
    client.post("/paper/account", json={"starting_cash": 10_000})
    response = client.post(
        "/paper/orders",
        json={
            "symbol": "AAPL", "side": "buy", "order_type": "market", "qty": 1,
            "take_profit": 50,
        },
    )
    assert response.status_code == 400
    assert "take_profit" in response.json()["detail"]["message"]
