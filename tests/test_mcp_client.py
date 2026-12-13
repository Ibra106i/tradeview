"""Terminal client: envelope translation, retries, transport failures, caps."""

from __future__ import annotations

import asyncio
import json

import httpx
import pytest

from app.mcp.client import (
    ApiError,
    ResponseTooLarge,
    TerminalClient,
    TerminalNotRunning,
)
from app.mcp.config import McpConfig, _env_bool


def make_client(handler, **overrides) -> TerminalClient:
    settings = {"base_url": "http://test", "rps": 1_000.0, **overrides}
    return TerminalClient(McpConfig(**settings), transport=httpx.MockTransport(handler))


async def test_get_drops_none_params_and_returns_object():
    seen = {}

    def handler(request: httpx.Request) -> httpx.Response:
        seen["params"] = dict(request.url.params)
        return httpx.Response(200, json={"symbol": "AAPL"})

    client = make_client(handler)
    try:
        payload = await client.get("/quote", symbol="AAPL", market=None)
    finally:
        await client.aclose()

    assert payload == {"symbol": "AAPL"}
    assert seen["params"] == {"symbol": "AAPL"}


@pytest.mark.parametrize(
    ("body", "code"),
    [
        ({"detail": {"code": "invalid_symbol", "message": "bad ticker"}}, "invalid_symbol"),
        ({"error": {"code": "provider_down", "message": "no provider"}}, "provider_down"),
        ({"detail": "plain detail"}, "http_422"),
    ],
)
async def test_error_envelopes_become_api_errors(body, code):
    client = make_client(lambda request: httpx.Response(422, json=body))
    try:
        with pytest.raises(ApiError) as excinfo:
            await client.get("/quote", symbol="NOPE")
    finally:
        await client.aclose()

    assert excinfo.value.code == code
    assert excinfo.value.status == 422
    assert str(excinfo.value)


async def test_http_error_without_envelope_uses_http_code():
    client = make_client(lambda request: httpx.Response(500, text="boom"))
    try:
        with pytest.raises(ApiError) as excinfo:
            await client.get("/quote")
    finally:
        await client.aclose()

    assert excinfo.value.code == "http_500"


async def test_503_is_retried_once(monkeypatch):
    calls = {"n": 0}

    def handler(request: httpx.Request) -> httpx.Response:
        calls["n"] += 1
        if calls["n"] == 1:
            return httpx.Response(
                503,
                json={"detail": {"code": "provider_unavailable", "message": "breaker open"}},
            )
        return httpx.Response(200, json={"ok": True})

    async def no_sleep(_seconds: float) -> None:
        return None

    monkeypatch.setattr("app.mcp.client.asyncio.sleep", no_sleep)
    client = make_client(handler)
    try:
        payload = await client.get("/quote", symbol="AAPL")
    finally:
        await client.aclose()

    assert payload == {"ok": True}
    assert calls["n"] == 2


async def test_second_503_is_reported(monkeypatch):
    async def no_sleep(_seconds: float) -> None:
        return None

    monkeypatch.setattr("app.mcp.client.asyncio.sleep", no_sleep)
    client = make_client(
        lambda request: httpx.Response(
            503, json={"detail": {"code": "provider_unavailable", "message": "down"}}
        )
    )
    try:
        with pytest.raises(ApiError) as excinfo:
            await client.get("/quote")
    finally:
        await client.aclose()

    assert excinfo.value.code == "provider_unavailable"


async def test_connection_refused_is_terminal_not_running():
    def handler(request: httpx.Request) -> httpx.Response:
        raise httpx.ConnectError("refused", request=request)

    client = make_client(handler)
    try:
        with pytest.raises(TerminalNotRunning) as excinfo:
            await client.get("/quote")
    finally:
        await client.aclose()

    assert "start it with" in str(excinfo.value)
    assert "http://test" in str(excinfo.value)


async def test_terminal_not_running_names_the_port_the_client_dials():
    # A hint naming :8000 while the client dials :8013 sends an agent chasing a
    # process that cannot fix the error.
    def handler(request: httpx.Request) -> httpx.Response:
        raise httpx.ConnectError("refused", request=request)

    client = make_client(handler, base_url="http://127.0.0.1:8013")
    try:
        with pytest.raises(TerminalNotRunning) as excinfo:
            await client.get("/quote")
    finally:
        await client.aclose()

    assert "--port 8013" in str(excinfo.value)
    assert "--port 8000" not in str(excinfo.value)


async def test_other_transport_errors_are_api_errors():
    def handler(request: httpx.Request) -> httpx.Response:
        raise httpx.ReadTimeout("slow", request=request)

    client = make_client(handler)
    try:
        with pytest.raises(ApiError) as excinfo:
            await client.get("/quote")
    finally:
        await client.aclose()

    assert excinfo.value.code == "transport_error"


async def test_upstream_payload_over_the_safety_cap_is_rejected():
    # The upstream cap is a memory guard on a trusted local API; it is much
    # larger than the response budget, so 5,000 daily bars are readable.
    big = {"rows": ["x" * 1_000 for _ in range(50)]}
    client = make_client(
        lambda request: httpx.Response(200, json=big), max_upstream_bytes=500
    )
    try:
        with pytest.raises(ResponseTooLarge) as excinfo:
            await client.get("/history")
    finally:
        await client.aclose()

    assert excinfo.value.code == "response_too_large"
    assert "500" in str(excinfo.value)


async def test_upstream_cap_is_above_the_response_budget():
    # 5,000 rows is ~1.5 MB of JSON: readable, then trimmed to the budget by the
    # tool that owns the rows.
    config = McpConfig()
    assert config.max_upstream_bytes > config.max_bytes * 4
    client = make_client(
        lambda request: httpx.Response(200, json={"rows": ["x" * 1_000] * 1_500})
    )
    try:
        assert (await client.get("/history"))["rows"]
    finally:
        await client.aclose()


async def test_non_object_json_is_invalid_response():
    client = make_client(lambda request: httpx.Response(200, json=[1, 2, 3]))
    try:
        with pytest.raises(ApiError) as excinfo:
            await client.get("/quote")
    finally:
        await client.aclose()

    assert excinfo.value.code == "invalid_response"


async def test_bodies_are_forwarded_for_post_patch_and_delete():
    bodies = []

    def handler(request: httpx.Request) -> httpx.Response:
        bodies.append((request.method, request.content.decode() or None))
        return httpx.Response(200, json={"ok": True})

    client = make_client(handler)
    try:
        await client.post("/alerts", {"symbol": "AAPL"})
        await client.patch("/alerts/1", {"name": "x"})
        await client.delete("/alerts", {"alert_ids": [1]})
    finally:
        await client.aclose()

    assert [(method, json.loads(body)) for method, body in bodies] == [
        ("POST", {"symbol": "AAPL"}),
        ("PATCH", {"name": "x"}),
        ("DELETE", {"alert_ids": [1]}),
    ]


async def test_empty_204_body_is_an_empty_object():
    client = make_client(lambda request: httpx.Response(204))
    try:
        assert await client.delete("/watchlists/2") == {}
    finally:
        await client.aclose()


def test_config_reads_environment(monkeypatch):
    monkeypatch.setenv("TRADEVIEW_BASE_URL", "http://127.0.0.1:9999/")
    monkeypatch.setenv("TRADEVIEW_MCP_ALLOW_WRITES", "yes")
    monkeypatch.setenv("TRADEVIEW_MCP_MAX_NOTIONAL", "1234.5")
    monkeypatch.setenv("TRADEVIEW_MCP_MAX_ROWS", "77")
    monkeypatch.setenv("TRADEVIEW_MCP_MAX_BYTES", "9000")
    monkeypatch.setenv("TRADEVIEW_MCP_RPS", "0.01")
    monkeypatch.setenv("TRADEVIEW_MCP_AUDIT", "var/audit.jsonl")
    monkeypatch.setenv("TRADEVIEW_MCP_TOKEN", "secret")

    config = McpConfig.from_env()

    assert config.base_url == "http://127.0.0.1:9999"
    assert config.allow_writes is True
    assert config.max_notional == pytest.approx(1234.5)
    assert config.max_rows == 77
    assert config.max_bytes == 9000
    assert config.rps == pytest.approx(0.1)  # floored so a typo cannot stall
    assert str(config.audit_path) == "var/audit.jsonl"
    assert config.token == "secret"
    assert config.transport == "stdio"
    assert config.host == "127.0.0.1"
    assert config.port == 8765
    assert config.clamped_rows(None, 300) == 77
    assert config.clamped_rows(0) == 1
    assert config.clamped_rows(10_000) == 77


@pytest.mark.parametrize(
    ("raw", "expected"),
    [("1", True), ("true", True), ("ON", True), ("0", False), ("no", False), ("", False)],
)
def test_env_bool(raw, expected, monkeypatch):
    monkeypatch.setenv("FLAG", raw)
    assert _env_bool("FLAG") is expected


def test_default_config_values():
    config = McpConfig()
    assert config.base_url == "http://127.0.0.1:8000"
    assert config.allow_writes is False
    assert config.max_notional == 25_000
    assert config.max_rows == 5_000
    assert config.max_bytes == 262_144
    assert config.rps == 5.0
    assert config.max_bytes > 8 * 1024


def test_token_bucket_refills(monkeypatch):
    from app.mcp.client import TokenBucket

    ticks = {"value": 100.0}
    monkeypatch.setattr("app.mcp.client.time.monotonic", lambda: ticks["value"])

    async def fake_sleep(seconds: float) -> None:
        ticks["value"] += seconds

    monkeypatch.setattr("app.mcp.client.asyncio.sleep", fake_sleep)

    async def run() -> int:
        bucket = TokenBucket(rate=2.0, capacity=2.0)
        await bucket.acquire()
        await bucket.acquire()
        ticks["value"] += 0.5  # one token accrued
        await bucket.acquire()
        return 3

    assert asyncio.run(run()) == 3


async def test_upstream_token_is_sent_as_a_bearer_header():
    """A mounted adapter crosses the terminal's own auth gate."""
    seen = {}

    def handler(request: httpx.Request) -> httpx.Response:
        seen["authorization"] = request.headers.get("authorization")
        return httpx.Response(200, json={"ok": True})

    client = make_client(handler, upstream_token="secret-token")
    try:
        await client.get("/quote", symbol="AAPL")
    finally:
        await client.aclose()

    assert seen["authorization"] == "Bearer secret-token"


async def test_no_authorization_header_without_a_token():
    seen = {}

    def handler(request: httpx.Request) -> httpx.Response:
        seen["authorization"] = request.headers.get("authorization")
        return httpx.Response(200, json={"ok": True})

    client = make_client(handler)
    try:
        await client.get("/quote", symbol="AAPL")
    finally:
        await client.aclose()

    assert seen["authorization"] is None
