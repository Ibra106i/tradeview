"""Per-market directory: venue detection, browse pages, cross-venue search."""

from __future__ import annotations

import json
import sys

import pytest

from app.services.directory import Directory
from app.services.markets import venue_for_symbol
from app.services.universe import Universe


def _write(root, code, rows, label="Test"):
    root.mkdir(parents=True, exist_ok=True)
    (root / f"{code}.json").write_text(
        json.dumps({"market": code, "label": label, "count": len(rows), "symbols": rows})
    )


def _row(symbol, name, cap=100, sector=None, currency="USD"):
    return {
        "symbol": symbol,
        "name": name,
        "type": "stock",
        "exchange": symbol,
        "sector": sector,
        "market_cap": cap,
        "currency": currency,
    }


@pytest.fixture
def directory(tmp_path):
    root = tmp_path / "directory"
    _write(root, "de", [_row("SIE.DE", "Siemens AG", 120_000, currency="EUR")], "Germany")
    _write(root, "l", [_row("AZN.L", "AstraZeneca PLC", 220_000, currency="GBp")], "UK")
    _write(
        root,
        "us",
        [
            _row("MSFT", "Microsoft Corporation", 3_000_000, "Technology"),
            _row("AAPL", "Apple Inc.", 4_000_000, "Technology"),
        ],
        "United States",
    )
    universe_path = tmp_path / "universe.json"
    universe_path.write_text(
        json.dumps(
            {
                "symbols": [
                    {
                        "symbol": "AAPL",
                        "name": "Apple Inc.",
                        "type": "stock",
                        "exchange": "NASDAQ",
                        "sector": None,
                        "industry": "Consumer Electronics",
                        "category": None,
                        "market_cap": 4_000_000,
                        "currency": "USD",
                    },
                    {
                        "symbol": "VTI",
                        "name": "Vanguard Total Stock Market ETF",
                        "type": "etf",
                        "exchange": "NYSE Arca",
                        "sector": None,
                        "industry": None,
                        "category": "Large Blend",
                        "market_cap": 1_000,
                        "currency": "USD",
                    },
                ]
            }
        )
    )
    return Directory(root=root, universe=Universe(universe_path))


def test_market_order_and_counts(directory):
    markets = directory.markets()
    assert [m["market"] for m in markets] == ["US", "DE", "L"]
    assert [m["count"] for m in markets] == [3, 1, 1]
    assert markets[1]["label"] == "Germany"


def test_universe_rows_are_merged_into_us(directory):
    total, rows = directory.list("US", limit=10)
    assert total == 3
    assert [row.symbol for row in rows] == ["AAPL", "MSFT", "VTI"]
    aapl = directory.get("AAPL")
    assert aapl is not None
    # Sector from the screener survives; industry comes from the curated list.
    assert aapl.sector == "Technology"
    assert aapl.industry == "Consumer Electronics"
    assert directory.get("VTI").type == "etf"


def test_list_filters_and_pages(directory):
    total, rows = directory.list("US", query="app", limit=10)
    assert total == 1 and rows[0].symbol == "AAPL"
    total, rows = directory.list("US", kind="etf", limit=10)
    assert total == 1 and rows[0].symbol == "VTI"
    total, rows = directory.list("US", limit=1, offset=1)
    assert total == 3 and [row.symbol for row in rows] == ["MSFT"]
    assert directory.list("XX", limit=10) is None


def test_search_spans_every_venue(directory):
    hits = directory.search("astra", limit=5)
    assert [row.symbol for row in hits] == ["AZN.L"]
    assert directory.get("AZN.L").market == "L"
    assert [row.symbol for row in directory.search("apple", limit=5)][0] == "AAPL"


@pytest.mark.parametrize(
    ("symbol", "code"),
    [
        ("AAPL", "US"),
        ("BRK.B", "US"),
        ("MRK.DE", "DE"),
        ("REL.L", "L"),
        ("3774.HK", "HK"),
        ("OGDC.KA", "KA"),
        ("2395.TW", "TW"),
        ("^GDAXI", "DE"),
    ],
)
def test_venue_for_symbol_accepts_supported_suffixes(symbol, code):
    info = venue_for_symbol(symbol)
    assert info is not None and info.code == code


@pytest.mark.parametrize("symbol", ["SHOP.TO", "ASML.AS", "SAP.F", "AZN.XC", ""])
def test_venue_for_symbol_rejects_foreign_suffixes(symbol):
    assert venue_for_symbol(symbol) is None


def test_installed_directory_loads_shipped_markets():
    """Guard the build artefact: the shipped files must parse into three markets."""
    directory = Directory(universe=Universe())
    markets = {m["market"]: m for m in directory.markets()}
    assert set(markets) == {"US", "DE", "L"}
    assert markets["US"]["count"] >= 7_000
    assert markets["DE"]["count"] >= 2_000
    assert markets["L"]["count"] >= 3_000
    assert directory.get("SIE.DE") is not None
    assert directory.get("AZN.L").currency == "GBp"
    assert sys.version_info >= (3, 12)


def test_universe_venue_comes_from_the_ticker_suffix():
    """`universe.json` predates the `market` field; the suffix must fill it in."""
    universe = Universe()
    assert universe.get("AAPL").market == "US"
    assert universe.get("OGDC.KA").market == "KA"
    assert universe.get("3774.HK").market == "HK"
    assert universe.get("2395.TW").market == "TW"
    assert universe.get("MRK.DE").market == "DE"
    assert universe.get("REL.L").market == "L"
