"""Derived maths: aggregation buckets, indicators and screener filters."""

from __future__ import annotations

from datetime import datetime, timedelta, timezone

import pytest

from app.mcp.derive import (
    SCREENER_COLUMNS,
    adx,
    aggregate_candles,
    bollinger,
    cci,
    ema,
    field_value,
    filter_rows,
    indicator_series,
    latest,
    macd,
    matches,
    momentum,
    normalise_candles,
    normalise_filters,
    rsi,
    screener_columns,
    sma,
    sort_rows,
    stochastic,
    technicals_rating,
    uses_quote_fields,
    vwap,
)


def bar(stamp: str, o: float, h: float, l: float, c: float, v: float = 1.0):
    return {"ts": stamp, "open": o, "high": h, "low": l, "close": c, "volume": v}


def iso(value: datetime) -> str:
    return value.astimezone(timezone.utc).isoformat().replace("+00:00", "Z")


# --------------------------------------------------------------------- candles
def test_normalise_sorts_and_skips_bad_rows():
    rows = normalise_candles(
        [
            bar("2024-01-02T00:00:00Z", 2, 3, 1, 2),
            {"ts": "not-a-date", "open": 1, "high": 1, "low": 1, "close": 1},
            bar("2024-01-01T00:00:00Z", 1, 2, 0.5, 1.5),
            {"open": 9, "high": 9, "low": 9, "close": 9},  # no timestamp
        ]
    )
    assert [row["c"] for row in rows] == [1.5, 2.0]
    assert rows[0]["_ts"] < rows[1]["_ts"]


def test_to_ts_assumes_utc():
    from app.mcp.derive import to_ts

    assert to_ts("2024-01-01T00:00:00").tzinfo == timezone.utc
    assert to_ts("2024-01-01T02:00:00+02:00").hour == 0


# ----------------------------------------------------------------- aggregation
def test_4h_buckets_are_utc_hour_groups():
    rows = aggregate_candles(
        [
            bar("2024-06-03T01:00:00Z", 10, 12, 9, 11, 2),
            bar("2024-06-03T02:00:00Z", 11, 15, 10, 14, 3),
            bar("2024-06-03T03:59:00Z", 14, 16, 13, 15, 5),
            bar("2024-06-03T04:00:00Z", 15, 18, 14, 17, 7),
            bar("2024-06-03T05:30:00Z", 17, 19, 16, 18, 11),
        ],
        "4h",
    )
    assert len(rows) == 2
    first, second = rows
    assert first["_ts"] == datetime(2024, 6, 3, 0, tzinfo=timezone.utc)
    assert (first["o"], first["h"], first["l"], first["c"], first["v"]) == (10, 16, 9, 15, 10)
    assert second["_ts"] == datetime(2024, 6, 3, 4, tzinfo=timezone.utc)
    assert (second["o"], second["h"], second["l"], second["c"], second["v"]) == (15, 19, 14, 18, 18)


def test_weekly_buckets_start_on_monday():
    rows = aggregate_candles(
        [
            bar("2024-06-03T14:00:00Z", 1, 2, 1, 2),  # Monday
            bar("2024-06-07T14:00:00Z", 2, 3, 2, 3),  # Friday
            bar("2024-06-09T14:00:00Z", 3, 4, 3, 4),  # Sunday
            bar("2024-06-10T14:00:00Z", 4, 5, 4, 5),  # next Monday
        ],
        "1W",
    )
    assert [row["_ts"] for row in rows] == [
        datetime(2024, 6, 3, tzinfo=timezone.utc),
        datetime(2024, 6, 10, tzinfo=timezone.utc),
    ]
    assert rows[0]["o"] == 1 and rows[0]["c"] == 4 and rows[0]["v"] == 3


def test_monthly_buckets_are_calendar_months():
    rows = aggregate_candles(
        [
            bar("2024-01-02T00:00:00Z", 1, 2, 0.5, 1.5),
            bar("2024-01-31T23:00:00Z", 1.5, 3, 1, 2.5),
            bar("2024-02-01T00:00:00Z", 2.5, 4, 2, 3.5),
        ],
        "M",
    )
    assert [row["_ts"] for row in rows] == [
        datetime(2024, 1, 1, tzinfo=timezone.utc),
        datetime(2024, 2, 1, tzinfo=timezone.utc),
    ]
    assert rows[0]["c"] == 2.5 and rows[1]["o"] == 2.5


def test_unknown_aggregation_interval_is_an_error():
    with pytest.raises(ValueError):
        aggregate_candles([bar("2024-01-01T00:00:00Z", 1, 1, 1, 1)], "2h")


# ------------------------------------------------------------------ indicators
def test_sma_aligns_none_until_the_window_is_full():
    assert sma([1, 2, 3, 4, 5], 3) == [None, None, 2.0, 3.0, 4.0]
    assert sma([1, 2], 5) == [None, None]
    assert sma([1, 2], 0) == [None, None]


def test_ema_seeds_with_sma_then_smooths():
    assert ema([1, 2, 3, 4, 5], 3) == [None, None, 2.0, 3.0, 4.0]
    assert ema([1, 2], 3) == [None, None]


def test_rsi_extremes_and_flat_series():
    rising = [float(value) for value in range(1, 31)]
    falling = list(reversed(rising))
    flat = [5.0] * 30

    assert latest(rsi(rising, 14)) == pytest.approx(100.0)
    assert latest(rsi(falling, 14)) == pytest.approx(0.0)
    assert latest(rsi(flat, 14)) == pytest.approx(50.0)
    assert latest(rsi([1.0, 2.0], 14)) is None


def test_macd_components_are_consistent():
    values = [100 + index * 0.5 for index in range(80)]
    result = macd(values)
    line, signal, histogram = result["macd"], result["signal"], result["hist"]

    assert len(line) == len(values)
    assert all(value is None for value in line[:25])
    assert line[60] is not None and signal[60] is not None and histogram[60] is not None
    assert histogram[60] == pytest.approx(line[60] - signal[60])
    assert line[79] > 0  # steadily rising closes


def test_bollinger_bands_collapse_on_a_flat_series():
    result = bollinger([5.0] * 30, period=20)
    assert result["middle"][29] == pytest.approx(5.0)
    assert result["upper"][29] == pytest.approx(5.0)
    assert result["lower"][29] == pytest.approx(5.0)
    assert result["upper"][10] is None


def test_adx_scores_the_uptrend():
    candles = normalise_candles(
        [
            bar(iso(datetime(2024, 1, 1, tzinfo=timezone.utc) + timedelta(days=index)),
                index, index + 2, index - 0.5, index + 1, 10)
            for index in range(60)
        ]
    )
    result = adx(candles, 14)
    assert latest(result["plus_di"]) > latest(result["minus_di"])
    value = latest(result["adx"])
    assert value is not None and 0 <= value <= 100


def test_vwap_of_a_constant_price_is_that_price():
    candles = normalise_candles(
        [bar(f"2024-01-{index:02d}T00:00:00Z", 10, 10, 10, 10, 2) for index in range(1, 6)]
    )
    assert vwap(candles) == [10.0] * 5


def test_stochastic_and_cci_on_a_flat_series():
    candles = normalise_candles(
        [bar(f"2024-01-{index:02d}T00:00:00Z", 10, 10, 10, 10) for index in range(1, 25)]
    )
    stoch = stochastic(candles, 14, 3)
    assert latest(stoch["k"]) == pytest.approx(50.0)
    assert latest(cci(candles, 20)) == pytest.approx(0.0)


def test_momentum_reads_the_n_bar_difference():
    assert momentum([1, 2, 4, 8], 2) == [None, None, 3.0, 6.0]
    assert latest([1, None, None]) == 1.0
    assert latest([None, None]) is None


# --------------------------------------------------------------- run_indicator
def test_indicator_series_sma_shape():
    candles = [bar(f"2024-01-{index:02d}T00:00:00Z", 1, 2, 0.5, float(index)) for index in range(1, 21)]
    _plots, values, metainfo = indicator_series(candles, "sma", {"period": 5})

    assert len(values) == 20
    assert values[0]["plot_0"] is None
    assert values[4]["plot_0"] is not None
    assert set(values[0]) == {"t", "plot_0"}
    assert metainfo["indicator"] == "sma"
    assert metainfo["params"] == {"period": 5}
    assert metainfo["plots"][0]["title"] == "SMA 5"
    assert metainfo["last_values"]["plot_0"] == pytest.approx(latest(sma([float(i) for i in range(1, 21)], 5)))


def test_indicator_series_macd_and_bollinger_plots():
    candles = [bar(f"2024-01-{index:02d}T00:00:00Z", 100, 101, 99, 100 + index * 0.3) for index in range(1, 61)]
    _plots, values, metainfo = indicator_series(candles, "macd")
    assert {plot["id"] for plot in metainfo["plots"]} == {"macd", "signal", "hist"}
    assert set(values[-1]) == {"t", "macd", "signal", "hist"}

    _plots, values, metainfo = indicator_series(candles, "bollinger", {"period": 10, "mult": 1.5})
    assert {plot["id"] for plot in metainfo["plots"]} == {"middle", "upper", "lower"}
    assert metainfo["params"] == {"period": 10, "mult": 1.5}
    assert all(key in values[-1] for key in ("middle", "upper", "lower"))


def test_indicator_series_vwap_and_bad_params():
    candles = [bar("2024-01-01T00:00:00Z", 10, 10, 10, 10)]
    _plots, values, metainfo = indicator_series(candles, "vwap")
    assert values[0]["plot_0"] == pytest.approx(10.0)
    assert metainfo["params"] == {}

    _plots, _values, metainfo = indicator_series(candles, "sma", {"period": "oops"})
    assert metainfo["params"] == {"period": 20}

    with pytest.raises(ValueError):
        indicator_series(candles, "ichimoku")


# ----------------------------------------------------------- technical rating
def test_technicals_rating_is_a_documented_local_subset():
    candles = [
        bar(iso(datetime(2023, 1, 1, tzinfo=timezone.utc) + timedelta(days=index)),
            100 + index, 102 + index, 99 + index, 101 + index, 1000)
        for index in range(260)
    ]
    rating = technicals_rating(candles)

    assert rating["method"] == "tradeview_local_v1"
    assert rating["coverage"] == {
        "oscillators": 4,
        "moving_averages": 12,
        "expected_oscillators": 4,
        "expected_moving_averages": 12,
        "bars": 260,
        "complete": True,
    }
    assert rating["summary"] in {"buy", "sell", "neutral"}
    assert len(rating["components"]) == 17  # 4 oscillators + 12 MAs + ADX
    assert all(item["available"] is True for item in rating["components"])
    assert sum(rating["counts"].values()) == len(rating["components"])
    assert all(item["signal"] in {"buy", "sell", "neutral"} for item in rating["components"])
    names = {item["name"] for item in rating["components"]}
    assert {"RSI(14)", "ADX(14)", "SMA(200)", "EMA(10)"} <= names
    assert "Not TradingView's rating" in rating["note"]


def test_technicals_rating_reports_short_history_instead_of_neutral():
    # 60 bars: the 10/20/30/50 averages exist, the 100/200 ones do not. Those
    # must be marked unavailable and left out of the counts, not counted as
    # neutral signals that dilute the rating.
    candles = [
        bar(iso(datetime(2023, 1, 1, tzinfo=timezone.utc) + timedelta(days=index)),
            100 + index, 102 + index, 99 + index, 101 + index, 1000)
        for index in range(60)
    ]
    rating = technicals_rating(candles)
    coverage = rating["coverage"]

    assert coverage["bars"] == 60
    assert coverage["complete"] is False
    assert (coverage["oscillators"], coverage["moving_averages"]) == (4, 8)
    missing = [item for item in rating["components"] if not item["available"]]
    assert {item["name"] for item in missing} == {"SMA(100)", "SMA(200)", "EMA(100)", "EMA(200)"}
    assert all(item["signal"] == "neutral" for item in missing)
    assert sum(rating["counts"].values()) == 13
    assert "unavailable rather than neutral" in rating["note"]


def test_technicals_rating_accepts_aggregated_candles():
    # aggregate_candles emits ``_ts`` rows; re-normalising them must not drop
    # every bar and collapse the rating to the empty-series four-components.
    daily = [
        bar(iso(datetime(2023, 1, 2, tzinfo=timezone.utc) + timedelta(days=index)),
            100 + index, 102 + index, 99 + index, 101 + index, 1000)
        for index in range(260)
    ]
    weekly = aggregate_candles(daily, "1W")
    rating = technicals_rating(weekly)

    assert rating["coverage"]["bars"] == len(weekly)
    assert len(rating["components"]) == 17
    assert rating["price"] == pytest.approx(360.0, rel=1e-6)


def test_technicals_rating_without_candles_is_neutral():
    rating = technicals_rating([])
    assert rating["price"] is None
    assert rating["summary"] == "neutral"
    assert all(item["value"] is None for item in rating["components"])


# -------------------------------------------------------------------- screener
def test_normalise_filters_dict_form():
    filters = {
        "market_cap": {"min": 1_000, "max": 5_000},
        "sector": "Technology",
        "type": ["stock", "etf"],
        "close": {"operator": "above", "value": 10},
    }
    parsed = normalise_filters(filters)
    assert parsed == [
        ("market_cap", "gte", 1_000),
        ("market_cap", "lte", 5_000),
        ("sector", "eq", "Technology"),
        ("type", "in", ["stock", "etf"]),
        ("close", "gt", 10),
    ]


def test_normalise_filters_list_and_empty_forms():
    parsed = normalise_filters(
        [
            {"field": "market_cap", "operator": ">", "value": 10},
            {"left": "name", "operation": "match", "right": "apple"},
            {"field": "sector", "operator": "in_range", "value": ["Technology", "Health"]},
            {"value": 1},
            "nonsense",
        ]
    )
    assert parsed == [
        ("market_cap", "gt", 10),
        ("name", "contains", "apple"),
        ("sector", "in", ["Technology", "Health"]),
    ]
    assert normalise_filters(None) == []


def test_field_value_aliases_and_quote_fields():
    row = {"symbol": "AAPL", "name": "Apple", "market_cap": 10, "close": 123}
    quotes = {"AAPL": {"price": 100, "change_percent": 2.5, "change": 2.4, "volume": 555}}

    assert field_value(row, "description") == "Apple"
    assert field_value(row, "ticker") == "AAPL"
    assert field_value(row, "regular_market_price", quotes) == 100
    assert field_value(row, "last", quotes) == 100
    assert field_value(row, "change_percent", quotes) == 2.5
    assert field_value(row, "change_abs", quotes) == 2.4
    assert field_value(row, "volume", quotes) == 555
    assert field_value(row, "market_cap_basic") == 10
    assert field_value(row, "close", {}) is None


def test_matches_supports_every_documented_operator():
    assert matches(5, "gt", 4)
    assert matches(5, "gte", 5)
    assert matches(4, "lt", 5)
    assert matches(5, "lte", 5)
    assert matches(5, "eq", 5.0)
    assert matches("Apple", "eq", "apple")
    assert matches("Apple", "neq", "Microsoft")
    assert matches("stock", "in", ["stock", "etf"])
    assert matches("stock", "not_in", ["etf"])
    assert matches("Apple Inc.", "contains", "apple")
    assert not matches(None, "gt", 1)
    assert matches(5, "contains", None) is False
    assert not matches(5, "wat", 1)


def test_filter_rows_combines_with_and():
    rows = [
        {"symbol": "AAPL", "name": "Apple", "market_cap": 3_000},
        {"symbol": "MSFT", "name": "Microsoft", "market_cap": 2_500},
        {"symbol": "TINY", "name": "Tiny", "market_cap": 10},
    ]
    filtered = filter_rows(rows, {"market_cap": {"min": 1_000}, "name": {"operator": "match", "value": "app"}})
    assert [row["symbol"] for row in filtered] == ["AAPL"]
    assert filter_rows(rows, None) == rows


def test_sort_rows_orders_by_field_with_nulls_last():
    rows = [
        {"symbol": "A", "market_cap": 3},
        {"symbol": "B", "market_cap": None},
        {"symbol": "C", "market_cap": 5},
    ]
    assert [row["symbol"] for row in sort_rows(rows, "market_cap", "desc")] == ["C", "A", "B"]
    assert [row["symbol"] for row in sort_rows(rows, "market_cap", "asc")] == ["A", "C", "B"]
    assert sort_rows(rows, None) == rows


def test_sort_rows_falls_back_to_string_comparison():
    rows = [{"symbol": "A", "name": 10}, {"symbol": "B", "name": "9"}]
    assert len(sort_rows(rows, "name", "asc")) == 2


def test_uses_quote_fields():
    assert uses_quote_fields({"close": {"min": 1}})
    assert uses_quote_fields(None, "volume")
    assert uses_quote_fields({"change_percent": {"min": 1}})
    assert not uses_quote_fields({"market_cap": {"min": 1}}, "sector")


def test_screener_columns_are_filterable():
    assert SCREENER_COLUMNS
    quote_columns = screener_columns(group="quote")
    assert quote_columns and all(row["group"] == "quote" for row in quote_columns)
    search = screener_columns(search="market cap")
    assert [row["field"] for row in search] == ["market_cap"]
    echoed = screener_columns(market="US")
    assert all(row["market"] == "US" for row in echoed)
    assert screener_columns(group="nope") == []
