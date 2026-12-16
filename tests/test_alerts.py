"""Server-side alerts: evaluator semantics, storage and HTTP routes.

Alerts moved out of ``localStorage`` so an MCP client can create a level that
still fires with the browser closed. These tests pin the edge-trigger rules and
the API contract the UI and the adapter share.
"""

from __future__ import annotations

import asyncio
import sqlite3
from datetime import datetime, timedelta, timezone
from types import SimpleNamespace

import pytest
from fastapi.testclient import TestClient

from app.config import Settings
from app.main import create_app
from app.models import Candle, Quote, utc_now
from app.services.alert_delivery import AlertDelivery, DeliveryConfig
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
    assert event["delivered"] is True  # in-app delivery is immediate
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
    assert event["delivered"] is True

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
    assert event["delivered"] is True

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

    cleared = client.patch(f"/alerts/{created['id']}", json={"expression": "  "})
    assert cleared.status_code == 400
    assert cleared.json()["detail"]["code"] == "invalid_expression"
    kept = next(a for a in client.get("/alerts").json()["alerts"] if a["id"] == created["id"])
    assert kept["expression"] == "rsi(14) < 30"


# ------------------------------------------------------- delivery channels (v3)
def test_alert_channels_validation_and_create(client):
    default = _create(client)
    assert default.status_code == 201
    assert default.json()["channels"] == ["in_app"]
    assert default.json()["delivery"] == "in_app"

    webhook_missing_url = _create(client, channels=["in_app", "webhook"])
    assert webhook_missing_url.status_code == 422

    bad_url = _create(
        client, channels=["webhook"], webhook_url="ftp://example.com/hook"
    )
    assert bad_url.status_code == 422

    bad_channel = _create(client, channels=["sms"])
    assert bad_channel.status_code == 422

    created = _create(
        client,
        channels=["in_app", "webhook"],
        webhook_url="https://example.com/hook",
    )
    assert created.status_code == 201
    body = created.json()
    assert body["channels"] == ["in_app", "webhook"]
    assert body["delivery"] == "in_app,webhook"
    assert body["webhook_url"] == "https://example.com/hook"

    listed = client.get("/alerts").json()
    assert listed["delivery"] == "in_app,webhook"

    switched = client.patch(f"/alerts/{body['id']}", json={"channels": ["email"]})
    assert switched.status_code == 200
    assert switched.json()["channels"] == ["email"]
    # A webhook channel without a URL is rejected on update too.
    missing = client.patch(
        f"/alerts/{body['id']}", json={"channels": ["webhook"], "webhook_url": None}
    )
    assert missing.status_code == 400
    patched = client.patch(
        f"/alerts/{body['id']}",
        json={"channels": ["in_app", "email"], "webhook_url": None},
    )
    assert patched.status_code == 200
    assert patched.json()["channels"] == ["in_app", "email"]


class FakeSender:
    def __init__(self, fail_times=0):
        self.fail_times = fail_times
        self.calls = []

    async def email(self, row, config):
        self.calls.append(("email", row.get("symbol"), row.get("price")))
        if self.fail_times > 0:
            self.fail_times -= 1
            raise RuntimeError("smtp said no")

    async def webhook(self, target, payload, timeout):
        self.calls.append(("webhook", target, payload.get("symbol")))
        if self.fail_times > 0:
            self.fail_times -= 1
            raise RuntimeError("webhook said no")


class MovingClock:
    def __init__(self, now):
        self.now = now

    def __call__(self):
        return self.now


async def test_webhook_delivery_succeeds_and_logs(expr_env):
    clock = MovingClock(expr_env.now)
    store = AlertStore(expr_env.store.path, clock=clock)
    sender = FakeSender()
    config = DeliveryConfig(max_attempts=3, retry_seconds=60.0)
    delivery = AlertDelivery(store, config, clock=clock, webhook_sender=sender.webhook)
    service = AlertService(store, expr_env.quotes, history=expr_env.history, delivery=delivery, clock=clock)
    alert = store.create(
        {
            "symbol": "AAPL",
            "price": 103.0,
            "condition": "greater",
            "auto_deactivate": False,
            "channels": ["in_app", "webhook"],
            "webhook_url": "https://example.com/hook",
        }
    )
    expr_env.quotes.prices["AAPL"] = 105.0
    fired = await service.evaluate()
    assert len(fired) == 1
    assert fired[0]["delivered"] is True
    assert [item["channel"] for item in fired[0]["deliveries"]] == ["in_app", "webhook"]
    assert sender.calls == [("webhook", "https://example.com/hook", "AAPL")]
    log = store.deliveries()
    assert {row["channel"]: row["status"] for row in log} == {
        "in_app": "delivered",
        "webhook": "delivered",
    }
    assert any(row["target"] == "https://example.com/hook" for row in log)
    assert store.events()[0]["delivered"] is True
    assert store.get(alert["id"])["active"] is True


async def test_webhook_failure_retries_then_fails_and_can_be_retried(expr_env):
    clock = MovingClock(expr_env.now)
    store = AlertStore(expr_env.store.path, clock=clock)
    sender = FakeSender(fail_times=3)
    config = DeliveryConfig(max_attempts=3, retry_seconds=60.0)
    delivery = AlertDelivery(store, config, clock=clock, webhook_sender=sender.webhook)
    service = AlertService(store, expr_env.quotes, history=expr_env.history, delivery=delivery, clock=clock)
    store.create(
        {
            "symbol": "AAPL",
            "price": 103.0,
            "condition": "greater",
            "auto_deactivate": False,
            "channels": ["webhook"],
            "webhook_url": "https://example.com/hook",
        }
    )
    expr_env.quotes.prices["AAPL"] = 105.0

    fired = await service.evaluate()
    assert fired[0]["delivered"] is False
    pending = store.deliveries()[0]
    assert pending["status"] == "pending" and pending["attempts"] == 1
    assert "webhook said no" in pending["last_error"]
    assert store.events()[0]["delivered"] is False

    # Before the backoff expires, nothing is attempted.
    assert await delivery.process_pending() == []

    clock.now = clock.now + timedelta(seconds=61)
    await delivery.process_pending()
    second = store.deliveries()[0]
    assert second["status"] == "pending" and second["attempts"] == 2

    clock.now = clock.now + timedelta(seconds=121)
    await delivery.process_pending()
    failed = store.deliveries()[0]
    assert failed["status"] == "failed" and failed["attempts"] == 3

    # A manual retry puts failed rows back in the queue and sends at once.
    assert store.retry_deliveries() == 1
    await delivery.process_pending()
    done = store.deliveries()[0]
    assert done["status"] == "delivered"
    assert store.events()[0]["delivered"] is True


async def test_email_requires_configuration_and_uses_smtp_when_present(expr_env):
    clock = MovingClock(expr_env.now)
    store = AlertStore(expr_env.store.path, clock=clock)
    sender = FakeSender()
    unconfigured = AlertDelivery(store, DeliveryConfig(), clock=clock, email_sender=sender.email)
    store.create(
        {
            "symbol": "AAPL",
            "price": 103.0,
            "condition": "greater",
            "auto_deactivate": False,
            "channels": ["email"],
        }
    )
    expr_env.quotes.prices["AAPL"] = 105.0
    service = AlertService(
        store, expr_env.quotes, history=expr_env.history, delivery=unconfigured, clock=clock
    )
    fired = await service.evaluate()
    assert fired[0]["delivered"] is False
    row = store.deliveries()[0]
    assert row["status"] == "failed"
    assert "not configured" in row["last_error"]
    assert sender.calls == []

    configured = DeliveryConfig(
        smtp_host="smtp.example.com", smtp_to="alerts@example.com", smtp_from="tv@example.com"
    )
    assert configured.email_configured is True
    store.create(
        {
            "symbol": "MSFT",
            "price": 50.0,
            "condition": "greater",
            "auto_deactivate": False,
            "channels": ["email"],
        }
    )
    expr_env.quotes.prices["MSFT"] = 60.0
    delivery = AlertDelivery(store, configured, clock=clock, email_sender=sender.email)
    service = AlertService(
        store, expr_env.quotes, history=expr_env.history, delivery=delivery, clock=clock
    )
    await service.evaluate()
    email_delivery = next(row for row in store.deliveries() if row["symbol"] == "MSFT")
    assert email_delivery["status"] == "delivered"
    assert email_delivery["target"] == "alerts@example.com"
    assert ("email", "MSFT", 60.0) in sender.calls


def test_delivery_routes_channels_log_and_test_send(client):
    profile = client.app.state.profiles["ibrahim"]
    sent = []

    def fake_webhook(target, payload, timeout):
        sent.append((target, payload["symbol"], payload["event"]))

    profile.alerts.delivery._webhook_sender = fake_webhook

    channels = client.get("/alerts/channels").json()
    names = {item["channel"]: item for item in channels["channels"]}
    assert set(names) == {"in_app", "email", "webhook"}
    assert names["in_app"]["available"] is True
    assert names["email"]["available"] is False

    created = _create(
        client,
        channels=["in_app", "webhook"],
        webhook_url="https://example.com/hook",
    ).json()
    alert_id = created["id"]

    test = client.post(f"/alerts/{alert_id}/test")
    assert test.status_code == 200
    body = test.json()
    assert body["delivered"] is True
    assert [item["channel"] for item in body["results"]] == ["in_app", "webhook"]
    assert sent == [("https://example.com/hook", "AAPL", "alert.fired")]

    store = profile.alert_store
    fired = store.record_fire(alert_id, 121.0, deactivate=False)
    deliveries = store.event_deliveries(fired["event_id"])
    assert {row["channel"]: row["status"] for row in deliveries} == {
        "in_app": "delivered",
        "webhook": "pending",
    }
    # Nothing has processed the queued webhook yet.
    log = client.get("/alerts/deliveries").json()
    assert log["count"] == 2
    assert any(row["status"] == "pending" for row in log["deliveries"])

    retry = client.post("/alerts/deliveries/retry", json={}).json()
    assert retry["retried"] == 0  # pending rows are left to the loop, not failed
    assert client.post("/alerts/999/test").status_code == 404


async def test_synchronous_senders_run_off_the_event_loop(tmp_path):
    import threading

    delivery = AlertDelivery(AlertStore(tmp_path / "a.db"))
    main_thread = threading.get_ident()
    seen = {}

    def sync_sender(value):
        seen["sync"] = threading.get_ident()
        return value + 1

    async def async_sender(value):
        seen["async"] = threading.get_ident()
        return value + 2

    assert await delivery._call(sync_sender, 1) == 2
    assert seen["sync"] != main_thread
    assert await delivery._call(async_sender, 1) == 3
    assert seen["async"] == main_thread


def test_delivery_log_masks_webhook_targets_and_errors(client):
    from app.services.alert_delivery import mask_text_urls, mask_webhook_target

    secret = "https://hooks.example.com/services/T/B/SECRET_TOKEN?token=abc"
    assert mask_webhook_target(secret) == "https://hooks.example.com/…"
    masked = mask_text_urls(f"POST {secret} failed")
    assert masked == "POST https://hooks.example.com/… failed"
    assert "SECRET_TOKEN" not in masked

    profile = client.app.state.profiles["ibrahim"]
    created = _create(client, channels=["webhook"], webhook_url=secret).json()
    fired = profile.alert_store.record_fire(created["id"], 121.0, deactivate=False)
    log = client.get("/alerts/deliveries").json()
    row = next(r for r in log["deliveries"] if r["event_id"] == fired["event_id"])
    assert row["target"] == "https://hooks.example.com/…"
    assert "SECRET_TOKEN" not in str(log)


async def test_webhook_url_is_masked_in_delivery_errors(tmp_path):
    clock = MovingClock(utc_now().replace(microsecond=0))
    store = AlertStore(tmp_path / "a.db", clock=clock)
    secret = "https://hooks.example.com/hook/SECRET_TOKEN"
    alert = store.create(
        {
            "symbol": "AAPL",
            "price": 100.0,
            "condition": "greater",
            "auto_deactivate": False,
            "channels": ["webhook"],
            "webhook_url": secret,
        }
    )
    store.record_fire(alert["id"], 101.0, deactivate=False)

    async def failing_sender(target, payload, timeout):
        raise RuntimeError(f"connect failed for {target}")

    delivery = AlertDelivery(
        store, DeliveryConfig(max_attempts=1), clock=clock, webhook_sender=failing_sender
    )
    await delivery.process_pending()
    row = store.deliveries()[0]
    assert "SECRET_TOKEN" not in row["last_error"]
    assert row["last_error"] == "connect failed for https://hooks.example.com/…"


async def test_concurrent_process_pending_sends_each_row_once(tmp_path):
    clock = MovingClock(utc_now().replace(microsecond=0))
    store = AlertStore(tmp_path / "a.db", clock=clock)
    alert = store.create(
        {
            "symbol": "AAPL",
            "price": 100.0,
            "condition": "greater",
            "auto_deactivate": False,
            "channels": ["webhook"],
            "webhook_url": "https://example.com/hook",
        }
    )
    store.record_fire(alert["id"], 101.0, deactivate=False)
    calls = []

    async def slow_sender(target, payload, timeout):
        await asyncio.sleep(0.02)
        calls.append(target)

    delivery = AlertDelivery(
        store, DeliveryConfig(max_attempts=3), clock=clock, webhook_sender=slow_sender
    )
    await asyncio.gather(delivery.process_pending(), delivery.process_pending())
    assert calls == ["https://example.com/hook"]
    assert store.deliveries()[0]["status"] == "delivered"


def test_test_and_retry_endpoints_are_rate_limited(client):
    from app.api.routes_alerts import TEST_RATE_LIMIT

    created = _create(client).json()
    for _ in range(TEST_RATE_LIMIT):
        assert client.post(f"/alerts/{created['id']}/test").status_code == 200
    limited = client.post(f"/alerts/{created['id']}/test")
    assert limited.status_code == 429
    assert limited.json()["detail"]["code"] == "rate_limited"
    assert limited.headers.get("retry-after")

    for _ in range(TEST_RATE_LIMIT):
        assert client.post("/alerts/deliveries/retry", json={}).status_code == 200
    limited_retry = client.post("/alerts/deliveries/retry", json={})
    assert limited_retry.status_code == 429
    assert limited_retry.json()["detail"]["code"] == "rate_limited"


def test_webhook_url_requires_http_host_and_no_credentials(client):
    assert _create(client, channels=["webhook"], webhook_url="http://").status_code == 422
    assert (
        _create(
            client, channels=["webhook"], webhook_url="https://user:pass@example.com/hook"
        ).status_code
        == 422
    )
    assert (
        _create(client, channels=["webhook"], webhook_url="https://example.com/hook").status_code
        == 201
    )


async def test_internal_webhook_targets_are_blocked_before_any_request(client):
    for url in (
        "http://127.0.0.1:9/hook",
        "http://localhost:9/hook",
        "http://[::1]:9/hook",
        "http://10.0.0.5/hook",
        "http://169.254.169.254/latest/meta-data",
    ):
        created = _create(client, channels=["webhook"], webhook_url=url).json()
        result = client.post(f"/alerts/{created['id']}/test")
        assert result.status_code == 200
        body = result.json()
        assert body["delivered"] is False
        entry = body["results"][0]
        assert entry["status"] == "failed"
        assert "public internet" in entry["error"], entry

