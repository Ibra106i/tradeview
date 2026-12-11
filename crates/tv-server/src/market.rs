use chrono::{DateTime, Datelike, Duration, NaiveDate, TimeZone, Utc, Weekday};
use chrono_tz::{America::New_York, Tz};
use serde_json::{json, Value};
use tv_core::Market;

use crate::timefmt::iso;

fn zone(market: Market) -> Tz {
    market.timezone().parse().unwrap_or(chrono_tz::UTC)
}

/// Clock for one venue. `now_et` is kept for the existing client and carries
/// the venue's local time; `now_local` names that honestly. Only the US has a
/// holiday calendar, and the payload says so rather than implying otherwise.
pub fn market_status_for(market: Market, now: DateTime<Utc>) -> Value {
    let tz = zone(market);
    let local = now.with_timezone(&tz);
    let today = local.date_naive();
    let session_today = is_session_for(market, today);
    let bounds = session_today.then(|| session_bounds_for(market, today));
    let open_at = bounds.map(|(open, _)| open);
    let close_at = bounds.map(|(_, close)| close);
    let extended = market.extended();
    let pre_open = session_today
        .then(|| extended.and_then(|((pre_h, pre_m), _)| at_local(market, today, pre_h, pre_m)))
        .flatten();
    let post_close = session_today
        .then(|| extended.and_then(|(_, (post_h, post_m))| at_local(market, today, post_h, post_m)))
        .flatten();

    let status = match (open_at, close_at) {
        (Some(open), Some(_)) if now < open => {
            if pre_open.is_some_and(|pre| now >= pre) {
                "pre"
            } else {
                "closed"
            }
        }
        (Some(open), Some(close)) if now >= open && now < close => "open",
        (Some(_), Some(_)) if post_close.is_some_and(|post| now < post) => "post",
        _ => "closed",
    };

    let label = match status {
        "pre" => "Pre-market",
        "open" => "Market open",
        "post" => "After hours",
        _ => "Market closed",
    };

    let next_event = match status {
        "open" => close_at.map(|at| json!({"type":"close","at":iso(at.fixed_offset()),"label":"Closes"})),
        "pre" => open_at.map(|at| json!({"type":"open","at":iso(at.fixed_offset()),"label":"Opens"})),
        _ if open_at.is_some_and(|open| now < open) => {
            open_at.map(|at| json!({"type":"open","at":iso(at.fixed_offset()),"label":"Opens"}))
        }
        _ => next_session_for(market, today)
            .map(|day| session_bounds_for(market, day).0)
            .map(|at| json!({"type":"open","at":iso(at.fixed_offset()),"label":"Opens"})),
    };

    json!({
        "status": status,
        "label": label,
        "is_open": status == "open",
        "is_trading_day": session_today,
        "session_date": today.to_string(),
        "now": iso(now.fixed_offset()),
        "now_et": iso(local.fixed_offset()),
        "now_local": iso(local.fixed_offset()),
        "timezone": market.timezone(),
        "market": market.code(),
        "market_label": market.label(),
        "currency": market.currency_hint(),
        "holiday_calendar": market.has_holiday_calendar(),
        "open": open_at.map(|at| iso(at.fixed_offset())),
        "close": close_at.map(|at| iso(at.fixed_offset())),
        "pre_open": pre_open.map(|at| iso(at.fixed_offset())),
        "post_close": post_close.map(|at| iso(at.fixed_offset())),
        "previous_close_session": previous_session_for(market, today).map(|day| day.to_string()),
        "next_event": next_event,
    })
}

pub fn is_session_for(market: Market, day: NaiveDate) -> bool {
    if matches!(day.weekday(), Weekday::Sat | Weekday::Sun) {
        return false;
    }
    if market.has_holiday_calendar() {
        !is_holiday(day) && !is_adhoc_closure(day)
    } else {
        // Weekends only: no holiday table for these venues yet.
        true
    }
}

pub fn session_bounds_for(market: Market, day: NaiveDate) -> (DateTime<Utc>, DateTime<Utc>) {
    let ((open_hour, open_minute), (close_hour, close_minute)) = market.session();
    if market.has_holiday_calendar() {
        let close_hour = if is_early_close(day) { 13 } else { 16 };
        return (
            at_et(day, 9, 30).expect("NYSE open is never in a DST gap"),
            at_et(day, close_hour, 0).expect("NYSE close is never in a DST gap"),
        );
    }
    (
        at_local(market, day, open_hour, open_minute)
            .expect("venue open is not in a DST gap"),
        at_local(market, day, close_hour, close_minute)
            .expect("venue close is not in a DST gap"),
    )
}

pub fn previous_session_for(market: Market, day: NaiveDate) -> Option<NaiveDate> {
    (1..=10)
        .map(|offset| day - Duration::days(offset))
        .find(|candidate| is_session_for(market, *candidate))
}

pub fn next_session_for(market: Market, day: NaiveDate) -> Option<NaiveDate> {
    (1..=15)
        .map(|offset| day + Duration::days(offset))
        .find(|candidate| is_session_for(market, *candidate))
}

/// Closed session windows for one venue inside `[start, end]`, clipped. The
/// window is walked in the venue's own local days so an evening UTC stamp does
/// not land on the wrong trading date.
pub fn closed_sessions_for(
    market: Market,
    start: DateTime<Utc>,
    end: DateTime<Utc>,
) -> Vec<(DateTime<Utc>, DateTime<Utc>)> {
    if end <= start {
        return Vec::new();
    }
    let tz = zone(market);
    let now = Utc::now();
    let mut day = start.with_timezone(&tz).date_naive();
    let last = end.with_timezone(&tz).date_naive();
    let mut out = Vec::new();
    while day <= last {
        if is_session_for(market, day) {
            let (open, close) = session_bounds_for(market, day);
            // Test the real close, not the clipped one: a request that ends
            // inside the session would otherwise look like a closed session.
            if close <= now {
                let lo = open.max(start);
                let hi = close.min(end);
                if hi > lo {
                    out.push((lo, hi));
                }
            }
        }
        day += Duration::days(1);
    }
    out
}

/// The venue-local calendar day a UTC instant belongs to.
///
/// Daily bars are stored at local midnight so the timestamp names the trading
/// day, but that instant is the previous UTC date everywhere east of Greenwich.
/// Comparing raw UTC dates would therefore mis-date every Asian session.
pub fn local_date(market: Market, at: DateTime<Utc>) -> NaiveDate {
    at.with_timezone(&zone(market)).date_naive()
}

/// Whether a stored bar belongs to the requested window.
///
/// A daily bar is stamped at local midnight, which can be hours before a
/// mid-session `start`, so daily windows compare venue days instead of instants.
pub fn bar_in_window(
    market: Market,
    timeframe: tv_core::Timeframe,
    at: DateTime<Utc>,
    start: DateTime<Utc>,
    end: DateTime<Utc>,
) -> bool {
    if timeframe == tv_core::Timeframe::D1 {
        let day = local_date(market, at);
        day >= local_date(market, start) && day <= local_date(market, end)
    } else {
        at >= start && at <= end
    }
}

/// Canonical daily-bar stamp: local midnight of the venue day containing `at`.
pub fn local_midnight(market: Market, at: DateTime<Utc>) -> DateTime<Utc> {
    let tz = zone(market);
    let day = at.with_timezone(&tz).date_naive();
    tz.with_ymd_and_hms(day.year(), day.month(), day.day(), 0, 0, 0)
        .earliest()
        .map(|value| value.with_timezone(&Utc))
        .unwrap_or(at)
}

fn at_et(day: NaiveDate, hour: u32, minute: u32) -> Option<DateTime<Utc>> {
    New_York
        .with_ymd_and_hms(day.year(), day.month(), day.day(), hour, minute, 0)
        .single()
        .map(|value| value.with_timezone(&Utc))
}

fn at_local(market: Market, day: NaiveDate, hour: u32, minute: u32) -> Option<DateTime<Utc>> {
    zone(market)
        .with_ymd_and_hms(day.year(), day.month(), day.day(), hour, minute, 0)
        .single()
        .map(|value| value.with_timezone(&Utc))
}

fn is_early_close(day: NaiveDate) -> bool {
    let thanksgiving = nth_weekday(day.year(), 11, Weekday::Thu, 4);
    let black_friday = thanksgiving + Duration::days(1);
    if day == black_friday {
        return true;
    }
    if day.month() == 12
        && day.day() == 24
        && matches!(
            day.weekday(),
            Weekday::Mon | Weekday::Tue | Weekday::Wed | Weekday::Thu | Weekday::Fri
        )
    {
        return true;
    }
    if day.month() == 7
        && day.day() == 3
        && matches!(
            day.weekday(),
            Weekday::Mon | Weekday::Tue | Weekday::Wed | Weekday::Thu
        )
    {
        return true;
    }
    false
}

fn is_holiday(day: NaiveDate) -> bool {
    let year = day.year();
    let holidays = [
        observed(NaiveDate::from_ymd_opt(year, 1, 1).unwrap()),
        nth_weekday(year, 1, Weekday::Mon, 3), // MLK
        nth_weekday(year, 2, Weekday::Mon, 3), // Presidents
        easter(year) - Duration::days(2),      // Good Friday
        last_weekday(year, 5, Weekday::Mon),   // Memorial
        observed(NaiveDate::from_ymd_opt(year, 6, 19).unwrap()), // Juneteenth
        observed(NaiveDate::from_ymd_opt(year, 7, 4).unwrap()),
        nth_weekday(year, 9, Weekday::Mon, 1),  // Labor
        nth_weekday(year, 11, Weekday::Thu, 4), // Thanksgiving
        observed(NaiveDate::from_ymd_opt(year, 12, 25).unwrap()),
    ];
    holidays.contains(&day)
}

/// Unscheduled full-day closures since 2006. exchange_calendars carries the
/// same table; these are the ones inside our 20-year daily lookback.
fn is_adhoc_closure(day: NaiveDate) -> bool {
    const CLOSURES: [(i32, u32, u32); 5] = [
        (2007, 1, 2),   // Gerald Ford national day of mourning
        (2012, 10, 29), // Hurricane Sandy
        (2012, 10, 30),
        (2018, 12, 5), // George H. W. Bush national day of mourning
        (2025, 1, 9),  // Jimmy Carter national day of mourning
    ];
    CLOSURES.contains(&(day.year(), day.month(), day.day()))
}

/// Saturday holidays move to Friday, Sunday holidays to Monday.
fn observed(day: NaiveDate) -> NaiveDate {
    match day.weekday() {
        Weekday::Sat => day - Duration::days(1),
        Weekday::Sun => day + Duration::days(1),
        _ => day,
    }
}

fn nth_weekday(year: i32, month: u32, weekday: Weekday, nth: u32) -> NaiveDate {
    let first = NaiveDate::from_ymd_opt(year, month, 1).unwrap();
    let offset = (weekday.num_days_from_monday() + 7 - first.weekday().num_days_from_monday()) % 7;
    first + Duration::days(offset as i64 + (nth as i64 - 1) * 7)
}

fn last_weekday(year: i32, month: u32, weekday: Weekday) -> NaiveDate {
    let next_month = if month == 12 {
        NaiveDate::from_ymd_opt(year + 1, 1, 1).unwrap()
    } else {
        NaiveDate::from_ymd_opt(year, month + 1, 1).unwrap()
    };
    let mut day = next_month - Duration::days(1);
    while day.weekday() != weekday {
        day -= Duration::days(1);
    }
    day
}

/// Anonymous Gregorian computus.
fn easter(year: i32) -> NaiveDate {
    let a = year % 19;
    let b = year / 100;
    let c = year % 100;
    let d = b / 4;
    let e = b % 4;
    let f = (b + 8) / 25;
    let g = (b - f + 1) / 3;
    let h = (19 * a + b - d - g + 15) % 30;
    let i = c / 4;
    let k = c % 4;
    let l = (32 + 2 * e + 2 * i - h - k) % 7;
    let m = (a + 11 * h + 22 * l) / 451;
    let month = (h + l - 7 * m + 114) / 31;
    let day = (h + l - 7 * m + 114) % 31 + 1;
    NaiveDate::from_ymd_opt(year, month as u32, day as u32).unwrap()
}

#[cfg(test)]
mod tests {
    use super::*;
    use chrono::Timelike;

    #[test]
    fn knows_weekends_and_holidays() {
        assert!(!is_session_for(Market::Us, NaiveDate::from_ymd_opt(2026, 12, 12).unwrap()));
        assert!(!is_session_for(Market::Us, NaiveDate::from_ymd_opt(2026, 12, 25).unwrap()));
        assert!(!is_session_for(Market::Us, NaiveDate::from_ymd_opt(2026, 4, 3).unwrap())); // Good Friday
        assert!(is_session_for(Market::Us, NaiveDate::from_ymd_opt(2026, 12, 11).unwrap()));
    }

    #[test]
    fn open_is_utc_five_thirty_during_est() {
        let day = NaiveDate::from_ymd_opt(2026, 12, 11).unwrap();
        let (open, close) = session_bounds_for(Market::Us, day);
        assert_eq!(open.hour(), 14); // 09:30 EST = 14:30 UTC
        assert_eq!(close.hour(), 21);
    }

    #[test]
    fn closed_sessions_skip_weekends_and_clip() {
        let start = Utc.with_ymd_and_hms(2026, 11, 2, 0, 0, 0).unwrap();
        let end = Utc.with_ymd_and_hms(2026, 11, 9, 0, 0, 0).unwrap();
        let sessions = closed_sessions_for(Market::Us, start, end);
        assert_eq!(sessions.len(), 5); // Mon 2nd .. Fri 6th; the weekend is skipped
        assert_eq!(sessions[0].0.hour(), 14);
        assert_eq!(sessions[0].1.hour(), 21);
    }

    #[test]
    fn knows_adhoc_closure() {
        assert!(!is_session_for(Market::Us, NaiveDate::from_ymd_opt(2025, 1, 9).unwrap()));
        assert!(!is_session_for(Market::Us, NaiveDate::from_ymd_opt(2012, 10, 29).unwrap()));
    }
}
