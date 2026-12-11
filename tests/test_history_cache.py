"""History cache behaviour with a fake provider (no network)."""

from __future__ import annotations

from datetime import datetime, timedelta, timezone

import pytest

from app.models import (
    AdjustmentBasis,
    Candle,
    CorporateAction,
    ProviderCapabilities,
    Timeframe,
    utc_now,
)
from app.providers.base import AllProvidersFailed, MarketDataProvider, ProviderError
from app.providers.registry import ProviderRegistry
from app.services.history import HistoryService
from app.storage.candles import CandleStore, CorporateActionStore, Ledger

# 2024-01-02 14:30 UTC == 09:30 ET, i.e. a real NYSE session open.
BASE = datetime(2024, 1, 2, 14, 30, tzinfo=timezone.utc)


class FakeProvider(MarketDataProvider):
    name = "fake"
    enabled = True

    def __init__(self, bars=None, *, lookback_days=None, empty=False):
        self.bars = list(bars or [])
        self.calls: list[tuple[datetime, datetime]] = []
        self.action_calls = 0
        self.fail_actions = False
        self.empty = empty
        self.lookback_days = lookback_days or {}

    async def get_candles(self, symbol, timeframe, start, end):
        self.calls.append((start, end))
        if self.empty:
            return []
        return [candle for candle in self.bars if start <= candle.ts <= end]

    async def get_quote(self, symbol):
        raise ProviderError(self.name, "quotes unsupported in fake")

    async def get_corporate_actions(self, symbol):
        self.action_calls += 1
        if self.fail_actions:
            raise ProviderError(self.name, "actions upstream down")
        return []

    def capabilities(self) -> ProviderCapabilities:
        return ProviderCapabilities(
            name=self.name,
            supported_timeframes=list(Timeframe),
            max_lookback_days=dict(self.lookback_days),
            is_delayed=False,
        )


def _candle(stamp: datetime, symbol: str = "AAPL") -> Candle:
    return Candle(
        symbol=symbol,
        ts=stamp,
        open=100.0,
        high=101.0,
        low=99.0,
        close=100.5,
        volume=1000.0,
        provider="fake",
        fetched_at=utc_now(),
        is_delayed=False,
        adjustment_basis=AdjustmentBasis.RAW,
    )


def _build(tmp_path, provider: FakeProvider, clock=lambda: 0.0):
    store = CandleStore(tmp_path)
    action_store = CorporateActionStore(tmp_path)
    registry = ProviderRegistry(
        {provider.name: provider},
        {capability: [provider.name] for capability in ("candles", "quote", "corporate_actions")},
        failure_threshold=3,
        cooldown_seconds=60,
    )
    service = HistoryService(store, registry, action_store=action_store, clock=clock)
    return service, store, registry


def _five_minute_bars(count: int, day: int = 2) -> list[Candle]:
    start = datetime(2024, 1, day, 14, 30, tzinfo=timezone.utc)
    return [_candle(start + timedelta(minutes=5 * index)) for index in range(count)]


async def test_second_call_makes_zero_provider_calls(tmp_path):
    bars = _five_minute_bars(12)
    provider = FakeProvider(bars)
    service, _, _ = _build(tmp_path, provider)
    start, end = bars[0].ts, bars[-1].ts

    first = await service.get_history("AAPL", Timeframe.M5, start, end, adjusted=False)
    assert len(first.candles) == 12
    assert first.provider_calls == 1
    assert len(provider.calls) == 1
    assert first.coverage_complete is True
    assert first.missing_ranges == []

    second = await service.get_history("AAPL", Timeframe.M5, start, end, adjusted=False)
    assert second.provider_calls == 0
    assert len(provider.calls) == 1, "second call must not touch the provider"
    assert len(second.candles) == 12
    assert second.stale is False


async def test_gap_fill_fetches_only_the_gap(tmp_path):
    bars = _five_minute_bars(20)
    provider = FakeProvider(bars)
    service, store, _ = _build(tmp_path, provider)

    cached = [candle for index, candle in enumerate(bars) if not 8 <= index <= 12]
    store.upsert_candles("AAPL", Timeframe.M5, cached)
    start, end = bars[0].ts, bars[-1].ts

    result = await service.get_history("AAPL", Timeframe.M5, start, end, adjusted=False)

    assert len(provider.calls) == 1
    gap_start, gap_end = provider.calls[0]
    assert gap_start == bars[7].ts + timedelta(minutes=5)
    assert gap_end == bars[13].ts
    assert gap_start.utcoffset() == timedelta(0)
    assert len(result.candles) == 20
    assert len(store.read("AAPL", Timeframe.M5)) == 20

    await service.get_history("AAPL", Timeframe.M5, start, end, adjusted=False)
    assert len(provider.calls) == 1


async def test_sub_bar_tail_is_not_fetched(tmp_path):
    bars = _five_minute_bars(6)
    provider = FakeProvider(bars)
    service, _, _ = _build(tmp_path, provider)
    start = bars[0].ts

    await service.get_history("AAPL", Timeframe.M5, start, bars[-1].ts, adjusted=False)
    calls = len(provider.calls)

    result = await service.get_history(
        "AAPL", Timeframe.M5, start, bars[-1].ts + timedelta(seconds=4), adjusted=False
    )
    assert len(provider.calls) == calls
    assert result.provider_calls == 0
    assert len(result.candles) == 6


# --------------------------------------------------------------------- D1 fixes
async def test_weekend_range_is_covered_and_the_repeat_makes_no_calls(tmp_path):
    """D1(c): a window with zero expected sessions may be recorded covered."""
    provider = FakeProvider(empty=True)
    service, store, _ = _build(tmp_path, provider)

    saturday = datetime(2024, 6, 8, tzinfo=timezone.utc)
    sunday = datetime(2024, 6, 9, 23, tzinfo=timezone.utc)

    first = await service.get_history("AAPL", Timeframe.D1, saturday, sunday, adjusted=False)
    assert first.provider_calls == 1
    assert len(provider.calls) == 1
    assert first.coverage_complete is True
    assert store.read_coverage("AAPL", Timeframe.D1) == [(saturday, sunday)]

    second = await service.get_history("AAPL", Timeframe.D1, saturday, sunday, adjusted=False)
    assert second.provider_calls == 0
    assert len(provider.calls) == 1


async def test_empty_for_expected_sessions_is_a_failure_and_stays_refetchable(tmp_path):
    """D1(b): empty with NYSE sessions open is a provider failure, never coverage."""
    provider = FakeProvider(bars=[], empty=True)
    service, store, registry = _build(tmp_path, provider)
    store.upsert_candles("AAPL", Timeframe.D1, [_candle(datetime(2024, 1, 2, 5, tzinfo=timezone.utc))])

    start = datetime(2024, 1, 2, tzinfo=timezone.utc)
    end = datetime(2024, 1, 10, tzinfo=timezone.utc)

    first = await service.get_history("AAPL", Timeframe.D1, start, end, adjusted=False)
    assert first.stale is True
    assert first.coverage_complete is False
    assert first.missing_ranges, "the unfilled sessions must be reported"
    assert store.read_coverage("AAPL", Timeframe.D1) == [], "failure must not reach the ledger"
    assert registry.breakers["fake"].snapshot().consecutive_failures == 1

    second = await service.get_history("AAPL", Timeframe.D1, start, end, adjusted=False)
    assert len(provider.calls) == 2, "the gap must be retried, not suppressed"
    assert second.coverage_complete is False


async def test_empty_cache_plus_failure_raises(tmp_path):
    provider = FakeProvider(empty=True)
    service, _, _ = _build(tmp_path, provider)

    with pytest.raises(AllProvidersFailed):
        await service.get_history(
            "AAPL",
            Timeframe.D1,
            datetime(2024, 1, 2, tzinfo=timezone.utc),
            datetime(2024, 1, 10, tzinfo=timezone.utc),
            adjusted=False,
        )


async def test_intraday_backfill_accumulates_across_three_runs(tmp_path):
    """D1(i): repeated intraday runs accumulate rows instead of losing days."""
    days = [
        [_candle(datetime(2024, 1, day, 14, 30 + 5 * index, tzinfo=timezone.utc))]
        for day, index in ((2, 0), (3, 0), (4, 0))
    ]
    provider = FakeProvider([bar for group in days for bar in group])
    service, store, _ = _build(tmp_path, provider)

    for day in (2, 3, 4):
        await service.get_history(
            "AAPL",
            Timeframe.M5,
            datetime(2024, 1, day, 14, 30, tzinfo=timezone.utc),
            datetime(2024, 1, day, 15, 0, tzinfo=timezone.utc),
            adjusted=False,
        )

    assert store.count("AAPL", Timeframe.M5) == 3
    assert len(provider.calls) == 3


async def test_coverage_never_extends_past_the_last_returned_bar(tmp_path):
    """D1(d): only the span actually filled is committed."""
    provider = FakeProvider(
        bars=[
            _candle(datetime(2024, 1, 2, 5, tzinfo=timezone.utc)),
            _candle(datetime(2024, 1, 3, 5, tzinfo=timezone.utc)),
        ]
    )
    service, store, _ = _build(tmp_path, provider)
    start = datetime(2024, 1, 2, tzinfo=timezone.utc)
    end = datetime(2024, 1, 10, tzinfo=timezone.utc)

    result = await service.get_history("AAPL", Timeframe.D1, start, end, adjusted=False)

    coverage = store.read_coverage("AAPL", Timeframe.D1)
    assert coverage == [(start, datetime(2024, 1, 4, 5, tzinfo=timezone.utc))]
    assert coverage[0][1] < end
    assert result.coverage_complete is False
    assert result.missing_ranges

    # Once the expiring negatives are gone the tail is refetched.
    store.write_ledger(
        "AAPL", Timeframe.D1, Ledger(ranges=coverage, negatives=[])
    )
    await service.get_history("AAPL", Timeframe.D1, start, end, adjusted=False)
    assert len(provider.calls) == 2


async def test_out_of_capability_range_is_never_covered(tmp_path):
    """D1(e): the 1m/30d window that used to be marked covered."""
    bars = [
        _candle(datetime(2024, 1, day, 14, 30, tzinfo=timezone.utc))
        for day in (24, 25, 26, 29, 30, 31)
    ]
    provider = FakeProvider(bars, lookback_days={Timeframe.M1.value: 7})
    service, store, _ = _build(tmp_path, provider)

    start = datetime(2024, 1, 1, tzinfo=timezone.utc)
    end = datetime(2024, 1, 31, tzinfo=timezone.utc)
    result = await service.get_history("AAPL", Timeframe.M1, start, end, adjusted=False)

    floor = datetime(2024, 1, 24, tzinfo=timezone.utc)
    assert provider.calls[0][0] == floor, "only the capable slice may be requested"
    assert result.out_of_capability == (start, floor)
    coverage = store.read_coverage("AAPL", Timeframe.M1)
    assert coverage and coverage[0][0] >= floor
    assert all(range_start >= floor for range_start, _ in coverage)


async def test_actions_failure_retries_after_five_minutes(tmp_path):
    """D2(f): a failed actions fetch must not buy a 24h silence."""
    now = [0.0]
    provider = FakeProvider(_five_minute_bars(3))
    provider.fail_actions = True
    service, _, _ = _build(tmp_path, provider, clock=lambda: now[0])
    start, end = provider.bars[0].ts, provider.bars[-1].ts

    first = await service.get_history("AAPL", Timeframe.M5, start, end, adjusted=True)
    assert first.actions_status == "unavailable"
    assert provider.action_calls == 1

    now[0] = 301.0
    provider.fail_actions = False
    second = await service.get_history("AAPL", Timeframe.M5, start, end, adjusted=True)
    assert provider.action_calls == 2, "retry must happen 5 minutes later, not 24 hours"
    assert second.actions_status == "ok"


async def test_adjusted_read_does_not_change_stored_raw_values(tmp_path):
    def bar(stamp: datetime, close: float) -> Candle:
        return Candle(
            symbol="AAPL",
            ts=stamp,
            open=close,
            high=close,
            low=close,
            close=close,
            volume=500.0,
            provider="fake",
            fetched_at=utc_now(),
            is_delayed=False,
            adjustment_basis=AdjustmentBasis.RAW,
        )

    split_at = BASE + timedelta(minutes=10)
    bars = [
        bar(BASE, 200.0),
        bar(BASE + timedelta(minutes=5), 200.0),
        bar(split_at, 100.0),
    ]
    provider = FakeProvider(bars)
    service, store, _ = _build(tmp_path, provider)
    service.action_store.upsert(
        [
            CorporateAction(
                symbol="AAPL",
                ts=split_at,
                action_type="split",
                ratio=2.0,
                provider="fake",
                fetched_at=utc_now(),
                is_delayed=False,
                adjustment_basis=AdjustmentBasis.RAW,
            )
        ]
    )

    raw_result = await service.get_history(
        "AAPL", Timeframe.M5, BASE, split_at, adjusted=False
    )
    assert [candle.close for candle in raw_result.candles] == [200.0, 200.0, 100.0]

    raw_before = store.read("AAPL", Timeframe.M5)
    adjusted_result = await service.get_history(
        "AAPL", Timeframe.M5, BASE, split_at, adjusted=True
    )
    raw_after = store.read("AAPL", Timeframe.M5)

    assert [candle.close for candle in adjusted_result.candles] == [100.0, 100.0, 100.0]
    assert list(raw_before["close"]) == list(raw_after["close"])
    assert 200.0 in list(raw_after["close"])
    assert adjusted_result.actions_applied
    assert adjusted_result.actions_applied[0]["action_type"] == "split"


async def test_fetched_at_is_persisted_not_regenerated(tmp_path):
    provider = FakeProvider(_five_minute_bars(3))
    service, store, _ = _build(tmp_path, provider)
    start, end = provider.bars[0].ts, provider.bars[-1].ts

    first = await service.get_history("AAPL", Timeframe.M5, start, end, adjusted=False)
    stamps = [candle.fetched_at for candle in first.candles]

    second = await service.get_history("AAPL", Timeframe.M5, start, end, adjusted=False)
    assert [candle.fetched_at for candle in second.candles] == stamps
    stored = store.read("AAPL", Timeframe.M5)
    assert list(stored["fetched_at"]) == [
        stamp for stamp in stored["fetched_at"]
    ]
