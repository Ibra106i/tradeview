//! Exchange identity derived from the ticker suffix.
//!
//! Yahoo encodes the venue in the symbol (`.DE`, `.L`, `.HK`, `.KA`, `.TW`) and
//! prices some venues in minor units (the LSE quotes in pence). Both facts are
//! needed before a number is shown to a user, so they live next to `Symbol`
//! rather than in the HTTP layer.

use std::fmt;

/// A trading venue the app can serve. `Other` exists so an unknown suffix still
/// round-trips instead of being rejected.
#[derive(Debug, Clone, Copy, PartialEq, Eq, Hash, PartialOrd, Ord)]
pub enum Market {
    Us,
    Xetra,
    Lse,
    Hkex,
    Psx,
    Twse,
    Other,
}

impl Market {
    pub const ALL: [Market; 6] = [
        Market::Us,
        Market::Xetra,
        Market::Lse,
        Market::Hkex,
        Market::Psx,
        Market::Twse,
    ];

    /// Postfix that identifies the venue in a Yahoo ticker.
    pub fn suffix(self) -> &'static str {
        match self {
            Self::Us => "",
            Self::Xetra => ".DE",
            Self::Lse => ".L",
            Self::Hkex => ".HK",
            Self::Psx => ".KA",
            Self::Twse => ".TW",
            Self::Other => "",
        }
    }

    /// Short code used in JSON and query strings (`?market=DE`).
    pub fn code(self) -> &'static str {
        match self {
            Self::Us => "US",
            Self::Xetra => "DE",
            Self::Lse => "L",
            Self::Hkex => "HK",
            Self::Psx => "KA",
            Self::Twse => "TW",
            Self::Other => "OTHER",
        }
    }

    pub fn from_code(code: &str) -> Option<Self> {
        let upper = code.trim().to_uppercase();
        if let Some(market) = Self::ALL.into_iter().find(|market| market.code() == upper) {
            return Some(market);
        }
        match upper.as_str() {
            "XETRA" | "FRA" | "F" | "GER" => Some(Self::Xetra),
            "LSE" | "LON" | "UK" => Some(Self::Lse),
            "HKEX" | "HKG" => Some(Self::Hkex),
            "PSX" | "KSE" | "KHI" => Some(Self::Psx),
            "TWSE" | "TAI" => Some(Self::Twse),
            "NYSE" | "NASDAQ" | "ARCX" | "BATS" => Some(Self::Us),
            _ => None,
        }
    }

    pub fn label(self) -> &'static str {
        match self {
            Self::Us => "United States",
            Self::Xetra => "Germany (Xetra)",
            Self::Lse => "United Kingdom (LSE)",
            Self::Hkex => "Hong Kong (HKEX)",
            Self::Psx => "Pakistan (PSX)",
            Self::Twse => "Taiwan (TWSE)",
            Self::Other => "Other",
        }
    }

    /// IANA zone the venue trades in.
    pub fn timezone(self) -> &'static str {
        match self {
            Self::Us => "America/New_York",
            Self::Xetra => "Europe/Berlin",
            Self::Lse => "Europe/London",
            Self::Hkex => "Asia/Hong_Kong",
            Self::Psx => "Asia/Karachi",
            Self::Twse => "Asia/Taipei",
            Self::Other => "UTC",
        }
    }

    /// Continuous session as local `(hour, minute)` pairs.
    ///
    /// Xetra and the LSE have an opening auction before the continuous book;
    /// the values here are the continuous session, which is what a chart shows.
    pub fn session(self) -> ((u32, u32), (u32, u32)) {
        match self {
            Self::Us => ((9, 30), (16, 0)),
            Self::Xetra => ((9, 0), (17, 30)),
            Self::Lse => ((8, 0), (16, 30)),
            Self::Hkex => ((9, 30), (16, 0)),
            Self::Psx => ((9, 32), (15, 30)),
            Self::Twse => ((9, 0), (13, 30)),
            Self::Other => ((0, 0), (23, 59)),
        }
    }

    /// Pre-session and post-session windows, local time, when the venue has one.
    pub fn extended(self) -> Option<((u32, u32), (u32, u32))> {
        match self {
            Self::Us => Some(((4, 0), (20, 0))),
            Self::Xetra => Some(((8, 0), (20, 0))),
            Self::Lse => Some(((7, 0), (17, 15))),
            Self::Hkex => Some(((9, 0), (16, 30))),
            _ => None,
        }
    }

    /// Whether a real holiday calendar is implemented for this venue.
    ///
    /// Only the US table is complete. The others fall back to weekends, and
    /// callers must surface that instead of pretending a holiday is a session.
    pub fn has_holiday_calendar(self) -> bool {
        matches!(self, Self::Us)
    }

    /// Currency the venue quotes in, as Yahoo reports it.
    pub fn currency_hint(self) -> &'static str {
        match self {
            Self::Us => "USD",
            Self::Xetra => "EUR",
            Self::Lse => "GBp",
            Self::Hkex => "HKD",
            Self::Psx => "PKR",
            Self::Twse => "TWD",
            Self::Other => "USD",
        }
    }

    /// Multiplier turning a quoted price into major units. The LSE quotes
    /// pence, so `3272` becomes `32.72` pounds.
    pub fn price_scale(self) -> f64 {
        match self {
            Self::Lse => 0.01,
            _ => 1.0,
        }
    }

    pub fn currency_display(self, currency: Option<&str>) -> String {
        match currency.unwrap_or_else(|| self.currency_hint()) {
            "GBp" | "GBX" => "GBP".to_string(),
            other => other.to_string(),
        }
    }
}

impl fmt::Display for Market {
    fn fmt(&self, f: &mut fmt::Formatter<'_>) -> fmt::Result {
        f.write_str(self.code())
    }
}

impl std::str::FromStr for Market {
    type Err = ();

    fn from_str(s: &str) -> Result<Self, Self::Err> {
        Self::from_code(s).ok_or(())
    }
}

/// Derive the venue from a ticker. Suffixes are checked longest-first so `.KA`
/// is not mistaken for a share-class dot. Yahoo's index symbols carry no
/// suffix, so the few indices the app shows are mapped explicitly.
pub fn market_of(symbol: &str) -> Market {
    let upper = symbol.trim().to_uppercase();
    match upper.as_str() {
        "^GDAXI" | "^MDAXI" | "^TECDAX" => return Market::Xetra,
        "^FTSE" | "^FTMC" => return Market::Lse,
        "^HSI" | "^HSCE" => return Market::Hkex,
        "^TWII" => return Market::Twse,
        "^KSE" | "^KSE100" => return Market::Psx,
        "^GSPC" | "^IXIC" | "^DJI" | "^RUT" | "^VIX" => return Market::Us,
        _ => {}
    }
    for market in Market::ALL {
        let suffix = market.suffix();
        if !suffix.is_empty() && upper.ends_with(suffix) && upper.len() > suffix.len() {
            return market;
        }
    }
    Market::Us
}

/// Venue for a ticker suffix, or `None` when the suffix names a market we do not
/// serve.
///
/// `market_of` treats anything without a known suffix as US, which is right for
/// quotes (a bare ticker is American) but wrong for search: Yahoo returns
/// Toronto, Amsterdam and Stuttgart listings whose prices this app cannot chart.
/// Dot-suffixed US share classes (`BRK.B`) stay US.
pub fn venue_for_symbol(symbol: &str) -> Option<Market> {
    let upper = symbol.trim().to_uppercase();
    if upper.is_empty() {
        return None;
    }
    let market = market_of(&upper);
    if market == Market::Us {
        if let Some((_, tail)) = upper.rsplit_once('.') {
            // US share classes are single letters A/B/C (BRK.B, BF.B). Every
            // other dot suffix belongs to a venue this app does not serve.
            let known = tail.len() == 1 && matches!(tail, "A" | "B" | "C");
            if !known {
                return None;
            }
        }
    }
    Some(market)
}

#[cfg(test)]
mod tests {
    use super::*;

    #[test]
    fn detects_every_supported_suffix() {
        assert_eq!(market_of("AAPL"), Market::Us);
        assert_eq!(market_of("MRK.DE"), Market::Xetra);
        assert_eq!(market_of("REL.L"), Market::Lse);
        assert_eq!(market_of("3774.HK"), Market::Hkex);
        assert_eq!(market_of("OGDC.KA"), Market::Psx);
        assert_eq!(market_of("2395.TW"), Market::Twse);
        assert_eq!(market_of("BRK.B"), Market::Us);
    }

    #[test]
    fn venue_rejects_markets_we_do_not_serve() {
        assert_eq!(venue_for_symbol("AAPL"), Some(Market::Us));
        assert_eq!(venue_for_symbol("BRK.B"), Some(Market::Us));
        assert_eq!(venue_for_symbol("MRK.DE"), Some(Market::Xetra));
        assert_eq!(venue_for_symbol("AZN.L"), Some(Market::Lse));
        assert_eq!(venue_for_symbol("SAP.F"), None);
        assert_eq!(venue_for_symbol("AZN.XC"), None);
        assert_eq!(venue_for_symbol("SHOP.TO"), None);
        assert_eq!(venue_for_symbol("ASML.AS"), None);
        assert_eq!(venue_for_symbol(""), None);
    }

    #[test]
    fn london_prices_are_pence() {
        assert_eq!(Market::Lse.price_scale(), 0.01);
        assert_eq!(3272.0 * Market::Lse.price_scale(), 32.72);
        assert_eq!(Market::Lse.currency_display(Some("GBp")), "GBP");
        assert_eq!(Market::Xetra.price_scale(), 1.0);
    }

    #[test]
    fn codes_round_trip() {
        for market in Market::ALL {
            assert_eq!(Market::from_code(market.code()), Some(market));
        }
        assert_eq!(Market::from_code("xetra"), Some(Market::Xetra));
        assert_eq!(Market::from_code("NASDAQ"), Some(Market::Us));
        assert_eq!(Market::from_code("nope"), None);
    }
}
