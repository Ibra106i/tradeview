"""Datetime ingress: to_utc is the one place that normalizes to UTC."""

from __future__ import annotations

from datetime import datetime, timedelta, timezone

import pytest

from app.models import Candle, Quote, Timeframe, to_utc, utc_now


def test_naive_datetime_is_assumed_utc():
    naive = datetime(2024, 1, 2, 14, 30)
    result = to_utc(naive)
    assert result.tzinfo is timezone.utc
    assert result.utcoffset() == timedelta(0)
    assert result.replace(tzinfo=None) == naive


def test_aware_datetime_is_converted_to_utc_not_relabelled():
    berlin = timezone(timedelta(hours=2))
    aware = datetime(2024, 1, 2, 14, 30, tzinfo=berlin)
    result = to_utc(aware)
    assert result.tzinfo is timezone.utc
    assert result == datetime(2024, 1, 2, 12, 30, tzinfo=timezone.utc)


def test_to_utc_is_idempotent():
    stamp = to_utc(utc_now())
    assert to_utc(stamp) == stamp


def test_candle_rejects_a_naive_timestamp_at_the_model_boundary():
    candle = Candle(
        symbol="AAPL",
        ts=datetime(2024, 1, 2, 14, 30),  # naive on purpose
        open=1.0,
        high=1.0,
        low=1.0,
        close=1.0,
        volume=1.0,
        provider="fake",
    )
    assert candle.ts.tzinfo is not None
    assert candle.ts.utcoffset() == timedelta(0)


def test_quote_timestamp_is_normalized_too():
    quote = Quote(
        symbol="AAPL",
        price=1.0,
        ts=datetime(2024, 1, 2, 14, 30),  # naive on purpose
        provider="fake",
    )
    assert quote.ts.utcoffset() == timedelta(0)


def test_every_timeframe_has_a_duration_and_no_negative_gap_window():
    for timeframe in Timeframe:
        assert timeframe.duration > timedelta(0)
        assert timeframe.interior_gap_min > timedelta(0)


def test_invalid_symbols_are_rejected():
    from app.models import validate_symbol

    for bad in ("", "aa pl", "TOOLONGSYMBOL", "A$B", "../etc", "a b"):
        with pytest.raises(ValueError):
            validate_symbol(bad)
    assert validate_symbol(" aapl ") == "AAPL"
