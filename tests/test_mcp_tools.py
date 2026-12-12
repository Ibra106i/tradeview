"""Every MCP tool against the fake Terminal API: args, paths and shapes."""

from __future__ import annotations

import httpx
import pytest

pytestmark = pytest.mark.usefixtures("api")


@pytest.fixture
async def api(tmp_path):
    from tests.mcp_helpers import FakeApi, close, make_server

    fake = FakeApi()
    pair = await make_server(fake, audit_path=tmp_path / "audit.jsonl")
    try:
        yield fake, pair[0]
    finally:
        await close(pair)


def ok(result):
    assert result.is_error is False, result.content[0].text
    assert result.structured_content["success"] is True
    assert result.content[0].text
    assert "\x00" not in result.content[0].text
    return result.structured_content


async def test_get_ohlcv_requests_history_and_paginates(api):
    fake, server = api
    result = await server.call_tool(
        "get_ohlcv", {"symbol": "NASDAQ:AAPL", "interval": "1D", "count": 50}
    )
    data = ok(result)

    call = fake.calls_to("/history")[0]
    assert call["params"]["symbol"] == "AAPL"
    assert call["params"]["tf"] == "1d"
    assert call["params"]["adjusted"] == "true"
    assert call["params"]["start"] and call["params"]["end"]

    assert data["symbol"] == "AAPL"
    assert data["symbol_requested"] == "NASDAQ:AAPL"
    assert data["interval"] == "1D"
    assert data["count"] == 50
    assert data["count_limit"] == 50
    assert data["has_more"] is True
    assert data["next_date_to"].endswith("Z")
    assert data["delayed"] is True
    assert data["as_of"] == "2024-04-30"
    assert len(data["rows"]) == 50
    assert set(data["rows"][0]) == {"t", "o", "h", "l", "c", "v"}
    assert data["summary"]["bar_count"] == 50
    assert data["coverage"]["coverage_complete"] is True
    assert "delayed" in data["notice"].lower()


async def test_get_ohlcv_applies_count_limit(api):
    _fake, server = api
    data = ok(await server.call_tool("get_ohlcv", {"symbol": "AAPL", "count": 5_000}))
    assert data["count"] == 120
    assert data["count_limit"] == 5_000
    assert data["has_more"] is False
    assert data["truncated"] is False
    assert data["next_date_to"] is None
    assert data["summary"]["bar_count"] == 120


async def test_get_ohlcv_aggregates_4h_from_hourly(api):
    fake, server = api
    data = ok(await server.call_tool("get_ohlcv", {"symbol": "AAPL", "interval": "4h", "count": 10}))
    assert fake.calls_to("/history")[0]["params"]["tf"] == "1h"
    assert data["interval"] == "4h"
    assert data["count"] == 10
    assert len(data["rows"]) == 10


async def test_get_ohlcv_columns_format(api):
    _fake, server = api
    data = ok(
        await server.call_tool(
            "get_ohlcv", {"symbol": "AAPL", "count": 10, "format": "columns"}
        )
    )
    assert "rows" not in data
    assert set(data["data"]) == {"t", "o", "h", "l", "c", "v"}
    assert len(data["data"]["t"]) == 10


async def test_get_ohlcv_summary_only(api):
    _fake, server = api
    data = ok(
        await server.call_tool(
            "get_ohlcv", {"symbol": "AAPL", "count": 10, "summary": True}
        )
    )
    assert "rows" not in data and "data" not in data
    assert data["summary_only"] is True
    assert data["summary"]["bar_count"] == 10
    assert "Aggregate stats only" in _text(await server.call_tool(
        "get_ohlcv", {"symbol": "AAPL", "count": 10, "summary": True}
    ))


async def test_get_ohlcv_explicit_start_returns_oldest_first(api):
    _fake, server = api
    data = ok(
        await server.call_tool(
            "get_ohlcv",
            {"symbol": "AAPL", "count": 10, "date_from": "2024-01-01T00:00:00Z"},
        )
    )
    assert data["rows"][0]["t"].startswith("2024-01-01")
    assert data["count"] == 10


@pytest.mark.parametrize(
    "arguments",
    [
        {"symbol": "AAPL", "interval": "2h"},
        {"symbol": "AAPL", "format": "json"},
        {"symbol": "AAPL", "date_from": "yesterday"},
    ],
)
async def test_get_ohlcv_rejects_bad_arguments(api, arguments):
    _fake, server = api
    result = await server.call_tool("get_ohlcv", arguments)
    assert result.is_error is True
    assert result.structured_content["error"].startswith("invalid_argument:")


async def test_get_ohlcv_unknown_exchange_is_symbol_not_found(api):
    fake, server = api
    result = await server.call_tool("get_ohlcv", {"symbol": "FOO:AAPL"})
    assert result.is_error is True
    assert result.structured_content["error"].startswith("symbol_not_found:")
    assert result.structured_content["details"]["suggestions"]
    assert fake.calls_to("/history") == []


async def test_search_symbols_returns_tv_format(api):
    _fake, server = api
    data = ok(await server.call_tool("search_symbols", {"query": "apple"}))
    assert data["count"] == 1
    row = data["results"][0]
    assert row["symbol"] == "NASDAQ:AAPL"
    assert row["ticker"] == "AAPL"
    assert row["description"] == "Apple Inc."
    assert row["type"] == "stock"
    assert row["market"] == "US"


async def test_search_symbols_falls_back_to_symbols(api):
    fake, server = api
    fake.add("GET", "/symbols/search", {"results": []})
    data = ok(await server.call_tool("search_symbols", {"query": "apple"}))
    assert data["count"] == 1
    assert fake.calls_to("/symbols")


async def test_search_symbols_filters_and_validates(api):
    _fake, server = api
    assert ok(await server.call_tool("search_symbols", {"query": "apple", "type_filter": "etf"}))["count"] == 0
    for arguments in ({"query": ""}, {"query": "a", "type_filter": "bond"}):
        result = await server.call_tool("search_symbols", arguments)
        assert result.is_error and result.structured_content["error"].startswith("invalid_argument:")


async def test_list_markets_includes_session_state(api):
    fake, server = api
    data = ok(await server.call_tool("list_markets", {}))
    # Every venue the resolver accepts is reported, built directory or not.
    assert data["count"] == 6
    assert [row["market"] for row in data["markets"]] == ["US", "DE", "L", "HK", "KA", "TW"]
    us = data["markets"][0]
    assert us["session"] == "Open"
    assert us["is_open"] is True
    assert us["listings"] == 7_373
    assert us["directory_built"] is True
    # No directory rows for L/HK/KA/TW: honest null, not a fabricated zero.
    assert [row["listings"] for row in data["markets"][2:]] == [None] * 4
    assert [row["directory_built"] for row in data["markets"][2:]] == [False] * 4
    assert "null for a venue with no built directory" in data["note"]
    assert len(fake.calls_to("/market/status")) == 6


async def test_list_markets_takes_the_venue_name_from_the_market_clock(api):
    fake, server = api
    # The live clock reports market_label; a venue with no directory row must
    # still come back named rather than as a bare code.
    fake.add("GET", "/market/status", {
        "status": "closed", "label": "Market closed", "is_open": False,
        "market": "HK", "market_label": "Hong Kong (HKEX)",
        "currency": "HKD", "timezone": "Asia/Hong_Kong",
    })
    data = ok(await server.call_tool("list_markets", {}))
    assert data["markets"][3]["label"] == "Hong Kong (HKEX)"
    assert data["markets"][3]["timezone"] == "Asia/Hong_Kong"


async def test_run_screener_symbolset_uses_quotes_and_tv_symbols(api):
    fake, server = api
    data = ok(
        await server.call_tool(
            "run_screener",
            {"symbolset": ["AAPL"], "sort_by": "close", "sort_order": "desc", "limit": 5},
        )
    )
    assert data["total"] == 1
    assert data["rows"][0]["symbol"] == "AAPL"
    assert data["rows"][0]["tv_symbol"] == "NASDAQ:AAPL"
    assert data["rows"][0]["close"] == 100.0
    assert fake.calls_to("/quotes")[0]["params"]["symbols"] == "AAPL"
    assert data["hint"] is None


async def test_run_screener_quote_filter_without_symbolset_returns_a_hint(api):
    fake, server = api
    data = ok(
        await server.call_tool(
            "run_screener", {"filters": {"close": {"min": 50}}, "market": "US"}
        )
    )
    assert data["rows"] == [] and data["total"] == 0
    assert "need a symbolset" in data["hint"]
    assert fake.calls_to("/quotes") == []


@pytest.mark.parametrize("preset", ["top_gainers", "top_losers", "most_active"])
async def test_run_screener_quote_presets_need_a_symbolset(api, preset):
    _fake, server = api
    data = ok(await server.call_tool("run_screener", {"filter_preset": preset}))
    assert data["rows"] == []
    assert "needs a symbolset" in data["hint"]


async def test_run_screener_unknown_preset_is_ignored_with_a_hint(api):
    _fake, server = api
    data = ok(await server.call_tool("run_screener", {"filter_preset": "moonshots", "market": "US"}))
    assert "unknown filter_preset" in data["hint"]


async def test_run_screener_filters_the_directory(api):
    _fake, server = api
    data = ok(
        await server.call_tool(
            "run_screener",
            {"market": "america", "symbol_types": ["stock"], "limit": 3, "columns": ["symbol", "name"]},
        )
    )
    assert data["count"] == 3
    assert data["total"] > 100
    assert data["truncated"] is True
    assert set(data["rows"][0]) == {"symbol", "name"}


async def test_run_screener_rejects_unknown_market_and_oversized_symbolset(api):
    _fake, server = api
    bad_market = await server.call_tool("run_screener", {"market": "mars"})
    assert bad_market.is_error and bad_market.structured_content["error"].startswith("invalid_argument:")

    too_many = await server.call_tool(
        "run_screener", {"symbolset": [f"S{index}" for index in range(301)]}
    )
    assert too_many.is_error and "capped" in too_many.structured_content["error"]


async def test_get_screener_columns_and_groups(api):
    _fake, server = api
    data = ok(await server.call_tool("get_screener_columns", {}))
    assert data["count"] == 15
    quote = ok(await server.call_tool("get_screener_columns", {"group": "quote"}))
    assert quote["count"] == 4
    assert all(row["group"] == "quote" for row in quote["columns"])


async def test_get_symbol_data_joins_profile_and_quote(api):
    fake, server = api
    data = ok(await server.call_tool("get_symbol_data", {"symbol": "AAPL"}))
    assert data["symbol"] == "AAPL"
    assert data["tv_symbol"] == "NASDAQ:AAPL"
    assert data["description"] == "Apple Inc."
    assert data["close"] == 100.0
    assert data["change"] == 1.0
    assert data["quote_available"] is True
    assert data["delayed"] is True
    assert data["as_of"] == "2024-06-03T20:00:00Z"
    assert data["quote_error"] is None
    assert fake.calls_to("/symbols/AAPL") and fake.calls_to("/quote")


async def test_get_symbol_data_keeps_the_profile_when_the_quote_fails(api):
    fake, server = api
    fake.add(
        "GET",
        "/quote",
        httpx.Response(500, json={"detail": {"code": "provider_down", "message": "no provider"}}),
    )
    data = ok(await server.call_tool("get_symbol_data", {"symbol": "AAPL"}))
    assert data["close"] is None
    assert data["quote_available"] is False
    assert "provider_down" in data["quote_error"]
    assert "Quote unavailable" in _text(await server.call_tool("get_symbol_data", {"symbol": "AAPL"}))


async def test_get_symbol_data_column_selection(api):
    _fake, server = api
    data = ok(await server.call_tool("get_symbol_data", {"symbol": "AAPL", "columns": ["symbol", "close"]}))
    assert data["symbol"] == "AAPL"
    assert data["close"] == 100.0
    assert "tv_symbol" not in data


async def test_get_symbol_data_batch_reports_bad_rows(api):
    _fake, server = api
    data = ok(
        await server.call_tool("get_symbol_data_batch", {"symbols": ["NASDAQ:AAPL", "MSFT", "BAD!"]})
    )
    assert data["count"] == 3
    assert data["rows"][0]["symbol"] == "AAPL"
    assert data["rows"][1]["symbol"] == "MSFT"
    assert data["rows"][1]["close"] == 100.0
    assert data["rows"][2] == {"symbol": "BAD!", "error": "symbol_not_found"}


async def test_get_symbol_data_batch_validates_size(api):
    _fake, server = api
    for arguments in ({"symbols": []}, {"symbols": [f"S{index}" for index in range(51)]}):
        result = await server.call_tool("get_symbol_data_batch", arguments)
        assert result.is_error and result.structured_content["error"].startswith("invalid_argument:")


async def test_get_technicals_rating_reports_method_and_coverage(api):
    _fake, server = api
    data = ok(await server.call_tool("get_technicals_rating", {"symbol": "AAPL"}))
    assert data["tv_symbol"] == "NASDAQ:AAPL"
    assert data["rating"]["method"] == "tradeview_local_v1"
    # The fake history is 120 daily bars: the 200-period averages have no value,
    # so coverage says 10 of 12 MAs rather than claiming a full rating.
    assert data["rating"]["coverage"] == {
        "oscillators": 4,
        "moving_averages": 10,
        "expected_oscillators": 4,
        "expected_moving_averages": 12,
        "bars": 120,
        "complete": False,
    }
    assert len(data["rating"]["components"]) == 17
    assert data["delayed"] is True
    assert "full coverage" in data["coverage_note"]


async def test_get_technicals_rating_aggregates_weekly_from_daily(api):
    # Regression: aggregate_candles emits ``_ts`` rows, and normalise_candles
    # used to ignore that key, dropping every bar and returning the empty-series
    # rating (4 components) for 4h/1W/M.
    _fake, server = api
    data = ok(
        await server.call_tool(
            "get_technicals_rating", {"symbol": "AAPL", "interval": "1W"}
        )
    )
    coverage = data["rating"]["coverage"]
    assert coverage["bars"] < 120
    assert len(data["rating"]["components"]) == 17
    assert data["rating"]["price"] is not None
    assert any(item["available"] for item in data["rating"]["components"])


async def test_get_technicals_rating_accepts_tradingview_intervals(api):
    _fake, server = api
    for interval in ("4h", "1W", "M"):
        data = ok(
            await server.call_tool(
                "get_technicals_rating", {"symbol": "AAPL", "interval": interval}
            )
        )
        assert data["interval"] == interval
        assert len(data["rating"]["components"]) == 17


async def test_get_technicals_rating_rejects_unknown_interval(api):
    _fake, server = api
    result = await server.call_tool("get_technicals_rating", {"symbol": "AAPL", "interval": "7D"})
    assert result.is_error is True
    assert result.structured_content["error"].startswith("invalid_argument:")


async def test_get_technicals_rating_without_data(api):
    fake, server = api
    payload = fake.routes[("GET", "/history")]
    fake.add("GET", "/history", {**payload, "candles": []})
    result = await server.call_tool("get_technicals_rating", {"symbol": "AAPL"})
    assert result.is_error and result.structured_content["error"].startswith("no_data:")


# ------------------------------------------------------------------- watchlists
async def test_list_and_get_watchlists(api):
    _fake, server = api
    listing = ok(await server.call_tool("list_watchlists", {}))
    assert listing["count"] == 1
    row = listing["watchlists"][0]
    assert row["watchlist_id"] == 1
    assert row["items"] == ["AAPL"]
    assert row["tv_symbols"] == ["NASDAQ:AAPL"]
    assert row["description"] == "Main list"

    single = ok(await server.call_tool("get_watchlist", {"watchlist_id": 1}))
    assert single["name"] == "Core"
    assert single["symbols"] == ["AAPL"]


async def test_get_active_watchlist_returns_the_first(api):
    _fake, server = api
    data = ok(await server.call_tool("get_active_watchlist", {}))
    assert data["watchlist_id"] == 1
    assert data["created"] is False


async def test_get_active_watchlist_does_not_create_without_writes(tmp_path):
    from tests.mcp_helpers import FakeApi, close, make_server

    fake = FakeApi()
    fake.add("GET", "/watchlists", {"watchlists": []})
    pair = await make_server(fake, allow_writes=False, audit_path=tmp_path / "audit.jsonl")
    try:
        data = ok(await pair[0].call_tool("get_active_watchlist", {}))
        assert data["watchlist"] is None and data["created"] is False
        assert "Writes are disabled" not in data["note"]  # note explains how to enable
        assert fake.calls_to("/watchlists") and not any(
            call["method"] == "POST" for call in fake.calls
        )
    finally:
        await close(pair)


async def test_get_active_watchlist_creates_with_writes(api):
    fake, server = api
    fake.add("GET", "/watchlists", {"watchlists": []})
    data = ok(await server.call_tool("get_active_watchlist", {}))
    assert data["created"] is True
    assert fake.calls_to("/watchlists")[-1]["method"] == "POST"
    assert fake.calls_to("/watchlists")[-1]["body"] == {"name": "Watchlist"}


async def test_create_watchlist_trims_name_and_adds_symbols(api):
    fake, server = api
    data = ok(await server.call_tool("create_watchlist", {"name": "  Core   list ", "symbols": ["XETRA:SAP"]}))
    assert data["watchlist_id"] == 1
    post = fake.calls_to("/watchlists")[0]
    assert post["body"] == {"name": "Core list"}
    item = fake.calls_to("/watchlists/1/items")[0]
    assert item["body"] == {"symbol": "SAP.DE"}


async def test_create_watchlist_rejects_an_empty_name(api):
    _fake, server = api
    result = await server.call_tool("create_watchlist", {"name": "   "})
    assert result.is_error and result.structured_content["error"].startswith("invalid_argument:")


async def test_delete_watchlist(api):
    fake, server = api
    data = ok(await server.call_tool("delete_watchlist", {"watchlist_id": 2}))
    assert data["watchlist_id"] == 2 and data["deleted"] is True
    assert fake.calls_to("/watchlists/2")[0]["method"] == "DELETE"


async def test_add_to_watchlist_resolves_symbols(api):
    fake, server = api
    data = ok(await server.call_tool("add_to_watchlist", {"watchlist_id": 1, "symbols": ["XETRA:SAP"]}))
    assert data["items"] == ["AAPL"]
    assert fake.calls_to("/watchlists/1/items")[0]["body"] == {"symbol": "SAP.DE"}


async def test_add_to_watchlist_requires_symbols(api):
    _fake, server = api
    result = await server.call_tool("add_to_watchlist", {"watchlist_id": 1, "symbols": []})
    assert result.is_error and result.structured_content["error"].startswith("invalid_argument:")


async def test_remove_from_watchlist_reports_missing_symbols(api):
    _fake, server = api
    data = ok(await server.call_tool("remove_from_watchlist", {"watchlist_id": 1, "symbols": ["AAPL", "MSFT"]}))
    assert data["missing"] == ["MSFT"]
    assert data["items"] == ["AAPL"]


async def test_update_watchlist_name_and_description(api):
    fake, server = api
    data = ok(await server.call_tool("update_watchlist", {"watchlist_id": 1, "description": "Renamed"}))
    assert data["description"] == "Main list"  # fake response echoes the stored row
    assert fake.calls_to("/watchlists/1")[0]["body"] == {"description": "Renamed"}

    result = await server.call_tool("update_watchlist", {"watchlist_id": 1})
    assert result.is_error and result.structured_content["error"].startswith("invalid_argument:")


# ------------------------------------------------------------------------ news
async def test_get_news_sanitises_and_hashes(api):
    _fake, server = api
    data = ok(await server.call_tool("get_news", {}))
    assert data["symbol"] == "MARKET"
    assert data["count"] == 1 and data["total_available"] == 1
    assert data["has_more"] is False
    item = data["items"][0]
    assert item["title"] == "Apple beats"  # HTML tags stripped
    assert len(item["id"]) == 16
    assert item["link"] == "https://example.test/a"
    assert item["provider"] == "Test Wire"
    assert isinstance(item["published"], int)
    assert item["full_text_available"] is False
    assert item["relatedSymbols"] == []
    assert item["short_description"] == "A summary"


async def test_get_news_for_a_symbol_and_pagination(api):
    _fake, server = api
    data = ok(await server.call_tool("get_news", {"symbol": "NASDAQ:AAPL"}))
    assert data["symbol"] == "AAPL"
    assert data["items"][0]["relatedSymbols"] == ["AAPL"]

    page = ok(await server.call_tool("get_news", {"symbol": "AAPL", "offset": 1}))
    assert page["count"] == 0 and page["has_more"] is False


async def test_get_news_story_returns_summary_not_full_text(api):
    _fake, server = api
    news = ok(await server.call_tool("get_news", {}))
    story_id = news["items"][0]["id"]

    story = ok(await server.call_tool("get_news_story", {"id": story_id}))
    assert story["id"] == story_id
    assert story["summary"] == "A summary"
    assert story["full_text_available"] is False
    assert "summary, not" in story["notice"]


async def test_get_news_story_can_warm_from_the_feed(api):
    _fake, server = api
    import hashlib

    story_id = hashlib.sha1(b"https://example.test/a").hexdigest()[:16]
    story = ok(await server.call_tool("get_news_story", {"id": story_id}))
    assert story["title"] == "Apple beats"


async def test_get_news_story_errors(api):
    _fake, server = api
    missing = await server.call_tool("get_news_story", {"id": "does-not-exist"})
    assert missing.is_error and missing.structured_content["error"].startswith("not_found:")
    empty = await server.call_tool("get_news_story", {"id": ""})
    assert empty.is_error and empty.structured_content["error"].startswith("invalid_argument:")


# ------------------------------------------------------------------ indicators
async def test_run_indicator_returns_tv_style_values(api):
    fake, server = api
    data = ok(
        await server.call_tool(
            "run_indicator",
            {"symbol": "AAPL", "interval": "1D", "indicator": "sma", "params": {"period": 5}, "return_bars": 10},
        )
    )
    assert fake.calls_to("/history")[0]["params"]["tf"] == "1d"
    assert data["indicator"] == "sma"
    assert data["bars"] == 10
    assert data["metainfo"]["params"] == {"period": 5}
    assert data["metainfo"]["plots"][0]["id"] == "plot_0"
    assert data["last_values"]["plot_0"] is not None
    assert set(data["values"][0]) == {"t", "plot_0"}


async def test_run_indicator_macd_and_4h(api):
    fake, server = api
    data = ok(
        await server.call_tool(
            "run_indicator", {"symbol": "AAPL", "interval": "4h", "indicator": "macd", "return_bars": 30}
        )
    )
    assert fake.calls_to("/history")[0]["params"]["tf"] == "1h"
    assert {plot["id"] for plot in data["metainfo"]["plots"]} == {"macd", "signal", "hist"}


async def test_run_indicator_rejects_bad_indicator_and_interval(api):
    _fake, server = api
    for arguments in (
        {"symbol": "AAPL", "indicator": "ichimoku"},
        {"symbol": "AAPL", "interval": "2h"},
    ):
        result = await server.call_tool("run_indicator", arguments)
        assert result.is_error and result.structured_content["error"].startswith("invalid_argument:")


async def test_run_indicator_without_data(api):
    fake, server = api
    payload = fake.routes[("GET", "/history")]
    fake.add("GET", "/history", {**payload, "candles": []})
    result = await server.call_tool("run_indicator", {"symbol": "AAPL"})
    assert result.is_error and result.structured_content["error"].startswith("no_data:")


# ----------------------------------------------------------------------- paper
async def test_get_paper_account_is_simulated(api):
    _fake, server = api
    data = ok(await server.call_tool("get_paper_account", {}))
    assert data["equity"] == 100_000.0
    assert data["simulated"] is True
    assert data["prices_delayed"] is True
    assert "simulated" in data["data_notice"].lower() or "no broker" in _text(
        await server.call_tool("get_paper_account", {})
    ).lower()


async def test_get_paper_orders_and_fills(api):
    fake, server = api
    orders = ok(await server.call_tool("get_paper_orders", {"symbol": "NASDAQ:AAPL", "status": "filled"}))
    assert orders["count"] == 1
    assert orders["orders"][0]["status"] == "filled"
    assert fake.calls_to("/paper/orders")[0]["params"] == {
        "status": "filled",
        "symbol": "AAPL",
        "limit": "50",
    }

    fills = ok(await server.call_tool("get_paper_fills", {"limit": 999}))
    assert fills["fills"] == []
    assert fake.calls_to("/paper/fills")[0]["params"]["limit"] == "500"


async def test_get_paper_performance_windows(api):
    fake, server = api
    data = ok(await server.call_tool("get_paper_performance", {"window": "3m"}))
    assert data["window"] == "3m"
    assert fake.calls_to("/paper/performance")[0]["params"] == {"window": "3m"}
    bad = await server.call_tool("get_paper_performance", {"window": "5y"})
    assert bad.is_error and bad.structured_content["error"].startswith("invalid_argument:")


async def test_place_paper_order_estimates_notional(api):
    fake, server = api
    data = ok(
        await server.call_tool(
            "place_paper_order",
            {"symbol": "NASDAQ:AAPL", "side": "buy", "order_type": "market", "qty": 2},
        )
    )
    body = fake.calls_to("/paper/orders")[0]["body"]
    assert body == {"symbol": "AAPL", "side": "buy", "order_type": "market", "tif": "day", "qty": 2}
    assert data["notional"] == 200.0
    assert data["notional_cap"] == 25_000.0
    assert data["simulated"] is True
    assert data["order"]["status"] == "filled"


async def test_place_paper_order_limit_price_sets_the_estimate(api):
    fake, server = api
    data = ok(
        await server.call_tool(
            "place_paper_order",
            {"symbol": "AAPL", "side": "sell", "order_type": "limit", "qty": 2, "limit_price": 50},
        )
    )
    assert data["notional"] == 100.0
    assert fake.calls_to("/paper/orders")[0]["body"]["limit_price"] == 50


@pytest.mark.parametrize(
    "arguments",
    [
        {"symbol": "AAPL", "side": "hold", "qty": 1},
        {"symbol": "AAPL", "side": "buy", "order_type": "market", "qty": 1, "notional": 100},
        {"symbol": "AAPL", "side": "buy"},
        {"symbol": "AAPL", "side": "buy", "order_type": "twap", "qty": 1},
    ],
)
async def test_place_paper_order_argument_checks(api, arguments):
    _fake, server = api
    result = await server.call_tool("place_paper_order", arguments)
    assert result.is_error and result.structured_content["error"].startswith("invalid_argument:")


async def test_cancel_and_close(api):
    fake, server = api
    cancelled = ok(await server.call_tool("cancel_paper_order", {"order_id": 1}))
    assert cancelled["cancelled"] is True
    assert fake.calls_to("/paper/orders/1")[0]["method"] == "DELETE"

    closed = ok(await server.call_tool("close_paper_position", {"symbol": "NASDAQ:AAPL"}))
    assert closed["closed_symbol"] == "AAPL"
    assert fake.calls_to("/paper/positions/AAPL/close")[0]["method"] == "POST"


async def test_manage_paper_funds_requires_confirmation(api):
    fake, server = api
    result = await server.call_tool(
        "manage_paper_funds", {"action": "deposit", "amount": 100, "confirm": False}
    )
    assert result.is_error is True
    assert result.structured_content["error"].startswith("confirm_required:")
    assert fake.calls_to("/paper/account/funds") == []


async def test_manage_paper_funds_deposit_and_withdraw(api):
    fake, server = api
    deposit = ok(
        await server.call_tool(
            "manage_paper_funds", {"action": "deposit", "amount": 100, "confirm": True, "note": "  top up "}
        )
    )
    assert deposit["action"] == "deposit" and deposit["amount"] == 100.0
    assert fake.calls_to("/paper/account/funds")[0]["body"] == {"amount": 100.0, "note": "top up"}

    withdraw = ok(
        await server.call_tool(
            "manage_paper_funds", {"action": "withdraw", "amount": 50, "confirm": True}
        )
    )
    assert withdraw["amount"] == 50.0
    assert fake.calls_to("/paper/account/funds")[1]["body"] == {"amount": -50.0}


async def test_manage_paper_funds_argument_checks(api):
    _fake, server = api
    for arguments in (
        {"action": "reset", "amount": 1, "confirm": True},
        {"action": "deposit", "amount": 0, "confirm": True},
        {"action": "deposit", "amount": "lots", "confirm": True},
    ):
        result = await server.call_tool("manage_paper_funds", arguments)
        assert result.is_error and result.structured_content["error"].startswith("invalid_argument:")


# ---------------------------------------------------------------------- alerts
async def test_create_alert_is_in_app_only(api):
    fake, server = api
    data = ok(
        await server.call_tool(
            "create_alert",
            {"symbol": "NASDAQ:AAPL", "price": 120, "condition": "cross_up", "name": " breakout "},
        )
    )
    assert fake.calls_to("/alerts")[0]["body"] == {
        "symbol": "AAPL",
        "price": 120.0,
        "condition": "cross_up",
        "resolution": "1m",
        "auto_deactivate": True,
        "name": "breakout",
    }
    assert data["created"] is True
    assert data["tv_symbol"] == "NASDAQ:AAPL"
    assert data["delivered"] is False
    assert data["delivery"] == "in_app"
    assert data["alert_id"] == 1


async def test_create_alert_argument_checks(api):
    _fake, server = api
    for arguments in (
        {"symbol": "AAPL", "price": 1, "condition": "above"},
        {"symbol": "AAPL", "price": 1, "resolution": "2h"},
        {"symbol": "AAPL", "price": 0},
        {"symbol": "AAPL", "price": "high"},
    ):
        result = await server.call_tool("create_alert", arguments)
        assert result.is_error and result.structured_content["error"].startswith("invalid_argument:")


async def test_update_alert(api):
    fake, server = api
    data = ok(await server.call_tool("update_alert", {"alert_id": 1, "name": "renamed"}))
    assert data["updated"] is True
    assert fake.calls_to("/alerts/1")[0]["body"] == {"name": "renamed"}

    empty = await server.call_tool("update_alert", {"alert_id": 1})
    assert empty.is_error and empty.structured_content["error"].startswith("invalid_argument:")
    bad = await server.call_tool("update_alert", {"alert_id": 1, "resolution": "weekly"})
    assert bad.is_error and bad.structured_content["error"].startswith("invalid_argument:")


async def test_delete_stop_and_restart_alerts(api):
    fake, server = api
    deleted = ok(await server.call_tool("delete_alert", {"alert_ids": [1]}))
    assert deleted["deleted"] == 1
    assert deleted["alert_ids"] == [1]
    assert deleted["delivery"] == "in_app"
    assert fake.calls_to("/alerts")[0]["body"] == {"alert_ids": [1]}

    stopped = ok(await server.call_tool("stop_alerts", {"alert_ids": [1]}))
    assert stopped["active"] is False and stopped["delivery"] == "in_app"
    assert fake.calls_to("/alerts/stop")[0]["body"] == {"alert_ids": [1]}

    restarted = ok(await server.call_tool("restart_alerts", {"alert_ids": [1]}))
    assert restarted["active"] is True
    assert fake.calls_to("/alerts/restart")[0]["body"] == {"alert_ids": [1]}


@pytest.mark.parametrize("arguments", [{"alert_ids": []}, {"alert_ids": ["x"]}, {"alert_ids": [-1]}])
async def test_alert_id_validation(api, arguments):
    _fake, server = api
    for tool in ("delete_alert", "stop_alerts", "restart_alerts", "get_alerts"):
        result = await server.call_tool(tool, arguments)
        assert result.is_error and result.structured_content["error"].startswith("invalid_argument:")


async def test_list_and_get_alerts(api):
    fake, server = api
    listing = ok(await server.call_tool("list_alerts", {"symbol": "NASDAQ:AAPL", "active": False}))
    assert listing["count"] == 1
    assert listing["alerts"][0]["delivered"] is False
    assert listing["alerts"][0]["tv_symbol"] == "NASDAQ:AAPL"
    assert fake.calls_to("/alerts")[0]["params"] == {"symbol": "AAPL", "active": "false"}

    fetched = ok(await server.call_tool("get_alerts", {"alert_ids": [1, 2]}))
    assert fetched["count"] == 1
    assert fetched["missing_alert_ids"] == [2]
    assert fake.calls_to("/alerts")[-1]["params"] == {"ids": "1,2"}


async def test_get_alerts_log(api):
    fake, server = api
    data = ok(
        await server.call_tool("get_alerts_log", {"days": 30, "symbol": "AAPL", "limit": 5_000})
    )
    assert data["count"] == 1
    assert data["days"] == 7  # fake echoes its own window
    assert data["events"][0]["threshold"] == 120.0
    assert fake.calls_to("/alerts/log")[0]["params"] == {
        "days": "30",
        "symbol": "AAPL",
        "limit": "1000",
    }


async def test_get_alerts_log_window_validation(api):
    _fake, server = api
    for days in (0, 91):
        result = await server.call_tool("get_alerts_log", {"days": days})
        assert result.is_error and result.structured_content["error"].startswith("invalid_argument:")


def _text(result) -> str:
    return result.content[0].text


async def test_get_ohlcv_trims_to_the_byte_budget_instead_of_failing(api, tmp_path):
    """A window bigger than the response budget returns the newest bars that fit."""
    from tests.mcp_helpers import FakeApi, close, make_server

    fake = FakeApi()
    pair = await make_server(fake, audit_path=tmp_path / "a.jsonl", max_bytes=12_000)
    server, _context = pair
    try:
        data = ok(await server.call_tool("get_ohlcv", {"symbol": "AAPL", "count": 120}))
    finally:
        await close(pair)

    assert data["byte_limited"] is True
    assert data["truncated"] is True and data["has_more"] is True
    assert data["count"] < 120 and data["count_limit"] == data["count"]
    assert data["next_date_to"]
    assert "response budget" in data["note"]
    # The newest bar survives; the oldest are the ones dropped.
    assert data["rows"][-1]["t"].startswith("2024-04-29")


async def test_a_tool_that_cannot_trim_reports_response_too_large(api, tmp_path):
    from tests.mcp_helpers import FakeApi, close, make_server

    fake = FakeApi()
    pair = await make_server(fake, audit_path=tmp_path / "a.jsonl", max_bytes=200)
    server, _context = pair
    try:
        result = await server.call_tool("list_markets", {})
    finally:
        await close(pair)
    assert result.is_error is True
    assert result.structured_content["error"].startswith("response_too_large:")
    assert "limit" in result.structured_content["hint"]
