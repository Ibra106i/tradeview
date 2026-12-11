"""Parquet-backed storage for raw candles, corporate actions and coverage state.

Layout:
    data/candles/{symbol}/{timeframe}.parquet              candles (schema v2)
    data/candles/{symbol}/{timeframe}.coverage.json        coverage ledger (v2)
    data/corporate_actions.parquet                         actions

Rules: raw data is never mutated by adjustment, merging dedupes on ``ts`` (newest
wins), and every write is atomic (temp file in the same directory, then
``os.replace``).

Schema v2 adds two per-row provenance columns:

* ``fetched_at``         -- when *this* row was downloaded (never regenerated on read)
* ``adjustment_basis``   -- RAW or SPLIT_ADJUSTED, fixed for the row's lifetime

A pre-v2 file cannot be interpreted (it has neither column, so read-time
adjustment would silently double-apply splits), so reading one raises
``CandleSchemaError`` with an explicit instruction instead of guessing.
"""

from __future__ import annotations

import json
import logging
import os
import re
import tempfile
import threading
from collections import defaultdict
from dataclasses import dataclass, field
from datetime import date, datetime, timedelta
from pathlib import Path

import pandas as pd
import pyarrow as pa
import pyarrow.parquet as pq

from app.models import AdjustmentBasis, Candle, CorporateAction, Timeframe, to_utc, utc_now

log = logging.getLogger(__name__)

SCHEMA_VERSION = 2
LEDGER_VERSION = 2

CANDLE_COLUMNS: list[str] = [
    "ts",
    "open",
    "high",
    "low",
    "close",
    "volume",
    "provider",
    "fetched_at",
    "adjustment_basis",
]
CANDLE_DTYPES: dict[str, str] = {
    "ts": "datetime64[ns, UTC]",
    "fetched_at": "datetime64[ns, UTC]",
    "adjustment_basis": "object",
}
ACTION_COLUMNS: list[str] = [
    "symbol",
    "ts",
    "action_type",
    "ratio",
    "cash_amount",
    "provider",
    "adjustment_basis",
]

_SAFE_SYMBOL_RE = re.compile(r"^[A-Z0-9.\-]{1,10}$")


class CandleSchemaError(RuntimeError):
    """An on-disk parquet file predates the current schema and cannot be read."""


def _safe_symbol(symbol: str) -> str:
    """Reject anything that could escape the data directory."""
    candidate = (symbol or "").strip().upper()
    if not _SAFE_SYMBOL_RE.match(candidate) or ".." in candidate:
        raise ValueError(f"unsafe symbol for storage path: {symbol!r}")
    return candidate


def _atomic_write_parquet(frame: pd.DataFrame, path: Path) -> None:
    """Write ``frame`` so a reader sees either the old file or the new one."""
    path.parent.mkdir(parents=True, exist_ok=True)
    fd, tmp_name = tempfile.mkstemp(
        prefix=f".{path.name}.", suffix=".tmp", dir=str(path.parent)
    )
    os.close(fd)
    tmp_path = Path(tmp_name)
    try:
        table = pa.Table.from_pandas(frame, preserve_index=False)
        metadata = dict(table.schema.metadata or {})
        metadata[b"terminal.schema_version"] = str(SCHEMA_VERSION).encode()
        table = table.replace_schema_metadata(metadata)
        pq.write_table(table, tmp_path)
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


@dataclass(frozen=True)
class NegativeEntry:
    """A range the provider positively had no bars for, with an expiry.

    Unlike coverage, this is provisional: once ``expires_at`` passes the range is
    fetched again, because bars may exist by then (a still-forming session, a
    late-arriving holiday bar, a provider that recovered).
    """

    start: datetime
    end: datetime
    reason: str
    expires_at: datetime

    def as_range(self) -> tuple[datetime, datetime]:
        return (self.start, self.end)


@dataclass
class Ledger:
    ranges: list[tuple[datetime, datetime]] = field(default_factory=list)
    negatives: list[NegativeEntry] = field(default_factory=list)

    def active_negatives(self, now: datetime | None = None) -> list[NegativeEntry]:
        moment = to_utc(now or utc_now())
        return [entry for entry in self.negatives if to_utc(entry.expires_at) > moment]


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
            return _empty_frame(CANDLE_COLUMNS, CANDLE_DTYPES)

        table = pq.read_table(path)
        version = (table.schema.metadata or {}).get(b"terminal.schema_version")
        columns = set(table.schema.names)
        missing = {"fetched_at", "adjustment_basis"} - columns
        if missing or (version is not None and version != str(SCHEMA_VERSION).encode()):
            raise CandleSchemaError(
                f"{path} uses an obsolete candle schema "
                f"(version={version!r}, missing columns={sorted(missing)}). "
                f"The current schema is v{SCHEMA_VERSION}. Delete the data directory "
                f"(or re-run scripts/repair_coverage.py after removing the file) and "
                f"backfill again; an old file cannot be adjusted safely."
            )

        frame = table.to_pandas()
        if frame.empty:
            return _empty_frame(CANDLE_COLUMNS, CANDLE_DTYPES)
        frame["ts"] = pd.to_datetime(frame["ts"], utc=True)
        frame["fetched_at"] = pd.to_datetime(frame["fetched_at"], utc=True, errors="coerce")
        frame["adjustment_basis"] = frame["adjustment_basis"].astype(str)
        frame = frame.sort_values("ts").reset_index(drop=True)
        return frame

    def count(self, symbol: str, timeframe: Timeframe) -> int:
        return int(len(self.read(symbol, timeframe)))

    def has_bars(self, symbol: str, timeframe: Timeframe) -> bool:
        return self.path_for(symbol, timeframe).exists()

    def stored_symbols(self) -> list[tuple[str, Timeframe]]:
        """(symbol, timeframe) pairs that already have a parquet file."""
        found: list[tuple[str, Timeframe]] = []
        for path in sorted(self.candles_root.glob("*/*.parquet")):
            try:
                timeframe = Timeframe(path.stem)
            except ValueError:
                continue
            found.append((path.parent.name, timeframe))
        return found

    # ----------------------------------------------------------------- ledger
    # A sidecar ledger of ranges already requested upstream. It keeps gap filling
    # idempotent for windows that legitimately contain no bars (weekends,
    # holidays), while ``negatives`` carry an expiry so stale "no data" answers
    # are retried instead of being trusted forever.
    def coverage_path(self, symbol: str, timeframe: Timeframe) -> Path:
        return (
            self.candles_root
            / _safe_symbol(symbol)
            / f"{timeframe.value}.coverage.json"
        )

    def read_ledger(self, symbol: str, timeframe: Timeframe) -> Ledger:
        path = self.coverage_path(symbol, timeframe)
        if not path.exists():
            return Ledger()
        try:
            payload = json.loads(path.read_text(encoding="utf-8"))
        except (OSError, ValueError):
            log.warning("unreadable coverage ledger at %s; treating as empty", path)
            return Ledger()

        ranges: list[tuple[datetime, datetime]] = []
        for item in payload.get("ranges", []):
            try:
                ranges.append(
                    (
                        to_utc(datetime.fromisoformat(item[0])),
                        to_utc(datetime.fromisoformat(item[1])),
                    )
                )
            except (TypeError, ValueError, IndexError):
                continue

        negatives: list[NegativeEntry] = []
        for item in payload.get("negatives", []):
            try:
                negatives.append(
                    NegativeEntry(
                        start=to_utc(datetime.fromisoformat(item["start"])),
                        end=to_utc(datetime.fromisoformat(item["end"])),
                        reason=str(item.get("reason") or "no_bars"),
                        expires_at=to_utc(datetime.fromisoformat(item["expires_at"])),
                    )
                )
            except (TypeError, ValueError, KeyError):
                continue

        return Ledger(ranges=_merge_ranges(ranges), negatives=negatives)

    def read_coverage(
        self, symbol: str, timeframe: Timeframe
    ) -> list[tuple[datetime, datetime]]:
        """Committed coverage ranges only (kept for callers that do not care about TTL)."""
        return self.read_ledger(symbol, timeframe).ranges

    def _write_ledger(self, symbol: str, timeframe: Timeframe, ledger: Ledger) -> None:
        path = self.coverage_path(symbol, timeframe)
        payload = {
            "version": LEDGER_VERSION,
            "symbol": _safe_symbol(symbol),
            "timeframe": timeframe.value,
            "ranges": [[item[0].isoformat(), item[1].isoformat()] for item in ledger.ranges],
            "negatives": [
                {
                    "start": entry.start.isoformat(),
                    "end": entry.end.isoformat(),
                    "reason": entry.reason,
                    "expires_at": entry.expires_at.isoformat(),
                }
                for entry in ledger.negatives
            ],
        }
        _atomic_write_text(json.dumps(payload, indent=2), path)

    def record_coverage(
        self, symbol: str, timeframe: Timeframe, start: datetime, end: datetime
    ) -> None:
        if end <= start:
            return
        path = self.coverage_path(symbol, timeframe)
        with self._locks.get(path):
            ledger = self.read_ledger(symbol, timeframe)
            ledger.ranges = _merge_ranges(ledger.ranges + [(start, end)])
            ledger.negatives = _prune(ledger.negatives)
            self._write_ledger(symbol, timeframe, ledger)

    def record_negative(
        self,
        symbol: str,
        timeframe: Timeframe,
        start: datetime,
        end: datetime,
        reason: str,
        expires_at: datetime,
    ) -> None:
        if end <= start:
            return
        path = self.coverage_path(symbol, timeframe)
        with self._locks.get(path):
            ledger = self.read_ledger(symbol, timeframe)
            ledger.negatives = _prune(ledger.negatives) + [
                NegativeEntry(
                    start=to_utc(start),
                    end=to_utc(end),
                    reason=reason,
                    expires_at=to_utc(expires_at),
                )
            ]
            self._write_ledger(symbol, timeframe, ledger)

    def write_ledger(self, symbol: str, timeframe: Timeframe, ledger: Ledger) -> None:
        """Replace the ledger wholesale (used by scripts/repair_coverage.py)."""
        path = self.coverage_path(symbol, timeframe)
        with self._locks.get(path):
            merged = Ledger(
                ranges=_merge_ranges(ledger.ranges),
                negatives=_prune(ledger.negatives),
            )
            self._write_ledger(symbol, timeframe, merged)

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
        if timeframe == Timeframe.D1:
            # One canonical stamp per trading day: venue local midnight. A file
            # written by an older build may still hold session-open stamps.
            prepared["ts"] = _daily_stamps(symbol, prepared["ts"])
        prepared["provider"] = prepared["provider"].astype(str)
        if "fetched_at" not in prepared:
            prepared["fetched_at"] = utc_now()
        prepared["fetched_at"] = pd.to_datetime(
            prepared["fetched_at"], utc=True, errors="coerce"
        )
        if "adjustment_basis" not in prepared:
            prepared["adjustment_basis"] = AdjustmentBasis.RAW.value
        prepared["adjustment_basis"] = prepared["adjustment_basis"].astype(str)
        prepared = prepared[CANDLE_COLUMNS]

        with self._locks.get(path):
            existing = self.read(symbol, timeframe)
            if timeframe == Timeframe.D1 and not existing.empty:
                existing = existing.copy()
                existing["ts"] = _daily_stamps(symbol, pd.to_datetime(existing["ts"], utc=True))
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
                    "fetched_at": candle.fetched_at,
                    "adjustment_basis": candle.adjustment_basis.value,
                }
                for candle in candles
            ]
        )
        return self.upsert_frame(symbol, timeframe, frame)


def _daily_stamps(symbol: str, stamps: pd.Series) -> pd.Series:
    # Imported here: app.services.__init__ imports HistoryService, which imports
    # this module, so a top-level import would close the cycle.
    from app.services.markets import daily_stamp, market_for_symbol

    info = market_for_symbol(symbol)
    return pd.Series(
        [pd.Timestamp(daily_stamp(info, value.to_pydatetime())) for value in stamps],
        index=stamps.index,
        dtype="datetime64[ns, UTC]",
    )


def _prune(negatives: list[NegativeEntry], now: datetime | None = None) -> list[NegativeEntry]:
    moment = to_utc(now or utc_now())
    keep: list[NegativeEntry] = []
    seen: set[tuple[datetime, datetime, str]] = set()
    for entry in negatives:
        if to_utc(entry.expires_at) <= moment:
            continue
        key = (to_utc(entry.start), to_utc(entry.end), entry.reason)
        if key in seen:
            continue
        seen.add(key)
        keep.append(entry)
    return keep


class CorporateActionStore:
    """Single parquet file of actions, deduped on (symbol, ts, action_type)."""

    def __init__(self, root: Path):
        self.root = Path(root)
        self.root.mkdir(parents=True, exist_ok=True)
        self.path = self.root / "corporate_actions.parquet"
        self._locks = _LockRegistry()

    def _empty(self) -> pd.DataFrame:
        return _empty_frame(
            ACTION_COLUMNS,
            {
                "ts": "datetime64[ns, UTC]",
                "action_type": "object",
                "ratio": "float64",
                "cash_amount": "float64",
                "adjustment_basis": "object",
            },
        )

    def read_all(self) -> pd.DataFrame:
        if not self.path.exists():
            return self._empty()
        frame = pd.read_parquet(self.path, engine="pyarrow")
        if frame.empty:
            return self._empty()
        frame["ts"] = pd.to_datetime(frame["ts"], utc=True)
        if "adjustment_basis" not in frame.columns:
            # Actions written before basis tracking: the only source was yfinance,
            # which reports split-adjusted amounts.
            frame["adjustment_basis"] = AdjustmentBasis.SPLIT_ADJUSTED.value
        frame["adjustment_basis"] = frame["adjustment_basis"].astype(str)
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
                    "adjustment_basis": action.adjustment_basis.value,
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
