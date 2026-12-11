"""Read-time corporate action adjustment, on real captured Yahoo frames.

Fixtures are raw yfinance output (auto_adjust=False) saved under tests/fixtures.
NVDA's 10:1 split took effect 2024-06-10; Yahoo had already divided history by 10
(2024-06-05 closes at 122.44, not ~1,224), which is what D2 is about.

Continuity is asserted the same way the spec asks: no close-to-close move across
the ex-date larger than 30%.
"""

from __future__ import annotations

from datetime import datetime, timezone
from pathlib import Path

import pandas as pd
import pytest

from app.models import AdjustmentBasis
from app.services.adjust import apply_corporate_actions

FIXTURES = Path(__file__).parent / "fixtures"
SPLIT_TS = pd.Timestamp("2024-06-10", tz="UTC")
SPLIT_RATIO = 10.0
DIVIDEND_TS = pd.Timestamp("2024-06-11", tz="UTC")


def _load(name: str) -> pd.DataFrame:
    path = FIXTURES / name
    if not path.exists():
        pytest.skip(f"fixture {name} was not captured (Yahoo rate limiting)")
    frame = pd.read_csv(path, index_col=0, parse_dates=True)
    frame.index = pd.to_datetime(frame.index, utc=True)
    return frame


def _candle_frame(
    source: pd.DataFrame,
    *,
    basis: AdjustmentBasis,
    fetched_at: str,
    pre_split_scale: float = 1.0,
    provider: str = "yfinance",
) -> pd.DataFrame:
    """Turn a yfinance frame into stored-candle shape.

    ``pre_split_scale`` undoes Yahoo's split adjustment for rows *before* the
    ex-date, which is what a row cached before the split would have held at the
    time. Rows on/after the ex-date are already in post-split terms.
    """
    before = source.index < SPLIT_TS
    price_scale = pd.Series(pre_split_scale, index=source.index).where(before, 1.0)
    frame = pd.DataFrame(
        {
            "ts": source.index,
            "open": source["Open"].to_numpy() * price_scale.to_numpy(),
            "high": source["High"].to_numpy() * price_scale.to_numpy(),
            "low": source["Low"].to_numpy() * price_scale.to_numpy(),
            "close": source["Close"].to_numpy() * price_scale.to_numpy(),
            "volume": source["Volume"].to_numpy() / price_scale.to_numpy(),
            "provider": provider,
            "adjustment_basis": basis.value,
        }
    )
    frame["fetched_at"] = pd.Timestamp(fetched_at, tz="UTC")
    return frame


def _split_action(basis: AdjustmentBasis = AdjustmentBasis.RAW) -> pd.DataFrame:
    return pd.DataFrame(
        [
            {
                "symbol": "NVDA",
                "ts": SPLIT_TS,
                "action_type": "split",
                "ratio": SPLIT_RATIO,
                "cash_amount": None,
                "provider": "yfinance",
                "adjustment_basis": basis.value,
            }
        ]
    )


def _max_move(frame: pd.DataFrame) -> float:
    ordered = frame.sort_values("ts")
    closes = ordered["close"].to_numpy()
    return float(abs(closes[1:] / closes[:-1] - 1.0).max())


def test_split_already_applied_upstream_is_not_applied_again():
    """D2(g)(1): SPLIT_ADJUSTED rows fetched after the split stay untouched."""
    raw = _candle_frame(
        _load("nvda_2024_05_28_2024_06_14.csv"),
        basis=AdjustmentBasis.SPLIT_ADJUSTED,
        fetched_at="2024-06-20T00:00:00",
    )
    applied: list[dict] = []
    adjusted = apply_corporate_actions(raw, _split_action(), applied=applied)

    pd.testing.assert_series_equal(
        adjusted["close"].reset_index(drop=True),
        raw["close"].reset_index(drop=True),
        check_names=False,
    )
    assert applied == []
    assert _max_move(adjusted) < 0.30


def test_rows_cached_before_the_split_are_rescaled_at_read_time():
    """D2(g)(2): a pre-split SPLIT_ADJUSTED cache still holds as-traded prices."""
    source = _load("nvda_2024_05_28_2024_06_14.csv")
    pre = _candle_frame(
        source,
        basis=AdjustmentBasis.SPLIT_ADJUSTED,
        fetched_at="2024-06-01T00:00:00",
        pre_split_scale=SPLIT_RATIO,
    )
    adjusted = apply_corporate_actions(pre, _split_action())
    today = _candle_frame(
        source,
        basis=AdjustmentBasis.SPLIT_ADJUSTED,
        fetched_at="2024-06-20T00:00:00",
    )

    pd.testing.assert_series_equal(
        adjusted["close"].reset_index(drop=True),
        today["close"].reset_index(drop=True),
        check_names=False,
        rtol=1e-9,
    )
    assert _max_move(adjusted) < 0.30


def test_raw_basis_is_adjusted_across_the_split():
    """D2(g)(3): Alpaca-style RAW data must be adjusted."""
    source = _load("nvda_2024_05_28_2024_06_14.csv")
    raw = _candle_frame(
        source,
        basis=AdjustmentBasis.RAW,
        fetched_at="2024-06-20T00:00:00",
        pre_split_scale=SPLIT_RATIO,
        provider="alpaca",
    )
    adjusted = apply_corporate_actions(raw, _split_action(AdjustmentBasis.RAW))

    pre = adjusted[adjusted["ts"] < SPLIT_TS]["close"]
    post = adjusted[adjusted["ts"] >= SPLIT_TS]["close"]
    assert pre.iloc[-1] == pytest.approx(120.888, rel=1e-3)
    assert post.iloc[0] == pytest.approx(121.79, rel=1e-3)
    assert _max_move(adjusted) < 0.30


def test_volume_scales_inversely_in_every_case():
    """D2(g)(4)."""
    source = _load("nvda_2024_05_28_2024_06_14.csv")
    for basis, scale, fetched in (
        (AdjustmentBasis.RAW, SPLIT_RATIO, "2024-06-20T00:00:00"),
        (AdjustmentBasis.SPLIT_ADJUSTED, SPLIT_RATIO, "2024-06-01T00:00:00"),
    ):
        raw = _candle_frame(
            source, basis=basis, fetched_at=fetched, pre_split_scale=scale
        )
        adjusted = apply_corporate_actions(raw, _split_action(basis))
        mask = adjusted["ts"] < SPLIT_TS
        before = raw.loc[mask, "volume"].to_numpy()
        after = adjusted.loc[mask, "volume"].to_numpy()
        assert after == pytest.approx(before * SPLIT_RATIO)

    untouched = _candle_frame(
        source,
        basis=AdjustmentBasis.SPLIT_ADJUSTED,
        fetched_at="2024-06-20T00:00:00",
    )
    applied = apply_corporate_actions(untouched, _split_action())
    pd.testing.assert_series_equal(
        applied["volume"].reset_index(drop=True),
        untouched["volume"].reset_index(drop=True),
        check_names=False,
    )


def test_mixed_provider_series_stays_continuous():
    """D2(g)(5): RAW rows from one provider, SPLIT_ADJUSTED from another."""
    source = _load("nvda_2024_05_28_2024_06_14.csv")
    raw_part = _candle_frame(
        source[source.index < SPLIT_TS],
        basis=AdjustmentBasis.RAW,
        fetched_at="2024-06-20T00:00:00",
        pre_split_scale=SPLIT_RATIO,
        provider="alpaca",
    )
    adjusted_part = _candle_frame(
        source[source.index >= SPLIT_TS],
        basis=AdjustmentBasis.SPLIT_ADJUSTED,
        fetched_at="2024-06-20T00:00:00",
        provider="yfinance",
    )
    mixed = pd.concat([raw_part, adjusted_part], ignore_index=True)

    result = apply_corporate_actions(mixed, _split_action())
    assert _max_move(result) < 0.30
    assert set(result["provider"]) == {"alpaca", "yfinance"}


def test_split_adjusted_dividend_amounts_are_not_rescaled():
    """Yahoo reports dividends already divided by later splits (NVDA 0.04 -> 0.004)."""
    source = _load("nvda_2024_05_28_2024_06_14.csv")
    raw = _candle_frame(
        source,
        basis=AdjustmentBasis.SPLIT_ADJUSTED,
        fetched_at="2024-06-20T00:00:00",
    )
    dividend = pd.DataFrame(
        [
            {
                "symbol": "NVDA",
                "ts": DIVIDEND_TS,
                "action_type": "dividend",
                "ratio": None,
                "cash_amount": 0.01,
                "provider": "yfinance",
                "adjustment_basis": AdjustmentBasis.SPLIT_ADJUSTED.value,
            }
        ]
    )
    applied: list[dict] = []
    adjusted = apply_corporate_actions(raw, dividend, applied=applied)

    prev_close = float(raw[raw["ts"] < DIVIDEND_TS]["close"].iloc[-1])
    expected = prev_close * (prev_close - 0.01) / prev_close
    assert float(adjusted[adjusted["ts"] < DIVIDEND_TS]["close"].iloc[-1]) == pytest.approx(
        expected, rel=1e-9
    )
    assert applied[0]["cash_amount"] == pytest.approx(0.01)


def test_raw_dividend_amounts_are_scaled_by_later_splits():
    """A pre-split $0.10 dividend is $0.01 once the 10:1 split is applied."""
    source = _load("nvda_2024_05_28_2024_06_14.csv")
    raw = _candle_frame(
        source,
        basis=AdjustmentBasis.RAW,
        fetched_at="2024-06-20T00:00:00",
        pre_split_scale=SPLIT_RATIO,
    )
    actions = pd.concat(
        [
            _split_action(AdjustmentBasis.RAW),
            pd.DataFrame(
                [
                    {
                        "symbol": "NVDA",
                        # A dividend paid *before* the split: its declared $0.10 is
                        # in pre-split dollars, so the 10:1 split makes it $0.01.
                        "ts": pd.Timestamp("2024-06-05", tz="UTC"),
                        "action_type": "dividend",
                        "ratio": None,
                        "cash_amount": 0.10,
                        "provider": "alpaca",
                        "adjustment_basis": AdjustmentBasis.RAW.value,
                    }
                ]
            ),
        ],
        ignore_index=True,
    )
    applied: list[dict] = []
    apply_corporate_actions(raw, actions, applied=applied)

    dividend_entry = [item for item in applied if item["action_type"] == "dividend"][0]
    assert dividend_entry["cash_amount"] == pytest.approx(0.01)


def test_aapl_fixture_has_no_discontinuity_across_the_2020_split():
    """Second real fixture (4:1 on 2020-08-31); skipped if rate limited."""
    source = _load("aapl_2020_08_20_2020_09_10.csv")
    split_ts = pd.Timestamp("2020-08-31", tz="UTC")
    frame = _candle_frame(
        source,
        basis=AdjustmentBasis.SPLIT_ADJUSTED,
        fetched_at="2020-09-10T00:00:00",
    )
    actions = pd.DataFrame(
        [
            {
                "symbol": "AAPL",
                "ts": split_ts,
                "action_type": "split",
                "ratio": 4.0,
                "cash_amount": None,
                "provider": "yfinance",
                "adjustment_basis": AdjustmentBasis.SPLIT_ADJUSTED.value,
            }
        ]
    )
    adjusted = apply_corporate_actions(frame, actions)
    assert _max_move(adjusted) < 0.30


def test_raw_frame_is_not_mutated():
    frame = pd.DataFrame(
        {
            "ts": pd.to_datetime(
                ["2024-06-05", "2024-06-10"], utc=True
            ),
            "open": [100.0, 10.0],
            "high": [100.0, 10.0],
            "low": [100.0, 10.0],
            "close": [100.0, 10.0],
            "volume": [10.0, 100.0],
            "provider": ["fake", "fake"],
            "adjustment_basis": [AdjustmentBasis.RAW.value] * 2,
        }
    )
    before = frame.copy(deep=True)
    apply_corporate_actions(frame, _split_action())
    pd.testing.assert_frame_equal(frame, before)


@pytest.mark.live
def test_live_nvda_series_is_continuous_across_the_split():
    """Opt-in: real network. Skipped by default via the `live` marker."""
    import yfinance as yf

    history = yf.Ticker("NVDA").history(
        start="2024-06-03", end="2024-06-14", interval="1d", auto_adjust=False
    )
    if history.empty:
        pytest.skip("Yahoo rate limited the live check")
    history.index = pd.to_datetime(history.index, utc=True)
    frame = _candle_frame(
        history,
        basis=AdjustmentBasis.SPLIT_ADJUSTED,
        fetched_at=datetime.now(timezone.utc).isoformat(),
    )
    adjusted = apply_corporate_actions(frame, _split_action())
    assert _max_move(adjusted) < 0.30
