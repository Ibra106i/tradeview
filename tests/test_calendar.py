"""NYSE calendar helpers (offline)."""

from __future__ import annotations

from datetime import date, datetime, timedelta, timezone

import pytest

from app.services import calendar as nyse


def _utc(*args) -> datetime:
    return datetime(*args, tzinfo=timezone.utc)


def test_weekend_has_no_sessions():
    assert nyse.sessions(_utc(2024, 6, 8), _utc(2024, 6, 9)) == []
    assert nyse.has_expected_session(_utc(2024, 6, 8), _utc(2024, 6, 9)) is False


def test_independence_day_is_not_a_session():
    assert nyse.sessions(_utc(2024, 7, 4), _utc(2024, 7, 4)) == []
    assert nyse.is_session(date(2024, 7, 4)) is False
    assert nyse.has_expected_session(_utc(2024, 7, 3), _utc(2024, 7, 5)) is True


def test_session_bounds_are_utc_and_cover_a_trading_day():
    start, end = nyse.session_bounds(date(2024, 6, 10))
    assert start == _utc(2024, 6, 10, 13, 30)
    assert end == _utc(2024, 6, 10, 20, 0)


def test_session_windows_are_clipped_to_the_request():
    windows = nyse.session_windows(
        _utc(2024, 6, 10, 15, 0), _utc(2024, 6, 10, 16, 0)
    )
    assert windows == [(_utc(2024, 6, 10, 15, 0), _utc(2024, 6, 10, 16, 0))]


def test_overnight_gap_contains_the_next_session():
    # Friday close to Monday open: the window touches Monday's session.
    assert nyse.has_expected_session(
        _utc(2024, 6, 7, 20, 0), _utc(2024, 6, 10, 14, 0)
    )


def test_sessions_inside_range_are_ordered_and_unique():
    days = nyse.sessions(_utc(2024, 6, 5), _utc(2024, 6, 14))
    assert days == [date(2024, 6, d) for d in (5, 6, 7, 10, 11, 12, 13, 14)]


def test_windows_never_extend_past_the_request():
    windows = nyse.session_windows(_utc(2024, 6, 5), _utc(2024, 6, 6, 23, 0))
    for start, end in windows:
        assert start >= _utc(2024, 6, 5)
        assert end <= _utc(2024, 6, 6, 23, 0)


def test_non_session_bounds_raise():
    with pytest.raises(ValueError):
        nyse.session_bounds(date(2024, 6, 8))


def test_future_sessions_are_projected_but_never_required():
    """The calendar projects future sessions; only closed ones may be expected."""
    future = datetime.now(timezone.utc) + timedelta(days=30)
    windows = nyse.session_windows(future, future + timedelta(days=2))
    assert windows, "the calendar knows future sessions"
    assert nyse.has_closed_session(future, future + timedelta(days=2)) is False


def test_todays_in_progress_session_is_not_required_yet():
    # 10:00 ET (EDT) on a Monday: the session is open but not finished.
    now = datetime(2024, 6, 10, 14, 0, tzinfo=timezone.utc)
    window = (datetime(2024, 6, 10, 5, tzinfo=timezone.utc),
              datetime(2024, 6, 10, 15, 0, tzinfo=timezone.utc))
    assert nyse.has_expected_session(*window) is True
    assert nyse.has_closed_session(*window, now=now) is False


def test_a_closed_session_is_required():
    now = datetime(2024, 6, 10, 21, 0, tzinfo=timezone.utc)  # 17:00 ET, after close
    window = (datetime(2024, 6, 10, 5, tzinfo=timezone.utc),
              datetime(2024, 6, 10, 21, 0, tzinfo=timezone.utc))
    assert nyse.has_closed_session(*window, now=now) is True
