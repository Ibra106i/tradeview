"""The MCP mount must answer for the deployed hostname, not only loopback.

The SDK validates ``Host`` (DNS-rebinding protection). Locally every request is
``127.0.0.1``, so a mount that only allow-lists loopback passes every local test
and then answers 421 to the real domain. These tests pin the deployed path.
"""

from __future__ import annotations

from fastapi.testclient import TestClient

from app.config import Settings
from app.main import _mcp_asgi, _public_hosts

INITIALIZE = {
    "jsonrpc": "2.0",
    "id": 1,
    "method": "initialize",
    "params": {
        "protocolVersion": "2025-06-18",
        "capabilities": {},
        "clientInfo": {"name": "test", "version": "1"},
    },
}
ACCEPT = {"accept": "application/json, text/event-stream"}


def test_fly_app_name_becomes_an_allowed_host(monkeypatch):
    monkeypatch.setenv("FLY_APP_NAME", "Example-App")
    settings = Settings(_env_file=None)
    hosts = _public_hosts(settings)
    assert "example-app.fly.dev" in hosts
    # Loopback stays allowed for local tooling.
    assert "127.0.0.1" in hosts and "localhost" in hosts


def test_explicit_public_host_is_a_comma_separated_list(monkeypatch):
    monkeypatch.delenv("FLY_APP_NAME", raising=False)
    settings = Settings(_env_file=None, public_host="tv.example.com, www.example.com")
    assert _public_hosts(settings)[:2] == ["tv.example.com", "www.example.com"]


def test_no_duplicate_hosts(monkeypatch):
    monkeypatch.setenv("FLY_APP_NAME", "tradeview-terminal")
    settings = Settings(_env_file=None, public_host="tradeview-terminal.fly.dev")
    hosts = _public_hosts(settings)
    assert hosts.count("tradeview-terminal.fly.dev") == 1


def test_mcp_answers_the_public_hostname(monkeypatch):
    """The regression: a public Host used to get 421 Misdirected Request."""
    monkeypatch.setenv("FLY_APP_NAME", "tradeview-terminal")
    settings = Settings(_env_file=None, access_token="unused-here")
    app = _mcp_asgi(settings)
    with TestClient(app, base_url="https://tradeview-terminal.fly.dev") as client:
        response = client.post("/mcp", json=INITIALIZE, headers=ACCEPT)
    assert response.status_code == 200
    assert response.headers.get("mcp-session-id")
    assert "event: message" in response.text


def test_mcp_rejects_an_unknown_host(monkeypatch):
    """Protection is kept on, not disabled to make the public host work."""
    monkeypatch.setenv("FLY_APP_NAME", "tradeview-terminal")
    settings = Settings(_env_file=None, access_token="unused-here")
    app = _mcp_asgi(settings)
    with TestClient(app, base_url="https://tradeview-terminal.fly.dev") as client:
        response = client.post(
            "/mcp", json=INITIALIZE, headers={**ACCEPT, "host": "attacker.example"}
        )
    assert response.status_code == 421


def test_loopback_still_works(monkeypatch):
    monkeypatch.delenv("FLY_APP_NAME", raising=False)
    settings = Settings(_env_file=None, access_token="unused-here")
    app = _mcp_asgi(settings)
    with TestClient(app, base_url="http://127.0.0.1:8080") as client:
        response = client.post("/mcp", json=INITIALIZE, headers=ACCEPT)
    assert response.status_code == 200
