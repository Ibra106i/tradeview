"""Pydantic models shared by providers, storage and the API.

Conventions:
* Every datetime is timezone-aware and stored/served in UTC.
* Candles are RAW (unadjusted). Adjustment happens at read time.
"""

from __future__ import annotations

import re
from datetime import datetime, timedelta, timezone
from enum import Enum
from typing import Literal

from pydantic import BaseModel, ConfigDict, Field, computed_field, field_validator

SYMBOL_PATTERN = r"^[A-Z0-9.\-^]{1,12}$"
_SYMBOL_RE = re.compile(SYMBOL_PATTERN)


def utc_now() -> datetime:
    return datetime.now(timezone.utc)


def to_utc(value: datetime) -> datetime:
    """Normalize any datetime to aware UTC. Naive input is assumed UTC."""
    if value.tzinfo is None:
        return value.replace(tzinfo=timezone.utc)
    return value.astimezone(timezone.utc)


class AdjustmentBasis(str, Enum):
    """What unit a provider's prices/volumes/dividends are already expressed in.

    RAW            -- as traded on the day; splits and dividends still need applying.
    SPLIT_ADJUSTED -- the provider already divided history for splits, so applying a
                      split again would double-count it (Yahoo/yfinance does this).
    """

    RAW = "RAW"
    SPLIT_ADJUSTED = "SPLIT_ADJUSTED"


def validate_symbol(value: str) -> str:
    symbol = (value or "").strip().upper()
    if not _SYMBOL_RE.match(symbol):
        raise ValueError(
            f"invalid symbol {value!r}: must match {SYMBOL_PATTERN} "
            "(1-12 chars of A-Z, 0-9, '.', '-')"
        )
    return symbol


class Timeframe(str, Enum):
    """Supported bar sizes, plus their conversion helpers."""

    M1 = "1m"
    M5 = "5m"
    M15 = "15m"
    M30 = "30m"
    H1 = "1h"
    D1 = "1d"

    @property
    def duration(self) -> timedelta:
        return _DURATIONS[self]

    @property
    def is_intraday(self) -> bool:
        return self is not Timeframe.D1

    @property
    def yfinance_interval(self) -> str:
        return _YF_INTERVALS[self]

    @property
    def alpaca_timeframe(self) -> str:
        return _ALPACA_TIMEFRAMES[self]

    @property
    def default_span_days(self) -> int:
        """Default lookback when the caller omits start/end."""
        return _DEFAULT_SPAN_DAYS[self]

    @property
    def interior_gap_min(self) -> timedelta:
        """Two consecutive cached bars further apart than this indicate a hole.

        The threshold is chosen above ordinary non-trading gaps (overnight,
        weekend, holiday) so that an idempotent second call never re-fetches.
        """
        return _GAP_MIN[self]

    @property
    def interior_gap_max(self) -> timedelta | None:
        """Holes larger than this are treated as non-trading periods, not gaps."""
        return _GAP_MAX[self]


_DURATIONS: dict[Timeframe, timedelta] = {
    Timeframe.M1: timedelta(minutes=1),
    Timeframe.M5: timedelta(minutes=5),
    Timeframe.M15: timedelta(minutes=15),
    Timeframe.M30: timedelta(minutes=30),
    Timeframe.H1: timedelta(hours=1),
    Timeframe.D1: timedelta(days=1),
}

_YF_INTERVALS: dict[Timeframe, str] = {
    Timeframe.M1: "1m",
    Timeframe.M5: "5m",
    Timeframe.M15: "15m",
    Timeframe.M30: "30m",
    Timeframe.H1: "1h",
    Timeframe.D1: "1d",
}

_ALPACA_TIMEFRAMES: dict[Timeframe, str] = {
    Timeframe.M1: "1Min",
    Timeframe.M5: "5Min",
    Timeframe.M15: "15Min",
    Timeframe.M30: "30Min",
    Timeframe.H1: "1Hour",
    Timeframe.D1: "1Day",
}

_DEFAULT_SPAN_DAYS: dict[Timeframe, int] = {
    Timeframe.M1: 5,
    Timeframe.M5: 20,
    Timeframe.M15: 40,
    Timeframe.M30: 60,
    Timeframe.H1: 60,
    Timeframe.D1: 365 * 2,
}

# (min, max) gap windows per timeframe; see Timeframe.interior_gap_min docstring.
_GAP_MIN: dict[Timeframe, timedelta] = {
    Timeframe.M1: timedelta(minutes=2),
    Timeframe.M5: timedelta(minutes=11),
    Timeframe.M15: timedelta(minutes=31),
    Timeframe.M30: timedelta(minutes=31),
    Timeframe.H1: timedelta(hours=2),
    # > 4 calendar days keeps Friday->Monday (3d) and Fri->Tue holiday bridges
    # out of the gap set; longer outages are still detected.
    Timeframe.D1: timedelta(days=4),
}

_GAP_MAX: dict[Timeframe, timedelta | None] = {
    Timeframe.M1: timedelta(minutes=20),
    Timeframe.M5: timedelta(minutes=60),
    Timeframe.M15: timedelta(hours=2),
    Timeframe.M30: timedelta(hours=3),
    Timeframe.H1: timedelta(hours=4),
    Timeframe.D1: None,
}


class Symbol(BaseModel):
    model_config = ConfigDict(str_strip_whitespace=True)

    symbol: str = Field(pattern=SYMBOL_PATTERN)

    @field_validator("symbol", mode="before")
    @classmethod
    def _normalize(cls, value: object) -> object:
        return validate_symbol(str(value)) if value is not None else value


class _ProviderTagged(BaseModel):
    """Provenance every provider-returned object must carry."""

    provider: str
    fetched_at: datetime = Field(default_factory=utc_now)
    is_delayed: bool = False
    adjustment_basis: AdjustmentBasis = AdjustmentBasis.RAW

    @field_validator("fetched_at")
    @classmethod
    def _aware(cls, value: datetime) -> datetime:
        return to_utc(value)


class Candle(_ProviderTagged):
    symbol: str
    ts: datetime
    open: float
    high: float
    low: float
    close: float
    volume: float = 0.0

    @field_validator("symbol")
    @classmethod
    def _symbol(cls, value: str) -> str:
        return validate_symbol(value)

    @field_validator("ts")
    @classmethod
    def _ts(cls, value: datetime) -> datetime:
        return to_utc(value)


class Quote(_ProviderTagged):
    symbol: str
    price: float
    ts: datetime
    open: float | None = None
    high: float | None = None
    low: float | None = None
    previous_close: float | None = None
    volume: float | None = None
    stale: bool = False
    currency: str | None = None
    market: str | None = None

    @field_validator("symbol")
    @classmethod
    def _symbol(cls, value: str) -> str:
        return validate_symbol(value)

    @field_validator("ts")
    @classmethod
    def _ts(cls, value: datetime) -> datetime:
        return to_utc(value)

    @computed_field  # type: ignore[prop-decorator]
    @property
    def change(self) -> float | None:
        """Absolute move versus the previous close, when known."""
        if self.previous_close is None:
            return None
        return round(self.price - self.previous_close, 6)

    @computed_field  # type: ignore[prop-decorator]
    @property
    def change_percent(self) -> float | None:
        """Percent move versus the previous close, when known."""
        if not self.previous_close:
            return None
        return round((self.price - self.previous_close) / self.previous_close * 100.0, 6)


class CorporateAction(_ProviderTagged):
    symbol: str
    ts: datetime
    action_type: Literal["split", "dividend"]
    ratio: float | None = Field(
        default=None, description="Split ratio: new shares per old share (2.0 == 2-for-1)."
    )
    cash_amount: float | None = Field(default=None, description="Dividend cash per share.")

    @field_validator("symbol")
    @classmethod
    def _symbol(cls, value: str) -> str:
        return validate_symbol(value)

    @field_validator("ts")
    @classmethod
    def _ts(cls, value: datetime) -> datetime:
        return to_utc(value)


class ProviderCapabilities(BaseModel):
    name: str
    supported_timeframes: list[Timeframe]
    max_lookback_days: dict[str, int] = Field(default_factory=dict)
    # Hard floor for any request (Alpaca: history starts 2016-01-01).
    history_start: datetime | None = None
    adjustment_basis: AdjustmentBasis = AdjustmentBasis.RAW
    is_delayed: bool = True
    supports_quotes: bool = True
    supports_corporate_actions: bool = True
    notes: str = ""
