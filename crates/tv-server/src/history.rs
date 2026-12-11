use std::collections::{BTreeMap, HashMap, HashSet};
use std::sync::{Arc, Mutex};
use std::time::{Duration, Instant};

use chrono::{DateTime, NaiveDate, Utc};
use serde::ser::SerializeSeq;
use serde::{Serialize, Serializer};
use serde_json::Value;
use tokio::sync::Mutex as AsyncMutex;
use tv_core::py_dt::{self, to_string as py_datetime};
use tv_core::{Candle, Symbol, Timeframe};

use crate::adjust::apply_corporate_actions;
use crate::error::ApiError;
use crate::store::CandleStore;
use crate::yahoo::YahooClient;

type Range = (DateTime<Utc>, DateTime<Utc>);

fn serialize_ranges<S: Serializer>(ranges: &[Range], serializer: S) -> Result<S::Ok, S::Error> {
    let mut seq = serializer.serialize_seq(Some(ranges.len()))?;
    for (from, to) in ranges {
        seq.serialize_element(&[py_datetime(from), py_datetime(to)])?;
    }
    seq.end()
}

fn serialize_opt_range<S: Serializer>(
    range: &Option<Range>,
    serializer: S,
) -> Result<S::Ok, S::Error> {
    match range {
        Some((from, to)) => serializer.serialize_some(&[py_datetime(from), py_datetime(to)]),
        None => serializer.serialize_none(),
    }
}

/// Mirror the Python registry's message so clients that surface `detail.message`
/// see the same wording for an empty upstream answer.
fn upstream_failure_message(
    market: tv_core::Market,
    start: DateTime<Utc>,
    end: DateTime<Utc>,
) -> String {
    format!(
        "all providers failed for candles: registry: all providers failed for candles: \
         yfinance: empty response for a range with expected {} sessions \
         ({}..{})",
        market.label(),
        crate::timefmt::iso(start.fixed_offset()),
        crate::timefmt::iso(end.fixed_offset()),
    )
}

#[derive(Debug, Clone, Serialize)]
pub struct HistoryResponse {
    pub symbol: String,
    pub timeframe: Timeframe,
    pub adjusted: bool,
    pub stale: bool,
    pub count: usize,
    pub providers: Vec<String>,
    #[serde(with = "py_dt")]
    pub start: DateTime<Utc>,
    #[serde(with = "py_dt")]
    pub end: DateTime<Utc>,
    pub candles: Vec<Candle>,
    pub coverage_complete: bool,
    #[serde(serialize_with = "serialize_ranges")]
    pub missing_ranges: Vec<(DateTime<Utc>, DateTime<Utc>)>,
    #[serde(serialize_with = "serialize_opt_range")]
    pub out_of_capability: Option<(DateTime<Utc>, DateTime<Utc>)>,
    pub actions_status: String,
    pub actions_applied: Vec<Value>,
}

pub struct HistoryService {
    store: Arc<CandleStore>,
    yahoo: Arc<YahooClient>,
    persist: bool,
    last_fetch: Mutex<HashMap<String, Instant>>,
    locks: Mutex<HashMap<String, Arc<AsyncMutex<()>>>>,
}

impl HistoryService {
    pub fn new(store: Arc<CandleStore>, yahoo: Arc<YahooClient>, persist: bool) -> Self {
        Self {
            store,
            yahoo,
            persist,
            last_fetch: Mutex::new(HashMap::new()),
            locks: Mutex::new(HashMap::new()),
        }
    }

    pub async fn get_history(
        &self,
        symbol: Symbol,
        timeframe: Timeframe,
        start: DateTime<Utc>,
        end: DateTime<Utc>,
        adjusted: bool,
    ) -> Result<HistoryResponse, ApiError> {
        if start >= end {
            return Err(ApiError::bad_request(
                "invalid_range",
                "start must be strictly before end",
            ));
        }

        let cap_start = end - chrono::Duration::days(timeframe.lookback_cap_days());
        let fetch_start = start.max(cap_start);
        let out_of_capability = (fetch_start > start).then_some((start, fetch_start));

        let cached = self.store.read(&symbol, timeframe).map_err(|error| {
            tracing::error!(%error, "candle read failed");
            ApiError::internal("candle store error")
        })?;

        let market = symbol.market();
        let in_window: Vec<Candle> = cached
            .iter()
            .filter(|candle| {
                crate::market::bar_in_window(market, timeframe, candle.ts, start, end)
            })
            .cloned()
            .collect();

        let needs_fetch =
            !missing_sessions(symbol.market(), &in_window, start, end, fetch_start).is_empty();
        let mut providers = Vec::new();
        let mut stale = false;
        let mut merged = in_window;

        if needs_fetch && fetch_start < end {
            let key = format!("{}:{}", symbol, timeframe.as_str());
            let gate = self.gate(&key);
            let _guard = gate.lock().await;

            if self.allow_fetch(&key) {
                match self
                    .yahoo
                    .candles(&symbol, timeframe, fetch_start, end)
                    .await
                {
                    Ok(fetched) if !fetched.is_empty() => {
                        providers.push("yfinance".to_string());
                        let previous_tail = merged.last().map(|candle| candle.ts);
                        merged = merge(&cached, &fetched);
                        if self.persist {
                            if let Err(error) = self.store.upsert(&symbol, timeframe, &fetched) {
                                tracing::warn!(%error, "candle persist failed; serving memory");
                            }
                        }
                        // If upstream had nothing newer, back off: after hours the
                        // tail will stay empty and we must not poll Yahoo every 5s.
                        if previous_tail.is_some()
                            && merged.last().map(|candle| candle.ts) == previous_tail
                        {
                            self.defer_fetch(&key, 300);
                        }
                    }
                    Ok(_) => {
                        // An empty answer for a closed session is a gap, not a
                        // broken feed: `missing_ranges` already says the bar is
                        // absent, and the Python app reports `stale: false`
                        // here too. Back off so the tail is not polled flat.
                        self.defer_fetch(&key, 300);
                    }
                    Err(error) => {
                        tracing::warn!(%error, symbol = %symbol, tf = %timeframe, "history upstream failed");
                        self.defer_fetch(&key, 60);
                        if merged.is_empty() {
                            return Err(ApiError::new(
                                axum::http::StatusCode::SERVICE_UNAVAILABLE,
                                crate::error::Envelope::Detail,
                                "upstream_unavailable",
                                upstream_failure_message(symbol.market(), fetch_start, end),
                            ));
                        }
                        stale = true;
                    }
                }
            }
            // Backoff (the previous request already asked and was answered, or
            // failed) is not stale data on its own: Python reports `stale`
            // only for an error raised while serving this request.
        }

        merged.retain(|candle| {
            crate::market::bar_in_window(symbol.market(), timeframe, candle.ts, start, end)
        });
        merged.sort_by_key(|candle| candle.ts);

        let mut actions_status = "not_requested".to_string();
        let mut actions_applied = Vec::new();
        if adjusted && !merged.is_empty() {
            match self.store.actions_for(&symbol) {
                Ok(actions) => {
                    let (applied, status) = apply_corporate_actions(&mut merged, &actions);
                    actions_applied = applied;
                    actions_status = status.to_string();
                }
                Err(error) => {
                    tracing::warn!(%error, symbol = %symbol, "corporate actions read failed");
                    actions_status = "unavailable".to_string();
                }
            }
        }

        let missing_ranges = missing_sessions(symbol.market(), &merged, start, end, fetch_start);
        let coverage_complete = missing_ranges.is_empty();

        Ok(HistoryResponse {
            symbol: symbol.to_string(),
            timeframe,
            adjusted,
            stale,
            count: merged.len(),
            providers,
            start,
            end,
            candles: merged,
            coverage_complete,
            missing_ranges,
            out_of_capability,
            actions_status,
            actions_applied,
        })
    }

    fn gate(&self, key: &str) -> Arc<AsyncMutex<()>> {
        let mut locks = self.locks.lock().unwrap_or_else(|e| e.into_inner());
        locks
            .entry(key.to_string())
            .or_insert_with(|| Arc::new(AsyncMutex::new(())))
            .clone()
    }

    fn allow_fetch(&self, key: &str) -> bool {
        let now = Instant::now();
        let mut next = self.last_fetch.lock().unwrap_or_else(|e| e.into_inner());
        match next.get(key) {
            Some(stamp) if now < *stamp => false,
            _ => {
                next.insert(key.to_string(), now + Duration::from_secs(5));
                true
            }
        }
    }

    fn defer_fetch(&self, key: &str, seconds: u64) {
        let mut next = self.last_fetch.lock().unwrap_or_else(|e| e.into_inner());
        next.insert(
            key.to_string(),
            Instant::now() + Duration::from_secs(seconds),
        );
    }
}

fn missing_sessions(
    market: tv_core::Market,
    candles: &[Candle],
    start: DateTime<Utc>,
    end: DateTime<Utc>,
    fetch_start: DateTime<Utc>,
) -> Vec<(DateTime<Utc>, DateTime<Utc>)> {
    let lo = start.max(fetch_start);
    if end <= lo {
        return Vec::new();
    }
    // A daily bar is stamped at local midnight, which is the previous UTC date
    // east of Greenwich; compare in the venue's own calendar.
    let have: HashSet<NaiveDate> = candles
        .iter()
        .map(|candle| crate::market::local_date(market, candle.ts))
        .collect();
    let mut windows = crate::market::closed_sessions_for(market, lo, end);
    if !market.has_holiday_calendar() {
        // No holiday table for this venue, so an exchange holiday looks exactly
        // like a hole. Only require the sessions after the newest cached bar;
        // interior holes are caught by bar spacing instead.
        if let Some(tail) = candles
            .iter()
            .map(|candle| crate::market::local_date(market, candle.ts))
            .max()
        {
            windows.retain(|(open, _)| crate::market::local_date(market, *open) >= tail);
        }
    }
    let mut missing = Vec::new();
    for (open, close) in windows {
        if have.contains(&crate::market::local_date(market, open)) {
            continue;
        }
        missing.push((open, close));
    }
    merge_ranges(missing)
}

fn merge_ranges(
    ranges: Vec<(DateTime<Utc>, DateTime<Utc>)>,
) -> Vec<(DateTime<Utc>, DateTime<Utc>)> {
    let mut ordered: Vec<_> = ranges.into_iter().filter(|(a, b)| b > a).collect();
    ordered.sort_by_key(|(start, _)| *start);
    let mut merged: Vec<(DateTime<Utc>, DateTime<Utc>)> = Vec::with_capacity(ordered.len());
    for (start, end) in ordered {
        match merged.last_mut() {
            Some((_, last_end)) if start <= *last_end => {
                if end > *last_end {
                    *last_end = end;
                }
            }
            _ => merged.push((start, end)),
        }
    }
    merged
}

fn merge(existing: &[Candle], fetched: &[Candle]) -> Vec<Candle> {
    let mut merged: BTreeMap<i64, Candle> = BTreeMap::new();
    for candle in existing.iter().chain(fetched.iter()) {
        merged.insert(
            candle.ts.timestamp_nanos_opt().unwrap_or_default(),
            candle.clone(),
        );
    }
    merged.into_values().collect()
}
