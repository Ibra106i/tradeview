"""Server-side alerts: evaluator semantics, storage and HTTP routes.

Alerts moved out of ``localStorage`` so an MCP client can create a level that
still fires with the browser closed. These tests pin the edge-trigger rules and
the API contract the UI and the adapter share.
"""

from __future__ import annotations

import sqlite3
from datetime import datetime, timedelta, timezone
from types import SimpleNamespace

import pytest
from fastapi.testclient import TestClient

from app.config import Settings
from app.main import create_app
from app.models import Candle, Quote, utc_now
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
    client.app.state.profiles["ibrahim"].alert_store.record_fire(alert_id, 121.5, deactivate=True)

    log = client.get("/alerts/log", params={"days": 7}).json()
    assert log["count"] == 1
    assert log["delivery"] == "in_app"
    event = log["events"][0]
    assert event["alert_id"] == alert_id
    assert event["threshold"] == 120.0
    assert event["price"] == 121.5
    assert event["delivered"] is False

# ------------------------------------------------------- expression alerts (v2)
class FakeHistory:
    def __init__(self, candles):
        self.candles = list(candles)
        self.calls = []

    async def get_history(self, symbol, timeframe, start, end, adjusted=True):
        self.calls.append((symbol, timeframe, start, end))
        return SimpleNamespace(candles=list(self.candles))


class Clock:
    def __init__(self, current):
        self.now = current

    def __call__(self):
        return self.now


def minute_bars(now, closes, *, symbol="AAPL"):
    """Completed 1m bars ending one minute before ``now``."""
    count = len(closes)
    out = []
    for i, close in enumerate(closes):
        ts = now - timedelta(minutes=count - i)
        out.append(
            Candle(
                symbol=symbol,
                provider="fake",
                ts=ts,
                open=close - 0.2,
                high=close + 0.5,
                low=close - 0.5,
                close=close,
                volume=1_000.0,
            )
        )
    return out


def bars_at(now, closes, *, start_minutes_ago, symbol="AAPL"):
    """Bars with fixed timestamps: the last one is ``start_minutes_ago - 1`` old."""
    base = now - timedelta(minutes=start_minutes_ago)
    out = []
    for i, close in enumerate(closes):
        out.append(
            Candle(
                symbol=symbol,
                provider="fake",
                ts=base + timedelta(minutes=i),
                open=close - 0.2,
                high=close + 0.5,
                low=close - 0.5,
                close=close,
                volume=1_000.0,
            )
        )
    return out


@pytest.fixture
def expr_env(tmp_path, now):
    clock = Clock(now)
    store = AlertStore(tmp_path / "expr.db", clock=clock)
    history = FakeHistory(minute_bars(now, [100.0, 101.0, 102.0]))
    quotes = FakeQuotes({"AAPL": 105.0})
    service = AlertService(store, quotes, history=history, clock=clock)
    return SimpleNamespace(
        store=store, history=history, quotes=quotes, service=service, clock=clock, now=now
    )


def _indicator(env, expression, **overrides):
    payload = {
        "symbol": "AAPL",
        "condition": "cross",
        "kind": "indicator",
        "expression": expression,
        "resolution": "1m",
        "auto_deactivate": False,
    }
    payload.update(overrides)
    return env.store.create(payload)


async def test_expression_alert_fires_on_the_crossing_bar_and_logs(expr_env):
    env = expr_env
    alert = _indicator(env, "cross_above(close, 101.5)")

    fired = await env.service.evaluate()
    assert len(fired) == 1
    event = fired[0]
    assert event["alert_id"] == alert["id"]
    assert event["kind"] == "indicator"
    assert event["expression"] == "cross_above(close, 101.5)"
    assert event["threshold"] is None
    assert event["price"] == 102.0
    assert event["value"] == 102.0
    assert event["bar_at"] == env.history.candles[-1].ts.isoformat()
    assert event["delivered"] is False

    updated = env.store.get(alert["id"])
    assert updated["fire_count"] == 1
    assert updated["active"] is True
    assert updated["price"] is None  # no single threshold price
    assert updated["last_bar_at"] == env.history.candles[-1].ts.isoformat()

    # Same closed bar again: judged already, so no duplicate.
    assert await env.service.evaluate() == []
    events = env.store.events()
    assert len(events) == 1
    assert events[0]["kind"] == "indicator"
    assert events[0]["threshold"] is None


async def test_expression_alert_waits_for_a_new_bar(expr_env):
    env = expr_env
    env.history.candles = bars_at(env.now, [100.0, 102.0], start_minutes_ago=2)
    alert = _indicator(env, "cross_above(close, 101.0)")
    fired = await env.service.evaluate()
    assert [item["alert_id"] for item in fired] == [alert["id"]]
    bar = env.store.get(alert["id"])["last_bar_at"]

    # One clock minute later a new bar closes. It is still above 101, so this
    # is not a crossing, but the cursor must advance past the judged bar.
    env.clock.now = env.now + timedelta(minutes=1)
    env.history.candles = bars_at(env.clock.now, [100.0, 102.0, 103.0], start_minutes_ago=3)
    assert await env.service.evaluate() == []
    assert env.store.get(alert["id"])["last_bar_at"] > bar


async def test_expression_alert_uses_cooldown_between_edges(expr_env):
    env = expr_env
    env.history.candles = minute_bars(env.now, [100.0, 102.0])
    alert = _indicator(env, "cross_above(close, 101.0)", cooldown_seconds=3600)
    fired = await env.service.evaluate()
    assert [item["alert_id"] for item in fired] == [alert["id"]]

    # A down bar then an up bar is a fresh edge, but the cooldown is active.
    env.clock.now = env.now + timedelta(minutes=5)
    env.history.candles = bars_at(
        env.clock.now, [100.0, 102.0, 99.0, 104.0], start_minutes_ago=4
    )
    assert await env.service.evaluate() == []
    assert env.store.get(alert["id"])["fire_count"] == 1

    # Past the cooldown a new edge fires again.
    env.clock.now = env.now + timedelta(hours=2)
    later = env.clock.now
    env.history.candles = bars_at(
        later, [100.0, 102.0, 99.0, 104.0, 98.0, 106.0], start_minutes_ago=6
    )
    fired = await env.service.evaluate()
    assert [item["alert_id"] for item in fired] == [alert["id"]]
    assert env.store.get(alert["id"])["fire_count"] == 2


async def test_expression_alert_ignores_the_forming_bar(expr_env):
    env = expr_env
    forming = Candle(
        symbol="AAPL",
        provider="fake",
        ts=env.now,
        open=150.0,
        high=205.0,
        low=149.0,
        close=200.0,
        volume=1_000.0,
    )
    env.history.candles = minute_bars(env.now, [100.0]) + [forming]
    alert = _indicator(env, "cross_above(close, 150.0)")

    assert await env.service.evaluate() == []
    assert env.store.get(alert["id"])["fire_count"] == 0


async def test_invalid_stored_expression_is_skipped_not_fatal(expr_env):
    env = expr_env
    alert = _indicator(env, "close >")
    assert await env.service.evaluate() == []
    assert env.store.get(alert["id"])["active"] is True


async def test_drawing_alert_uses_the_price_path_and_keeps_its_kind(expr_env):
    env = expr_env
    alert = env.store.create(
        {
            "symbol": "AAPL",
            "price": 110.0,
            "condition": "cross_up",
            "kind": "drawing",
            "auto_deactivate": True,
        }
    )
    env.quotes.prices["AAPL"] = 105.0
    assert await env.service.evaluate() == []
    env.quotes.prices["AAPL"] = 112.0
    fired = await env.service.evaluate()
    assert len(fired) == 1
    assert fired[0]["kind"] == "drawing"
    assert fired[0]["threshold"] == 110.0
    assert fired[0]["auto_deactivated"] is True


def test_old_alert_table_is_migrated_in_place(tmp_path, now):
    path = tmp_path / "legacy.db"
    with sqlite3.connect(path) as connection:
        connection.executescript(
            """
            CREATE TABLE alerts (
                id INTEGER PRIMARY KEY AUTOINCREMENT,
                symbol TEXT NOT NULL,
                price REAL NOT NULL,
                condition TEXT NOT NULL,
                resolution TEXT NOT NULL DEFAULT '1m',
                name TEXT,
                message TEXT,
                active INTEGER NOT NULL DEFAULT 1,
                auto_deactivate INTEGER NOT NULL DEFAULT 1,
                expires_at TEXT,
                created_at TEXT NOT NULL,
                fired_at TEXT,
                fire_count INTEGER NOT NULL DEFAULT 0,
                last_price REAL
            );
            INSERT INTO alerts (symbol, price, condition, created_at)
            VALUES ('AAPL', 120, 'cross_up', '2026-01-01T00:00:00+00:00');
            """
        )
    store = AlertStore(path, clock=lambda: now)
    store.init_schema()
    legacy = store.list()[0]
    assert legacy["kind"] == "price"
    assert legacy["cooldown_seconds"] == 0
    assert legacy["price"] == 120.0

    created = store.create(
        {
            "symbol": "AAPL",
            "kind": "indicator",
            "expression": "close > sma(close, 20)",
            "condition": "cross",
            "auto_deactivate": False,
        }
    )
    assert created["kind"] == "indicator"
    assert created["price"] is None


def test_create_indicator_alert_and_preview_via_api(client):
    now = datetime.now(timezone.utc).replace(microsecond=0)
    client.app.state.history_service = FakeHistory(minute_bars(now, [100.0, 101.0, 102.0]))

    created = client.post(
        "/alerts",
        json={
            "symbol": "AAPL",
            "kind": "indicator",
            "expression": "cross_above(close, 101.5)",
            "resolution": "1m",
        },
    )
    assert created.status_code == 201
    body = created.json()
    assert body["kind"] == "indicator"
    assert body["price"] is None
    assert body["expression"] == "cross_above(close, 101.5)"
    assert body["auto_deactivate"] is False
    assert body["delivery"] == "in_app"

    preview = client.post(
        "/alerts/preview",
        json={"symbol": "aapl", "expression": "cross_above(close, 101.5)", "resolution": "1m"},
    )
    assert preview.status_code == 200
    data = preview.json()
    assert data["valid"] is True
    assert data["fires"] is True
    assert data["close"] == 102.0
    assert data["bars"] == 3
    assert data["bar_at"] == minute_bars(now, [100.0, 101.0, 102.0])[-1].ts.isoformat()


def test_indicator_alert_validation_and_bad_preview(client):
    missing = client.post("/alerts", json={"symbol": "AAPL", "kind": "indicator"})
    assert missing.status_code == 422

    broken = client.post(
        "/alerts",
        json={"symbol": "AAPL", "kind": "indicator", "expression": "rsi(14) >"},
    )
    assert broken.status_code == 422

    no_price = client.post(
        "/alerts", json={"symbol": "AAPL", "kind": "drawing", "condition": "cross_up"}
    )
    assert no_price.status_code == 422

    preview = client.post(
        "/alerts/preview",
        json={"symbol": "AAPL", "expression": "nope(1) > 0", "resolution": "1m"},
    )
    assert preview.status_code == 400
    assert preview.json()["detail"]["code"] == "invalid_expression"


def test_patch_can_change_the_expression_and_cooldown(client):
    created = client.post(
        "/alerts",
        json={
            "symbol": "AAPL",
            "kind": "indicator",
            "expression": "close > sma(close, 20)",
            "cooldown_seconds": 0,
        },
    ).json()
    patched = client.patch(
        f"/alerts/{created['id']}",
        json={"expression": "rsi(14) < 30", "cooldown_seconds": 3600},
    )
    assert patched.status_code == 200
    assert patched.json()["expression"] == "rsi(14) < 30"
    assert patched.json()["cooldown_seconds"] == 3600

    broken = client.patch(f"/alerts/{created['id']}", json={"expression": "rsi("})
    assert broken.status_code == 400
    assert broken.json()["detail"]["code"] == "invalid_expression"

