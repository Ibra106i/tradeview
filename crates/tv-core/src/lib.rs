//! Shared domain types for the Tradeview server.
//!
//! Everything here is deliberately small and allocation-light: these values sit
//! on the hot path (parquet decode -> adjustment -> JSON) and are also the
//! contract shape the existing JavaScript client consumes.

use std::fmt;
use std::str::FromStr;

use chrono::{DateTime, Duration, Utc};
use serde::{Deserialize, Deserializer, Serialize, Serializer};

pub mod market;

pub use market::{market_of, venue_for_symbol, Market};

/// Tickers carry a venue suffix (`.DE`, `.L`, `.HK`, `.KA`, `.TW`) and Hong Kong
/// and Taiwan codes are numeric, so digits are part of the alphabet. `^` lets a
/// Yahoo index (`^GDAXI`, `^HSI`) through unchanged.
pub const SYMBOL_PATTERN: &str = "^[A-Z0-9.\\-^]{1,12}$";

#[derive(Debug, Clone, PartialEq, Eq, thiserror::Error)]
pub enum SymbolError {
    #[error(
        "invalid symbol '{0}': must match {SYMBOL_PATTERN} (1-12 chars of A-Z, 0-9, '.', '-')"
    )]
    Invalid(String),
}

/// A normalized ticker. Lowercase input is uppercased.
#[derive(Debug, Clone, PartialEq, Eq, Hash, PartialOrd, Ord)]
pub struct Symbol(String);

impl Symbol {
    pub fn parse(value: &str) -> Result<Self, SymbolError> {
        let upper = value.trim().to_uppercase();
        let valid = !upper.is_empty()
            && upper.len() <= 12
            && upper.chars().all(|c| {
                c.is_ascii_uppercase() || c.is_ascii_digit() || c == '.' || c == '-' || c == '^'
            });
        if valid {
            Ok(Self(upper))
        } else {
            Err(SymbolError::Invalid(value.to_string()))
        }
    }

    pub fn as_str(&self) -> &str {
        &self.0
    }

    /// The venue encoded in the suffix.
    pub fn market(&self) -> Market {
        market_of(&self.0)
    }

    /// Yahoo uses a dash for share classes; Tradeview stores a dot.
    pub fn yahoo(&self) -> String {
        match self.0.as_str() {
            "BRK.B" => "BRK-B".to_string(),
            "BF.B" => "BF-B".to_string(),
            other => other.to_string(),
        }
    }
}

impl fmt::Display for Symbol {
    fn fmt(&self, f: &mut fmt::Formatter<'_>) -> fmt::Result {
        f.write_str(&self.0)
    }
}

impl FromStr for Symbol {
    type Err = SymbolError;

    fn from_str(s: &str) -> Result<Self, Self::Err> {
        Self::parse(s)
    }
}

impl Serialize for Symbol {
    fn serialize<S: Serializer>(&self, serializer: S) -> Result<S::Ok, S::Error> {
        serializer.serialize_str(&self.0)
    }
}

impl<'de> Deserialize<'de> for Symbol {
    fn deserialize<D: Deserializer<'de>>(deserializer: D) -> Result<Self, D::Error> {
        let raw = String::deserialize(deserializer)?;
        Symbol::parse(&raw).map_err(serde::de::Error::custom)
    }
}

#[derive(Debug, Clone, Copy, PartialEq, Eq, Hash)]
pub enum Timeframe {
    M1,
    M5,
    M15,
    M30,
    H1,
    D1,
}

impl Timeframe {
    pub const ALL: [Timeframe; 6] = [
        Timeframe::M1,
        Timeframe::M5,
        Timeframe::M15,
        Timeframe::M30,
        Timeframe::H1,
        Timeframe::D1,
    ];

    pub fn as_str(self) -> &'static str {
        match self {
            Self::M1 => "1m",
            Self::M5 => "5m",
            Self::M15 => "15m",
            Self::M30 => "30m",
            Self::H1 => "1h",
            Self::D1 => "1d",
        }
    }

    pub fn duration(self) -> Duration {
        match self {
            Self::M1 => Duration::minutes(1),
            Self::M5 => Duration::minutes(5),
            Self::M15 => Duration::minutes(15),
            Self::M30 => Duration::minutes(30),
            Self::H1 => Duration::hours(1),
            Self::D1 => Duration::days(1),
        }
    }

    pub fn is_intraday(self) -> bool {
        self != Self::D1
    }

    pub fn yahoo_interval(self) -> &'static str {
        match self {
            Self::M1 => "1m",
            Self::M5 => "5m",
            Self::M15 => "15m",
            Self::M30 => "30m",
            Self::H1 => "1h",
            Self::D1 => "1d",
        }
    }

    /// Default lookback when the caller omits `start`/`end`.
    pub fn default_span_days(self) -> i64 {
        match self {
            Self::M1 => 5,
            Self::M5 => 20,
            Self::M15 => 40,
            Self::M30 => 60,
            Self::H1 => 60,
            Self::D1 => 730,
        }
    }

    /// Free-provider depth. Requests older than this are clamped and reported.
    pub fn lookback_cap_days(self) -> i64 {
        match self {
            Self::M1 => 7,
            Self::M5 | Self::M15 | Self::M30 | Self::H1 => 60,
            Self::D1 => 365 * 20,
        }
    }
}

impl fmt::Display for Timeframe {
    fn fmt(&self, f: &mut fmt::Formatter<'_>) -> fmt::Result {
        f.write_str(self.as_str())
    }
}

impl FromStr for Timeframe {
    type Err = String;

    fn from_str(s: &str) -> Result<Self, Self::Err> {
        match s {
            "1m" => Ok(Self::M1),
            "5m" => Ok(Self::M5),
            "15m" => Ok(Self::M15),
            "30m" => Ok(Self::M30),
            "1h" => Ok(Self::H1),
            "1d" => Ok(Self::D1),
            _ => Err("Input should be '1m', '5m', '15m', '30m', '1h' or '1d'".to_string()),
        }
    }
}

impl Serialize for Timeframe {
    fn serialize<S: Serializer>(&self, serializer: S) -> Result<S::Ok, S::Error> {
        serializer.serialize_str(self.as_str())
    }
}

impl<'de> Deserialize<'de> for Timeframe {
    fn deserialize<D: Deserializer<'de>>(deserializer: D) -> Result<Self, D::Error> {
        let raw = String::deserialize(deserializer)?;
        raw.parse().map_err(serde::de::Error::custom)
    }
}

#[derive(Debug, Clone, Copy, PartialEq, Eq, Serialize, Deserialize)]
pub enum AdjustmentBasis {
    #[serde(rename = "RAW")]
    Raw,
    #[serde(rename = "SPLIT_ADJUSTED")]
    SplitAdjusted,
}

impl AdjustmentBasis {
    pub fn as_str(self) -> &'static str {
        match self {
            Self::Raw => "RAW",
            Self::SplitAdjusted => "SPLIT_ADJUSTED",
        }
    }
}

impl FromStr for AdjustmentBasis {
    type Err = String;

    fn from_str(s: &str) -> Result<Self, Self::Err> {
        match s {
            "RAW" => Ok(Self::Raw),
            "SPLIT_ADJUSTED" => Ok(Self::SplitAdjusted),
            other => Err(format!("unknown adjustment basis {other:?}")),
        }
    }
}

#[derive(Debug, Clone, Serialize, Deserialize)]
pub struct Candle {
    pub provider: String,
    #[serde(with = "py_dt")]
    pub fetched_at: DateTime<Utc>,
    pub is_delayed: bool,
    pub adjustment_basis: AdjustmentBasis,
    pub symbol: String,
    #[serde(with = "py_dt")]
    pub ts: DateTime<Utc>,
    pub open: f64,
    pub high: f64,
    pub low: f64,
    pub close: f64,
    pub volume: f64,
}

#[derive(Debug, Clone, Serialize, Deserialize)]
pub struct Quote {
    pub provider: String,
    #[serde(with = "py_dt")]
    pub fetched_at: DateTime<Utc>,
    pub is_delayed: bool,
    pub adjustment_basis: AdjustmentBasis,
    pub symbol: String,
    pub price: f64,
    #[serde(with = "py_dt")]
    pub ts: DateTime<Utc>,
    pub open: Option<f64>,
    pub high: Option<f64>,
    pub low: Option<f64>,
    pub previous_close: Option<f64>,
    pub volume: Option<f64>,
    pub stale: bool,
    /// Computed fields, serialized because the UI reads them directly.
    pub change: Option<f64>,
    pub change_percent: Option<f64>,
    /// Venue and quote currency. `currency` is Yahoo's code, so the LSE reports
    /// `GBp` (pence); `market` is the venue short code (`US`, `DE`, `L`, ...).
    #[serde(default)]
    pub currency: Option<String>,
    #[serde(default)]
    pub market: Option<String>,
}

impl Quote {
    #[allow(clippy::too_many_arguments)]
    pub fn build(
        symbol: String,
        price: f64,
        ts: DateTime<Utc>,
        provider: String,
        fetched_at: DateTime<Utc>,
        adjustment_basis: AdjustmentBasis,
        stale: bool,
        open: Option<f64>,
        high: Option<f64>,
        low: Option<f64>,
        previous_close: Option<f64>,
        volume: Option<f64>,
    ) -> Self {
        let change = previous_close.map(|prev| round6(price - prev));
        let change_percent = match previous_close {
            Some(prev) if prev != 0.0 => Some(round6((price - prev) / prev * 100.0)),
            _ => None,
        };
        let venue = market_of(&symbol);
        Self {
            provider,
            fetched_at,
            is_delayed: true,
            adjustment_basis,
            symbol,
            price,
            ts,
            open,
            high,
            low,
            previous_close,
            volume,
            stale,
            change,
            change_percent,
            currency: Some(venue.currency_hint().to_string()),
            market: Some(venue.code().to_string()),
        }
    }

    /// Override the currency with the venue-reported code (Yahoo's `meta.currency`).
    pub fn with_currency(mut self, currency: Option<&str>) -> Self {
        if let Some(code) = currency.map(str::trim).filter(|code| !code.is_empty()) {
            self.currency = Some(code.to_string());
        }
        self
    }
}

#[derive(Debug, Clone, Serialize, Deserialize)]
pub struct CorporateAction {
    pub symbol: String,
    #[serde(with = "py_dt")]
    pub ts: DateTime<Utc>,
    pub action_type: String,
    pub ratio: Option<f64>,
    pub cash_amount: Option<f64>,
    pub provider: String,
    pub adjustment_basis: AdjustmentBasis,
}

pub fn round6(value: f64) -> f64 {
    (value * 1_000_000.0).round() / 1_000_000.0
}

/// Timestamps the way pydantic v2 serializes `datetime`: RFC 3339 with a `Z`
/// suffix and at most six fractional digits. Deserialization stays permissive.
pub mod py_dt {
    use chrono::{DateTime, Utc};
    use serde::{Deserialize, Deserializer, Serializer};

    /// pydantic's datetime text: `2026-12-11T11:47:49.368539Z`.
    pub fn to_string(value: &DateTime<Utc>) -> String {
        if value.timestamp_subsec_micros() == 0 {
            value.format("%Y-%m-%dT%H:%M:%SZ").to_string()
        } else {
            value.format("%Y-%m-%dT%H:%M:%S%.6fZ").to_string()
        }
    }

    pub fn serialize<S: Serializer>(value: &DateTime<Utc>, serializer: S) -> Result<S::Ok, S::Error> {
        serializer.serialize_str(&to_string(value))
    }

    pub fn deserialize<'de, D: Deserializer<'de>>(deserializer: D) -> Result<DateTime<Utc>, D::Error> {
        let raw = String::deserialize(deserializer)?;
        DateTime::parse_from_rfc3339(&raw)
            .map(|value| value.with_timezone(&Utc))
            .map_err(serde::de::Error::custom)
    }
}

#[cfg(test)]
mod tests {
    use super::*;

    #[test]
    fn symbols_are_normalized_and_validated() {
        assert_eq!(Symbol::parse(" aapl ").unwrap().as_str(), "AAPL");
        assert_eq!(Symbol::parse("BRK.B").unwrap().yahoo(), "BRK-B");
        assert!(Symbol::parse("").is_err());
        assert!(Symbol::parse("this-is-too-long").is_err());
        assert!(Symbol::parse("AAPL/../x").is_err());
    }

    #[test]
    fn foreign_tickers_keep_their_suffix_and_venue() {
        for (raw, code) in [
            ("MRK.DE", "DE"),
            ("REL.L", "L"),
            ("3774.HK", "HK"),
            ("2395.TW", "TW"),
            ("OGDC.KA", "KA"),
            ("AAPL", "US"),
        ] {
            let symbol = Symbol::parse(raw).unwrap();
            assert_eq!(symbol.as_str(), raw);
            assert_eq!(symbol.market().code(), code);
            // The suffix is part of the Yahoo ticker, not a share-class dash.
            assert_eq!(symbol.yahoo(), raw);
        }
        assert_eq!(Symbol::parse("^GDAXI").unwrap().market(), Market::Xetra);
        assert_eq!(
            Symbol::parse("SAP.DE").unwrap().market().currency_hint(),
            "EUR"
        );
    }

    #[test]
    fn timeframe_round_trips_the_wire_values() {
        for tf in Timeframe::ALL {
            let json = serde_json::to_string(&tf).unwrap();
            assert_eq!(json, format!("\"{}\"", tf.as_str()));
            let back: Timeframe = serde_json::from_str(&json).unwrap();
            assert_eq!(back, tf);
        }
        assert_eq!(Timeframe::D1.default_span_days(), 730);
    }

    #[test]
    fn quote_computes_change_like_python() {
        let q = Quote::build(
            "AAPL".into(),
            101.5,
            Utc::now(),
            "yfinance".into(),
            Utc::now(),
            AdjustmentBasis::Raw,
            false,
            None,
            None,
            None,
            Some(100.0),
            None,
        );
        assert_eq!(q.change, Some(1.5));
        assert_eq!(q.change_percent, Some(1.5));
    }
}
