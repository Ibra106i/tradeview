"""Rewrite daily parquet files onto the canonical venue-midnight stamp.

Older builds wrote two conventions into the same file: the Python app stamped a
daily bar at local midnight, while the Rust server kept Yahoo's opening-bell
timestamp. Dedupe was by exact ``ts``, so both rows survived and the chart drew
a phantom candle for the same session.

This script normalizes every ``1d.parquet`` to local midnight, keeps the newest
row per session, and backs up the original under ``/tmp``.

    .venv/bin/python scripts/migrate_daily_stamps.py --dry-run
    .venv/bin/python scripts/migrate_daily_stamps.py
"""

from __future__ import annotations

import argparse
import shutil
import sys
from datetime import datetime, timezone
from pathlib import Path

import pandas as pd

sys.path.insert(0, str(Path(__file__).resolve().parents[1]))

from app.services.markets import daily_stamp, market_for_symbol  # noqa: E402
from app.storage.candles import _atomic_write_parquet  # noqa: E402


def migrate(path: Path, dry_run: bool, backup_root: Path) -> tuple[int, int]:
    symbol = path.parent.name
    frame = pd.read_parquet(path)
    if frame.empty:
        return 0, 0
    info = market_for_symbol(symbol)
    before = len(frame)

    normalized = frame.copy()
    normalized["ts"] = pd.to_datetime(normalized["ts"], utc=True)
    normalized["ts"] = pd.Series(
        [pd.Timestamp(daily_stamp(info, value.to_pydatetime())) for value in normalized["ts"]],
        index=normalized.index,
        dtype="datetime64[ns, UTC]",
    )
    if "fetched_at" in normalized:
        normalized["fetched_at"] = pd.to_datetime(normalized["fetched_at"], utc=True)
        normalized = normalized.sort_values(["ts", "fetched_at"], na_position="first")
    else:
        normalized = normalized.sort_values("ts")
    normalized = normalized.drop_duplicates(subset=["ts"], keep="last")
    normalized = normalized.sort_values("ts").reset_index(drop=True)

    changed = len(normalized) != before or not normalized["ts"].equals(frame["ts"])
    if dry_run or not changed:
        return before, len(normalized)

    backup = backup_root / symbol / path.name
    backup.parent.mkdir(parents=True, exist_ok=True)
    shutil.copy2(path, backup)
    _atomic_write_parquet(normalized, path)
    return before, len(normalized)


def main() -> None:
    parser = argparse.ArgumentParser()
    parser.add_argument("--data-dir", default="data/candles")
    parser.add_argument("--dry-run", action="store_true")
    args = parser.parse_args()

    root = Path(args.data_dir)
    stamp = datetime.now(timezone.utc).strftime("%Y%m%dT%H%M%SZ")
    backup_root = Path("/tmp") / f"tradeview-1d-backup-{stamp}"

    total_before = total_after = 0
    for path in sorted(root.glob("*/1d.parquet")):
        before, after = migrate(path, args.dry_run, backup_root)
        if (before, after) == (0, 0):
            continue
        total_before += before
        total_after += after
        marker = "would change" if args.dry_run and before != after else "ok"
        if before != after:
            marker = "dry-run" if args.dry_run else "rewritten"
        print(f"{path.parent.name:10s} {before:5d} -> {after:5d}  {marker}")

    verb = "would leave" if args.dry_run else "left"
    print(f"\n{verb} {total_after} rows from {total_before}")
    if not args.dry_run and total_before != total_after:
        print(f"backups: {backup_root}")


if __name__ == "__main__":
    main()
