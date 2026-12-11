"""Venue metadata derived from a ticker suffix, plus a clock per exchange.

Yahoo encodes the venue in the symbol (``.DE``, ``.L``, ``.HK``, ``.KA``,
``.TW``) and quotes the LSE in pence, so both facts must travel with every
number the UI prints. This mirrors ``crates/tv-core/src/market.rs``.

Only the US has a holiday calendar. The other venues fall back to weekends and
say so in ``holiday_calendar`` instead of pretending a holiday is a session.
"""

from __future__ import annotations

from dataclasses import dataclass
from datetime import date, datetime, time, timedelta, timezone
from zoneinfo import ZoneInfo

from app.services import calendar as us_calendar
from app.services.market_status import market_status as us_market_status


@dataclass(frozen=True)
class MarketInfo:
    code: str
    label: str
    timezone: str
    currency: str
    open: time
    close: time
    extended: tuple[time, time] | None
    holiday_calendar: bool

    @property
    def scale(self) -> float:
        """Multiplier from quoted units to major units (LSE quotes pence)."""
        return 0.01 if self.code == "L" else 1.0

    @property
    def currency_display(self) -> str:
        return "GBP" if self.currency in {"GBp", "GBX"} else self.currency


MARKETS: dict[str, MarketInfo] = {
    "US": MarketInfo("US", "United States", "America/New_York", "USD", time(9, 30), time(16, 0), (time(4, 0), time(20, 0)), True),
    "DE": MarketInfo("DE", "Germany (Xetra)", "Europe/Berlin", "EUR", time(9, 0), time(17, 30), (time(8, 0), time(20, 0)), False),
    "L": MarketInfo("L", "United Kingdom (LSE)", "Europe/London", "GBp", time(8, 0), time(16, 30), (time(7, 0), time(17, 15)), False),
    "HK": MarketInfo("HK", "Hong Kong (HKEX)", "Asia/Hong_Kong", "HKD", time(9, 30), time(16, 0), (time(9, 0), time(16, 30)), False),
    "KA": MarketInfo("KA", "Pakistan (PSX)", "Asia/Karachi", "PKR", time(9, 32), time(15, 30), None, False),
    "TW": MarketInfo("TW", "Taiwan (TWSE)", "Asia/Taipei", "TWD", time(9, 0), time(13, 30), None, False),
}

_SUFFIXES = ((".DE", "DE"), (".L", "L"), (".HK", "HK"), (".KA", "KA"), (".TW", "TW"))

_INDEX_MARKETS = {
    "^GDAXI": "DE",
    "^MDAXI": "DE",
    "^TECDAX": "DE",
    "^FTSE": "L",
    "^HSI": "HK",
    "^HSCE": "HK",
    "^TWII": "TW",
    "^GSPC": "US",
    "^IXIC": "US",
    "^DJI": "US",
}

_ALIASES = {
    "XETRA": "DE",
    "FRA": "DE",
    "GER": "DE",
    "LSE": "L",
    "LON": "L",
    "UK": "L",
    "HKEX": "HK",
    "HKG": "HK",
    "PSX": "KA",
    "KSE": "KA",
    "KHI": "KA",
    "TWSE": "TW",
    "TAI": "TW",
    "NYSE": "US",
    "NASDAQ": "US",
}


def market_for_symbol(symbol: str) -> MarketInfo:
    upper = (symbol or "").strip().upper()
    if upper in _INDEX_MARKETS:
        return MARKETS[_INDEX_MARKETS[upper]]
    for suffix, code in _SUFFIXES:
        if upper.endswith(suffix) and len(upper) > len(suffix):
            return MARKETS[code]
    return MARKETS["US"]


def venue_for_symbol(symbol: str) -> MarketInfo | None:
    """Venue for a ticker, or None when its suffix is a market we do not serve.

    ``market_for_symbol`` treats anything without a known suffix as US, which is
    right for quotes (a bare ticker is American) but wrong for search: Yahoo
    returns Toronto, Amsterdam and Stuttgart listings whose prices this app
    cannot chart. Dot-suffixed US share classes (``BRK.B``) stay US.
    """
    upper = (symbol or "").strip().upper()
    if not upper:
        return None
    if upper in _INDEX_MARKETS:
        return MARKETS[_INDEX_MARKETS[upper]]
    for suffix, code in _SUFFIXES:
        if upper.endswith(suffix) and len(upper) > len(suffix):
            return MARKETS[code]
    if "." in upper:
        # US share classes are single letters A/B/C (BRK.B, BF.B). Every other
        # dot suffix belongs to a venue this app does not serve (.TO, .AS, .F).
        tail = upper.rsplit(".", 1)[1]
        if len(tail) != 1 or tail not in {"A", "B", "C"}:
            return None
    return MARKETS["US"]


def market_for_code(code: str | None) -> MarketInfo | None:
    if not code:
        return MARKETS["US"]
    upper = code.strip().upper()
    if upper in MARKETS:
        return MARKETS[upper]
    return MARKETS.get(_ALIASES.get(upper, ""))


def market_status_for(info: MarketInfo, now: datetime | None = None) -> dict:
    if info.code == "US":
        # Keep the NYSE calendar (holidays, early closes) as the single source.
        payload = us_market_status(now)
        payload.update(
            now_local=payload["now_et"],
            market=info.code,
            market_label=info.label,
            currency=info.currency,
            holiday_calendar=True,
        )
        return payload

    moment = _utc(now)
    tz = ZoneInfo(info.timezone)
    local = moment.astimezone(tz)
    today = local.date()
    session_today = today.weekday() < 5

    open_at = _at(today, info.open, tz) if session_today else None
    close_at = _at(today, info.close, tz) if session_today else None
    pre_open = _at(today, info.extended[0], tz) if session_today and info.extended else None
    post_close = _at(today, info.extended[1], tz) if session_today and info.extended else None

    status = "closed"
    if open_at and close_at:
        if moment < open_at:
            status = "pre" if pre_open and moment >= pre_open else "closed"
        elif moment < close_at:
            status = "open"
        elif post_close and moment < post_close:
            status = "post"

    next_event = _next_event(moment, today, open_at, close_at, status, info, tz)

    return {
        "status": status,
        "label": {
            "pre": "Pre-market",
            "open": "Market open",
            "post": "After hours",
            "closed": "Market closed",
        }[status],
        "is_open": status == "open",
        "is_trading_day": session_today,
        "session_date": today.isoformat(),
        "now": moment.isoformat(),
        "now_et": local.isoformat(),
        "now_local": local.isoformat(),
        "timezone": info.timezone,
        "market": info.code,
        "market_label": info.label,
        "currency": info.currency,
        "holiday_calendar": False,
        "open": open_at.isoformat() if open_at else None,
        "close": close_at.isoformat() if close_at else None,
        "pre_open": pre_open.isoformat() if pre_open else None,
        "post_close": post_close.isoformat() if post_close else None,
        "previous_close_session": _previous_session(today).isoformat(),
        "next_event": next_event,
    }


def _next_event(
    moment: datetime,
    today: date,
    open_at: datetime | None,
    close_at: datetime | None,
    status: str,
    info: MarketInfo,
    tz: ZoneInfo,
) -> dict | None:
    if status == "open" and close_at is not None:
        return {"type": "close", "at": close_at.isoformat(), "label": "Closes"}
    if status == "pre" and open_at is not None:
        return {"type": "open", "at": open_at.isoformat(), "label": "Opens"}
    if open_at is not None and moment < open_at:
        return {"type": "open", "at": open_at.isoformat(), "label": "Opens"}
    for offset in range(1, 16):
        day = today + timedelta(days=offset)
        if day.weekday() >= 5:
            continue
        candidate = _at(day, info.open, tz)
        if candidate > moment:
            return {"type": "open", "at": candidate.isoformat(), "label": "Opens"}
    return None


def _previous_session(today: date) -> date:
    day = today - timedelta(days=1)
    while day.weekday() >= 5:
        day -= timedelta(days=1)
    return day


def _at(day: date, clock: time, tz: ZoneInfo) -> datetime:
    return datetime.combine(day, clock, tzinfo=tz).astimezone(timezone.utc)


def is_session(info: MarketInfo, day: date) -> bool:
    """Weekdays only outside the US, where a holiday table is not available."""
    if day.weekday() >= 5:
        return False
    if info.holiday_calendar:
        return us_calendar.is_session(day)
    return True


def session_bounds(info: MarketInfo, day: date) -> tuple[datetime, datetime]:
    """UTC open/close for one venue session, including US early closes."""
    if info.holiday_calendar:
        return us_calendar.session_bounds(day)
    tz = ZoneInfo(info.timezone)
    return _at(day, info.open, tz), _at(day, info.close, tz)


def closed_sessions(
    info: MarketInfo,
    start: datetime,
    end: datetime,
    now: datetime | None = None,
) -> list[tuple[datetime, datetime]]:
    """Session windows inside [start, end] that have already closed at ``now``."""
    start = _utc(start)
    end = _utc(end)
    if end <= start:
        return []
    moment = _utc(now)
    tz = ZoneInfo(info.timezone)
    day = start.astimezone(tz).date()
    last = end.astimezone(tz).date()
    out: list[tuple[datetime, datetime]] = []
    while day <= last:
        if is_session(info, day):
            open_at, close_at = session_bounds(info, day)
            # Test the real close, not the clipped one: a request that ends
            # inside the session would otherwise look like a closed session.
            if close_at <= moment:
                lo, hi = max(open_at, start), min(close_at, end)
                if hi > lo:
                    out.append((lo, hi))
        day += timedelta(days=1)
    return out


def local_date(info: MarketInfo, at: datetime) -> date:
    """The venue-local calendar day a UTC instant belongs to."""
    return _utc(at).astimezone(ZoneInfo(info.timezone)).date()


def local_midnight(info: MarketInfo, at: datetime) -> datetime:
    """Canonical daily-bar stamp: local midnight of the venue day."""
    tz = ZoneInfo(info.timezone)
    day = local_date(info, at)
    return datetime.combine(day, time(0, 0), tzinfo=tz).astimezone(timezone.utc)


def daily_stamp(info: MarketInfo, at: datetime) -> datetime:
    """Normalize a daily-bar timestamp, accepting date-only values.

    yfinance hands back a tz-aware index for most venues but a bare date for
    some US frames. A bare date already names the trading day, so interpreting
    it as UTC midnight would shift the bar a day west.
    """
    if at.tzinfo is None:
        tz = ZoneInfo(info.timezone)
        return datetime.combine(at.date(), time(0, 0), tzinfo=tz).astimezone(timezone.utc)
    return local_midnight(info, at)


def _utc(value: datetime | None) -> datetime:
    if value is None:
        return datetime.now(timezone.utc)
    if value.tzinfo is None:
        return value.replace(tzinfo=timezone.utc)
    return value.astimezone(timezone.utc)


__all__ = [
    "MARKETS",
    "MarketInfo",
    "closed_sessions",
    "daily_stamp",
    "is_session",
    "local_date",
    "local_midnight",
    "market_for_code",
    "market_for_symbol",
    "market_status_for",
    "session_bounds",
    "venue_for_symbol",
]
