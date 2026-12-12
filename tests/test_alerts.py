"""Server-side alerts: evaluator semantics, storage and HTTP routes.

Alerts moved out of ``localStorage`` so an MCP client can create a level that
still fires with the browser closed. These tests pin the edge-trigger rules and
the API contract the UI and the adapter share.
"""

from __future__ import annotations

from datetime import datetime, timedelta, timezone

import pytest
from fastapi.testclient import TestClient

from app.config import Settings
from app.main import create_app
from app.models import Quote, utc_now
from app.services.alerts import AlertService, parse_expiration, should_fire
from app.storage.alerts import AlertNotFound, AlertStore


@pytest.fixture
def client(tmp_path):
    app = create_app(Settings(data_dir=tmp_path, provider_chain="yfinance"))
    with TestClient(app) as test_client:
        yield test_client


def _create(client, **overrides):
    payload = {
        "symbol": "AAPL",
        "price": 120.0,
        "condition": "cross_up",
        "resolution": "1m",
        "name": "breakout",
    }
    payload.update(overrides)
    return client.post("/alerts", json=payload)


# ------------------------------------------------------------------ expiration
def test_date_only_expiration_means_end_of_day_utc():
    assert parse_expiration("2026-12-31") == "2026-12-31T23:59:59+00:00"
    assert parse_expiration("2026-12-31T12:00:00Z") == "2026-12-31T12:00:00+00:00"
    assert parse_expiration("2026-12-31T12:00:00+02:00") == "2026-12-31T10:00:00+00:00"
    assert parse_expiration(None) is None
    with pytest.raises(ValueError):
        parse_expiration("next friday")


# ---------------------------------------------------------------- edge triggers
@pytest.mark.parametrize(
    ("condition", "previous", "current", "expected"),
    [
        # First sample: levels may already be true, crossings have not happened.
        ("cross", None, 120.0, False),
        ("cross_up", None, 120.0, False),
        ("cross_down", None, 120.0, False),
        ("greater", None, 121.0, True),
        ("greater", None, 120.0, False),
        ("less", None, 119.0, True),
        # Levels are edge-triggered so an alert does not fire every poll.
        ("greater", 119.0, 121.0, True),
        ("greater", 121.0, 122.0, False),
        ("less", 121.0, 119.0, True),
        ("less", 119.0, 118.0, False),
        # Crossings require the threshold to be between the two samples.
        ("cross_up", 119.0, 121.0, True),
        ("cross_up", 121.0, 122.0, False),
        ("cross_up", 119.0, 120.0, False),
        ("cross_down", 121.0, 119.0, True),
        ("cross_down", 119.0, 118.0, False),
        ("cross", 119.0, 121.0, True),
        ("cross", 121.0, 119.0, True),
        ("cross", 118.0, 119.0, False),
        ("unknown", 119.0, 121.0, False),
    ],
)
def test_should_fire(condition, previous, current, expected):
    assert should_fire(condition, 120.0, previous, current) is expected


# ------------------------------------------------------------------ evaluation
class FakeQuotes:
    def __init__(self, prices):
        self.prices = prices
        self.calls = 0

    async def get_quotes(self, symbols):
        self.calls += 1
        quotes = {}
        errors = {}
        for symbol in symbols:
            if symbol in self.prices:
                quotes[symbol] = Quote(
                    symbol=symbol, price=self.prices[symbol], ts=utc_now(), provider="fake"
                )
            else:
                errors[symbol] = "no quote"
        return quotes, errors, utc_now()


@pytest.fixture
def now():
    return datetime.now(timezone.utc).replace(microsecond=0)


@pytest.fixture
def store(tmp_path, now):
    return AlertStore(tmp_path / "alerts.db", clock=lambda: now)


@pytest.fixture
def quotes():
    return FakeQuotes({"AAPL": 105.0})


@pytest.fixture
def service(store, quotes, now):
    return AlertService(store, quotes, clock=lambda: now)


async def test_crossing_needs_two_samples_then_fires_and_deactivates(store, quotes, service):
    alert = store.create(
        {"symbol": "AAPL", "price": 110.0, "condition": "cross_up", "resolution": "1m"}
    )

    assert await service.evaluate() == []
    assert store.get(alert["id"])["last_price"] == 105.0

    quotes.prices["AAPL"] = 112.0
    fired = await service.evaluate()

    assert len(fired) == 1
    event = fired[0]
    assert event["alert_id"] == alert["id"]
    assert event["price"] == 112.0
    assert event["threshold"] == 110.0
    assert event["delivered"] is False
    assert event["auto_deactivated"] is True

    updated = store.get(alert["id"])
    assert updated["active"] is False
    assert updated["fire_count"] == 1
    events = store.events()
    assert len(events) == 1 and events[0]["symbol"] == "AAPL"


async def test_level_condition_can_fire_on_the_first_sample(store, quotes, service):
    alert = store.create(
        {"symbol": "AAPL", "price": 100.0, "condition": "greater", "auto_deactivate": False}
    )
    quotes.prices["AAPL"] = 101.0

    fired = await service.evaluate()
    assert [item["alert_id"] for item in fired] == [alert["id"]]
    assert store.get(alert["id"])["active"] is True

    # Same price again: no new edge, so no duplicate event.
    assert await service.evaluate() == []
    assert len(store.events()) == 1


async def test_expired_alerts_are_deactivated_without_a_quote(store, quotes, service, now):
    alert = store.create(
        {
            "symbol": "AAPL",
            "price": 100.0,
            "condition": "greater",
            "expires_at": (now - timedelta(minutes=1)).isoformat(),
        }
    )

    assert await service.evaluate() == []
    assert store.get(alert["id"])["active"] is False
    assert quotes.calls == 0


async def test_missing_quote_is_skipped_and_last_price_is_kept(store, quotes, service):
    alert = store.create({"symbol": "MSFT", "price": 100.0, "condition": "cross_up"})
    assert await service.evaluate() == []
    assert store.get(alert["id"])["last_price"] is None


def test_store_update_and_missing_rows(store):
    alert = store.create({"symbol": "AAPL", "price": 1.0, "condition": "cross"})
    updated = store.update(alert["id"], {"name": "renamed", "auto_deactivate": False})
    assert updated["name"] == "renamed" and updated["auto_deactivate"] is False
    with pytest.raises(AlertNotFound):
        store.update(999, {"name": "x"})
    with pytest.raises(AlertNotFound):
        store.get(999)


# --------------------------------------------------------------------- HTTP API
def test_create_list_patch_stop_restart_and_delete(client):
    created = _create(client, expiration="2026-12-31")
    assert created.status_code == 201
    body = created.json()
    alert_id = body["id"]
    assert body["symbol"] == "AAPL"
    assert body["delivery"] == "in_app"
    assert body["evaluated_by"] == "server"
    assert body["expires_at"] == "2026-12-31T23:59:59+00:00"

    listed = client.get("/alerts", params={"symbol": "aapl", "active": "true"}).json()
    assert listed["count"] == 1 and listed["delivery"] == "in_app"

    patched = client.patch(f"/alerts/{alert_id}", json={"name": "renamed"}).json()
    assert patched["name"] == "renamed"

    stopped = client.post("/alerts/stop", json={"alert_ids": [alert_id]}).json()
    assert stopped["updated"] == 1 and stopped["alerts"][0]["active"] is False
    assert client.get("/alerts", params={"active": "false"}).json()["count"] == 1

    restarted = client.post("/alerts/restart", json={"alert_ids": [alert_id]}).json()
    assert restarted["alerts"][0]["active"] is True

    deleted = client.request("DELETE", "/alerts", json={"alert_ids": [alert_id]}).json()
    assert deleted == {
        "deleted": 1,
        "alert_ids": [alert_id],
        "delivery": "in_app",
    }
    assert client.get("/alerts").json()["count"] == 0


def test_alert_validation_and_missing_rows(client):
    assert _create(client, price=0).status_code == 422
    assert _create(client, condition="above").status_code == 422
    assert _create(client, expiration="someday").status_code == 400

    empty = client.patch("/alerts/1", json={})
    assert empty.status_code == 400
    assert empty.json()["detail"]["code"] == "invalid_argument"

    missing = client.patch("/alerts/999", json={"name": "x"})
    assert missing.status_code == 404
    assert missing.json()["detail"]["code"] == "not_found"

    bad_ids = client.get("/alerts", params={"ids": "1,oops"})
    assert bad_ids.status_code == 400
    assert bad_ids.json()["detail"]["code"] == "invalid_argument"


def test_fire_log_reports_threshold_and_in_app_delivery(client):
    alert_id = _create(client).json()["id"]
    client.app.state.alert_store.record_fire(alert_id, 121.5, deactivate=True)

    log = client.get("/alerts/log", params={"days": 7}).json()
    assert log["count"] == 1
    assert log["delivery"] == "in_app"
    event = log["events"][0]
    assert event["alert_id"] == alert_id
    assert event["threshold"] == 120.0
    assert event["price"] == 121.5
    assert event["delivered"] is False
