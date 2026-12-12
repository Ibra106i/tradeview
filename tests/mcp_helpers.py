"""Shared fakes for the MCP adapter tests (no network, no real terminal)."""

from __future__ import annotations

import json
from datetime import datetime, timedelta, timezone
from typing import Any, Callable

import httpx

from app.mcp.config import McpConfig
from app.mcp.server import build_server


def candles(count: int = 120) -> list[dict[str, Any]]:
    start = datetime(2024, 1, 1, tzinfo=timezone.utc)
    rows = []
    price = 100.0
    for index in range(count):
        price += 0.4 if index % 3 else -0.2
        rows.append(
            {
                "ts": (start + timedelta(days=index)).isoformat().replace("+00:00", "Z"),
                "open": price - 0.5,
                "high": price + 1.0,
                "low": price - 1.0,
                "close": price,
                "volume": 1_000 + index,
            }
        )
    return rows


def quote(symbol: str = "AAPL", price: float = 100.0) -> dict[str, Any]:
    return {
        "symbol": symbol,
        "price": price,
        "ts": "2024-06-03T20:00:00Z",
        "open": price - 1,
        "high": price + 1,
        "low": price - 2,
        "volume": 1_000_000,
        "provider": "test",
        "fetched_at": "2024-06-03T20:00:05Z",
        "is_delayed": True,
        "currency": "USD",
        "change": 1.0,
        "change_percent": 1.0,
    }


def watchlist() -> dict[str, Any]:
    return {
        "id": 1,
        "name": "Core",
        "description": "Main list",
        "items": ["AAPL"],
    }


def alert_row(alert_id: int = 1) -> dict[str, Any]:
    return {
        "id": alert_id,
        "symbol": "AAPL",
        "price": 120.0,
        "condition": "cross_up",
        "resolution": "1m",
        "name": "breakout",
        "message": "watch it",
        "active": True,
        "auto_deactivate": True,
        "expires_at": None,
        "created_at": "2024-06-03T20:00:00Z",
        "fired_at": None,
        "fire_count": 0,
        "last_price": 110.0,
        "delivered": False,
    }


def paper_order() -> dict[str, Any]:
    return {
        "id": 1,
        "symbol": "AAPL",
        "side": "buy",
        "order_type": "market",
        "qty": 1,
        "status": "filled",
        "filled_qty": 1,
        "avg_fill_price": 100.0,
        "reject_reason": None,
    }


Payload = dict[str, Any] | Callable[[dict[str, Any]], dict[str, Any]]


class FakeApi:
    """MockTransport handler with exact route matching and a call log."""

    def __init__(self):
        self.calls: list[dict[str, Any]] = []
        self.routes: dict[tuple[str, str], Payload] = {}
        self._install_defaults()

    def add(self, method: str, path: str, payload: Payload) -> None:
        self.routes[(method, path)] = payload

    async def __call__(self, request: httpx.Request) -> httpx.Response:
        raw = request.content.decode("utf-8") if request.content else ""
        body = json.loads(raw) if raw else None
        record = {
            "method": request.method,
            "path": request.url.path,
            "params": dict(request.url.params),
            "body": body,
        }
        self.calls.append(record)
        payload = self.routes.get((request.method, request.url.path))
        if payload is None:
            return httpx.Response(
                404,
                json={"detail": {"code": "not_found", "message": f"no mock for {request.url.path}"}},
            )
        if callable(payload):
            payload = payload(record)
        if isinstance(payload, httpx.Response):
            return payload
        return httpx.Response(200, json=payload)

    def calls_to(self, path: str) -> list[dict[str, Any]]:
        return [call for call in self.calls if call["path"] == path]

    def _install_defaults(self) -> None:
        history = {
            "symbol": "AAPL",
            "tf": "1d",
            "count": 120,
            "candles": candles(),
            "coverage_complete": True,
            "missing_ranges": [],
            "out_of_capability": None,
            "start": "2024-01-01",
            "end": "2024-04-30",
            "currency": "USD",
            "symbol_note": None,
        }
        self.add("GET", "/history", history)
        self.add("GET", "/symbols/markets", {"markets": [
            {"market": "US", "label": "United States", "count": 7373, "generated_at": "2024-06-01"},
            {"market": "DE", "label": "Germany", "count": 2384, "generated_at": "2024-06-01"},
        ]})
        status = {
            "market": "US",
            "status": "open",
            "label": "Open",
            "is_open": True,
            "open": "09:30",
            "close": "16:00",
            "currency": "USD",
            "timezone": "America/New_York",
        }
        self.add("GET", "/market/status", status)
        self.add("GET", "/symbols/search", {"query": "apple", "results": [
            {"symbol": "AAPL", "name": "Apple Inc.", "type": "stock", "exchange": "NASDAQ",
             "sector": "Technology", "market": "US", "currency": "USD"},
        ]})
        self.add("GET", "/symbols", {"count": 1, "symbols": [
            {"symbol": "AAPL", "name": "Apple Inc.", "type": "stock", "exchange": "NASDAQ",
             "market": "US", "sector": "Technology", "currency": "USD"},
        ]})
        self.add("GET", "/symbols/AAPL", {
            "symbol": "AAPL", "name": "Apple Inc.", "type": "stock", "exchange": "NASDAQ",
            "sector": "Technology", "industry": "Consumer Electronics", "category": None,
            "market_cap": 3_000_000_000_000, "currency": "USD", "market": "US",
        })
        self.add("GET", "/quote", quote())

        def quotes(record: dict[str, Any]) -> dict[str, Any]:
            symbols = [s for s in record["params"].get("symbols", "AAPL").split(",") if s]
            return {
                "as_of": "2024-06-03T20:00:00Z",
                "quotes": {symbol: quote(symbol) for symbol in symbols},
                "errors": {},
            }

        self.add("GET", "/quotes", quotes)
        self.add("GET", "/watchlists", {"watchlists": [watchlist()]})
        self.add("GET", "/watchlists/1", watchlist())
        self.add("POST", "/watchlists", watchlist())
        self.add("POST", "/watchlists/1/items", watchlist())
        self.add("DELETE", "/watchlists/1/items/AAPL", watchlist())
        self.add("PATCH", "/watchlists/1", watchlist())
        self.add("DELETE", "/watchlists/2", {})
        self.add("GET", "/news", {"items": [
            {"title": "Apple <b>beats</b>", "url": "https://example.test/a", "summary": "A summary",
             "published_at": "2024-06-03T12:00:00Z", "publisher": "Test Wire"},
        ]})
        self.add("GET", "/paper/account", {
            "equity": 100_000.0, "cash": 100_000.0, "positions_value": 0.0,
            "realized_pnl": 0.0, "unrealized_pnl": 0.0, "base_currency": "USD",
            "as_of": "2024-06-03T20:00:00Z", "positions": [],
        })
        self.add("GET", "/paper/orders", {"orders": [paper_order()]})
        self.add("GET", "/paper/fills", {"fills": []})
        self.add("GET", "/paper/performance", {"window": "all", "equity": 100_000.0, "curve": []})
        self.add("POST", "/paper/orders", paper_order())
        self.add("DELETE", "/paper/orders/1", {**paper_order(), "status": "cancelled"})
        self.add("POST", "/paper/positions/AAPL/close", {"order": paper_order()})
        self.add("POST", "/paper/account/funds", {"cash": 100_100.0, "equity": 100_100.0})
        self.add("GET", "/alerts", {"alerts": [alert_row()], "count": 1, "delivery": "in_app",
                                    "as_of": "2024-06-03T20:00:00Z"})
        self.add("POST", "/alerts", {**alert_row(), "delivery": "in_app"})
        self.add("PATCH", "/alerts/1", {**alert_row(), "delivery": "in_app"})
        self.add("DELETE", "/alerts", {"deleted": 1, "alert_ids": [1], "delivery": "in_app"})
        self.add("POST", "/alerts/stop", {"updated": 1, "alert_ids": [1], "active": False,
                                          "alerts": [alert_row()]})
        self.add("POST", "/alerts/restart", {"updated": 1, "alert_ids": [1], "active": True,
                                             "alerts": [alert_row()]})
        self.add("GET", "/alerts/log", {
            "events": [{"id": 1, "alert_id": 1, "fired_at": "2024-06-03T20:00:00Z",
                        "price": 121.0, "threshold": 120.0, "delivered": False,
                        "symbol": "AAPL", "condition": "cross_up", "name": None, "message": None}],
            "count": 1, "days": 7, "delivery": "in_app", "as_of": "2024-06-03T20:00:00Z",
        })


async def make_server(
    fake: FakeApi,
    *,
    allow_writes: bool = True,
    max_notional: float = 25_000.0,
    max_rows: int = 5_000,
    max_bytes: int = 262_144,
    rps: float = 1_000.0,
    audit_path=None,
):
    config = McpConfig(
        base_url="http://test",
        allow_writes=allow_writes,
        max_notional=max_notional,
        max_rows=max_rows,
        max_bytes=max_bytes,
        rps=rps,
        audit_path=audit_path or McpConfig().audit_path,
    )
    server, context = build_server(config)
    await context.client._http.aclose()
    context.client._http = httpx.AsyncClient(
        base_url="http://test", transport=httpx.MockTransport(fake)
    )
    return server, context


async def close(server_and_context) -> None:
    _server, context = server_and_context
    await context.client.aclose()


# One valid argument set per tool, used by the tools and contract suites.
TOOL_ARGUMENTS: dict[str, dict[str, Any]] = {
    "get_ohlcv": {"symbol": "NASDAQ:AAPL", "count": 50},
    "search_symbols": {"query": "apple"},
    "list_markets": {},
    "run_screener": {"symbolset": ["AAPL"], "sort_by": "close", "limit": 5},
    "get_screener_columns": {},
    "get_symbol_data": {"symbol": "AAPL"},
    "get_symbol_data_batch": {"symbols": ["AAPL", "MSFT"]},
    "get_technicals_rating": {"symbol": "AAPL"},
    "list_watchlists": {},
    "get_watchlist": {"watchlist_id": 1},
    "get_active_watchlist": {},
    "create_watchlist": {"name": "Core"},
    "delete_watchlist": {"watchlist_id": 2},
    "add_to_watchlist": {"watchlist_id": 1, "symbols": ["AAPL"]},
    "remove_from_watchlist": {"watchlist_id": 1, "symbols": ["AAPL"]},
    "update_watchlist": {"watchlist_id": 1, "name": "Core 2"},
    "get_news": {},
    "get_news_story": {"id": "pending"},
    "run_indicator": {
        "symbol": "AAPL",
        "indicator": "sma",
        "params": {"period": 5},
        "return_bars": 10,
    },
    "get_paper_account": {},
    "get_paper_orders": {},
    "get_paper_fills": {},
    "get_paper_performance": {"window": "1m"},
    "place_paper_order": {"symbol": "AAPL", "side": "buy", "qty": 1},
    "cancel_paper_order": {"order_id": 1},
    "close_paper_position": {"symbol": "AAPL"},
    "manage_paper_funds": {"action": "deposit", "amount": 100, "confirm": True},
    "create_alert": {"symbol": "AAPL", "price": 120.0, "condition": "cross_up"},
    "update_alert": {"alert_id": 1, "name": "renamed"},
    "delete_alert": {"alert_ids": [1]},
    "stop_alerts": {"alert_ids": [1]},
    "restart_alerts": {"alert_ids": [1]},
    "list_alerts": {},
    "get_alerts": {"alert_ids": [1]},
    "get_alerts_log": {},
}


async def call_every_tool(server) -> dict[str, Any]:
    """Call all 35 tools once against the fake API and return their results."""
    results: dict[str, Any] = {}
    for name, arguments in TOOL_ARGUMENTS.items():
        if name == "get_news_story":
            news = results["get_news"]
            story_id = news.structured_content["items"][0]["id"]
            arguments = {"id": story_id}
        results[name] = await server.call_tool(name, dict(arguments))
    return results


async def tool_snapshot_async(server) -> dict[str, Any]:
    tools = []
    for tool in await server.list_tools():
        dump = tool.model_dump(by_alias=True)
        annotation = dump.get("annotations") or {}

        def flag(name: str) -> Any:
            camel = {
                "read_only_hint": "readOnlyHint",
                "destructive_hint": "destructiveHint",
                "idempotent_hint": "idempotentHint",
            }[name]
            return annotation.get(name, annotation.get(camel))

        tools.append(
            {
                "name": dump["name"],
                "input_schema": dump.get("inputSchema"),
                "read_only": flag("read_only_hint"),
                "destructive": flag("destructive_hint"),
                "idempotent": flag("idempotent_hint"),
            }
        )
    tools.sort(key=lambda item: item["name"])
    return {"count": len(tools), "tools": tools}


__all__ = [
    "FakeApi",
    "TOOL_ARGUMENTS",
    "alert_row",
    "call_every_tool",
    "candles",
    "close",
    "make_server",
    "paper_order",
    "quote",
    "tool_snapshot_async",
    "watchlist",
]
