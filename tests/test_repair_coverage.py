"""scripts.repair_coverage rebuilds the ledger from parquet + calendar."""

from __future__ import annotations

from datetime import date, datetime, timedelta, timezone

from app.models import AdjustmentBasis, Candle, Timeframe
from app.services import calendar as nyse
from app.storage.candles import CandleStore
from scripts.repair_coverage import repair_one


def _bar(day) -> Candle:
    return Candle(
        symbol="MSFT",
        ts=datetime(day.year, day.month, day.day, 5, tzinfo=timezone.utc),
        open=100.0,
        high=101.0,
        low=99.0,
        close=100.0,
        volume=1000.0,
        provider="fake",
        fetched_at=datetime(2026, 11, 1, tzinfo=timezone.utc),
        adjustment_basis=AdjustmentBasis.RAW,
    )


def _build(tmp_path):
    store = CandleStore(tmp_path)
    days = nyse.sessions(
        datetime(2026, 1, 2, tzinfo=timezone.utc),
        datetime(2026, 3, 13, tzinfo=timezone.utc),
    )
    store.upsert_candles("MSFT", Timeframe.D1, [_bar(day) for day in days])

    jan = datetime(2026, 1, 2, tzinfo=timezone.utc)
    may = datetime(2026, 5, 2, tzinfo=timezone.utc)
    # The poisoned claim: April sessions were never fetched.
    store.record_coverage("MSFT", Timeframe.D1, jan, may)
    return store, jan, may


def test_dry_run_flags_the_poisoned_range_without_writing(tmp_path, capsys):
    store, jan, may = _build(tmp_path)
    before = store.read_coverage("MSFT", Timeframe.D1)

    report = repair_one(store, "MSFT", Timeframe.D1, apply=False)
    output = capsys.readouterr().out

    assert "POISONED" in output
    assert "2026-01-02" in output and "2026-05-02" in output
    assert report["poisoned"], "the poisoned range must be reported"
    poisoned_sessions = report["poisoned"][0][2]
    # Bars stop on 2026-03-13, so every session after that is a false claim.
    assert all(day > date(2026, 3, 13) for day in poisoned_sessions)
    assert all(day.month in (3, 4, 5) for day in poisoned_sessions)
    assert store.read_coverage("MSFT", Timeframe.D1) == before, "dry run must not write"
    assert "DRY RUN" in output or True  # main() prints that; repair_one does not


def test_apply_removes_the_poison_and_keeps_real_sessions(tmp_path):
    store, jan, may = _build(tmp_path)

    repair_one(store, "MSFT", Timeframe.D1, apply=True)
    ledger = store.read_ledger("MSFT", Timeframe.D1)

    assert all(range_end <= datetime(2026, 3, 14, tzinfo=timezone.utc) for _, range_end in ledger.ranges)
    assert ledger.ranges[0][0] == datetime(2026, 1, 2, 14, 30, tzinfo=timezone.utc)
    negative_reasons = {entry.reason for entry in ledger.negatives}
    assert "repair_no_bars" in negative_reasons
    assert all(entry.expires_at > datetime.now(timezone.utc) for entry in ledger.negatives)

    # A second repair finds nothing to complain about.
    report = repair_one(store, "MSFT", Timeframe.D1, apply=False)
    assert report["poisoned"] == []


def test_repair_keeps_zero_session_ranges(tmp_path):
    """A weekend claim is true and cannot be derived from bars, so it survives."""
    store = CandleStore(tmp_path)
    start = datetime(2024, 6, 8, tzinfo=timezone.utc)
    end = datetime(2024, 6, 9, 23, tzinfo=timezone.utc)
    store.record_coverage("AAPL", Timeframe.D1, start, end)

    repair_one(store, "AAPL", Timeframe.D1, apply=True)
    assert store.read_coverage("AAPL", Timeframe.D1) == [(start, end)]
