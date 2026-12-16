"""Cache-first history service.

get_history():
  1. load the cached range from parquet,
  2. compute the missing ranges (gaps) versus the requested range,
  3. fetch ONLY those gaps through the registry and merge them into the cache,
  4. slice, then adjust for corporate actions if requested.

Coverage rules (the reason this file is careful):

* The exchange calendar decides whether a gap *should* contain bars. A provider
  that returns nothing for a window with NYSE sessions is a FAILURE — it raises
  through the registry, counts against the breaker and falls back. It is never
  written to the coverage ledger, so the gap stays refetchable.
* A window with no sessions (weekend, holiday, future) may be recorded as covered,
  which keeps second calls free of upstream traffic.
* After a successful fetch, committed coverage never extends past the last bar
  returned. The span after it is recorded as a *negative* entry with an expiry,
  and expected sessions that came back empty are negative entries too. Expiry is
  6 hours for ranges ending in the last 7 days, otherwise 7 days.
* Anything older than the provider's capability floor (yfinance 1m: ~7 days,
  sub-hourly: ~60 days; Alpaca: 2016-01-01) is clamped out and never marked
  covered.
"""

from __future__ import annotations

import logging
import time
from dataclasses import dataclass, field
from datetime import date, datetime, timedelta

import pandas as pd

from app.models import (
    AdjustmentBasis,
    Candle,
    ProviderCapabilities,
    Timeframe,
    to_utc,
    utc_now,
    validate_symbol,
)
from app.providers.base import AllProvidersFailed, ProviderError
from app.providers.registry import ProviderRegistry
from app.services import calendar as nyse
from app.services.markets import (
    closed_sessions as market_closed_sessions,
    local_date,
    market_for_symbol,
)
from app.services.adjust import apply_corporate_actions
from app.storage.candles import CandleStore, CorporateActionStore, Ledger

log = logging.getLogger(__name__)

ACTIONS_RECHECK_SECONDS = 24 * 60 * 60
# A failed actions fetch is retried after this long, not after a full day.
ACTIONS_RETRY_SECONDS = 5 * 60

NEGATIVE_TTL_RECENT = 6 * 60 * 60
NEGATIVE_TTL_OLD = 7 * 24 * 60 * 60
RECENT_WINDOW_SECONDS = 7 * 24 * 60 * 60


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
    coverage_complete: bool = True
    missing_ranges: list[tuple[datetime, datetime]] = field(default_factory=list)
    out_of_capability: tuple[datetime, datetime] | None = None
    actions_status: str = "ok"
    actions_applied: list[dict] = field(default_factory=list)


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


def _clip(
    ranges: list[tuple[datetime, datetime]], start: datetime, end: datetime
) -> list[tuple[datetime, datetime]]:
    clipped: list[tuple[datetime, datetime]] = []
    for range_start, range_end in ranges:
        lo = max(range_start, start)
        hi = min(range_end, end)
        if hi > lo:
            clipped.append((lo, hi))
    return clipped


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

        floor = self.capability_floor(timeframe, end)
        fetch_start = max(start, floor) if floor else start

        frame = self.store.read(symbol, timeframe)
        gaps = compute_missing_ranges(list(frame["ts"]), start, end, timeframe)

        ledger: Ledger = self.store.read_ledger(symbol, timeframe)
        gaps = subtract_coverage(gaps, ledger.ranges)
        gaps = subtract_coverage(gaps, [entry.as_range() for entry in ledger.active_negatives()])
        gaps = [
            (gap_start, gap_end)
            for gap_start, gap_end in gaps
            if (gap_end - gap_start) >= timeframe.duration
        ]
        gaps = _clip(gaps, fetch_start, end)

        errors: list[str] = []
        providers: set[str] = set()
        provider_calls = 0

        info = market_for_symbol(symbol)
        for gap_start, gap_end in gaps:
            # Only a session that has already closed can be *required* to have a
            # bar; an in-progress one may legitimately still be empty.
            expect = bool(market_closed_sessions(info, gap_start, gap_end))
            provider_calls += 1
            try:
                candles = await self.registry.get_candles(
                    symbol,
                    timeframe,
                    gap_start,
                    gap_end,
                    require_bars=expect,
                )
            except AllProvidersFailed as exc:
                errors.append(str(exc))
                log.warning(
                    "history gap fetch failed symbol=%s tf=%s %s..%s (expected_sessions=%s): %s",
                    symbol,
                    timeframe.value,
                    gap_start.isoformat(),
                    gap_end.isoformat(),
                    expect,
                    exc,
                )
                continue

            if not candles:
                ttl = self._negative_ttl(gap_end)
                if market_closed_sessions(info, gap_start, gap_end) or nyse.has_expected_session(
                    gap_start, gap_end
                ):
                    # A session exists but has not closed yet, so an empty answer is
                    # provisional: remember it briefly and retry, never commit it.
                    self.store.record_negative(
                        symbol,
                        timeframe,
                        gap_start,
                        gap_end,
                        "session_not_closed",
                        utc_now() + timedelta(seconds=ttl),
                    )
                    log.info(
                        "upstream fetch symbol=%s tf=%s %s..%s -> 0 bars "
                        "(session not closed yet, retry in %ss)",
                        symbol,
                        timeframe.value,
                        gap_start.isoformat(),
                        gap_end.isoformat(),
                        ttl,
                    )
                else:
                    # Truly no NYSE session here (weekend/holiday): safe to commit.
                    self.store.record_coverage(symbol, timeframe, gap_start, gap_end)
                    log.info(
                        "upstream fetch symbol=%s tf=%s %s..%s -> 0 bars "
                        "(no expected session)",
                        symbol,
                        timeframe.value,
                        gap_start.isoformat(),
                        gap_end.isoformat(),
                    )
                continue

            providers.update(candle.provider for candle in candles)
            self.store.upsert_candles(symbol, timeframe, candles)
            last_ts = max(candle.ts for candle in candles)
            covered_end = min(gap_end, last_ts + timeframe.duration)
            self.store.record_coverage(symbol, timeframe, gap_start, covered_end)
            self._record_gaps(
                symbol, timeframe, gap_start, gap_end, candles, last_ts
            )
            log.info(
                "upstream fetch symbol=%s tf=%s %s..%s -> %d bars via %s "
                "(covered through %s)",
                symbol,
                timeframe.value,
                gap_start.isoformat(),
                gap_end.isoformat(),
                len(candles),
                ",".join(sorted({candle.provider for candle in candles})),
                covered_end.isoformat(),
            )

        if gaps:
            frame = self.store.read(symbol, timeframe)

        missing = self._missing_sessions(frame, symbol, timeframe, start, end, fetch_start)
        out_of_capability = (start, min(fetch_start, end)) if fetch_start > start else None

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
                coverage_complete=not missing,
                missing_ranges=missing,
                out_of_capability=out_of_capability,
            )

        if timeframe == Timeframe.D1:
            lo_day, hi_day = local_date(info, start), local_date(info, end)
            view = frame[
                frame["ts"].map(
                    lambda stamp: lo_day
                    <= local_date(info, stamp.to_pydatetime())
                    <= hi_day
                )
            ].copy()
        else:
            view = frame[(frame["ts"] >= start) & (frame["ts"] <= end)].copy()
        actions_status = "ok"
        actions_applied: list[dict] = []
        if adjusted and not view.empty:
            actions, actions_status = await self._actions_for(symbol)
            view = apply_corporate_actions(view, actions, applied=actions_applied)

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
            coverage_complete=not missing,
            missing_ranges=missing,
            out_of_capability=out_of_capability,
            actions_status=actions_status if adjusted else "not_requested",
            actions_applied=actions_applied,
        )

    def get_cached_history(
        self,
        symbol: str,
        timeframe: Timeframe,
        start: datetime,
        end: datetime,
        adjusted: bool = True,
    ) -> HistoryResult | None:
        """Read-only history from the local parquet cache; never calls a provider.

        Returns ``None`` when the symbol has no cached bars in the range, so a
        bulk scan can tell uncached symbols apart from symbols with no match.
        This is synchronous on purpose: callers run it in a worker thread so a
        whole-market scan cannot block the event loop.
        """
        symbol = validate_symbol(symbol)
        start = to_utc(start)
        end = to_utc(end)
        frame = self.store.read(symbol, timeframe)
        if frame.empty:
            return None
        info = market_for_symbol(symbol)
        if timeframe == Timeframe.D1:
            lo_day, hi_day = local_date(info, start), local_date(info, end)
            view = frame[
                frame["ts"].map(
                    lambda stamp: lo_day
                    <= local_date(info, stamp.to_pydatetime())
                    <= hi_day
                )
            ].copy()
        else:
            view = frame[(frame["ts"] >= start) & (frame["ts"] <= end)].copy()
        if view.empty:
            return None
        if adjusted:
            actions = self.action_store.read_for_symbol(symbol)
            if actions is not None and not actions.empty:
                view = apply_corporate_actions(view, actions)
        candles = self._to_candles(view, symbol)
        return HistoryResult(
            symbol=symbol,
            timeframe=timeframe,
            start=start,
            end=end,
            adjusted=adjusted,
            candles=candles,
            stale=True,
            providers=sorted({candle.provider for candle in candles}),
            coverage_complete=False,
        )

    def rows_cached(self, symbol: str, timeframe: Timeframe) -> int:
        return self.store.count(symbol, timeframe)

    # -------------------------------------------------------------- capability
    def capability_floor(self, timeframe: Timeframe, end: datetime) -> datetime | None:
        """Earliest instant any enabled provider can serve for this timeframe."""
        floors: list[datetime] = []
        for provider in self.registry.enabled_chain("candles"):
            capabilities: ProviderCapabilities = provider.capabilities()
            if timeframe not in capabilities.supported_timeframes:
                continue
            if capabilities.history_start is not None:
                floors.append(to_utc(capabilities.history_start))
            days = capabilities.max_lookback_days.get(timeframe.value)
            if days:
                floors.append(end - timedelta(days=days))
        return min(floors) if floors else None

    # ----------------------------------------------------------------- private
    def _record_gaps(
        self,
        symbol: str,
        timeframe: Timeframe,
        gap_start: datetime,
        gap_end: datetime,
        candles: list[Candle],
        last_ts: datetime,
    ) -> None:
        """Record expiring negatives for everything the fetch could not fill."""
        expires_at = utc_now() + timedelta(seconds=self._negative_ttl(gap_end))
        info = market_for_symbol(symbol)
        have: set[date] = {local_date(info, candle.ts) for candle in candles}
        for open_at, close_at in market_closed_sessions(info, gap_start, gap_end):
            if local_date(info, open_at) in have:
                continue
            self.store.record_negative(
                symbol,
                timeframe,
                max(open_at, gap_start),
                min(close_at, gap_end),
                "no_bars",
                expires_at,
            )
        tail_start = last_ts + timeframe.duration
        if tail_start < gap_end:
            self.store.record_negative(
                symbol, timeframe, tail_start, gap_end, "tail_after_last_bar", expires_at
            )

    def _negative_ttl(self, gap_end: datetime) -> int:
        recent = to_utc(utc_now()) - timedelta(seconds=RECENT_WINDOW_SECONDS)
        if to_utc(gap_end) >= recent:
            return NEGATIVE_TTL_RECENT
        return NEGATIVE_TTL_OLD

    def _missing_sessions(
        self,
        frame: pd.DataFrame,
        symbol: str,
        timeframe: Timeframe,
        start: datetime,
        end: datetime,
        fetch_start: datetime,
    ) -> list[tuple[datetime, datetime]]:
        """Session windows inside the provider-capable range with no cached bar."""
        lo = max(start, fetch_start)
        if end <= lo:
            return []
        info = market_for_symbol(symbol)
        if frame.empty:
            have: set[date] = set()
        else:
            have = {
                local_date(info, stamp.to_pydatetime())
                for stamp in pd.to_datetime(frame["ts"], utc=True)
            }
        sessions = market_closed_sessions(info, lo, end)
        if not info.holiday_calendar and not frame.empty:
            # No holiday table for this venue, so an exchange holiday looks
            # exactly like a hole. Only require the sessions after the newest
            # cached bar; interior holes are caught by bar spacing instead.
            tail = max(
                local_date(info, stamp.to_pydatetime())
                for stamp in pd.to_datetime(frame["ts"], utc=True)
            )
            sessions = [w for w in sessions if local_date(info, w[0]) >= tail]
        missing: list[tuple[datetime, datetime]] = []
        for open_at, close_at in sessions:
            if local_date(info, open_at) in have:
                continue
            missing.append((max(open_at, lo), min(close_at, end)))
        return _merge_ranges(missing)

    async def _actions_for(self, symbol: str) -> tuple[pd.DataFrame, str]:
        """Actions plus their provenance status (``ok`` / ``stale`` / ``unavailable``)."""
        now = self._clock()
        cached = self.action_store.read_for_symbol(symbol)
        checked_at = self._actions_checked.get(symbol)
        if checked_at is not None and now - checked_at < ACTIONS_RECHECK_SECONDS:
            return cached, "ok"

        try:
            actions = await self.registry.get_corporate_actions(symbol)
        except AllProvidersFailed as exc:
            # Do NOT stamp the full 24h recheck on failure: retry in 5 minutes.
            self._actions_checked[symbol] = now - (ACTIONS_RECHECK_SECONDS - ACTIONS_RETRY_SECONDS)
            status = "stale" if cached is not None and not cached.empty else "unavailable"
            log.info("corporate actions unavailable for %s (status=%s): %s", symbol, status, exc)
            return cached, status

        if actions:
            self.action_store.upsert(actions)
        self._actions_checked[symbol] = now
        return self.action_store.read_for_symbol(symbol), "ok"

    def _to_candles(self, frame: pd.DataFrame, symbol: str) -> list[Candle]:
        if frame.empty:
            return []
        delay_by_provider = self._delay_flags()
        stamps = pd.to_datetime(frame["ts"], utc=True)
        fetched = pd.to_datetime(frame["fetched_at"], utc=True, errors="coerce")
        bases = frame["adjustment_basis"].astype(str)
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
                fetched_at=to_utc(fetched_stamp.to_pydatetime(warn=False)),
                is_delayed=delay_by_provider.get(str(row.provider), True),
                adjustment_basis=AdjustmentBasis(basis),
            )
            for stamp, fetched_stamp, basis, row in zip(
                stamps, fetched, bases, frame.itertuples(index=False)
            )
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
