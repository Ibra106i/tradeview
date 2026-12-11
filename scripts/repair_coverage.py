"""Rebuild the coverage ledger from parquet contents + the NYSE calendar.

The ledger is derived state. This script derives it from what is actually on disk,
so it can undo entries that claim coverage for sessions with no bars (the
poisoning defect) without re-downloading anything.

    python -m scripts.repair_coverage                # dry run, prints the diff
    python -m scripts.repair_coverage --apply        # write the rebuilt ledger
    python -m scripts.repair_coverage --symbols MSFT --tf 1d --apply

Dry-run is the default. It prints, per symbol/timeframe:

* POISONED entries: ledger ranges whose sessions have no bars in parquet and no
  live negative entry justifying them. These are the ones that permanently hide
  real data.
* what would be removed and what would be added.
"""

from __future__ import annotations

import argparse
import logging
from datetime import datetime, timedelta

import pandas as pd

from app.config import get_settings
from app.models import Timeframe, to_utc, utc_now
from app.services import calendar as nyse
from app.storage.candles import CandleStore, Ledger, NegativeEntry, _merge_ranges

log = logging.getLogger(__name__)

REPAIR_NEGATIVE_TTL = timedelta(days=7)


def _parse_args(argv: list[str] | None = None) -> argparse.Namespace:
    parser = argparse.ArgumentParser(
        description="Rebuild the candle coverage ledger from parquet + NYSE calendar."
    )
    parser.add_argument("--symbols", nargs="*", help="Limit to these tickers")
    parser.add_argument(
        "--tf",
        action="append",
        choices=[tf.value for tf in Timeframe],
        help="Limit to these timeframes (repeatable). Default: all on disk.",
    )
    parser.add_argument(
        "--apply",
        action="store_true",
        help="Write the rebuilt ledger (default is a dry run).",
    )
    return parser.parse_args(argv)


def _targets(store: CandleStore, symbols: list[str] | None, timeframes: list[str] | None):
    wanted_symbols = {symbol.upper() for symbol in symbols} if symbols else None
    wanted_tfs = {Timeframe(value) for value in timeframes} if timeframes else None

    found: set[tuple[str, Timeframe]] = set(store.stored_symbols())
    for path in store.candles_root.glob("*/*.coverage.json"):
        try:
            timeframe = Timeframe(path.name.split(".")[0])
        except ValueError:
            continue
        found.add((path.parent.name, timeframe))

    for symbol, timeframe in sorted(found, key=lambda item: (item[0], item[1].value)):
        if wanted_symbols and symbol not in wanted_symbols:
            continue
        if wanted_tfs and timeframe not in wanted_tfs:
            continue
        yield symbol, timeframe


def repair_one(
    store: CandleStore, symbol: str, timeframe: Timeframe, apply: bool
) -> dict:
    frame = store.read(symbol, timeframe)
    ledger = store.read_ledger(symbol, timeframe)
    now = utc_now()

    if frame.empty:
        have: set = set()
        first = last = None
    else:
        stamps = pd.to_datetime(frame["ts"], utc=True)
        have = set(stamps.dt.date)
        first, last = stamps.min(), stamps.max()

    # Sessions that genuinely hold bars become committed coverage.
    covered: list[tuple[datetime, datetime]] = []
    for day in sorted(have):
        covered.append(nyse.session_bounds(day))

    # Ledger ranges that contain no session at all (weekend/holiday/future) stay:
    # they are true and cannot be derived from bars.
    zero_session_ranges = [
        (range_start, range_end)
        for range_start, range_end in ledger.ranges
        if not nyse.sessions(range_start, range_end)
    ]

    active = {entry.as_range() for entry in ledger.active_negatives(now)}
    poisoned: list[tuple[datetime, datetime, list]] = []
    for range_start, range_end in ledger.ranges:
        sessions = nyse.sessions(range_start, range_end)
        if not sessions:
            continue
        bad = [
            day
            for day in sessions
            if day not in have
            and not any(
                neg_start <= nyse.session_bounds(day)[0]
                and nyse.session_bounds(day)[1] <= neg_end
                for neg_start, neg_end in active
            )
        ]
        if bad:
            poisoned.append((range_start, range_end, bad))

    # Expected sessions between the first and last bar with no bar get an expiring
    # negative so they are retried later rather than trusted forever. Sessions that
    # were falsely claimed covered are also retried: removing the claim without a
    # negative would simply re-fetch them on every request.
    new_negatives: list[NegativeEntry] = []
    seen_days: set[date] = set()
    if first is not None and last is not None:
        for day in nyse.sessions(first.to_pydatetime(), last.to_pydatetime()):
            if day in have:
                continue
            open_at, close_at = nyse.session_bounds(day)
            new_negatives.append(
                NegativeEntry(
                    start=open_at,
                    end=close_at,
                    reason="repair_no_bars",
                    expires_at=now + REPAIR_NEGATIVE_TTL,
                )
            )
            seen_days.add(day)
    for _range_start, _range_end, bad in poisoned:
        for day in bad:
            if day in seen_days:
                continue
            open_at, close_at = nyse.session_bounds(day)
            new_negatives.append(
                NegativeEntry(
                    start=open_at,
                    end=close_at,
                    reason="repair_no_bars",
                    expires_at=now + REPAIR_NEGATIVE_TTL,
                )
            )
            seen_days.add(day)

    rebuilt = Ledger(
        ranges=_merge_ranges(covered + zero_session_ranges),
        negatives=ledger.active_negatives(now) + new_negatives,
    )

    report = {
        "symbol": symbol,
        "timeframe": timeframe.value,
        "rows": int(len(frame)),
        "sessions_with_bars": len(have),
        "poisoned": poisoned,
        "removed_ranges": len(ledger.ranges) - len(zero_session_ranges),
        "added_ranges": len(rebuilt.ranges),
        "added_negatives": len(new_negatives),
    }

    print(
        f"{symbol} {timeframe.value}: rows={report['rows']} "
        f"sessions_with_bars={report['sessions_with_bars']}"
    )
    for range_start, range_end, bad in poisoned:
        preview = ", ".join(str(day) for day in bad[:5])
        more = "" if len(bad) <= 5 else f" (+{len(bad) - 5} more)"
        print(
            f"  POISONED {range_start.isoformat()}..{range_end.isoformat()}: "
            f"{len(bad)} session(s) claimed covered with no bars: {preview}{more}"
        )
    print(
        f"  would remove {report['removed_ranges']} range claim(s), "
        f"keep {len(rebuilt.ranges)} session/zero-session range(s), "
        f"add {report['added_negatives']} expiring negative(s)"
    )

    if apply:
        store.write_ledger(symbol, timeframe, rebuilt)
        print("  APPLIED")
    return report


def main(argv: list[str] | None = None) -> int:
    logging.basicConfig(level=logging.INFO, format="%(levelname)s %(message)s")
    args = _parse_args(argv)
    store = CandleStore(get_settings().data_dir)

    targets = list(_targets(store, args.symbols, args.tf))
    if not targets:
        print("nothing to repair (no parquet or ledger files found)")
        return 0

    for symbol, timeframe in targets:
        repair_one(store, symbol, timeframe, args.apply)

    if not args.apply:
        print("\nDRY RUN: nothing written. Re-run with --apply to rewrite the ledgers.")
    return 0


if __name__ == "__main__":
    raise SystemExit(main())
