"""Parquet-backed storage for raw candles and corporate actions.

Layout:
    data/candles/{symbol}/{timeframe}.parquet
    data/corporate_actions.parquet

Rules: raw data is never mutated by adjustment, merging dedupes on ``ts``
(newest wins), and every write is atomic (temp file in the same directory, then
``os.replace``).
"""

from __future__ import annotations

import json
import logging
import os
import re
import tempfile
import threading
from collections import defaultdict
from datetime import datetime
from pathlib import Path

import pandas as pd

from app.models import Candle, CorporateAction, Timeframe, to_utc

log = logging.getLogger(__name__)

CANDLE_COLUMNS: list[str] = ["ts", "open", "high", "low", "close", "volume", "provider"]
ACTION_COLUMNS: list[str] = [
    "symbol",
    "ts",
    "action_type",
    "ratio",
    "cash_amount",
    "provider",
]

_SAFE_SYMBOL_RE = re.compile(r"^[A-Z0-9.\-]{1,10}$")


def _safe_symbol(symbol: str) -> str:
    """Reject anything that could escape the data directory."""
    candidate = (symbol or "").strip().upper()
    if not _SAFE_SYMBOL_RE.match(candidate) or ".." in candidate:
        raise ValueError(f"unsafe symbol for storage path: {symbol!r}")
    return candidate


def _atomic_write_parquet(frame: pd.DataFrame, path: Path) -> None:
    path.parent.mkdir(parents=True, exist_ok=True)
    fd, tmp_name = tempfile.mkstemp(
        prefix=f".{path.name}.", suffix=".tmp", dir=str(path.parent)
    )
    os.close(fd)
    tmp_path = Path(tmp_name)
    try:
        frame.to_parquet(tmp_path, engine="pyarrow", index=False)
        os.replace(tmp_path, path)
    finally:
        if tmp_path.exists():
            tmp_path.unlink(missing_ok=True)


def _empty_frame(columns: list[str], dtypes: dict[str, str]) -> pd.DataFrame:
    data = {column: pd.Series(dtype=dtypes.get(column, "float64")) for column in columns}
    return pd.DataFrame(data)


def _atomic_write_text(text: str, path: Path) -> None:
    path.parent.mkdir(parents=True, exist_ok=True)
    fd, tmp_name = tempfile.mkstemp(prefix=f".{path.name}.", suffix=".tmp", dir=str(path.parent))
    tmp_path = Path(tmp_name)
    try:
        with os.fdopen(fd, "w", encoding="utf-8") as handle:
            handle.write(text)
        os.replace(tmp_path, path)
    finally:
        tmp_path.unlink(missing_ok=True)


def _merge_ranges(
    ranges: list[tuple[datetime, datetime]],
) -> list[tuple[datetime, datetime]]:
    usable = sorted(
        ((to_utc(start), to_utc(end)) for start, end in ranges if end > start),
        key=lambda item: item[0],
    )
    if not usable:
        return []
    merged = [usable[0]]
    for start, end in usable[1:]:
        last_start, last_end = merged[-1]
        if start <= last_end:
            merged[-1] = (last_start, max(last_end, end))
        else:
            merged.append((start, end))
    return merged


class _LockRegistry:
    """Per-path write locks so concurrent requests cannot interleave a merge."""

    def __init__(self) -> None:
        self._locks: defaultdict[str, threading.Lock] = defaultdict(threading.Lock)
        self._meta = threading.Lock()

    def get(self, key: Path) -> threading.Lock:
        with self._meta:
            return self._locks[str(key)]


class CandleStore:
    def __init__(self, root: Path):
        self.root = Path(root)
        self.candles_root = self.root / "candles"
        self.candles_root.mkdir(parents=True, exist_ok=True)
        self._locks = _LockRegistry()

    # ------------------------------------------------------------------ paths
    def path_for(self, symbol: str, timeframe: Timeframe) -> Path:
        return self.candles_root / _safe_symbol(symbol) / f"{timeframe.value}.parquet"

    # ------------------------------------------------------------------ reads
    def read(self, symbol: str, timeframe: Timeframe) -> pd.DataFrame:
        path = self.path_for(symbol, timeframe)
        if not path.exists():
            return _empty_frame(CANDLE_COLUMNS, {"ts": "datetime64[ns, UTC]"})
        frame = pd.read_parquet(path, engine="pyarrow")
        if frame.empty:
            return _empty_frame(CANDLE_COLUMNS, {"ts": "datetime64[ns, UTC]"})
        frame["ts"] = pd.to_datetime(frame["ts"], utc=True)
        frame = frame.sort_values("ts").reset_index(drop=True)
        return frame

    def count(self, symbol: str, timeframe: Timeframe) -> int:
        return int(len(self.read(symbol, timeframe)))

    # --------------------------------------------------------------- coverage
    # A sidecar ledger of ranges we have already requested upstream. It makes
    # gap filling idempotent even when a provider legitimately returns no bars
    # (weekends, holidays, not-yet-listed symbols, still-forming last bar).
    def coverage_path(self, symbol: str, timeframe: Timeframe) -> Path:
        return (
            self.candles_root
            / _safe_symbol(symbol)
            / f"{timeframe.value}.coverage.json"
        )

    def read_coverage(
        self, symbol: str, timeframe: Timeframe
    ) -> list[tuple[datetime, datetime]]:
        path = self.coverage_path(symbol, timeframe)
        if not path.exists():
            return []
        try:
            payload = json.loads(path.read_text(encoding="utf-8"))
        except (OSError, ValueError):
            log.warning("unreadable coverage ledger at %s; treating as empty", path)
            return []

        ranges: list[tuple[datetime, datetime]] = []
        for item in payload.get("ranges", []):
            try:
                ranges.append((to_utc(datetime.fromisoformat(item[0])), to_utc(datetime.fromisoformat(item[1]))))
            except (TypeError, ValueError, IndexError):
                continue
        return _merge_ranges(ranges)

    def record_coverage(
        self, symbol: str, timeframe: Timeframe, start: datetime, end: datetime
    ) -> None:
        path = self.coverage_path(symbol, timeframe)
        with self._locks.get(path):
            merged = _merge_ranges(self.read_coverage(symbol, timeframe) + [(start, end)])
            payload = {
                "symbol": _safe_symbol(symbol),
                "timeframe": timeframe.value,
                "ranges": [[item[0].isoformat(), item[1].isoformat()] for item in merged],
            }
            _atomic_write_text(json.dumps(payload, indent=2), path)

    # ----------------------------------------------------------------- writes
    def upsert_frame(
        self, symbol: str, timeframe: Timeframe, incoming: pd.DataFrame
    ) -> int:
        """Merge frames into the parquet file. Returns total rows after merge."""
        if incoming is None or incoming.empty:
            return self.count(symbol, timeframe)

        path = self.path_for(symbol, timeframe)
        prepared = incoming.copy()
        prepared["ts"] = pd.to_datetime(prepared["ts"], utc=True)
        prepared["provider"] = prepared["provider"].astype(str)
        prepared = prepared[CANDLE_COLUMNS]

        with self._locks.get(path):
            existing = self.read(symbol, timeframe)
            combined = pd.concat([existing, prepared], ignore_index=True)
            combined = (
                combined.drop_duplicates(subset=["ts"], keep="last")
                .sort_values("ts")
                .reset_index(drop=True)
            )
            _atomic_write_parquet(combined, path)
        return int(len(combined))

    def upsert_candles(
        self, symbol: str, timeframe: Timeframe, candles: list[Candle]
    ) -> int:
        if not candles:
            return self.count(symbol, timeframe)
        frame = pd.DataFrame(
            [
                {
                    "ts": candle.ts,
                    "open": candle.open,
                    "high": candle.high,
                    "low": candle.low,
                    "close": candle.close,
                    "volume": candle.volume,
                    "provider": candle.provider,
                }
                for candle in candles
            ]
        )
        return self.upsert_frame(symbol, timeframe, frame)


class CorporateActionStore:
    """Single parquet file of actions, deduped on (symbol, ts, action_type)."""

    def __init__(self, root: Path):
        self.root = Path(root)
        self.root.mkdir(parents=True, exist_ok=True)
        self.path = self.root / "corporate_actions.parquet"
        self._locks = _LockRegistry()

    def read_all(self) -> pd.DataFrame:
        if not self.path.exists():
            return _empty_frame(
                ACTION_COLUMNS,
                {
                    "ts": "datetime64[ns, UTC]",
                    "action_type": "object",
                    "ratio": "float64",
                    "cash_amount": "float64",
                },
            )
        frame = pd.read_parquet(self.path, engine="pyarrow")
        if frame.empty:
            return _empty_frame(
                ACTION_COLUMNS,
                {
                    "ts": "datetime64[ns, UTC]",
                    "action_type": "object",
                    "ratio": "float64",
                    "cash_amount": "float64",
                },
            )
        frame["ts"] = pd.to_datetime(frame["ts"], utc=True)
        return frame.sort_values(["symbol", "ts"]).reset_index(drop=True)

    def read_for_symbol(self, symbol: str) -> pd.DataFrame:
        frame = self.read_all()
        if frame.empty:
            return frame
        return frame[frame["symbol"] == _safe_symbol(symbol)].reset_index(drop=True)

    def upsert(self, actions: list[CorporateAction]) -> int:
        if not actions:
            return len(self.read_all())

        incoming = pd.DataFrame(
            [
                {
                    "symbol": action.symbol,
                    "ts": action.ts,
                    "action_type": action.action_type,
                    "ratio": action.ratio,
                    "cash_amount": action.cash_amount,
                    "provider": action.provider,
                }
                for action in actions
            ]
        )
        incoming["ts"] = pd.to_datetime(incoming["ts"], utc=True)

        with self._locks.get(self.path):
            existing = self.read_all()
            combined = pd.concat([existing, incoming[ACTION_COLUMNS]], ignore_index=True)
            combined = (
                combined.drop_duplicates(
                    subset=["symbol", "ts", "action_type"], keep="last"
                )
                .sort_values(["symbol", "ts"])
                .reset_index(drop=True)
            )
            _atomic_write_parquet(combined, self.path)
        return int(len(combined))
