"""US market clock for the terminal header.

Regular session comes from the NYSE calendar (holidays, early closes). Pre-market
and after-hours are fixed 04:00-09:30 and 16:00-20:00 ET; that is an informational
convenience, not a claim that every symbol trades in those windows.
"""

from __future__ import annotations

from datetime import date, datetime, time, timedelta, timezone
from zoneinfo import ZoneInfo

from app.services import calendar as nyse

ET = ZoneInfo("America/New_York")
PRE_OPEN = time(4, 0)
POST_CLOSE = time(20, 0)


def market_status(now: datetime | None = None) -> dict:
    moment = _utc(now)
    now_et = moment.astimezone(ET)
    today = now_et.date()

    session_today = nyse.is_session(today)
    open_at = close_at = None
    if session_today:
        open_at, close_at = nyse.session_bounds(today)

    status = "closed"
    if session_today and open_at and close_at:
        if moment < open_at:
            status = "pre" if now_et.time() >= PRE_OPEN else "closed"
        elif moment < close_at:
            status = "open"
        elif now_et.time() < POST_CLOSE:
            status = "post"

    next_event = _next_event(moment, today, open_at, close_at, status)
    previous_close = _previous_session_close(today)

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
        "now_et": now_et.isoformat(),
        "timezone": "America/New_York",
        "open": open_at.isoformat() if open_at else None,
        "close": close_at.isoformat() if close_at else None,
        "pre_open": _at(today, PRE_OPEN).isoformat() if session_today else None,
        "post_close": _at(today, POST_CLOSE).isoformat() if session_today else None,
        "previous_close_session": previous_close.isoformat() if previous_close else None,
        "next_event": next_event,
    }


def _next_event(
    moment: datetime,
    today: date,
    open_at: datetime | None,
    close_at: datetime | None,
    status: str,
) -> dict | None:
    if status == "open" and close_at is not None:
        return {"type": "close", "at": close_at.isoformat(), "label": "Closes"}
    if status == "pre" and open_at is not None:
        return {"type": "open", "at": open_at.isoformat(), "label": "Opens"}
    if open_at is not None and moment < open_at:
        return {"type": "open", "at": open_at.isoformat(), "label": "Opens"}
    for offset in range(0, 16):
        day = today + timedelta(days=offset)
        if not nyse.is_session(day):
            continue
        next_open, _next_close = nyse.session_bounds(day)
        if next_open <= moment:
            continue
        return {"type": "open", "at": next_open.isoformat(), "label": "Opens"}
    return None


def _previous_session_close(today: date) -> date | None:
    for offset in range(1, 16):
        day = today - timedelta(days=offset)
        if nyse.is_session(day):
            return day
    return None


def _at(day: date, clock: time) -> datetime:
    return datetime.combine(day, clock, tzinfo=ET).astimezone(timezone.utc)


def _utc(value: datetime | None) -> datetime:
    if value is None:
        return datetime.now(timezone.utc)
    if value.tzinfo is None:
        return value.replace(tzinfo=timezone.utc)
    return value.astimezone(timezone.utc)


__all__ = ["market_status", "ET"]
