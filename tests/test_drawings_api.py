"""Per-profile drawing storage and HTTP routes."""

from __future__ import annotations

from fastapi.testclient import TestClient
import pytest

from app.config import Settings
from app.main import create_app
from app.storage.drawings import DrawingStore

TREND = {
    "id": "d1",
    "type": "trend",
    "tf": "1d",
    "scope": "tf",
    "visible": True,
    "t1": "2026-01-05T00:00:00.000Z",
    "p1": 100.5,
    "t2": "2026-02-05T00:00:00.000Z",
    "p2": 120.0,
}


@pytest.fixture
def client(tmp_path):
    app = create_app(Settings(data_dir=tmp_path, provider_chain="yfinance"))
    with TestClient(app) as test_client:
        yield test_client


def test_first_read_is_uninitialized_then_round_trips(client):
    first = client.get("/drawings/AAPL")
    assert first.status_code == 200
    assert first.json()["initialized"] is False
    assert first.json()["drawings"] == []

    saved = client.put("/drawings/AAPL", json={"drawings": [TREND]})
    assert saved.status_code == 200
    body = saved.json()
    assert body["initialized"] is True
    assert body["count"] == 1
    assert body["drawings"] == [TREND]

    again = client.get("/drawings/AAPL")
    assert again.json()["drawings"] == [TREND]


def test_put_replaces_the_whole_symbol_set(client):
    client.put("/drawings/AAPL", json={"drawings": [TREND]})
    line = {"id": "d2", "type": "hline", "tf": "1d", "scope": "all", "p": 150}
    replaced = client.put("/drawings/AAPL", json={"drawings": [line]})
    assert replaced.json()["count"] == 1
    assert replaced.json()["drawings"][0]["id"] == "d2"


def test_adjust_modes_and_symbols_are_separate(client):
    client.put("/drawings/AAPL", params={"adjust": "adj"}, json={"drawings": [TREND]})
    assert client.get("/drawings/AAPL", params={"adjust": "raw"}).json()["drawings"] == []
    assert client.get("/drawings/AAPL", params={"adjust": "adj"}).json()["count"] == 1
    assert client.get("/drawings/MSFT").json()["initialized"] is False


def test_delete_marks_initialized_and_clears(client):
    client.put("/drawings/AAPL", json={"drawings": [TREND]})
    cleared = client.delete("/drawings/AAPL")
    assert cleared.status_code == 200
    assert cleared.json()["initialized"] is True
    assert cleared.json()["drawings"] == []
    assert client.get("/drawings/AAPL").json()["drawings"] == []


def test_invalid_payload_is_rejected(client):
    bad_type = client.put("/drawings/AAPL", json={"drawings": [{**TREND, "type": "nope"}]})
    assert bad_type.status_code == 422
    no_id = client.put("/drawings/AAPL", json={"drawings": [{**TREND, "id": ""}]})
    assert no_id.status_code == 422
    duplicate = client.put("/drawings/AAPL", json={"drawings": [TREND, TREND]})
    assert duplicate.status_code == 422
    bad_symbol = client.get("/drawings/AAPL%20BAD")
    assert bad_symbol.status_code == 422


def test_drawing_payload_limits_and_unknown_fields(client):
    unknown = client.put("/drawings/AAPL", json={"drawings": [{**TREND, "evil": 1}]})
    assert unknown.status_code == 422

    deep = {"id": "d1", "type": "brush", "points": [[[[[[[[[[1]]]]]]]]]]}
    assert client.put("/drawings/AAPL", json={"drawings": [deep]}).status_code == 422

    extra_point_key = {
        "id": "d1",
        "type": "brush",
        "points": [{"t": "2026-01-05T00:00:00Z", "p": 1.0, "x": 2}],
    }
    assert client.put("/drawings/AAPL", json={"drawings": [extra_point_key]}).status_code == 422

    too_many = {
        "id": "d1",
        "type": "brush",
        "points": [{"t": "2026-01-05T00:00:00Z", "p": 1.0}] * 2001,
    }
    assert client.put("/drawings/AAPL", json={"drawings": [too_many]}).status_code == 422

    big = [
        {"id": f"d{i}", "type": "hline", "p": 1.0, "text": "x" * 190_000}
        for i in range(6)
    ]
    assert client.put("/drawings/AAPL", json={"drawings": big}).status_code == 422


def test_request_body_limit_returns_413(client):
    response = client.put("/drawings/AAPL", json={"drawings": [], "pad": "x" * 2_100_000})
    assert response.status_code == 413
    assert response.json()["detail"]["code"] == "payload_too_large"


def test_two_profiles_do_not_share_drawings(tmp_path):
    app = create_app(Settings(data_dir=tmp_path, provider_chain="yfinance"))
    other = DrawingStore(tmp_path / "profiles" / "johnny.db")
    owner = DrawingStore(tmp_path / "profiles" / "ibrahim.db")
    assert app is not None
    owner.replace("AAPL", "adj", [TREND])
    assert owner.get("AAPL")["count"] == 1
    assert other.get("AAPL")["count"] == 0
