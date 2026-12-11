"""NYSE trading calendar.

Expected sessions are what separate "the provider has nothing because the market
was closed" from "the provider returned nothing and that is a failure". Everything
here is offline: ``exchange_calendars`` ships the holiday rules.

Only XNYS is used. The backend has no notion of other venues.
"""

from __future__ import annotations

from datetime import date, datetime, time, timezone

import pandas as pd
from exchange_calendars import get_calendar
from exchange_calendars.exchange_calendar_xnys import XNYSExchangeCalendar

CALENDAR_NAME = "XNYS"

# Built lazily: constructing the calendar parses holiday tables and is not free.
_calendar: XNYSExchangeCalendar | None = None


def _cal() -> XNYSExchangeCalendar:
    global _calendar
    if _calendar is None:
        _calendar = get_calendar(CALENDAR_NAME)
    return _calendar


def sessions(start: datetime, end: datetime) -> list[date]:
    """NYSE sessions whose date falls inside [start, end] (UTC, inclusive)."""
    start = _utc(start)
    end = _utc(end)
    if end < start:
        return []
    index = _cal().sessions_in_range(start.date(), end.date())
    return [stamp.date() for stamp in index]


def session_bounds(day: date) -> tuple[datetime, datetime]:
    """UTC open/close for one session."""
    calendar = _cal()
    stamp = pd.Timestamp(day)
    if not calendar.is_session(stamp):
        raise ValueError(f"{day} is not an NYSE session")
    return (
        calendar.session_open(stamp).to_pydatetime().astimezone(timezone.utc),
        calendar.session_close(stamp).to_pydatetime().astimezone(timezone.utc),
    )


def session_windows(start: datetime, end: datetime) -> list[tuple[datetime, datetime]]:
    """Session [open, close] windows intersecting [start, end]."""
    start = _utc(start)
    end = _utc(end)
    windows: list[tuple[datetime, datetime]] = []
    for day in sessions(start, end):
        open_at, close_at = session_bounds(day)
        if close_at <= start or open_at > end:
            continue
        windows.append((max(open_at, start), min(close_at, end)))
    return windows


def has_expected_session(start: datetime, end: datetime) -> bool:
    """True when the window contains NYSE trading time at all."""
    return bool(session_windows(start, end))


def closed_sessions(
    start: datetime, end: datetime, now: datetime | None = None
) -> list[tuple[datetime, datetime]]:
    """Session windows inside [start, end] that have already closed at ``now``.

    Only a closed session can be *required* to have a bar. An in-progress session
    (or one in the future) may legitimately have nothing yet, so treating it as
    expected would turn a normal pre-open request into a provider failure.
    """
    moment = _utc(now or datetime.now(timezone.utc))
    return [
        window for window in session_windows(start, end) if window[1] <= moment
    ]


def has_closed_session(
    start: datetime, end: datetime, now: datetime | None = None
) -> bool:
    """True when a bar should already exist for some session in the window."""
    return bool(closed_sessions(start, end, now))


def is_session(day: date) -> bool:
    return bool(_cal().is_session(pd.Timestamp(day)))


def session_start_of(stamp: datetime) -> date:
    """Session date a UTC timestamp belongs to (pre-open stamps map to that day)."""
    return _utc(stamp).date()


def _utc(value: datetime) -> datetime:
    if value.tzinfo is None:
        return value.replace(tzinfo=timezone.utc)
    return value.astimezone(timezone.utc)


__all__ = [
    "CALENDAR_NAME",
    "closed_sessions",
    "has_closed_session",
    "has_expected_session",
    "is_session",
    "session_bounds",
    "session_start_of",
    "session_windows",
    "sessions",
]
