"""Read-time corporate action adjustment."""

from __future__ import annotations

from datetime import datetime, timezone

import pandas as pd
import pytest

from app.services.adjust import apply_corporate_actions


def _frame() -> pd.DataFrame:
    stamps = [
        datetime(2024, 6, 10, 4, 0, tzinfo=timezone.utc),
        datetime(2024, 6, 11, 4, 0, tzinfo=timezone.utc),
        datetime(2024, 6, 12, 4, 0, tzinfo=timezone.utc),
    ]
    return pd.DataFrame(
        {
            "ts": stamps,
            "open": [99.0, 100.0, 50.0],
            "high": [101.0, 101.0, 51.0],
            "low": [98.0, 99.0, 49.0],
            "close": [100.0, 100.0, 50.0],
            "volume": [100.0, 100.0, 200.0],
            "provider": ["fake", "fake", "fake"],
        }
    )


def _split_action(ex_date: datetime) -> pd.DataFrame:
    return pd.DataFrame(
        [
            {
                "symbol": "AAPL",
                "ts": ex_date,
                "action_type": "split",
                "ratio": 2.0,
                "cash_amount": None,
                "provider": "fake",
            }
        ]
    )


def test_two_for_one_split_halves_prices_and_doubles_volume():
    raw = _frame()
    actions = _split_action(datetime(2024, 6, 12, 4, 0, tzinfo=timezone.utc))

    adjusted = apply_corporate_actions(raw, actions)

    # Pre-split bars: prices / 2, volume * 2.
    assert adjusted.loc[0, "close"] == pytest.approx(50.0)
    assert adjusted.loc[1, "open"] == pytest.approx(50.0)
    assert adjusted.loc[0, "high"] == pytest.approx(50.5)
    assert adjusted.loc[0, "volume"] == pytest.approx(200.0)
    assert adjusted.loc[1, "volume"] == pytest.approx(200.0)

    # Bars on/after the ex-date are untouched (already split-adjusted upstream).
    assert adjusted.loc[2, "close"] == pytest.approx(50.0)
    assert adjusted.loc[2, "volume"] == pytest.approx(200.0)


def test_raw_frame_is_not_mutated():
    raw = _frame()
    before = raw.copy(deep=True)
    apply_corporate_actions(
        raw, _split_action(datetime(2024, 6, 12, 4, 0, tzinfo=timezone.utc))
    )
    pd.testing.assert_frame_equal(raw, before)


def test_dividend_back_adjusts_prior_bars():
    raw = _frame()
    actions = pd.DataFrame(
        [
            {
                "symbol": "AAPL",
                "ts": datetime(2024, 6, 12, 4, 0, tzinfo=timezone.utc),
                "action_type": "dividend",
                "ratio": None,
                "cash_amount": 1.0,
                "provider": "fake",
            }
        ]
    )

    adjusted = apply_corporate_actions(raw, actions)

    # prev_close = 100, factor = 99/100.
    assert adjusted.loc[1, "close"] == pytest.approx(99.0)
    assert adjusted.loc[0, "open"] == pytest.approx(99.0 * 99.0 / 100.0)
    assert adjusted.loc[2, "close"] == pytest.approx(50.0)


def test_no_actions_is_a_plain_copy():
    raw = _frame()
    result = apply_corporate_actions(raw, None)
    pd.testing.assert_frame_equal(result, raw)
    assert result is not raw
