//! Optional enrichment: live search, company profiles, news and market movers.
//!
//! Everything here degrades to the static universe or an empty list instead of
//! failing the page. Results are cached in-process with the same TTLs the Python
//! service used, so repeat views never touch the network.

use std::collections::{HashMap, HashSet};
use std::sync::{Arc, Mutex};
use std::time::{Duration, Instant};

use chrono::{TimeZone, Utc};
use serde_json::{json, Map, Value};
use tv_core::{venue_for_symbol, Market, Symbol};

use crate::directory::Directory;
use crate::timefmt::iso;
use crate::universe::{placeholder, SymbolInfo, Universe};
use crate::yahoo::YahooClient;

const SEARCH_TTL: Duration = Duration::from_secs(600);
const NEWS_TTL: Duration = Duration::from_secs(480);
const SCREEN_TTL: Duration = Duration::from_secs(90);
const PROFILE_TTL: Duration = Duration::from_secs(6 * 60 * 60);

const ALLOWED_TYPES: [&str; 2] = ["EQUITY", "ETF"];

pub struct MarketMeta {
    universe: Arc<Universe>,
    directory: Arc<Directory>,
    yahoo: Arc<YahooClient>,
    cache: Mutex<HashMap<String, (Instant, Value)>>,
}

impl MarketMeta {
    pub fn new(universe: Arc<Universe>, directory: Arc<Directory>, yahoo: Arc<YahooClient>) -> Self {
        Self {
            universe,
            directory,
            yahoo,
            cache: Mutex::new(HashMap::new()),
        }
    }

    fn cached(&self, key: &str, ttl: Duration) -> Option<Value> {
        let cache = self.cache.lock().unwrap_or_else(|e| e.into_inner());
        cache
            .get(key)
            .filter(|(at, _)| at.elapsed() < ttl)
            .map(|(_, value)| value.clone())
    }

    fn store(&self, key: String, value: Value) {
        let mut cache = self.cache.lock().unwrap_or_else(|e| e.into_inner());
        if cache.len() > 512 {
            cache.clear();
        }
        cache.insert(key, (Instant::now(), value));
    }

    // ------------------------------------------------------------------ search
    pub async fn search(&self, query: &str, limit: usize) -> Vec<Value> {
        let needle = query.trim();
        if needle.is_empty() {
            return Vec::new();
        }
        let key = format!("search:{}|{}", needle.to_lowercase(), limit);
        if let Some(cached) = self.cached(&key, SEARCH_TTL) {
            return cached.as_array().cloned().unwrap_or_default();
        }

        let local = if self.directory.is_empty() {
            self.universe.search(needle, limit)
        } else {
            self.directory.search(needle, limit)
        };
        let mut merged: Vec<Value> = local
            .into_iter()
            .filter_map(|row| serde_json::to_value(row).ok())
            .collect();
        let mut seen: HashSet<String> = merged
            .iter()
            .filter_map(|row| row.get("symbol").and_then(Value::as_str))
            .map(str::to_string)
            .collect();

        if let Ok(payload) = self.yahoo.search(needle, limit).await {
            if let Some(items) = payload.get("quotes").and_then(Value::as_array) {
                for raw in items {
                    let Some(row) = normalize_search_item(raw) else {
                        continue;
                    };
                    let symbol = row["symbol"].as_str().unwrap_or_default().to_string();
                    if seen.contains(&symbol) {
                        continue;
                    }
                    seen.insert(symbol.clone());
                    let row = match self
                        .directory
                        .get(&symbol)
                        .or_else(|| self.universe.get(&symbol))
                    {
                        Some(static_row) => merge_static(static_row, row),
                        None => row,
                    };
                    merged.push(row);
                    if merged.len() >= limit {
                        break;
                    }
                }
            }
        }

        if merged.is_empty() {
            if let Ok(symbol) = Symbol::parse(needle) {
                if !symbol.as_str().contains('^') && venue_for_symbol(symbol.as_str()).is_some() {
                    let mut row = placeholder(symbol.as_str());
                    row.name = format!("{symbol} (live lookup)");
                    if let Ok(value) = serde_json::to_value(row) {
                        merged.push(value);
                    }
                }
            }
        }

        let value = Value::Array(merged);
        self.store(key, value.clone());
        value.as_array().cloned().unwrap_or_default()
    }

    // ----------------------------------------------------------------- profile
    pub async fn profile(&self, symbol: &Symbol) -> Value {
        let key = format!("profile:{}", symbol);
        if let Some(cached) = self.cached(&key, PROFILE_TTL) {
            return cached;
        }
        let static_row = self
            .directory
            .get(symbol.as_str())
            .or_else(|| self.universe.get(symbol.as_str()));
        let mut base = static_row
            .and_then(|row| serde_json::to_value(row).ok())
            .unwrap_or_else(|| {
                json!({
                    "symbol": symbol.as_str(),
                    "name": symbol.as_str(),
                    "type": "stock",
                    "exchange": "US",
                    "sector": null,
                    "industry": null,
                    "category": null,
                    "market_cap": null,
                    "currency": "USD",
                })
            });
        if let Some(map) = base.as_object_mut() {
            for (field, value) in profile_nulls() {
                map.entry(field).or_insert(value);
            }
            map.insert("partial".to_string(), Value::Bool(true));
        }

        if let Ok(payload) = self.yahoo.profile(symbol).await {
            if let Some(entry) = payload.pointer("/quoteSummary/result/0") {
                if let Some(map) = base.as_object_mut() {
                    apply_profile(map, entry);
                }
            }
        }

        self.store(key, base.clone());
        base
    }

    // -------------------------------------------------------------------- news
    pub async fn news(&self, symbol: Option<&Symbol>) -> Vec<Value> {
        let key = symbol
            .map(|s| s.to_string())
            .unwrap_or_else(|| "MARKET".into());
        let cache_key = format!("news:{key}");
        if let Some(cached) = self.cached(&cache_key, NEWS_TTL) {
            return cached.as_array().cloned().unwrap_or_default();
        }
        let query = symbol.map(|s| s.yahoo()).unwrap_or_else(|| "SPY".into());
        let rows = match self.yahoo.news(&query, 10).await {
            Ok(payload) => normalize_news(&payload),
            Err(_) => Vec::new(),
        };
        let value = Value::Array(rows);
        self.store(cache_key, value.clone());
        value.as_array().cloned().unwrap_or_default()
    }

    // ------------------------------------------------------------------ movers
    pub async fn movers(&self) -> Value {
        let screens = [
            ("gainers", "day_gainers", 12usize),
            ("losers", "day_losers", 12),
            ("active", "most_actives", 12),
        ];
        let mut out = Map::new();
        for (label, screen_id, count) in screens {
            let cache_key = format!("screen:{screen_id}");
            let rows = if let Some(cached) = self.cached(&cache_key, SCREEN_TTL) {
                cached.as_array().cloned().unwrap_or_default()
            } else {
                let rows = match self.yahoo.screen(screen_id, count).await {
                    Ok(payload) => normalize_screen(
                        payload
                            .pointer("/finance/result/0/quotes")
                            .and_then(Value::as_array),
                    ),
                    Err(_) => Vec::new(),
                };
                self.store(cache_key, Value::Array(rows.clone()));
                rows
            };
            out.insert(label.to_string(), Value::Array(rows));
        }
        Value::Object(out)
    }
}

fn profile_nulls() -> Vec<(String, Value)> {
    [
        "description",
        "website",
        "country",
        "enterprise_value",
        "pe",
        "forward_pe",
        "peg",
        "price_to_book",
        "price_to_sales",
        "eps",
        "forward_eps",
        "dividend_yield",
        "beta",
        "week52_high",
        "week52_low",
        "avg_volume",
        "shares_outstanding",
        "employees",
        "recommendation",
        "target_mean",
        "ex_dividend_date",
        "profit_margin",
        "return_on_equity",
        "total_revenue",
        "total_assets",
    ]
    .into_iter()
    .map(|field| (field.to_string(), Value::Null))
    .collect()
}

/// Every Yahoo number arrives as `{"raw": 1.23, "fmt": "1.23"}`.
fn raw(value: Option<&Value>) -> Option<f64> {
    match value? {
        Value::Number(number) => number.as_f64(),
        Value::Object(map) => map.get("raw").and_then(Value::as_f64),
        _ => None,
    }
}

fn number_field(entry: &Value, module: &str, field: &str) -> Option<f64> {
    raw(entry.pointer(&format!("/{module}/{field}")))
}

fn text_field(entry: &Value, module: &str, field: &str) -> Option<String> {
    entry
        .pointer(&format!("/{module}/{field}"))
        .and_then(Value::as_str)
        .map(str::trim)
        .filter(|value| !value.is_empty())
        .map(str::to_string)
}

fn apply_profile(map: &mut Map<String, Value>, entry: &Value) {
    let name = text_field(entry, "price", "longName")
        .or_else(|| text_field(entry, "price", "shortName"))
        .or_else(|| text_field(entry, "assetProfile", "longName"));
    let exchange = text_field(entry, "price", "fullExchangeName")
        .or_else(|| text_field(entry, "price", "exchangeName"));
    let sector = text_field(entry, "assetProfile", "sector");
    let quote_type = text_field(entry, "price", "quoteType");

    let mut set = |field: &str, value: Value| {
        if !value.is_null() {
            map.insert(field.to_string(), value);
        }
    };

    if let Some(name) = name {
        set("name", Value::String(name));
    }
    if let Some(exchange) = exchange {
        set("exchange", Value::String(exchange));
    }
    if let Some(sector) = sector {
        set("sector", Value::String(sector));
    }
    if let Some(kind) = quote_type {
        let kind = if kind.eq_ignore_ascii_case("ETF") {
            "etf"
        } else {
            "stock"
        };
        set("type", Value::String(kind.to_string()));
    }
    if let Some(industry) = text_field(entry, "assetProfile", "industry") {
        set("industry", Value::String(industry));
    }
    if let Some(category) = text_field(entry, "assetProfile", "category") {
        set("category", Value::String(category));
    }
    if let Some(currency) = text_field(entry, "price", "currency") {
        set("currency", Value::String(currency));
    }
    if let Some(country) = text_field(entry, "assetProfile", "country") {
        set("country", Value::String(country));
    }
    if let Some(website) = text_field(entry, "assetProfile", "website") {
        set("website", Value::String(website));
    }
    if let Some(description) = text_field(entry, "assetProfile", "longBusinessSummary") {
        set("description", Value::String(description));
    }

    let ints = [
        ("market_cap", ("price", "marketCap")),
        (
            "enterprise_value",
            ("defaultKeyStatistics", "enterpriseValue"),
        ),
        ("avg_volume", ("summaryDetail", "averageVolume")),
        (
            "shares_outstanding",
            ("defaultKeyStatistics", "sharesOutstanding"),
        ),
        ("employees", ("assetProfile", "fullTimeEmployees")),
        ("total_revenue", ("financialData", "totalRevenue")),
        ("total_assets", ("financialData", "totalAssets")),
    ];
    for (field, (module, source)) in ints {
        if let Some(value) = number_field(entry, module, source) {
            set(field, json!(value as i64));
        }
    }

    let floats = [
        ("pe", ("summaryDetail", "trailingPE")),
        ("forward_pe", ("summaryDetail", "forwardPE")),
        ("peg", ("defaultKeyStatistics", "pegRatio")),
        ("price_to_book", ("defaultKeyStatistics", "priceToBook")),
        (
            "price_to_sales",
            ("summaryDetail", "priceToSalesTrailing12Months"),
        ),
        ("eps", ("defaultKeyStatistics", "trailingEps")),
        ("forward_eps", ("defaultKeyStatistics", "forwardEps")),
        ("beta", ("summaryDetail", "beta")),
        ("week52_high", ("summaryDetail", "fiftyTwoWeekHigh")),
        ("week52_low", ("summaryDetail", "fiftyTwoWeekLow")),
        ("target_mean", ("financialData", "targetMeanPrice")),
        ("profit_margin", ("financialData", "profitMargins")),
        ("return_on_equity", ("financialData", "returnOnEquity")),
    ];
    for (field, (module, source)) in floats {
        if let Some(value) = number_field(entry, module, source) {
            set(field, json!(value));
        }
    }

    if let Some(value) = number_field(entry, "summaryDetail", "trailingAnnualDividendYield")
        .or_else(|| number_field(entry, "summaryDetail", "dividendYield"))
    {
        set("dividend_yield", json!(value));
    }
    if let Some(value) = text_field(entry, "financialData", "recommendationKey") {
        set("recommendation", Value::String(value));
    }
    if let Some(seconds) = raw(entry.pointer("/summaryDetail/exDividendDate")) {
        if let Some(at) = Utc.timestamp_opt(seconds as i64, 0).single() {
            set("ex_dividend_date", Value::String(iso(at.fixed_offset())));
        }
    }

    map.insert("partial".to_string(), Value::Bool(false));
}

fn merge_static(static_row: &SymbolInfo, remote: Value) -> Value {
    let Ok(Value::Object(mut base)) = serde_json::to_value(static_row) else {
        return remote;
    };
    if let Value::Object(remote) = remote {
        for (field, value) in remote {
            if !value.is_null() {
                base.insert(field, value);
            }
        }
    }
    Value::Object(base)
}

/// Yahoo exchange code -> venue, for the markets this app serves.
fn exchange_market(exchange: &str) -> Option<Market> {
    Some(match exchange.trim().to_uppercase().as_str() {
        "NMS" | "NGM" | "NCM" | "NYQ" | "PCX" | "ASE" | "BTS" | "BAT" | "PNK" | "OQB" | "OQX" => {
            Market::Us
        }
        "GER" | "FRA" | "STU" | "MUN" | "BER" | "DUS" | "HAM" | "HAN" => Market::Xetra,
        "LSE" | "CXE" => Market::Lse,
        "HKG" => Market::Hkex,
        "KAR" => Market::Psx,
        "TAI" => Market::Twse,
        _ => return None,
    })
}

/// The venue a Yahoo search row belongs to, or `None` if it is not ours.
///
/// The exchange code is authoritative (`SAP.F` is the Frankfurt floor copy of
/// `SAP.DE` and must not be shown as a German listing). When Yahoo omits the
/// code, the ticker suffix decides, and unsupported suffixes are rejected.
fn venue_for(exchange: &str, symbol: &str) -> Option<Market> {
    let info = venue_for_symbol(symbol)?;
    match exchange_market(exchange) {
        Some(venue) => (venue == info).then_some(info),
        None => {
            // Display names such as "NasdaqGS" only ever describe US venues.
            let lower = exchange.to_lowercase();
            if lower.contains("nasdaq") || lower.contains("nyse") {
                (info == Market::Us).then_some(info)
            } else {
                Some(info)
            }
        }
    }
}

fn normalize_search_item(raw: &Value) -> Option<Value> {
    let symbol = raw
        .get("symbol")
        .and_then(Value::as_str)?
        .trim()
        .to_uppercase();
    let quote_type = raw
        .get("quoteType")
        .and_then(Value::as_str)
        .unwrap_or_default()
        .to_uppercase();
    if !ALLOWED_TYPES.contains(&quote_type.as_str()) {
        return None;
    }
    if symbol.contains('=')
        || symbol.contains('^')
        || symbol.contains('/')
        || symbol.ends_with("-USD")
    {
        return None;
    }
    let exchange = raw
        .get("exchange")
        .and_then(Value::as_str)
        .filter(|value| !value.is_empty())
        .or_else(|| raw.get("exchDisp").and_then(Value::as_str))
        .unwrap_or("US");
    let venue = venue_for(exchange, &symbol)?;
    let name = raw
        .get("shortname")
        .and_then(Value::as_str)
        .or_else(|| raw.get("longname").and_then(Value::as_str))
        .unwrap_or(&symbol);
    Some(json!({
        "symbol": symbol,
        "name": name,
        "type": if quote_type == "ETF" { "etf" } else { "stock" },
        "exchange": exchange,
        "market": venue.code(),
        "currency": venue.currency_hint(),
        "sector": raw.get("sector").and_then(Value::as_str),
    }))
}

fn normalize_screen(items: Option<&Vec<Value>>) -> Vec<Value> {
    let mut rows = Vec::new();
    for raw in items.into_iter().flatten() {
        let Some(symbol) = raw.get("symbol").and_then(Value::as_str) else {
            continue;
        };
        let quote_type = raw
            .get("quoteType")
            .and_then(Value::as_str)
            .unwrap_or_default()
            .to_uppercase();
        if !ALLOWED_TYPES.contains(&quote_type.as_str())
            || symbol.contains('=')
            || symbol.contains('^')
            || symbol.ends_with("-USD")
        {
            continue;
        }
        let Some(price) = raw.get("regularMarketPrice").and_then(Value::as_f64) else {
            continue;
        };
        let name = raw
            .get("shortName")
            .and_then(Value::as_str)
            .or_else(|| raw.get("longName").and_then(Value::as_str))
            .unwrap_or(symbol);
        let exchange = raw
            .get("fullExchangeName")
            .and_then(Value::as_str)
            .or_else(|| raw.get("exchange").and_then(Value::as_str))
            .unwrap_or("US");
        rows.push(json!({
            "symbol": symbol.to_uppercase(),
            "name": name,
            "type": if quote_type == "ETF" { "etf" } else { "stock" },
            "exchange": exchange,
            "price": price,
            "change": raw.get("regularMarketChange").and_then(Value::as_f64),
            "change_percent": raw.get("regularMarketChangePercent").and_then(Value::as_f64),
            "volume": raw
                .get("regularMarketVolume")
                .and_then(Value::as_f64)
                .map(|value| value as i64),
            "market_cap": raw.get("marketCap").and_then(Value::as_f64).map(|v| v as i64),
            "sector": raw.get("sector").and_then(Value::as_str),
        }));
    }
    rows
}

fn text_of(value: Option<&Value>) -> Option<&str> {
    value
        .and_then(Value::as_str)
        .map(str::trim)
        .filter(|text| !text.is_empty())
}

fn normalize_news(payload: &Value) -> Vec<Value> {
    let mut rows = Vec::new();
    let mut seen = HashSet::new();
    let edges = payload
        .pointer("/data/lightyearList/main/edges")
        .and_then(Value::as_array);
    for edge in edges.into_iter().flatten() {
        let Some(asset) = edge.pointer("/node/asset") else {
            continue;
        };
        let kind = match asset.get("__typename").and_then(Value::as_str) {
            Some("Story") => "STORY",
            Some("Video") => "VIDEO",
            Some("Outlink") => "OUTLINK",
            _ => continue,
        };
        let attrs = asset.get("contentAttributes");
        let attr = |key: &str| attrs.and_then(|value| value.get(key));
        let Some(title) = text_of(asset.get("title")) else {
            continue;
        };
        if !seen.insert(title.to_string()) {
            continue;
        }
        let publisher = text_of(attrs.and_then(|value| value.pointer("/provider/displayName")))
            .or_else(|| text_of(asset.pointer("/provider/displayName")))
            .unwrap_or("Yahoo Finance");
        let url = if kind == "OUTLINK" {
            text_of(asset.get("url"))
        } else {
            text_of(attr("canonicalUrl")).or_else(|| text_of(attr("clickthroughUrl")))
        };
        let thumbnail = text_of(attrs.and_then(|value| value.pointer("/thumbnail/url")));
        let published_at =
            text_of(attr("publishTime")).or_else(|| text_of(asset.get("displayTime")));
        let summary = text_of(attr("summary"))
            .or_else(|| text_of(asset.get("description")))
            .or_else(|| text_of(attr("description")));
        rows.push(json!({
            "title": title,
            "publisher": publisher,
            "url": url,
            "published_at": published_at,
            "thumbnail": thumbnail,
            "kind": kind,
            "summary": summary,
        }));
        if rows.len() >= 12 {
            break;
        }
    }
    rows
}
