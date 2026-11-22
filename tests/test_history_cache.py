"""History cache behaviour with a fake provider (no network)."""

from __future__ import annotations

from datetime import datetime, timedelta, timezone

from app.models import Candle, CorporateAction, ProviderCapabilities, Timeframe, utc_now
from app.providers.base import MarketDataProvider, ProviderError
from app.providers.registry import ProviderRegistry
from app.services.history import HistoryService
from app.storage.candles import CandleStore, CorporateActionStore

BASE = datetime(2024, 1, 2, 14, 0, tzinfo=timezone.utc)


class FakeProvider(MarketDataProvider):
    name = "fake"
    enabled = True

    def __init__(self, bars: list[Candle] | None = None):
        self.bars = list(bars or [])
        self.calls: list[tuple[datetime, datetime]] = []
        self.action_calls = 0

    async def get_candles(self, symbol, timeframe, start, end):
        self.calls.append((start, end))
        return [candle for candle in self.bars if start <= candle.ts <= end]

    async def get_quote(self, symbol):
        raise ProviderError(self.name, "quotes unsupported in fake")

    async def get_corporate_actions(self, symbol):
        self.action_calls += 1
        return []

    def capabilities(self) -> ProviderCapabilities:
        return ProviderCapabilities(
            name=self.name,
            supported_timeframes=list(Timeframe),
            is_delayed=False,
        )


def _candle(stamp: datetime) -> Candle:
    return Candle(
        symbol="AAPL",
        ts=stamp,
        open=100.0,
        high=101.0,
        low=99.0,
        close=100.5,
        volume=1000.0,
        provider="fake",
        fetched_at=utc_now(),
        is_delayed=False,
    )


def _build(tmp_path, provider: FakeProvider):
    store = CandleStore(tmp_path)
    action_store = CorporateActionStore(tmp_path)
    registry = ProviderRegistry(
        {provider.name: provider},
        {capability: [provider.name] for capability in ("candles", "quote", "corporate_actions")},
        failure_threshold=3,
        cooldown_seconds=60,
    )
    service = HistoryService(store, registry, action_store=action_store)
    return service, store, registry


def _five_minute_bars(count: int) -> list[Candle]:
    return [_candle(BASE + timedelta(minutes=5 * index)) for index in range(count)]


async def test_second_call_makes_zero_provider_calls(tmp_path):
    bars = _five_minute_bars(12)
    provider = FakeProvider(bars)
    service, _, _ = _build(tmp_path, provider)
    start, end = bars[0].ts, bars[-1].ts

    first = await service.get_history("AAPL", Timeframe.M5, start, end, adjusted=False)
    assert len(first.candles) == 12
    assert first.provider_calls == 1
    assert len(provider.calls) == 1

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

    # And it is now idempotent.
    await service.get_history("AAPL", Timeframe.M5, start, end, adjusted=False)
    assert len(provider.calls) == 1


async def test_sub_bar_tail_is_not_fetched(tmp_path):
    bars = _five_minute_bars(6)
    provider = FakeProvider(bars)
    service, _, _ = _build(tmp_path, provider)
    start = bars[0].ts

    await service.get_history("AAPL", Timeframe.M5, start, bars[-1].ts, adjusted=False)
    calls = len(provider.calls)

    # "now" a few seconds past the last bar: nothing new can have formed.
    result = await service.get_history(
        "AAPL", Timeframe.M5, start, bars[-1].ts + timedelta(seconds=4), adjusted=False
    )
    assert len(provider.calls) == calls
    assert result.provider_calls == 0
    assert len(result.candles) == 6


async def test_empty_upstream_range_is_not_requested_twice(tmp_path):
    bars = _five_minute_bars(6)
    provider = FakeProvider(bars)
    service, _, _ = _build(tmp_path, provider)
    start, end = bars[0].ts, bars[-1].ts

    await service.get_history("AAPL", Timeframe.M5, start, end, adjusted=False)
    calls = len(provider.calls)

    # Ask for an earlier weekend-ish window the provider has nothing for.
    earlier_end = start - timedelta(minutes=5)
    earlier_start = earlier_end - timedelta(minutes=30)
    await service.get_history("AAPL", Timeframe.M5, earlier_start, earlier_end, adjusted=False)
    assert len(provider.calls) == calls + 1

    await service.get_history("AAPL", Timeframe.M5, earlier_start, earlier_end, adjusted=False)
    assert len(provider.calls) == calls + 1, "empty ranges are remembered as covered"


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
        )

    split_at = BASE + timedelta(minutes=10)
    bars = [
        bar(BASE, 200.0),
        bar(BASE + timedelta(minutes=5), 200.0),
        bar(split_at, 100.0),
    ]
    provider = FakeProvider(bars)
    service, store, _ = _build(tmp_path, provider)
    store_actions = service.action_store
    store_actions.upsert(
        [
            CorporateAction(
                symbol="AAPL",
                ts=split_at,
                action_type="split",
                ratio=2.0,
                provider="fake",
                fetched_at=utc_now(),
                is_delayed=False,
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

    # Read-time adjustment halves pre-split closes...
    assert [candle.close for candle in adjusted_result.candles] == [100.0, 100.0, 100.0]
    # ...while the parquet file still holds the raw values, byte-for-byte.
    assert list(raw_before["close"]) == list(raw_after["close"])
    assert 200.0 in list(raw_after["close"])
