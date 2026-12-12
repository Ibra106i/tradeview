"""``EXCHANGE:TICKER`` compatibility: resolution, notes and suggestions."""

from __future__ import annotations

import json
from pathlib import Path

import pytest

from app.mcp.symbols import (
    EXCHANGE_SUFFIX,
    MARKET_ALIASES,
    ResolvedSymbol,
    SymbolNotFound,
    SymbolResolver,
    market_code,
    tv_symbol,
)
from app.services.directory import Directory

US_ROWS = [
    {"symbol": "AAPL", "name": "Apple Inc.", "type": "stock", "exchange": "NASDAQ", "currency": "USD"},
    {"symbol": "SAP", "name": "SAP SE ADR", "type": "stock", "exchange": "NYSE", "currency": "USD"},
    {"symbol": "MSFT", "name": "Microsoft", "type": "stock", "exchange": "NASDAQ", "currency": "USD"},
]
DE_ROWS = [
    {"symbol": "SAP.DE", "name": "SAP SE", "type": "stock", "exchange": "XETRA", "currency": "EUR"},
    {"symbol": "BMW.DE", "name": "BMW", "type": "stock", "exchange": "XETRA", "currency": "EUR"},
]
L_ROWS = [
    {"symbol": "VOD.L", "name": "Vodafone", "type": "stock", "exchange": "LSE", "currency": "GBp"},
]


def write_market(root: Path, code: str, label: str, rows: list[dict]) -> None:
    payload = {"label": label, "generated_at": "2024-06-01", "symbols": rows}
    (root / f"{code.lower()}.json").write_text(json.dumps(payload), encoding="utf-8")


@pytest.fixture
def directory(tmp_path: Path) -> Directory:
    write_market(tmp_path, "US", "United States", US_ROWS)
    write_market(tmp_path, "DE", "Germany (Xetra)", DE_ROWS)
    write_market(tmp_path, "L", "United Kingdom (LSE)", L_ROWS)
    return Directory(root=tmp_path)


@pytest.fixture
def resolver(directory: Directory) -> SymbolResolver:
    return SymbolResolver(directory)


@pytest.mark.parametrize(
    ("requested", "canonical", "market", "exchange"),
    [
        ("NASDAQ:AAPL", "AAPL", "US", "NASDAQ"),
        ("NYSE:SAP", "SAP", "US", "NYSE"),
        ("XETRA:SAP", "SAP.DE", "DE", "XETRA"),
        ("LSE:VOD", "VOD.L", "L", "LSE"),
        ("HKEX:0700", "0700.HK", "HK", "HKEX"),
        ("PSX:OGDC", "OGDC.KA", "KA", "PSX"),
        ("TWSE:2330", "2330.TW", "TW", "TWSE"),
    ],
)
def test_exchange_symbols_round_trip(resolver, requested, canonical, market, exchange):
    resolved = resolver.resolve(requested)
    assert resolved.symbol == canonical
    assert resolved.market == market
    assert resolved.exchange == exchange
    assert resolved.requested == requested


@pytest.mark.parametrize(
    ("alias", "code"),
    [
        ("america", "US"),
        ("USA", "US"),
        ("germany", "DE"),
        ("uk", "L"),
        ("london", "L"),
        ("hong kong", "HK"),
        ("pakistan", "KA"),
        ("taiwan", "TW"),
        ("DE", "DE"),
    ],
)
def test_market_aliases(alias, code):
    assert market_code(alias) == code


def test_market_code_defaults_for_missing_and_unknown():
    assert market_code(None) is None
    assert market_code("  ") is None
    assert market_code("mars", "US") == "US"
    assert MARKET_ALIASES["AMERICA"] == "US"


def test_every_tv_exchange_has_a_suffix_and_market():
    for exchange, (suffix, market) in EXCHANGE_SUFFIX.items():
        assert suffix in {"", ".DE", ".L", ".HK", ".KA", ".TW"}
        assert market in {"US", "DE", "L", "HK", "KA", "TW"}
        assert exchange == exchange.upper()


def test_bare_ticker_known_to_the_directory_has_no_note(resolver):
    resolved = resolver.resolve("AAPL")
    assert resolved.symbol == "AAPL"
    assert resolved.exchange == "NASDAQ"
    assert resolved.market == "US"
    assert resolved.note is None
    assert resolved.fields() == {"symbol": "AAPL"}


def test_bare_yahoo_suffix_is_kept(resolver):
    resolved = resolver.resolve("sap.de")
    assert resolved.symbol == "SAP.DE"
    assert resolved.market == "DE"
    assert resolved.exchange == "XETRA"
    assert resolved.requested == "sap.de"
    # Case-insensitive match: ``symbol_requested`` is only echoed when it differs.
    assert resolved.fields() == {"symbol": "SAP.DE"}


def test_unknown_bare_ticker_carries_a_note(resolver):
    resolved = resolver.resolve("ZZZZ")
    assert resolved.symbol == "ZZZZ"
    assert resolved.market == "US"
    assert "bare ticker not found" in (resolved.note or "")
    fields = resolved.fields()
    assert fields["symbol_note"] == resolved.note
    assert "symbol_requested" not in fields


def test_requested_echo_only_when_it_differs(resolver):
    resolved = resolver.resolve("XETRA:SAP")
    fields = resolved.fields()
    assert fields["symbol"] == "SAP.DE"
    assert fields["symbol_requested"] == "XETRA:SAP"
    assert "symbol_note" not in fields


def test_unknown_exchange_lists_at_most_five_suggestions(resolver):
    with pytest.raises(SymbolNotFound) as excinfo:
        resolver.resolve("FOO:AAPL")

    assert excinfo.value.code == "symbol_not_found"
    assert 1 <= len(excinfo.value.suggestions) <= 5
    assert "NASDAQ:AAPL" in excinfo.value.suggestions


def test_us_exchange_rejects_a_foreign_suffix(resolver):
    with pytest.raises(SymbolNotFound) as excinfo:
        resolver.resolve("NASDAQ:SAP.DE")
    assert "DE ticker on a US exchange" in str(excinfo.value)
    assert excinfo.value.suggestions


def test_exchange_without_a_matching_listing_suggests_alternatives(resolver):
    with pytest.raises(SymbolNotFound) as excinfo:
        resolver.resolve("XETRA:VOD")
    assert "no DE listing" in str(excinfo.value)
    assert any(item.startswith("LSE:VOD") for item in excinfo.value.suggestions)


@pytest.mark.parametrize("value", ["", "   ", "AAPL!", "$AAPL", "A" * 17])
def test_invalid_tickers_raise_symbol_not_found(resolver, value):
    with pytest.raises(SymbolNotFound):
        resolver.resolve(value)


def test_spaces_in_a_ticker_are_removed(resolver):
    assert resolver.resolve(" A A P L ").symbol == "AAPL"


def test_a_known_suffix_on_an_unknown_market_still_resolves_without_directory():
    resolved = SymbolResolver().resolve("0700.HK")
    assert resolved.symbol == "0700.HK"
    assert resolved.market == "HK"
    assert resolved.exchange == "HKEX"
    assert resolved.note is None


def test_us_ticker_is_not_rejected_for_an_unknown_directory():
    resolved = SymbolResolver().resolve("NASDAQ:AAPL")
    assert resolved.symbol == "AAPL"
    assert resolved.exchange == "NASDAQ"


@pytest.mark.parametrize(
    ("symbol", "exchange", "expected"),
    [
        ("AAPL", "NASDAQ", "NASDAQ:AAPL"),
        ("SAP", "NYSE", "NYSE:SAP"),
        ("SAP.DE", "XETRA", "XETRA:SAP.DE"),
        ("VOD.L", "LSE", "LSE:VOD.L"),
        ("0700.HK", None, "HKEX:0700.HK"),
        ("OGDC.KA", None, "PSX:OGDC.KA"),
        ("2330.TW", None, "TWSE:2330.TW"),
        ("AAPL", "NYSEARCA", "AMEX:AAPL"),
        ("AAPL", "FRA", "XETRA:AAPL"),
    ],
)
def test_tv_symbol_rendering(symbol, exchange, expected):
    assert tv_symbol(symbol, exchange=exchange) == expected


def test_tv_symbol_uses_directory_exchange(directory):
    assert tv_symbol("SAP.DE", directory=directory) == "XETRA:SAP.DE"
    assert tv_symbol("AAPL", directory=directory) == "NASDAQ:AAPL"


def test_resolved_fields_shape():
    resolved = ResolvedSymbol(
        symbol="SAP.DE",
        requested="XETRA:SAP",
        market="DE",
        exchange="XETRA",
        name="SAP SE",
        currency="EUR",
        type="stock",
        note="note",
    )
    assert resolved.fields() == {
        "symbol": "SAP.DE",
        "symbol_requested": "XETRA:SAP",
        "symbol_note": "note",
    }


class _NullClient:
    """ToolContext only needs a client to exist for resolution tests."""


def test_tool_context_resolves_through_the_lazy_directory(directory, monkeypatch):
    from app.mcp import context as context_module
    from app.mcp.config import McpConfig
    from app.mcp.context import ToolContext

    # Production builds a ToolContext with no directory and loads one on first
    # use. A resolver constructed before that load skips the directory entirely,
    # losing name/currency and adding a false "not found" note, so resolve
    # before touching ``context.directory``.
    monkeypatch.setattr(context_module, "Directory", lambda: directory)
    context = ToolContext(McpConfig(), _NullClient())
    resolved = context.resolve("AAPL")
    assert (resolved.name, resolved.currency) == ("Apple Inc.", "USD")
    assert resolved.note is None
    assert context.resolve("SAP.DE").currency == "EUR"
    assert context.resolve("BBCA").note is not None


@pytest.mark.parametrize(
    ("requested", "currency"),
    [
        ("AAPL", "USD"),
        ("SAP.DE", "EUR"),
        ("VOD.L", "GBp"),
        ("0700.HK", "HKD"),
        ("OGDC.KA", "PKR"),
        ("2330.TW", "TWD"),
        ("HKEX:0005", "HKD"),
        ("NYSE:SAP", "USD"),
    ],
)
def test_currency_is_known_without_a_directory_row(resolver, requested, currency):
    # A venue dictates quoted units even when the listing has no directory row.
    assert resolver.resolve(requested).currency == currency
