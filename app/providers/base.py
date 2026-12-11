"""Abstract market data provider contract."""

from __future__ import annotations

from abc import ABC, abstractmethod
from datetime import datetime

from app.models import Candle, CorporateAction, ProviderCapabilities, Quote, Timeframe


class ProviderError(Exception):
    """Any provider failure surfaced to the registry.

    Providers must never leak transport/parsing exceptions; they are converted
    to ``ProviderError`` so a single provider cannot crash the API.
    """

    def __init__(self, provider: str, message: str, *, retryable: bool = True):
        self.provider = provider
        self.message = message
        self.retryable = retryable
        super().__init__(f"{provider}: {message}")


class ProviderEmptyError(ProviderError):
    """A provider answered successfully but with no bars for a range in which the
    exchange was open, so bars should have existed. This is a failure, not a
    "market was closed" fact, and must never be written to the coverage ledger.
    """


class AllProvidersFailed(Exception):
    """Every provider in the chain failed for one capability."""

    def __init__(self, capability: str, errors: list[ProviderError]):
        self.capability = capability
        self.errors = errors
        detail = "; ".join(str(error) for error in errors) or "no provider available"
        super().__init__(f"all providers failed for {capability}: {detail}")


class MarketDataProvider(ABC):
    """Every provider implementation returns normalized, UTC, provider-tagged data."""

    name: str = "base"
    enabled: bool = True

    @abstractmethod
    async def get_candles(
        self, symbol: str, timeframe: Timeframe, start: datetime, end: datetime
    ) -> list[Candle]:
        """Bars ascending by ts, inclusive of start, exclusive-ish of end.

        The returned bars carry ``adjustment_basis`` describing whether the source
        already split-adjusted them.
        """

    @abstractmethod
    async def get_quote(self, symbol: str) -> Quote:
        """Latest price snapshot. May be delayed; must set ``is_delayed``."""

    @abstractmethod
    async def get_corporate_actions(self, symbol: str) -> list[CorporateAction]:
        """Splits and cash dividends, ascending by ts."""

    @abstractmethod
    def capabilities(self) -> ProviderCapabilities:
        """Static description: timeframes, max lookback, delay, known limits."""

    def supports_timeframe(self, timeframe: Timeframe) -> bool:
        return timeframe in self.capabilities().supported_timeframes

    async def aclose(self) -> None:
        """Release network resources. Default: nothing to do."""
