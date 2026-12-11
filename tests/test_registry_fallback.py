"""Registry fallback + circuit breaker lifecycle."""

from __future__ import annotations

from datetime import datetime, timedelta, timezone

import pytest

from app.models import Candle, ProviderCapabilities, Timeframe, utc_now
from app.providers.base import AllProvidersFailed, MarketDataProvider, ProviderError
from app.providers.registry import CircuitState, ProviderRegistry

START = datetime(2024, 1, 2, tzinfo=timezone.utc)
END = START + timedelta(days=5)
CAPABILITIES = ProviderCapabilities(
    name="x", supported_timeframes=list(Timeframe), is_delayed=False
)


def _candle(provider: str) -> Candle:
    return Candle(
        symbol="AAPL",
        ts=START,
        open=1.0,
        high=1.0,
        low=1.0,
        close=1.0,
        volume=1.0,
        provider=provider,
        fetched_at=utc_now(),
        is_delayed=False,
    )


class FlakyProvider(MarketDataProvider):
    enabled = True

    def __init__(self, name: str, *, fail: bool = True, empty: bool = False):
        self.name = name
        self.fail = fail
        self.empty = empty
        self.calls = 0

    async def get_candles(self, symbol, timeframe, start, end, options=None):
        self.calls += 1
        if self.fail:
            raise ProviderError(self.name, "upstream exploded")
        if self.empty:
            return []
        return [_candle(self.name)]

    async def get_quote(self, symbol):
        raise ProviderError(self.name, "no quote")

    async def get_corporate_actions(self, symbol):
        return []

    def capabilities(self) -> ProviderCapabilities:
        return CAPABILITIES.model_copy(update={"name": self.name})


def _registry(primary: FlakyProvider, backup: FlakyProvider, clock) -> ProviderRegistry:
    chains = {
        "candles": [primary.name, backup.name],
        "quote": [primary.name, backup.name],
        "corporate_actions": [primary.name, backup.name],
    }
    return ProviderRegistry(
        {primary.name: primary, backup.name: backup},
        chains,
        failure_threshold=3,
        cooldown_seconds=60,
        clock=clock,
    )


async def test_breaker_opens_falls_back_and_recovers_after_half_open():
    now = [0.0]
    primary = FlakyProvider("primary", fail=True)
    backup = FlakyProvider("backup", fail=False)
    registry = _registry(primary, backup, lambda: now[0])

    for _ in range(3):
        candles = await registry.get_candles("AAPL", Timeframe.D1, START, END)
        assert candles[0].provider == "backup"

    assert primary.calls == 3
    assert registry.breakers["primary"].state is CircuitState.OPEN

    candles = await registry.get_candles("AAPL", Timeframe.D1, START, END)
    assert candles[0].provider == "backup"
    assert primary.calls == 3

    health = {row["provider"]: row for row in registry.health()}
    assert health["primary"]["state"] == "open"
    assert "upstream exploded" in health["primary"]["last_error"]
    assert health["backup"]["state"] == "closed"

    primary.fail = False
    now[0] = 61.0
    assert registry.breakers["primary"].state is CircuitState.HALF_OPEN

    candles = await registry.get_candles("AAPL", Timeframe.D1, START, END)
    assert candles[0].provider == "primary"
    assert primary.calls == 4
    assert registry.breakers["primary"].state is CircuitState.CLOSED


async def test_failed_half_open_trial_reopens_the_breaker():
    now = [0.0]
    primary = FlakyProvider("primary", fail=True)
    backup = FlakyProvider("backup", fail=False)
    registry = _registry(primary, backup, lambda: now[0])

    for _ in range(3):
        await registry.get_candles("AAPL", Timeframe.D1, START, END)
    now[0] = 61.0

    candles = await registry.get_candles("AAPL", Timeframe.D1, START, END)
    assert candles[0].provider == "backup"
    assert registry.breakers["primary"].state is CircuitState.OPEN
    assert registry.breakers["primary"].snapshot().consecutive_failures == 4


async def test_all_providers_failed_raises_with_every_error():
    now = [0.0]
    primary = FlakyProvider("primary", fail=True)
    backup = FlakyProvider("backup", fail=True)
    registry = _registry(primary, backup, lambda: now[0])

    with pytest.raises(AllProvidersFailed) as info:
        await registry.get_candles("AAPL", Timeframe.D1, START, END)

    assert len(info.value.errors) == 2
    assert {error.provider for error in info.value.errors} == {"primary", "backup"}


async def test_disabled_provider_is_skipped_without_counting_failures():
    now = [0.0]
    primary = FlakyProvider("primary", fail=True)
    primary.enabled = False
    backup = FlakyProvider("backup", fail=False)
    registry = _registry(primary, backup, lambda: now[0])

    candles = await registry.get_candles("AAPL", Timeframe.D1, START, END)
    assert candles[0].provider == "backup"
    assert primary.calls == 0
    assert registry.breakers["primary"].snapshot().consecutive_failures == 0


async def test_require_bars_turns_an_empty_answer_into_a_failure():
    """D1(b): empty with sessions open must count against the breaker and fall back."""
    now = [0.0]
    empty_primary = FlakyProvider("primary", fail=False, empty=True)
    backup = FlakyProvider("backup", fail=False)
    registry = _registry(empty_primary, backup, lambda: now[0])

    candles = await registry.get_candles(
        "AAPL", Timeframe.D1, START, END, require_bars=True
    )
    assert candles[0].provider == "backup", "fallback must serve the bars"
    assert registry.breakers["primary"].snapshot().consecutive_failures == 1
    assert "expected NYSE sessions" in (registry.breakers["primary"].last_error or "")


async def test_require_bars_off_keeps_empty_as_success():
    now = [0.0]
    empty_primary = FlakyProvider("primary", fail=False, empty=True)
    backup = FlakyProvider("backup", fail=False)
    registry = _registry(empty_primary, backup, lambda: now[0])

    candles = await registry.get_candles("AAPL", Timeframe.D1, START, END)
    assert candles == []
    assert empty_primary.calls == 1
    assert registry.breakers["primary"].snapshot().consecutive_failures == 0
