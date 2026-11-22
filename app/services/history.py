"""Cache-first history service.

get_history():
  1. load the cached range from parquet,
  2. compute the missing ranges (gaps) versus the requested range,
  3. fetch ONLY those gaps through the registry and merge them into the cache,
  4. slice, then adjust for corporate actions if requested.

The second identical call performs zero upstream requests: gaps are derived from
cached timestamps, so covered ranges produce an empty gap set. Non-trading gaps
(overnight/weekend/holiday) are deliberately not treated as holes.
"""

from __future__ import annotations

import logging
import time
from dataclasses import dataclass, field
from datetime import datetime, timedelta

import pandas as pd

from app.models import (
    Candle,
    ProviderCapabilities,
    Timeframe,
    to_utc,
    utc_now,
    validate_symbol,
)
from app.providers.base import AllProvidersFailed, ProviderError
from app.providers.registry import ProviderRegistry
from app.services.adjust import apply_corporate_actions
from app.storage.candles import CandleStore, CorporateActionStore

log = logging.getLogger(__name__)

ACTIONS_RECHECK_SECONDS = 24 * 60 * 60


@dataclass
class HistoryResult:
    symbol: str
    timeframe: Timeframe
    start: datetime
    end: datetime
    adjusted: bool
    candles: list[Candle]
    stale: bool = False
    provider_calls: int = 0
    providers: list[str] = field(default_factory=list)
    gaps: list[tuple[datetime, datetime]] = field(default_factory=list)
    errors: list[str] = field(default_factory=list)


def compute_missing_ranges(
    cached: list[datetime],
    start: datetime,
    end: datetime,
    timeframe: Timeframe,
) -> list[tuple[datetime, datetime]]:
    """Ranges inside [start, end] with no cached coverage."""
    if end <= start:
        return []

    stamps = sorted(to_utc(stamp) for stamp in cached)
    in_range = [stamp for stamp in stamps if start <= stamp <= end]
    if not in_range:
        return [(start, end)]

    gaps: list[tuple[datetime, datetime]] = []
    first, last = in_range[0], in_range[-1]

    if first > start:
        gaps.append((start, first))
    if last < end and (end - last) >= timeframe.duration:
        # Shorter than a bar means only the still-forming bar is missing: skip it.
        gaps.append((last, end))

    min_gap = timeframe.interior_gap_min
    max_gap = timeframe.interior_gap_max
    for previous, current in zip(in_range, in_range[1:]):
        delta = current - previous
        if delta <= min_gap:
            continue
        if max_gap is not None and delta > max_gap:
            # Bigger than an intraday session window: a market closure, not a hole.
            continue
        gaps.append((previous + timeframe.duration, current))

    return _merge_ranges(gaps)


def subtract_coverage(
    gaps: list[tuple[datetime, datetime]],
    coverage: list[tuple[datetime, datetime]],
) -> list[tuple[datetime, datetime]]:
    """Remove ranges already requested upstream from the gap list."""
    if not coverage:
        return gaps
    ordered = sorted(coverage)
    remaining: list[tuple[datetime, datetime]] = []
    for gap_start, gap_end in gaps:
        cursor = gap_start
        for covered_start, covered_end in ordered:
            if covered_end <= cursor or covered_start >= gap_end:
                continue
            if covered_start > cursor:
                remaining.append((cursor, min(covered_start, gap_end)))
            cursor = max(cursor, covered_end)
            if cursor >= gap_end:
                break
        if cursor < gap_end:
            remaining.append((cursor, gap_end))
    return [(start, end) for start, end in remaining if end > start]


def _merge_ranges(ranges: list[tuple[datetime, datetime]]) -> list[tuple[datetime, datetime]]:
    usable = [(start, end) for start, end in ranges if end > start]
    if not usable:
        return []
    usable.sort(key=lambda item: item[0])
    merged = [usable[0]]
    for start, end in usable[1:]:
        last_start, last_end = merged[-1]
        if start <= last_end:
            merged[-1] = (last_start, max(last_end, end))
        else:
            merged.append((start, end))
    return merged


class HistoryService:
    def __init__(
        self,
        store: CandleStore,
        registry: ProviderRegistry,
        *,
        action_store: CorporateActionStore,
        clock=time.monotonic,
    ):
        self.store = store
        self.registry = registry
        self.action_store = action_store
        self._clock = clock
        self._actions_checked: dict[str, float] = {}

    # ------------------------------------------------------------------ public
    async def get_history(
        self,
        symbol: str,
        timeframe: Timeframe,
        start: datetime,
        end: datetime,
        adjusted: bool = True,
    ) -> HistoryResult:
        symbol = validate_symbol(symbol)
        start = to_utc(start)
        end = to_utc(end)
        if end <= start:
            raise ValueError("end must be after start")

        frame = self.store.read(symbol, timeframe)
        gaps = compute_missing_ranges(list(frame["ts"]), start, end, timeframe)
        gaps = subtract_coverage(gaps, self.store.read_coverage(symbol, timeframe))
        # A window shorter than one bar cannot contain a bar: asking upstream for
        # it only produces noise (e.g. a few seconds of clock skew between runs).
        gaps = [
            (gap_start, gap_end)
            for gap_start, gap_end in gaps
            if (gap_end - gap_start) >= timeframe.duration
        ]

        errors: list[str] = []
        providers: set[str] = set()
        provider_calls = 0

        for gap_start, gap_end in gaps:
            provider_calls += 1
            try:
                candles = await self.registry.get_candles(
                    symbol, timeframe, gap_start, gap_end
                )
            except AllProvidersFailed as exc:
                errors.append(str(exc))
                log.warning(
                    "history gap fetch failed symbol=%s tf=%s %s..%s: %s",
                    symbol,
                    timeframe.value,
                    gap_start.isoformat(),
                    gap_end.isoformat(),
                    exc,
                )
                continue

            if not candles:
                # Nothing exists in that window (weekend/holiday/limit). Remember
                # it so we do not ask again for the same range.
                self.store.record_coverage(symbol, timeframe, gap_start, gap_end)
                log.info(
                    "upstream fetch symbol=%s tf=%s %s..%s -> 0 bars (empty range)",
                    symbol,
                    timeframe.value,
                    gap_start.isoformat(),
                    gap_end.isoformat(),
                )
                continue

            providers.update(candle.provider for candle in candles)
            self.store.upsert_candles(symbol, timeframe, candles)
            self.store.record_coverage(symbol, timeframe, gap_start, gap_end)
            log.info(
                "upstream fetch symbol=%s tf=%s %s..%s -> %d bars via %s",
                symbol,
                timeframe.value,
                gap_start.isoformat(),
                gap_end.isoformat(),
                len(candles),
                ",".join(sorted({candle.provider for candle in candles})),
            )

        if gaps:
            frame = self.store.read(symbol, timeframe)

        if frame.empty:
            if errors:
                raise AllProvidersFailed(
                    "candles", [ProviderError("registry", message) for message in errors]
                )
            return HistoryResult(
                symbol=symbol,
                timeframe=timeframe,
                start=start,
                end=end,
                adjusted=adjusted,
                candles=[],
                stale=False,
                provider_calls=provider_calls,
                providers=sorted(providers),
                gaps=gaps,
                errors=errors,
            )

        view = frame[(frame["ts"] >= start) & (frame["ts"] <= end)].copy()
        if adjusted and not view.empty:
            actions = await self._actions_for(symbol)
            view = apply_corporate_actions(view, actions)

        candles = self._to_candles(view, symbol)
        stale = bool(errors)

        return HistoryResult(
            symbol=symbol,
            timeframe=timeframe,
            start=start,
            end=end,
            adjusted=adjusted,
            candles=candles,
            stale=stale,
            provider_calls=provider_calls,
            providers=sorted(providers),
            gaps=gaps,
            errors=errors,
        )

    def rows_cached(self, symbol: str, timeframe: Timeframe) -> int:
        return self.store.count(symbol, timeframe)

    # ----------------------------------------------------------------- private
    async def _actions_for(self, symbol: str) -> pd.DataFrame:
        """Actions for a symbol, fetched at most once per 24h per process."""
        now = self._clock()
        checked_at = self._actions_checked.get(symbol)
        if checked_at is not None and now - checked_at < ACTIONS_RECHECK_SECONDS:
            return self.action_store.read_for_symbol(symbol)

        try:
            actions = await self.registry.get_corporate_actions(symbol)
        except AllProvidersFailed as exc:
            log.info("corporate actions unavailable for %s: %s", symbol, exc)
            self._actions_checked[symbol] = now
            return self.action_store.read_for_symbol(symbol)

        if actions:
            self.action_store.upsert(actions)
        self._actions_checked[symbol] = now
        return self.action_store.read_for_symbol(symbol)

    def _to_candles(self, frame: pd.DataFrame, symbol: str) -> list[Candle]:
        if frame.empty:
            return []
        delay_by_provider = self._delay_flags()
        fetched_at = utc_now()
        stamps = pd.to_datetime(frame["ts"], utc=True)
        return [
            Candle(
                symbol=symbol,
                ts=to_utc(stamp.to_pydatetime()),
                open=float(row.open),
                high=float(row.high),
                low=float(row.low),
                close=float(row.close),
                volume=float(row.volume),
                provider=str(row.provider),
                fetched_at=fetched_at,
                is_delayed=delay_by_provider.get(str(row.provider), True),
            )
            for stamp, row in zip(stamps, frame.itertuples(index=False))
        ]

    def _delay_flags(self) -> dict[str, bool]:
        flags: dict[str, bool] = {}
        for provider in self.registry.providers.values():
            capabilities: ProviderCapabilities = provider.capabilities()
            flags[provider.name] = capabilities.is_delayed
        return flags


def default_range(timeframe: Timeframe, end: datetime | None = None) -> tuple[datetime, datetime]:
    end = to_utc(end or utc_now())
    return end - timedelta(days=timeframe.default_span_days), end
