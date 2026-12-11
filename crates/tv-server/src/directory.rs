//! Per-market symbol directories built from Yahoo's screener.
//!
//! `app/data/universe.json` is a curated 424-name US list: enough for instant
//! search, far too small to browse a market. The directory files next to it are
//! full exchange listings built by `scripts/build_directory.py`:
//!
//! ```text
//! app/data/directory/us.json   7,373 US exchange listings (no OTC)
//! app/data/directory/de.json   2,384 Xetra listings
//! app/data/directory/l.json    3,429 LSE listings
//! ```
//!
//! Rows use the same shape as the universe, so `/symbols`, `/symbols/{symbol}`
//! and search all read one type. The curated universe is merged into the US
//! list: it carries ETFs and sector labels the screener does not return.
//!
//! This mirrors `app/services/directory.py`; keep the two in step.

use std::collections::{HashMap, HashSet};
use std::path::Path;
use std::sync::Arc;

use serde::Deserialize;
use serde_json::{json, Value};

use crate::universe::{score, SymbolInfo, Universe};

/// Display order of the venue tabs. Only venues the app can quote and chart.
pub const MARKET_ORDER: [&str; 3] = ["US", "DE", "L"];

fn market_label(code: &str) -> &'static str {
    match code {
        "US" => "United States",
        "DE" => "Germany (Xetra)",
        "L" => "United Kingdom (LSE)",
        _ => "Unknown",
    }
}

#[derive(Debug, Deserialize)]
struct DirectoryFile {
    #[serde(default)]
    label: Option<String>,
    #[serde(default)]
    generated_at: Option<String>,
    #[serde(default)]
    symbols: Vec<SymbolInfo>,
}

#[derive(Debug, Clone)]
pub struct MarketDirectory {
    pub market: String,
    pub label: String,
    pub generated_at: Option<String>,
    pub rows: Vec<SymbolInfo>,
}

impl MarketDirectory {
    fn meta(&self) -> Value {
        json!({
            "market": self.market,
            "label": self.label,
            "generated_at": self.generated_at,
            "count": self.rows.len(),
        })
    }
}

#[derive(Debug)]
pub struct Directory {
    markets: Vec<MarketDirectory>,
    index: HashMap<String, usize>,
    by_symbol: HashMap<String, SymbolInfo>,
}

impl Directory {
    /// Load every directory beside `root`; a missing or broken file is skipped.
    pub fn load(root: &Path, universe: Arc<Universe>) -> Self {
        let mut markets: Vec<MarketDirectory> = Vec::new();
        for code in MARKET_ORDER {
            let path = root.join(format!("{}.json", code.to_lowercase()));
            let raw = match std::fs::read_to_string(&path) {
                Ok(raw) => raw,
                Err(error) => {
                    tracing::info!(%error, path = %path.display(), "symbol directory missing");
                    continue;
                }
            };
            let file: DirectoryFile = match serde_json::from_str(&raw) {
                Ok(file) => file,
                Err(error) => {
                    tracing::warn!(%error, path = %path.display(), "symbol directory unreadable");
                    continue;
                }
            };
            let label = file
                .label
                .clone()
                .filter(|value| !value.is_empty())
                .unwrap_or_else(|| market_label(code).to_string());
            let mut rows = file.symbols;
            for row in &mut rows {
                row.market = code.to_string();
            }
            markets.push(MarketDirectory {
                market: code.to_string(),
                label,
                generated_at: file.generated_at,
                rows,
            });
        }

        let mut directory = Self {
            index: markets
                .iter()
                .enumerate()
                .map(|(index, info)| (info.market.clone(), index))
                .collect(),
            markets,
            by_symbol: HashMap::new(),
        };
        directory.merge_universe(&universe);
        directory.reindex();
        directory
    }

    /// Add the curated US list: ETFs and sector labels the screener lacks.
    fn merge_universe(&mut self, universe: &Universe) {
        let Some(index) = self.index.get("US").copied() else {
            return;
        };
        let rows = &mut self.markets[index].rows;
        let known: HashMap<String, usize> = rows
            .iter()
            .enumerate()
            .map(|(index, row)| (row.symbol.clone(), index))
            .collect();
        let mut seen: HashSet<String> = known.keys().cloned().collect();

        for info in universe.all() {
            if let Some(&position) = known.get(&info.symbol) {
                let row = &mut rows[position];
                if row.sector.is_none() {
                    row.sector = info.sector.clone();
                }
                if row.industry.is_none() {
                    row.industry = info.industry.clone();
                }
                if row.category.is_none() {
                    row.category = info.category.clone();
                }
            } else if seen.insert(info.symbol.clone()) {
                rows.push(info.clone());
            }
        }
        rows.sort_by(|a, b| {
            let ac = a.market_cap.unwrap_or(0);
            let bc = b.market_cap.unwrap_or(0);
            bc.cmp(&ac).then_with(|| a.symbol.cmp(&b.symbol))
        });
    }

    fn reindex(&mut self) {
        self.by_symbol = self
            .markets
            .iter()
            .flat_map(|info| info.rows.iter().cloned())
            .map(|row| (row.symbol.clone(), row))
            .collect();
    }

    pub fn markets(&self) -> Vec<Value> {
        self.markets.iter().map(MarketDirectory::meta).collect()
    }

    pub fn is_empty(&self) -> bool {
        self.markets.is_empty()
    }

    pub fn market(&self, code: &str) -> Option<&MarketDirectory> {
        self.index
            .get(&code.trim().to_uppercase())
            .map(|&index| &self.markets[index])
    }

    pub fn get(&self, symbol: &str) -> Option<&SymbolInfo> {
        self.by_symbol.get(&symbol.trim().to_uppercase())
    }

    /// Filtered page of one market. Returns `None` for a market we do not serve.
    pub fn list(
        &self,
        market: &str,
        kind: Option<&str>,
        query: &str,
        limit: usize,
        offset: usize,
    ) -> Option<(usize, Vec<&SymbolInfo>)> {
        let info = self.market(market)?;
        let kind = kind.map(str::trim).filter(|value| !value.is_empty());
        let needle = query.trim().to_uppercase();
        let rows: Vec<&SymbolInfo> = info
            .rows
            .iter()
            .filter(|row| {
                kind.map(|kind| row.kind.eq_ignore_ascii_case(kind))
                    .unwrap_or(true)
            })
            .filter(|row| {
                needle.is_empty()
                    || row.symbol.to_uppercase().contains(&needle)
                    || row.name.to_uppercase().contains(&needle)
            })
            .collect();
        let total = rows.len();
        let page = rows.into_iter().skip(offset).take(limit).collect();
        Some((total, page))
    }

    /// Ranked matches across every venue, best first.
    pub fn search(&self, query: &str, limit: usize) -> Vec<&SymbolInfo> {
        let needle = query.trim().to_uppercase();
        if needle.is_empty() {
            return Vec::new();
        }
        let mut scored: Vec<(i64, &SymbolInfo)> = self
            .by_symbol
            .values()
            .filter_map(|row| score(row, &needle).map(|value| (value, row)))
            .collect();
        scored.sort_by(|(a_score, a), (b_score, b)| {
            a_score
                .cmp(b_score)
                .then_with(|| b.market_cap.unwrap_or(0).cmp(&a.market_cap.unwrap_or(0)))
                .then_with(|| a.symbol.cmp(&b.symbol))
        });
        scored
            .into_iter()
            .take(limit.max(1))
            .map(|(_, row)| row)
            .collect()
    }
}

#[cfg(test)]
mod tests {
    use super::*;

    fn temp_root(name: &str) -> std::path::PathBuf {
        let dir = std::env::temp_dir().join(format!("tv-directory-{name}-{}", std::process::id()));
        let _ = std::fs::remove_dir_all(&dir);
        std::fs::create_dir_all(&dir).unwrap();
        dir
    }

    fn write(root: &Path, code: &str, rows: Value) {
        std::fs::write(
            root.join(format!("{code}.json")),
            json!({ "label": code, "generated_at": "2026-01-01T00:00:00+00:00", "symbols": rows })
                .to_string(),
        )
        .unwrap();
    }

    fn universe(root: &Path) -> Arc<Universe> {
        let path = root.join("universe.json");
        std::fs::write(
            &path,
            json!({
                "symbols": [
                    { "symbol": "AAPL", "name": "Apple Inc.", "type": "stock",
                      "exchange": "NASDAQ", "sector": null, "industry": "Consumer Electronics",
                      "category": null, "market_cap": 4000000i64, "currency": "USD" },
                    { "symbol": "VTI", "name": "Total Market ETF", "type": "etf",
                      "exchange": "NYSE Arca", "sector": null, "industry": null,
                      "category": "Large Blend", "market_cap": 1000i64, "currency": "USD" }
                ]
            })
            .to_string(),
        )
        .unwrap();
        Arc::new(Universe::load(&path).unwrap())
    }

    fn sample(root: &Path) -> Directory {
        let universe = universe(root);
        write(
            root,
            "us",
            json!([
                { "symbol": "MSFT", "name": "Microsoft", "type": "stock", "exchange": "NASDAQ",
                  "market_cap": 3000000i64, "currency": "USD" },
                { "symbol": "AAPL", "name": "Apple Inc.", "type": "stock", "exchange": "NASDAQ",
                  "sector": "Technology", "market_cap": 4000000i64, "currency": "USD" }
            ]),
        );
        write(
            root,
            "de",
            json!([
                { "symbol": "SIE.DE", "name": "Siemens AG", "type": "stock", "exchange": "XETRA",
                  "market_cap": 120000i64, "currency": "EUR" }
            ]),
        );
        write(
            root,
            "l",
            json!([
                { "symbol": "AZN.L", "name": "AstraZeneca PLC", "type": "stock", "exchange": "LSE",
                  "market_cap": 220000i64, "currency": "GBp" }
            ]),
        );
        Directory::load(root, universe)
    }

    #[test]
    fn merges_universe_into_us_and_sorts_by_cap() {
        let root = temp_root("merge");
        let directory = sample(&root);
        let (total, rows) = directory.list("US", None, "", 10, 0).unwrap();
        assert_eq!(total, 3);
        assert_eq!(
            rows.iter().map(|row| row.symbol.as_str()).collect::<Vec<_>>(),
            vec!["AAPL", "MSFT", "VTI"]
        );
        let aapl = directory.get("AAPL").unwrap();
        assert_eq!(aapl.sector.as_deref(), Some("Technology"));
        assert_eq!(aapl.industry.as_deref(), Some("Consumer Electronics"));
        assert_eq!(aapl.market, "US");
        assert_eq!(directory.get("VTI").unwrap().kind, "etf");
        assert_eq!(directory.get("AZN.L").unwrap().market, "L");
        let _ = std::fs::remove_dir_all(&root);
    }

    #[test]
    fn filters_pages_and_rejects_unknown_markets() {
        let root = temp_root("filter");
        let directory = sample(&root);
        assert_eq!(directory.list("US", Some("etf"), "", 10, 0).unwrap().0, 1);
        assert_eq!(directory.list("US", None, "app", 10, 0).unwrap().0, 1);
        let (total, rows) = directory.list("US", None, "", 1, 1).unwrap();
        assert_eq!(total, 3);
        assert_eq!(rows[0].symbol, "MSFT");
        assert!(directory.list("XX", None, "", 10, 0).is_none());
        assert_eq!(directory.markets().len(), 3);
        let _ = std::fs::remove_dir_all(&root);
    }

    #[test]
    fn search_spans_every_venue() {
        let root = temp_root("search");
        let directory = sample(&root);
        let hits = directory.search("astra", 5);
        assert_eq!(hits.len(), 1);
        assert_eq!(hits[0].symbol, "AZN.L");
        let hits = directory.search("apple", 5);
        assert_eq!(hits[0].symbol, "AAPL");
        assert!(directory.search("   ", 5).is_empty());
        let _ = std::fs::remove_dir_all(&root);
    }
}
