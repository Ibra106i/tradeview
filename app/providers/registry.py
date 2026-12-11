"""Provider registry: ordered fallback chain + per-provider circuit breaker.

Breaker lifecycle per provider:
  closed  -- (3 consecutive failures) --> open
  open    -- (60s cooldown elapsed)    --> half_open (one trial request)
  half_open -- (success) --> closed / (failure) --> open
"""

from __future__ import annotations

import logging
import threading
import time
from collections.abc import Awaitable, Callable
from dataclasses import dataclass
from datetime import datetime
from enum import Enum
from typing import Any

from app.models import Candle, CorporateAction, Quote, Timeframe, utc_now
from app.providers.base import (
    AllProvidersFailed,
    MarketDataProvider,
    ProviderEmptyError,
    ProviderError,
)

log = logging.getLogger(__name__)

HealthSink = Callable[[str, str, str | None], None]


class CircuitState(str, Enum):
    CLOSED = "closed"
    OPEN = "open"
    HALF_OPEN = "half_open"


@dataclass
class BreakerSnapshot:
    provider: str
    state: CircuitState
    consecutive_failures: int
    last_error: str | None
    opened_at: datetime | None

    def as_dict(self) -> dict[str, Any]:
        return {
            "provider": self.provider,
            "state": self.state.value,
            "consecutive_failures": self.consecutive_failures,
            "last_error": self.last_error,
            "opened_at": self.opened_at.isoformat() if self.opened_at else None,
        }


class CircuitBreaker:
    def __init__(
        self,
        provider: str,
        *,
        failure_threshold: int = 3,
        cooldown_seconds: float = 60.0,
        clock: Callable[[], float] = time.monotonic,
        sink: HealthSink | None = None,
    ):
        self.provider = provider
        self.failure_threshold = failure_threshold
        self.cooldown_seconds = cooldown_seconds
        self._clock = clock
        self._sink = sink
        self._lock = threading.Lock()
        self._consecutive_failures = 0
        self._state = CircuitState.CLOSED
        # Monotonic stamp for cooldown math; wall clock for reporting.
        self._opened_monotonic: float | None = None
        self._opened_at: datetime | None = None
        self._last_error: str | None = None
        self._trial_in_flight = False

    # ------------------------------------------------------------- read side
    def _effective_state(self) -> CircuitState:
        if self._state is CircuitState.OPEN and self._opened_monotonic is not None:
            if self._clock() - self._opened_monotonic >= self.cooldown_seconds:
                return CircuitState.HALF_OPEN
        return self._state

    @property
    def state(self) -> CircuitState:
        with self._lock:
            return self._effective_state()

    @property
    def last_error(self) -> str | None:
        with self._lock:
            return self._last_error

    def snapshot(self) -> BreakerSnapshot:
        with self._lock:
            return BreakerSnapshot(
                provider=self.provider,
                state=self._effective_state(),
                consecutive_failures=self._consecutive_failures,
                last_error=self._last_error,
                opened_at=self._opened_at,
            )

    # ------------------------------------------------------------ gate logic
    def allow_request(self) -> tuple[bool, str]:
        """Return (allowed, reason). Claims the single half-open trial slot."""
        with self._lock:
            state = self._effective_state()
            if state is CircuitState.CLOSED:
                return True, "closed"
            if state is CircuitState.HALF_OPEN:
                if self._state is not CircuitState.HALF_OPEN:
                    self._state = CircuitState.HALF_OPEN
                    self._trial_in_flight = False
                if self._trial_in_flight:
                    return False, "half_open trial in flight"
                self._trial_in_flight = True
                return True, "half_open trial"
            remaining = self.cooldown_seconds - (
                self._clock() - (self._opened_monotonic or 0.0)
            )
            return False, f"breaker open for {max(0.0, remaining):.0f}s"

    def record_success(self) -> None:
        with self._lock:
            self._consecutive_failures = 0
            self._opened_monotonic = None
            self._opened_at = None
            self._trial_in_flight = False
            recovered = self._state is not CircuitState.CLOSED
            self._state = CircuitState.CLOSED
        if recovered:
            log.info("circuit breaker closed for %s", self.provider)
            self._emit("closed")

    def record_failure(self, error: str) -> None:
        with self._lock:
            self._consecutive_failures += 1
            self._last_error = error
            self._trial_in_flight = False
            should_open = (
                self._state is CircuitState.HALF_OPEN
                or self._consecutive_failures >= self.failure_threshold
            )
            if should_open:
                self._state = CircuitState.OPEN
                self._opened_monotonic = self._clock()
                self._opened_at = utc_now()
                opened = True
            else:
                opened = False
            state = self._state.value
        if opened:
            log.warning("circuit breaker opened for %s: %s", self.provider, error)
        self._emit(state)

    def _emit(self, state: str) -> None:
        if self._sink is None:
            return
        try:
            self._sink(self.provider, state, self._last_error)
        except Exception:  # noqa: BLE001 - health persistence must never break data flow
            log.exception("failed to persist provider health for %s", self.provider)


class ProviderRegistry:
    """Capability-keyed ordered fallback chain over a set of providers."""

    def __init__(
        self,
        providers: dict[str, MarketDataProvider],
        chains: dict[str, list[str]],
        *,
        failure_threshold: int = 3,
        cooldown_seconds: float = 60.0,
        clock: Callable[[], float] = time.monotonic,
        health_sink: HealthSink | None = None,
    ):
        self.providers = providers
        self.chains = chains
        self.breakers = {
            name: CircuitBreaker(
                name,
                failure_threshold=failure_threshold,
                cooldown_seconds=cooldown_seconds,
                clock=clock,
                sink=health_sink,
            )
            for name in providers
        }

    # ------------------------------------------------------------------ util
    def enabled_chain(self, capability: str) -> list[MarketDataProvider]:
        chain: list[MarketDataProvider] = []
        for name in self.chains.get(capability, []):
            provider = self.providers.get(name)
            if provider is None:
                log.warning("provider %r in chain %r is not registered", name, capability)
                continue
            if not provider.enabled:
                continue
            chain.append(provider)
        return chain

    def _supports(self, provider: MarketDataProvider, capability: str, args: tuple) -> tuple[bool, str]:
        caps = provider.capabilities()
        if capability == "quote" and not caps.supports_quotes:
            return False, "quotes unsupported"
        if capability == "corporate_actions" and not caps.supports_corporate_actions:
            return False, "corporate actions unsupported"
        if capability == "candles":
            timeframe = args[1] if len(args) > 1 else None
            if timeframe is not None and timeframe not in caps.supported_timeframes:
                return False, f"timeframe {getattr(timeframe, 'value', timeframe)} unsupported"
        return True, ""

    async def _execute(
        self,
        capability: str,
        method: str,
        *args: Any,
        require_bars: bool = False,
    ) -> Any:
        errors: list[ProviderError] = []
        chain = self.enabled_chain(capability)

        for provider in chain:
            ok, reason = self._supports(provider, capability, args)
            if not ok:
                errors.append(ProviderError(provider.name, reason, retryable=False))
                continue

            breaker = self.breakers[provider.name]
            allowed, gate_reason = breaker.allow_request()
            if not allowed:
                errors.append(
                    ProviderError(provider.name, f"skipped: {gate_reason}", retryable=False)
                )
                continue

            try:
                result = await getattr(provider, method)(*args)
                if require_bars and capability == "candles" and not result:
                    raise ProviderEmptyError(
                        provider.name,
                        "empty response for a range with expected NYSE sessions "
                        f"({args[2].isoformat()}..{args[3].isoformat()})",
                    )
            except ProviderError as exc:
                breaker.record_failure(str(exc))
                errors.append(exc)
                log.warning("%s.%s failed: %s", provider.name, method, exc)
                continue
            except Exception as exc:  # noqa: BLE001 - never let a provider kill the request
                error = ProviderError(provider.name, f"unexpected: {exc}")
                breaker.record_failure(str(error))
                errors.append(error)
                log.exception("%s.%s raised unexpectedly", provider.name, method)
                continue

            breaker.record_success()
            return result

        raise AllProvidersFailed(capability, errors)

    # --------------------------------------------------------------- methods
    async def get_candles(
        self,
        symbol: str,
        timeframe: Timeframe,
        start,
        end,
        *,
        require_bars: bool = False,
    ) -> list[Candle]:
        """Fetch bars. ``require_bars`` turns an empty answer into a provider failure,
        so it counts against the breaker and triggers fallback instead of being
        mistaken for a closed market."""
        return await self._execute(
            "candles",
            "get_candles",
            symbol,
            timeframe,
            start,
            end,
            require_bars=require_bars,
        )

    async def get_quote(self, symbol: str) -> Quote:
        return await self._execute("quote", "get_quote", symbol)

    async def get_quotes(self, symbols: list[str]) -> dict[str, Quote]:
        """Best-effort batch snapshots from the first provider that supports them.

        Providers without a batch implementation are skipped; the quote service
        falls back to per-symbol requests for anything still missing.
        """
        for provider in self.enabled_chain("quote"):
            if not hasattr(provider, "get_quotes"):
                continue
            breaker = self.breakers[provider.name]
            allowed, _reason = breaker.allow_request()
            if not allowed:
                continue
            try:
                result = await provider.get_quotes(symbols)  # type: ignore[attr-defined]
            except ProviderError as exc:
                breaker.record_failure(str(exc))
                log.warning("%s.get_quotes failed: %s", provider.name, exc)
                continue
            except Exception as exc:  # noqa: BLE001 - never let a provider kill the request
                error = ProviderError(provider.name, f"unexpected: {exc}")
                breaker.record_failure(str(error))
                log.exception("%s.get_quotes raised unexpectedly", provider.name)
                continue
            if result:
                breaker.record_success()
                return result
        return {}

    async def get_corporate_actions(self, symbol: str) -> list[CorporateAction]:
        return await self._execute("corporate_actions", "get_corporate_actions", symbol)

    async def aclose(self) -> None:
        for provider in self.providers.values():
            try:
                await provider.aclose()
            except Exception:  # noqa: BLE001 - best-effort shutdown
                log.exception("failed closing provider %s", provider.name)

    # ---------------------------------------------------------------- health
    def health(self) -> list[dict[str, Any]]:
        rows: list[dict[str, Any]] = []
        for name, provider in self.providers.items():
            snapshot = self.breakers[name].snapshot().as_dict()
            caps = provider.capabilities()
            rows.append(
                {
                    **snapshot,
                    "enabled": provider.enabled,
                    "is_delayed": caps.is_delayed,
                    "adjustment_basis": caps.adjustment_basis.value,
                    "supported_timeframes": [tf.value for tf in caps.supported_timeframes],
                    "capabilities": caps.model_dump(mode="json"),
                }
            )
        return rows


def persist_health_factory(db) -> HealthSink:
    """Adapter wiring breaker transitions into the sqlite provider_health table."""

    def _sink(provider: str, state: str, last_error: str | None) -> None:
        db.upsert_provider_health(provider, state, last_error, updated_at=utc_now())

    return _sink


__all__ = [
    "CircuitBreaker",
    "CircuitState",
    "ProviderRegistry",
    "persist_health_factory",
    "Awaitable",
]
