"""Parquet storage: atomicity, schema guard, persisted provenance."""

from __future__ import annotations

import os
from datetime import datetime, timedelta, timezone

import pandas as pd
import pyarrow as pa
import pyarrow.parquet as pq
import pytest

from app.models import AdjustmentBasis, Candle, Timeframe
from app.storage import candles as candles_module
from app.storage.candles import CandleSchemaError, CandleStore

TS = datetime(2024, 6, 5, 4, 0, tzinfo=timezone.utc)


def _candle(close: float = 100.0) -> Candle:
    return Candle(
        symbol="AAPL",
        ts=TS,
        open=close,
        high=close,
        low=close,
        close=close,
        volume=10.0,
        provider="fake",
        fetched_at=datetime(2024, 6, 20, tzinfo=timezone.utc),
        adjustment_basis=AdjustmentBasis.SPLIT_ADJUSTED,
    )


def test_fetched_at_and_basis_are_persisted_not_regenerated(tmp_path):
    store = CandleStore(tmp_path)
    store.upsert_candles("AAPL", Timeframe.D1, [_candle()])

    frame = store.read("AAPL", Timeframe.D1)
    assert frame.loc[0, "fetched_at"].to_pydatetime() == datetime(
        2024, 6, 20, tzinfo=timezone.utc
    )
    assert frame.loc[0, "adjustment_basis"] == AdjustmentBasis.SPLIT_ADJUSTED.value


def test_failed_write_leaves_the_original_file_and_no_temp_file(tmp_path, monkeypatch):
    store = CandleStore(tmp_path)
    store.upsert_candles("AAPL", Timeframe.D1, [_candle(100.0)])
    path = store.path_for("AAPL", Timeframe.D1)
    before = pd.read_parquet(path)

    def explode(*args, **kwargs):
        raise OSError("disk full mid-write")

    monkeypatch.setattr(candles_module.os, "replace", explode)
    with pytest.raises(OSError):
        store.upsert_candles("AAPL", Timeframe.D1, [_candle(999.0)])
    monkeypatch.undo()

    after = pd.read_parquet(path)
    pd.testing.assert_frame_equal(before, after)
    assert float(after.loc[0, "close"]) == 100.0
    leftovers = [name for name in os.listdir(path.parent) if name.endswith(".tmp")]
    assert leftovers == [], f"temp files left behind: {leftovers}"


def test_old_schema_file_fails_loudly(tmp_path):
    store = CandleStore(tmp_path)
    path = store.path_for("AAPL", Timeframe.D1)
    path.parent.mkdir(parents=True, exist_ok=True)
    legacy = pd.DataFrame(
        {
            "ts": pd.to_datetime([TS], utc=True),
            "open": [1.0],
            "high": [1.0],
            "low": [1.0],
            "close": [1.0],
            "volume": [1.0],
            "provider": ["fake"],
        }
    )
    table = pa.Table.from_pandas(legacy, preserve_index=False)
    pq.write_table(table, path)

    with pytest.raises(CandleSchemaError) as info:
        store.read("AAPL", Timeframe.D1)
    message = str(info.value)
    assert "obsolete candle schema" in message
    assert "fetched_at" in message and "adjustment_basis" in message


def test_merge_dedupes_on_ts_and_keeps_the_newest_row(tmp_path):
    store = CandleStore(tmp_path)
    store.upsert_candles("AAPL", Timeframe.D1, [_candle(100.0)])
    store.upsert_candles("AAPL", Timeframe.D1, [_candle(200.0)])

    frame = store.read("AAPL", Timeframe.D1)
    assert len(frame) == 1
    assert float(frame.loc[0, "close"]) == 200.0


def test_ledger_negatives_expire(tmp_path):
    from app.models import utc_now

    store = CandleStore(tmp_path)
    now = utc_now()
    later = TS + timedelta(minutes=10)
    store.record_negative(
        "AAPL", Timeframe.D1, TS, later, "expired", now - timedelta(minutes=1)
    )
    store.record_negative(
        "AAPL", Timeframe.D1, TS, later, "live", now + timedelta(hours=1)
    )

    ledger = store.read_ledger("AAPL", Timeframe.D1)
    assert [entry.reason for entry in ledger.negatives] == ["live"]
    assert [entry.as_range() for entry in ledger.active_negatives(now)] == [(TS, later)]
    assert ledger.active_negatives(now + timedelta(hours=2)) == []
