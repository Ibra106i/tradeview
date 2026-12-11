//! Timestamp formatting that matches what the Python service emitted.
//!
//! The JS client (and any saved fixtures) compare these strings, so precision
//! and the UTC suffix matter:
//!
//! * pydantic model fields (`ts`, `fetched_at`, history `start`/`end`) render
//!   as RFC 3339 with `Z`; see [`tv_core::py_dt`].
//! * Hand-built payload strings (`market/status`, `as_of`, `ex_date`, gaps)
//!   render as `datetime.isoformat()`: `+00:00` offset, no fraction when the
//!   microsecond component is zero.

use chrono::{DateTime, FixedOffset};

/// `datetime.isoformat()` shape: `2026-12-11T11:47:49.368539+00:00`.
pub fn iso(dt: DateTime<FixedOffset>) -> String {
    if dt.timestamp_subsec_micros() == 0 {
        dt.format("%Y-%m-%dT%H:%M:%S%:z").to_string()
    } else {
        dt.format("%Y-%m-%dT%H:%M:%S%.6f%:z").to_string()
    }
}

#[cfg(test)]
mod tests {
    use super::*;
    use chrono::{Duration, TimeZone, Utc};

    #[test]
    fn matches_python_isoformat() {
        let at = Utc.with_ymd_and_hms(2026, 12, 11, 11, 47, 49).unwrap()
            + Duration::microseconds(368_539);
        assert_eq!(iso(at.fixed_offset()), "2026-12-11T11:47:49.368539+00:00");

        let whole = Utc.with_ymd_and_hms(2026, 12, 11, 14, 30, 0).unwrap();
        assert_eq!(iso(whole.fixed_offset()), "2026-12-11T14:30:00+00:00");
    }
}
